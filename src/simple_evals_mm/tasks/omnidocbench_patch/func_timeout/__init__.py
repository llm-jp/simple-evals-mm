"""Stand-in for the `func_timeout` package inside the OmniDocBench evaluator container (put first on its PYTHONPATH by
tasks/omnidocbench.py; the evaluator's own code is unchanged).

The evaluator calls func_timeout(match_timeout_sec, match_gt2pred, args=...) once per page and falls back to its
chunked matching on FunctionTimedOut. The real package enforces the limit by raising an exception inside the running
thread; a thread stopped while it holds a lock (seen: logging._releaseLock) leaves the evaluator's other threads waiting
forever. Here the function runs in a forked child process instead, with the limit on its CPU time (RLIMIT_CPU), so a
busy machine does not push more pages past it; the child is killed on the limit (or after WALL_FACTOR x the limit of
wall time, at most WALL_CAP_S) and FunctionTimedOut is raised in the caller, which is never interrupted.

A fork from the evaluator's threads can inherit a lock another thread held at that moment. Seen (2026-12-15, Molmo3-8B):
children blocked for good in importlib's per-module lock, taken by the multiprocessing.Process start of the
evaluator's latex_to_text (the first import of multiprocessing.popen_fork by several threads at once); with no CPU and
no output the run was killed as stalled, five times. So the modules the matching imports lazily are imported here,
before any fork, and a child whose process tree uses no CPU for BLOCKED_S is killed and the call run again in a new
fork (up to BLOCKED_TRIES forks, then FunctionTimedOut): a blocked child is a fork artifact, not a slow page, and the
evaluator's own waits inside a page are shorter (latex_to_text: 30 s).
"""
# multiprocessing.* / queue: what multiprocessing.Process / Queue import on first use, imported here once,
# single-threaded, before any fork (see the docstring)
import multiprocessing.connection
import multiprocessing.popen_fork
import multiprocessing.queues
import multiprocessing.reduction
import multiprocessing.synchronize  # noqa: F401 - the first imports bind `multiprocessing`
import os
import pickle
import queue  # noqa: F401
import resource
import signal
import sys
import tempfile
import time

__version__ = "simple-evals-mm process stand-in 2"
WALL_FACTOR = 4  # wall-clock cap: WALL_FACTOR x the limit, at most WALL_CAP_S
WALL_CAP_S = 900.0  # under the runner's stall window (omnidocbench.EVAL_STALL_S): a waited-for child never stalls a run
BLOCKED_S = 120.0  # no CPU in the child's process tree for this long (at most 3/4 of the wall cap): blocked
BLOCKED_TRIES = 3
_POLL_S = 0.05
_CPU_POLL_S = 10.0


def _tree_cpu(pid):
    """CPU ticks (user + system) of process group `pid` (the child and its own children), or None without /proc."""
    if not os.path.isdir("/proc"):
        return None
    total = 0
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat") as f:
                fields = f.read().rsplit(")", 1)[1].split()
        except OSError:
            continue
        if int(fields[2]) == pid:  # state ppid pgrp ...: utime(11) stime(12)
            total += int(fields[11]) + int(fields[12])
    return total


class FunctionTimedOut(BaseException):  # the real one derives from BaseException too
    def __init__(self, msg="", timedOutAfter=None, timedOutFunction=None, timedOutArgs=None, timedOutKwargs=None):
        super().__init__(msg)
        self.msg, self.timedOutAfter = msg, timedOutAfter
        self.timedOutFunction, self.timedOutArgs, self.timedOutKwargs = timedOutFunction, timedOutArgs, timedOutKwargs


_BLOCKED = object()


def func_timeout(timeout, func, args=(), kwargs=None):
    """func(*args, **kwargs) in a forked child limited to `timeout` CPU seconds; its return value (pickled) or its
    exception is passed back; FunctionTimedOut when the limit is reached. A blocked child is forked again."""
    kwargs = kwargs or {}
    for _ in range(BLOCKED_TRIES):
        out = _run_once(timeout, func, args, kwargs)
        if out is not _BLOCKED:
            return out
    raise FunctionTimedOut(f"Function {getattr(func, '__name__', func)}: child blocked in {BLOCKED_TRIES} forks",
                           timeout, func, args, kwargs)


def _run_once(timeout, func, args, kwargs):
    """One forked child: its value, its exception raised, FunctionTimedOut, or _BLOCKED."""
    fd, path = tempfile.mkstemp(prefix="func_timeout_")
    os.close(fd)
    pid = os.fork()
    if pid == 0:  # child: never returns
        code = 0
        try:
            os.setpgid(0, 0)  # its own process group: _tree_cpu / killpg cover the child's children too
            # fresh stdout / stderr objects: the inherited ones may be locked by a thread that does not exist here
            # (loguru and logging re-create their own locks at fork)
            sys.stdout = open(1, "w", buffering=1, closefd=False)  # noqa: SIM115
            sys.stderr = open(2, "w", buffering=1, closefd=False)  # noqa: SIM115
            cpu = max(1, int(timeout + 0.999))
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
            try:
                out = ("ok", func(*args, **kwargs))
            except BaseException as e:  # noqa: BLE001 - passed back to the caller
                out = ("err", e)
            sys.stdout.flush()
            sys.stderr.flush()
            with open(path, "wb") as f:
                try:
                    pickle.dump(out, f)
                except Exception as e:  # noqa: BLE001 - an unpicklable value or exception
                    f.seek(0)
                    f.truncate()
                    pickle.dump(("err", RuntimeError(f"func_timeout stand-in: cannot pass back {out[0]}: {e!r}")), f)
        except BaseException:  # noqa: BLE001
            code = 1
        finally:
            os._exit(code)
    try:
        os.setpgid(pid, pid)  # also from here: no race with the child's own call
    except OSError:
        pass
    start = polled = changed = time.monotonic()
    wall = min(WALL_FACTOR * timeout, WALL_CAP_S)
    deadline, blocked_s = start + wall, min(BLOCKED_S, 0.75 * wall)
    cpu, blocked = None, False
    try:
        while True:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                break
            now = time.monotonic()
            if now - polled >= _CPU_POLL_S:
                polled, c = now, _tree_cpu(pid)
                if c != cpu:
                    changed, cpu = now, c
                blocked = c is not None and now - changed >= blocked_s
            if blocked or now > deadline:
                _kill_group(pid)
                os.waitpid(pid, 0)
                status = None
                break
            time.sleep(_POLL_S)
        if blocked:
            return _BLOCKED
        if status is not None and os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0 and os.path.getsize(path):
            with open(path, "rb") as f:
                kind, value = pickle.load(f)
            if kind == "ok":
                return value
            raise value
        raise FunctionTimedOut(f"Function {getattr(func, '__name__', func)} timed out after {timeout} seconds",
                               timeout, func, args, kwargs)
    finally:
        os.remove(path)


def _kill_group(pid):
    for kill in (lambda: os.killpg(pid, signal.SIGKILL), lambda: os.kill(pid, signal.SIGKILL)):
        try:
            kill()
        except OSError:
            pass
