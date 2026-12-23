# Resume and continue

The same command again: only the missing trials run:

```bash
sem run -m openrouter/qwen/qwen3.8-27b -d gpqa --job-name NAME
```

The same, from the stored config:

```bash
sem job resume -p jobs/NAME
```

Also regenerate the trials that failed transiently:

```bash
sem job resume -p jobs/NAME -f provider_failed
```

What a resume would do, and whether it is allowed:

```bash
sem job resume -p jobs/NAME --dry-run
```

A job resumes only when nothing that changes its results differs: settings, data, endpoint or server, and code. At
a later commit it resumes when the code change cannot affect its trials (a change to grading only is verified again
at the end); otherwise it is refused, with the changed files listed.

## Continue in a new job: `--from`

The same model, settings and datasets as NAME (and any datasets you add), in a new job:

```bash
sem run -m openrouter/qwen/qwen3.8-27b --effort high -d gpqa,mmmu \
    --from jobs/NAME --job-name NAME__v2 --dry-run
```

Then run it (only the trials that cannot be reused are generated):

```bash
sem run -m openrouter/qwen/qwen3.8-27b --effort high -d gpqa,mmmu \
    --from jobs/NAME --job-name NAME__v2
```

Per trial, `--from` copies the source's trial when it is still valid (same task, same request and settings),
verifies it again when only the grading changed (or only the task's answer: the request it renders is identical),
and generates the rest; `--dry-run` prints the counts and reasons.
Use it after a refused resume, after updating simple-evals-mm, or to add datasets to a finished setting.

## After a dataset change: `--reuse-unchanged`

A fix to a dataset (a new revision, a re-pinned source, an edited prompt of a few tasks) changes its module, so plain
`--from` generates every trial of that dataset again. With `--reuse-unchanged`, a trial is still copied when the
request the new code would send for it is the one it sent; only the tasks whose request changed are generated:

```bash
sem run -m openrouter/qwen/qwen3.8-27b --effort low -d scicode_verified \
    --from jobs/NAME --reuse-unchanged --job-name NAME__v2 --dry-run
```

The dry run lists per dataset the counts, the reasons and the tasks that would be generated. A served model's server
need not be up for it: without one, the plan uses the source job's settings and server manifest and says so
(`sem run` compares the real ones). Then run it without `--dry-run`. What is compared, per trial:

- the messages: the new code renders the task (the new data) and replays the trial's own answers for the later turns;
  every system and user text, every image (by content hash) and the dataset's assistant turns must equal the ones
  recorded in the trajectory;
- the rest of the request: the same model, resolved settings and request body, endpoint or server manifest and agent
  as the source job (otherwise the run is refused), the same seed;
- framework files changed since the trial: the message side (data loading, the dataset base) is covered by the
  rendered messages; the error policy only for trials that did not fail; the sampler code only when the golden
  request bodies of the job's API format are equal at both commits (this model's own body too) and the trial's max
  tokens were not refitted. A change to the agent, the trial code or an unknown file still generates every trial.

Every copied trial keeps its answer, timestamps and usage and records `reused_from` (source job, trial, the commit
that generated it, the reason); lock.json `derived_from` records the source and `reuse_unchanged`. All the dataset's
trials, copied or new, are graded again with the new verifier. `sem job show` reports the copies apart: their cost
was spent by the source job and is not in the new job's model cost. `sem jobs compare` sees a job generated on the
new data: the copies' requests are identical to what the new code sends.
