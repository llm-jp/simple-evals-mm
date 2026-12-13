# SPDX-License-Identifier: Apache-2.0
"""Stop a multimodal item from being split across prefill chunks.

vLLM already means to refuse this: `disable_chunked_mm_input` is forced on for Molmo3 because the
converted config sets `is_mm_prefix_lm` (`vllm/platforms/cuda.py:317-327`), which makes the image
span bidirectional. But the rollback implementing it only fires while the request is still *before*
the item:

    if (disable_chunked_mm_input and num_computed_tokens < start_pos
            and num_computed_tokens + num_new_tokens < start_pos + num_encoder_tokens):
        num_new_tokens = max(0, start_pos - (num_computed_tokens + shift_computed_tokens))

and that rollback is itself what leaves a request sitting at exactly
`num_computed_tokens == start_pos`. On the next step the `<` no longer holds, the guard is skipped,
and a token budget smaller than the image (the budget is shared with every other request in the
step) splits it. Measured: at `max_num_batched_tokens=4096, max_num_seqs=16` the head primed on 521
and then 511 of an image's 529 high-res positions on consecutive runs; at `max_num_seqs=1` the same
workload is clean, because one request always has the whole budget.

A split image cannot be repaired downstream. The bidirectional range covers the whole item
(`gpu_model_runner.py:2368`), but the first chunk's queries can only attend to keys already in the
cache, so its image rows never see the second chunk's tokens. The hidden states therefore differ
from an unsplit prefill, and with them both the LM output and the grounding head's `patch_k`, which
projects exactly those rows. So this has to be prevented, not accommodated.

The fix re-applies the coverage test after the fact, with the `num_computed_tokens < start_pos`
precondition dropped. Upstream's own formula already yields zero when the request is sitting on the
boundary, and the caller skips a request scheduled zero tokens, so it simply waits for a step with
room. It cannot starve: `compute_mm_encoder_budget` guarantees
`max_num_batched_tokens >= max_tokens_per_mm_item` whenever `disable_chunked_mm_input` is set, so a
request scheduled first in a step always fits.
"""


def clamp_to_whole_items(mm_features, num_computed_tokens, scheduled, shift_computed_tokens=0):
    """Tokens to schedule so no multimodal item is left half-covered, or None if none is.

    Split out from the patch so it can be tested without an engine: it is pure arithmetic over
    `(offset, length)` pairs. `mm_features` must be ordered by offset, as vLLM keeps it.
    """
    end = num_computed_tokens + scheduled
    for feature in mm_features or ():
        start = feature.mm_position.offset
        length = feature.mm_position.length
        # Untouched this step, or covered end to end. Items finished in an earlier step take the
        # second branch, since their end is at or below `num_computed_tokens`.
        if start >= end or start + length <= end:
            continue
        # Partially covered. Stop short of the item, which is zero tokens when we are already
        # standing on its first token -- the case upstream's `<` precondition misses.
        return max(0, start - (num_computed_tokens + shift_computed_tokens))
    return None


def align_model_runner_version() -> None:
    """Make the config agree with the model runner vllm-omni actually builds, so a resume works.

    vllm-omni downgrades the *worker* to the v1 model runner and tells nobody:

        # vllm_omni/worker/gpu_ar_worker.py:108
        if self.use_v2_model_runner:
            logger.warning("OMNI GPUARWorker forces v1 model runner for omni hooks.")
            self.use_v2_model_runner = False
        self.model_runner = GPUARModelRunner(...)

    That assignment is local to the worker. The scheduler, in the engine core process, reads
    `vllm_config.use_v2_model_runner` for itself (`v1/core/sched/scheduler.py:290`) and still
    believes v2 is in use -- so when a preempted request comes back it takes the v2 branch, folding
    it into `scheduled_new_reqs` and putting the tokens it already generated in
    `NewRequestData.prefill_token_ids` (`v1/core/sched/scheduler.py:1088-1101`). No v1 worker runner
    reads that field. The v1 branch instead routes the request through `scheduled_resumed_reqs`,
    where `CachedRequestData` carries the tokens in a form the runner does read.

    So the resumed request arrives with its generated positions left at the `-1` the token buffer
    was initialised with, and dies in the vocabulary embedding gather. `-1` trips the same
    "index out of bounds" assert as a too-large id, and being a device-side assert it poisons the
    CUDA context, so it kills the engine core rather than failing the request. Measured on a
    778-token prompt preempted after 5 generated tokens:
    `out_of_range=5 at=[778, 779, 780, 781, 782] vals=[-1, -1, -1, -1, -1]`.

    None of this is Molmo3-specific -- any model preempted under vllm-omni's AR worker gets `-1`
    token ids back. Aligning the config with the runner that will actually be built is a smaller and
    more honest fix than teaching the scheduler's v2 branch about a v1 runner, and `setdefault`
    leaves an explicit choice alone.

    Must run before the config is read, which is why `register()` calls it first: `envs` starts
    caching after service initialisation, and the scheduler latches the value in its constructor.
    """
    import os

    os.environ.setdefault("VLLM_USE_V2_MODEL_RUNNER", "0")


def install_forced_preemption() -> None:
    """Preempt a request once it has generated `MOLMO3_FORCE_PREEMPT_AFTER` tokens. Testing only.

    Preemption is otherwise very hard to provoke on purpose. `num_gpu_blocks_override` is vLLM's own
    knob for it, but for this model it does not reach a clean preemption: the pool must hold one
    `max_model_len` request, sizing it to one request makes the scheduler *queue* instead of evict,
    and shrinking it far enough to evict starves the image cache -- which is a KV cache group
    drawing on the same blocks -- into a device-side assert.

    Forcing the transition directly avoids all of that and exercises exactly the path a real
    eviction takes: `_preempt_request` is vLLM's own routine, so blocks and the encoder cache are
    freed, `num_computed_tokens` is zeroed and the request returns to the waiting queue just as it
    would under memory pressure. Preempting *before* the step is scheduled keeps the output
    consistent with a request that is already gone.

    Each request is preempted at most once, which terminates while still putting *every* request
    through the resume path. That is what lets the parity suite double as the replay test: a request
    preempted mid-generation has to come back and still match the HF reference token for token, and
    a suite where only the first request was ever preempted would leave the segmentation and
    multi-image cases untested.
    """
    import os
    import time

    after = os.environ.get("MOLMO3_FORCE_PREEMPT_AFTER")
    if not after:
        return

    from vllm.v1.core.sched.scheduler import Scheduler

    threshold = int(after)
    original = Scheduler.schedule
    if getattr(original, "_molmo3_forced_preempt", False):
        return

    def schedule(self, *args, **kwargs):
        # Release a request held out to put a real step between eviction and resume. Without that
        # gap the eviction and the resume happen in one `schedule()` call, so the resume is scheduled
        # before the in-flight step's token has been committed to `all_token_ids` -- a state real
        # memory pressure cannot produce, because the step that evicts a request necessarily runs
        # without it. Measured on stock vLLM: same-step resume duplicates the in-flight token, and a
        # one-step gap is clean. So conclusions drawn without the gap are about the harness.
        held = self.__dict__.get("_molmo3_held")
        if held is not None:
            self.__dict__["_molmo3_held_for"] = self.__dict__.get("_molmo3_held_for", 0) + 1
            if self.__dict__["_molmo3_held_for"] > 1:
                self.waiting.prepend_request(held)
                print(f"[molmo3-sched] releasing {held.request_id} after a held step: "
                      f"all_token_ids={len(held.all_token_ids)} "
                      f"placeholders={held.num_output_placeholders}", flush=True)
                self.__dict__["_molmo3_held"] = None

        done = self.__dict__.setdefault("_molmo3_preempted", set())
        # One at a time while holding: the held request is parked here with nothing else referencing
        # it, so a second preemption would drop the first for good and the engine would wait forever.
        if self.__dict__.get("_molmo3_held") is not None:
            return original(self, *args, **kwargs)
        for request in list(self.running):
            if request.request_id not in done and request.num_output_tokens >= threshold:
                print(
                    f"[molmo3-sched] FORCING preemption of {request.request_id} after "
                    f"{request.num_output_tokens} generated tokens (testing only); "
                    f"placeholders={request.num_output_placeholders} "
                    f"all_token_ids={len(request.all_token_ids)} "
                    f"prompt={len(request.prompt_token_ids or ())}",
                    flush=True)
                self.running.remove(request)
                self._preempt_request(request, time.monotonic())
                done.add(request.request_id)
                # Holding needs someone else to keep the engine core busy, or it goes idle on an
                # empty waiting queue and no later `schedule()` runs to release this one. With a
                # single request in flight the gap cannot be simulated at all, so say so rather than
                # letting a same-step resume pass for a preemption test.
                if len(self.running) or len(self.waiting):
                    self.waiting.remove_requests([request])
                    self.__dict__["_molmo3_held"] = request
                    self.__dict__["_molmo3_held_for"] = 0
                else:
                    print(
                        "[molmo3-sched] WARNING: only request in flight, so it resumes in this same "
                        "step -- before the in-flight token is committed. That is not a state real "
                        "preemption produces; run >=2 concurrent requests to exercise the real one.",
                        flush=True)
                # `_preempt_request` puts it straight back on the waiting queue, so this same
                # `schedule()` call will resume it -- whereas real memory pressure always leaves a
                # step in between, because the step that evicted the request necessarily ran without
                # it. One thing depends on that gap: `_make_cached_request_data` fills the
                # `all_token_ids` entry only for a request absent from `prev_step_scheduled_req_ids`
                # (scheduler.py:1368), which is refreshed at the *end* of `schedule()` (:1118), and
                # the runner then reads that entry unconditionally under async scheduling. Without
                # the gap it is a KeyError that says nothing about preemption.
                #
                # So the gap is simulated where it is actually observed rather than by holding the
                # request back a step: holding it deadlocks whenever it is the only request in
                # flight, since the engine core goes idle with an empty waiting queue and no later
                # `schedule()` ever runs to release it.
                self.prev_step_scheduled_req_ids.discard(request.request_id)
                break
        return original(self, *args, **kwargs)

    schedule._molmo3_forced_preempt = True
    Scheduler.schedule = schedule


def install_pressure_probe() -> None:
    """Report how close the engine is to needing a preemption, gated on MOLMO3_PRESSURE_PROBE=1.

    Stress runs kept producing zero preemptions with no way to tell how far off they were: vLLM's
    periodic metrics line (which carries running/waiting counts and KV usage) does not appear in the
    vllm-omni server log at all, so utilization is invisible. Preemption is only reached when
    `allocate_slots` returns None for a *running* request (scheduler.py:603), which needs the pool to
    hold the prompts but not the grown sequences -- a window you cannot aim for blind.
    """
    import os

    if os.environ.get("MOLMO3_PRESSURE_PROBE") != "1":
        return

    from vllm.v1.core.sched.scheduler import Scheduler

    original = Scheduler.schedule
    if getattr(original, "_molmo3_pressure_probe", False):
        return

    def schedule(self, *args, **kwargs):
        output = original(self, *args, **kwargs)
        step = self.__dict__.get("_molmo3_step", 0) + 1
        self.__dict__["_molmo3_step"] = step
        if step % 20 == 0:
            free = used = total = -1
            try:
                blocks = self.kv_cache_manager.block_pool
                free = blocks.get_num_free_blocks()
                total = blocks.num_gpu_blocks
                used = total - free
            except AttributeError:
                pass
            print(f"[molmo3-pressure] step={step} running={len(self.running)} "
                  f"waiting={len(self.waiting)} blocks_used={used}/{total} "
                  f"({100.0 * used / total if total > 0 else float('nan'):.1f}%)", flush=True)
        return output

    schedule._molmo3_pressure_probe = True
    Scheduler.schedule = schedule


def install_state_survival_probe() -> None:
    """Report whether each scheduled request still has its entry in `model_intermediate_buffer`.

    Testing only, gated on `MOLMO3_STATE_PROBE=1`. Hooked on the runner rather than the model
    because this has to run *before* `embed_input_ids`, which is where a resumed request currently
    fails -- and because `embed_input_ids` never receives the buffer, so the model cannot see it.

    What it settles: vllm-omni pops that buffer only for finished requests, and vLLM reuses
    `self.requests[req_id]` across a resume (replacing only `block_ids`), so a preempted request
    should come back with its grounding state intact. "Intact" is the hazard as much as the
    opportunity: the handle inside it still looks usable while naming blocks vLLM has reassigned.
    """
    import os

    if os.environ.get("MOLMO3_STATE_PROBE") != "1":
        return

    from vllm_omni.worker.gpu_ar_model_runner import GPUARModelRunner

    original = GPUARModelRunner.execute_model
    if getattr(original, "_molmo3_state_probe", False):
        return

    def execute_model(self, scheduler_output, *args, **kwargs):
        buffer = getattr(self, "model_intermediate_buffer", None)
        if buffer is not None:
            cached = getattr(scheduler_output, "scheduled_cached_reqs", None)
            resumed = set(getattr(cached, "resumed_req_ids", None) or ())
            scheduled = [r.req_id for r in
                         getattr(scheduler_output, "scheduled_new_reqs", None) or ()]
            for req_id in scheduled:
                print(
                    f"[molmo3-probe] new req {req_id}: in_buffer={req_id in buffer} "
                    f"keys={len(buffer)}", flush=True)
            for req_id in resumed:
                state = (buffer.get(req_id) or {}).get("molmo3_grounding_state")
                # The two numbers the resumed-token recovery depends on:
                # `output_token_ids = all_token_ids[-num_output_tokens:]`. They agree only if
                # `num_output_tokens` counts tokens that exist, and the scheduler adds
                # `num_output_placeholders` to it, which under async scheduling counts a token that
                # has been scheduled but not yet sampled.
                try:
                    at = cached.req_ids.index(req_id)
                    print(
                        f"[molmo3-probe] RESUMED accounting {req_id}: "
                        f"num_output_tokens={cached.num_output_tokens[at]} "
                        f"all_token_ids={len(cached.all_token_ids.get(req_id) or ())} "
                        f"num_computed_tokens={cached.num_computed_tokens[at]}", flush=True)
                except (AttributeError, ValueError, IndexError, TypeError) as err:
                    print(f"[molmo3-probe] RESUMED accounting unavailable: {err!r}", flush=True)
                print(
                    f"[molmo3-probe] RESUMED req {req_id}: in_buffer={req_id in buffer} "
                    f"state={'present' if state is not None else 'gone'}"
                    + (f" is_primed={state.is_primed} images_absorbed={state.images_absorbed}"
                       f" last_image_position={state.last_image_position}"
                       if state is not None else ""), flush=True)
        return original(self, scheduler_output, *args, **kwargs)

    execute_model._molmo3_state_probe = True
    GPUARModelRunner.execute_model = execute_model


def install() -> None:
    """Patch the base scheduler in this process. Idempotent.

    `MOLMO3_SCHEDULER_PATCH=0` skips it, which is how the split is reproduced on demand.
    """
    import os

    from vllm.v1.core.sched.scheduler import Scheduler

    debug = os.environ.get("MOLMO3_SCHEDULER_DEBUG") == "1"

    install_forced_preemption()
    install_pressure_probe()
    install_state_survival_probe()

    if os.environ.get("MOLMO3_SCHEDULER_PATCH") == "0":
        return

    original = Scheduler._try_schedule_encoder_inputs
    if getattr(original, "_molmo3_patched", False):
        return

    def _try_schedule_encoder_inputs(
        self, request, num_computed_tokens, num_new_tokens, encoder_compute_budget,
        shift_computed_tokens=0,
    ):
        result = original(
            self, request, num_computed_tokens, num_new_tokens, encoder_compute_budget,
            shift_computed_tokens)
        if not self.scheduler_config.disable_chunked_mm_input:
            return result
        scheduled = result[1]
        if scheduled == 0:
            return result

        if debug:
            # The state upstream's precondition stops checking: sitting at or inside an item. It
            # is entered routinely -- five requests were in it at the recorded failure -- and only
            # becomes a split when the step's share also lands short, which is why the split
            # itself is rare and timing-dependent. Counting the state, not just the split, is what
            # makes a zero here mean something.
            for feature in request.mm_features or ():
                start = feature.mm_position.offset
                if start <= num_computed_tokens < start + feature.mm_position.length:
                    print(
                        f"[molmo3-sched] inside a multimodal item with upstream's guard off: "
                        f"num_computed_tokens={num_computed_tokens} start_pos={start} "
                        f"length={feature.mm_position.length} scheduled={scheduled}",
                        flush=True)

        clamped = clamp_to_whole_items(
            request.mm_features, num_computed_tokens, scheduled, shift_computed_tokens)
        if clamped is None:
            return result
        # Printed rather than logged: this runs in the stage engine core subprocess, whose stdout
        # *is* forwarded to the parent log, while a logger outside vLLM's own `vllm.*` namespace
        # gets no handler and is silently dropped -- which cost a run to notice. Whether the gap is
        # being hit is not otherwise observable: the split it produces is silent unless the
        # grounding head happens to notice a partial image.
        if debug:
            print(
                f"[molmo3-sched] deferring a request whose multimodal item would have split: "
                f"num_computed_tokens={num_computed_tokens} scheduled={scheduled} -> {clamped}",
                flush=True)
        # Re-run rather than editing the result, so the encoder budget and cache accounting are
        # redone for the shorter range by the code that owns them.
        return original(
            self, request, num_computed_tokens, clamped, encoder_compute_budget,
            shift_computed_tokens)

    _try_schedule_encoder_inputs._molmo3_patched = True
    Scheduler._try_schedule_encoder_inputs = _try_schedule_encoder_inputs
    # Unconditional: this runs in a subprocess, so without it there is no way to tell a patch that
    # never fired from a patch that was never installed.
    print(f"[molmo3-sched] chunking guard installed on {Scheduler.__name__}", flush=True)
