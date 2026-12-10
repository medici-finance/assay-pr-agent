# Martian-50

The [Martian Code Review Benchmark](https://github.com/withmartian/code-review-benchmark#offline--fixed-dataset-reproducible-results) offline set holds 50 public pull requests from five repositories and 173 human-verified golden comments. This rig runs the pinned Assay reviewer over those pull requests once, then judges and scores the result with the benchmark's own pipeline and scorer. It makes no leaderboard submission.

The set is a held-back test here. Its cases and answer key are public, so treat it as hidden by freezing before the first review and by keeping the two sides apart:

- **The review side** gets the frozen base and head of each case and the pull request's title and body, and nothing else: `manifest.json` holds no golden link. Golden comments, the benchmark's own annotation comment, later fixes, other tools' findings and judge inputs stay on the scoring side, which reaches them through `golden.json`.
- **The scoring side** reads the published reviews, the golden comments and the judges.
- **Before scoring**, compare the roster with every earlier development roster (`--roster`, repeatable). If any case overlaps, report the full 50-case result and the overlap-free subset side by side; `results.md` carries both.
- **Keep the results** in a separate ledger series, and out of candidate selection, prompt changes and calibration. Compare with a published score only when the roster, the judge and the scoring profile match.

The benchmark's judges are called by key through an OpenAI-compatible endpoint, not by subscription. Freeze the reviewer, the tier, the benchmark revision, the judge models and the scoring profile before the first review; `freeze.json` holds all of them.

## Rerun from a fresh full Git clone

Use a POSIX host with Git, Python 3.12, uv, the `gh` CLI and the reviewer's provider CLI. Authenticate `gh` to the account that reads public pull requests, and sign in to the provider CLI with its subscription (for Claude Code, a Claude.ai subscription: `claude auth login`; an API key or a token in the environment is never used). Pass the trial's development rosters so the overlap check covers them; a ReviewBench run's `manifest.json` is one. A case overlaps a roster row that names its repository and pull request number, or its head commit; a shared base commit is not an overlap, because other pull requests were opened against it.

```sh
rig="$PWD/benchmarks/martian-50"
run="$PWD/.benchmark-runs/martian-50"
mkdir -p "$(dirname "$run")"
"$rig/prepare.sh" "$run" --tag v0.13.0 --provider claude --model claude-sonnet-5-5 -- \
  --roster "$PWD/.benchmark-runs/reviewbench-219/manifest.json" --roster <development-roster.json>
"$run/reviewer/.venv/bin/python" "$run/run.py"
"$run/reviewer/.venv/bin/python" "$run/export.py" "$run"
MARTIAN_API_KEY=<key> MARTIAN_BASE_URL=<endpoint> python3 "$run/score.py" "$run"
```

Preparation makes no model call. It pins the Assay revision (`--tag`, else the checkout's own commit), stages the reviewer, fetches the benchmark at the revision this rig was read from, verifies it, and freezes the roster. Each review then fetches both revisions of its case into a disposable checkout and writes a receipt and findings under the run's tier, as the [ReviewBench-219](../reviewbench-219/README.md) rig does. The review runner reads the frozen reviewer once, stops early without the provider's login and refuses a run whose `reviewer.json` no longer matches the freeze, refuses a manifest edited since the freeze before any checkout, and ends with one sentence naming the file when `reviewer.json` is not a reviewer; refuses a run that a review has tied to another reviewer, and gives each review the frozen reviewer it started with. Each review asks the provider CLI itself, so its receipt names the login reported before it, confirms its checkout holds both revisions of its case, and ties the run to the frozen reviewer. The last review to end without a review gives the tie back when the run holds none; the freeze still names the frozen reviewer, so a misspelt model is corrected by preparing a new run directory, which makes no model call. A review asked to terminate (`SIGTERM` or `SIGHUP`) gives its account of the tie back as one that fails does; one killed outright does not, and an unpublished run then keeps its tie. The runner visits every case, skips a case already reviewed, and stops the whole run when one case fails. The export refuses a run that lacks a review unless `--allow-incomplete` is given. Scoring resumes from the judgments an earlier call saved. A saved judgment is kept only for a case whose exported comments are unchanged since it was made (`judged.json` records what each was made for): a case whose comments changed is grouped and judged again, and the others are not judged again. `--rescore` scores saved judgments without calling a judge and refuses a case judged for another export; `--judge <model>` scores with one frozen judge only.

## What is frozen, and how it is scored

**Revisions.** The benchmark lists each case by the pull request it was taken from. A case keyed by, or pointing at, a pull request of the original repository is read from that pull request's current base and head. The other cases were assembled inside a benchmark repository and are read from its copy. `manifest.json` records the source of every case under `revision_source`, and `golden.json` links each case's index to its golden entry. An original pull request updated after the benchmark copied it is reviewed at its newer revisions, which the published tools did not see; the manifest holds the exact commits.

**Review.** One call per case on the frozen tier, with the pull request's title and body as the author's description, by the same pinned driver ReviewBench-219 uses. A case over the tier's budget is a review with no findings and counts against recall.

**Export.** Each finding becomes one line-specific review comment, in the shape the benchmark's download step writes. A case without a published review is exported with no comments, so it also counts against recall. `export.json` lists the review state of every case.

**Scoring.** The benchmark's pipeline normally asks a model to split each tool's review text into separate issues. An Assay review is already one issue per finding, so the export is written to each judge's `candidates.json` directly and no extraction call is made. The pinned duplicate-grouping and judging steps then run for this tool alone, and the benchmark's own `score_profiles.py` computes precision, recall and F1 for the strict, core and all profiles. The judge accepts semantic matches, as the benchmark defines them. `results.json` also recomputes every published tool under the same judge and scorer for context, where the benchmark publishes results for that judge; a custom judge has none and reports its own evaluations alone.

Each judge is a model ID at the endpoint named by `MARTIAN_BASE_URL`, called with `MARTIAN_API_KEY`; both are read from the environment and never from a file. The default judges are the three the benchmark publishes results for; freeze others with `--judge <model>`. A case the judge left with an error is listed under `with_judge_errors`, and its scores are not complete until it is judged again.

Not exercised by this rig's own tests: a live review, a live judge call and a leaderboard submission.
