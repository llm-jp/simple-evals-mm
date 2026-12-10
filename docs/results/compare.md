# Compare results

Two jobs can be compared on a dataset when they asked the model the same questions in the same way and scored the
answers the same way. Jobs made at the same commit always can. Jobs made at different commits (other versions) can
too, as long as nothing that decides the prompts or the rewards of **that dataset** changed between them; a version
number alone does not say so ([Versioning](../versioning.md)). `sem jobs compare` checks it per dataset:

```bash
sem jobs compare jobs/mine jobs/theirs
```

```mermaid
flowchart TD
    A[Same tasks and dataset settings?<br/>datasets.lock digest, resolved args] -- no --> X[✗ not comparable]
    A -- yes --> B[Same prompts actually sent?<br/>texts and image hashes, task by task]
    B -- no --> X
    B -- yes --> C[Request body of a model changed<br/>between the commits? golden snapshot]
    C -- yes --> R[? review by hand]
    C -- no --> D[Scoring changed between the commits?<br/>golden rewards; the judge identity]
    D -- yes --> G[↻ comparable after sem job regrade<br/>of the older job at the newer commit]
    D -- "no snapshot to tell" --> R
    D -- no --> OK[✓ comparable]
```

| Mark | Meaning | What to do |
|---|---|---|
| ✓ | same tasks, same prompts, same scoring | compare |
| ↻ | same prompts; the scoring (verifier code or judge) differs | `sem job regrade` the older job at the newer commit (no model calls), then compare |
| ? | something changed that the checks cannot decide | read the note; once checked, record it (the leaderboard spec's `comparability_reviewed`) |
| ✗ | other tasks, settings or prompts | not comparable: rerun one of them at the other's version |

Examples:

| Change between the two jobs' commits | Result |
|---|---|
| a new dataset added, the site code edited | ✓ (other datasets' files only) |
| a framework file changed, but every task was sent the same prompt | ✓, the changed files listed as a note |
| a verifier bug fix (e.g. a regex) | ↻ when the dataset's golden rewards changed, else ✓ |
| another `--judge-model` | ↻ |
| the dataset's prompt template changed | ✗ (the prompts sent differ) |
| a dataset arg such as LiveCodeBench's date window | ✗ (other tasks); the same window given explicitly or by default is ✓ |
| an upstream answer fix (the data's revision and `tasks_sha256` change, the prompts do not) | ✗ for jobs generated before; ✓ once they are regraded at the new data ([answer-only change](../jobs/regrade.md#tasks-that-changed-since-generation)) |

`sem site build` runs the same check on every leaderboard column. A finding checked by hand goes under
`comparability_reviewed` in `site/leaderboard.yaml`: `match` (a substring of the finding), `note` (why it does not
matter) and, optionally, `dataset` (only that column). A dataset whose prompts depend on the model's own answers
(a follow-up turn sent only after some answers, or a step that quotes the model's earlier code) shows ✗ for the
prompts and needs such a review: check that the turns the model did not shape are identical.

## Across versions

Each release lists the datasets it changes (`sem datasets diff <previous tag> <tag>`, see
[Data locks and snapshots](../datasets/data-locks.md#what-a-release-changes)); `sem jobs compare` decides for actual
jobs from what they recorded. To put your results next to another team's, see [Sharing](sharing.md).
