# ReviewBench-219

The frozen pilot used Codex Sol 6.2 via ChatGPT subscription for both the Assay reviewer and the semantic matching judge. Regular and Max each reviewed the same 219 public PR revisions once. The official leaderboard uses a different judging configuration. The runnable experiment here reproduces those two arms. [Upstream methodology](https://github.com/review-bench/ReviewBench/blob/86b8fd643e7bbcf41d1cdddd54cc450a420075d1/docs/METHODOLOGY.md)

## Rerun from a fresh full Git clone

Use a POSIX host with Git, Python 3.12, uv, Node.js 22 or later, npm and the Codex CLI. Authenticate Codex with a ChatGPT subscription for live review and judging. To review with Claude Code instead, install it and sign in with a Claude.ai subscription (`claude auth login`); the review runs on a subscription only: an API key, a Console account or a token in the environment is never used, because the login check asks the CLI, and the review runs, with those left out of the environment. Judging still uses Codex. The preparation step downloads the pinned dataset and dependencies, validates all PR identities and installs the Assay revision used for the published run. It makes no model calls. The parent directory of the chosen run path must exist.

```sh
rig="$PWD/benchmarks/reviewbench-219"
run="$PWD/.benchmark-runs/reviewbench-219"
mkdir -p "$(dirname "$run")"
"$rig/prepare.sh" "$run"
```

To test a release, fetch its tag and use `"$rig/prepare.sh" "$run" --tag v0.12.0` in a fresh directory. Pass `--provider claude --model claude-sonnet-5-5` (or `--provider codex --model <id>`) to choose the reviewer; `--provider claude` without `--model` is refused. Preparation writes the choice to `reviewer.json`, and every receipt records the provider, the model and the login the provider CLI reported. A Claude review runs on the operator's own Claude Code sign-in and does not wait on a usage window, because only the Codex CLI reports one. The candidate's agent name is `assay-<tier>-<model>`, so each reviewer is scored under its own name. A run directory prepared without `reviewer.json` reviews with Codex Sol, as the published baselines did. A run stays with its reviewer: the first review in a run directory to pass every check ties it to that reviewer in `reviewer-bound.json`, and any other reviewer is refused from then on, as is a run whose earlier reviews came from another reviewer. The runner reads the choice once, refuses such a run before any checkout (by its tie when it has one, else by its published reviews; a published review whose receipt is missing is named, with how to recover) and stops early without the provider's login; it writes no tie, so a run in which no review got that far can be taken by another reviewer. A review publishes only in a run that is still its own, checked again under the claim lock. A review that ends without publishing one, in a run that has published none, gives the tie back: a misspelt model can then be corrected in `reviewer.json` and the run started again. A run that has published a review keeps its tie, and so does a tie another reviewer holds. The runner gives each review the reviewer it started with. Each review asks the provider CLI itself, so its receipt names the login reported before it, confirms its checkout is a working checkout at the head of its case that holds its base, and refuses a `reviewer.json` changed after startup. Preparation peels the tag to its full commit SHA in `assay-pin.json`. Keep the source clone and tag available for tagged runs so each review can confirm the current ref still points to the prepared commit. Omitting the tag selects the historical reviewer, which runs from the prepared directory alone. Both check the installed package against the pin and record the revision in each receipt. The summary rejects receipts from another revision.

The following commands consume subscription usage. The judge requires the model ID `gpt-6.2-sol`. Keep the run directory to resume after interruptions. The review phase fetches the public benchmark mirrors or original PR repositories at the pinned base and head, makes a disposable checkout for each case, and writes per-tier receipts and findings. The matcher requires both PR identity and same-file anchors, and records the provider-reported usage for each uncached judgment.

Resume an older prepared run with the scripts and reviewer environment staged by its original preparation. If it predates `assay-pin.json` and you copied in newer scripts, restore the original scripts from that preparation. For a pinned comparison, prepare a separate run directory. Creating a pin in the old directory would leave existing reviews without verified release provenance.

Keep the per-tier `attempts/` directories with the findings and scores. Publishing the candidate commits the review, and the candidate identifies its exact attempt receipt by ID and hash. In a pinned run, the matcher checks each candidate's receipt, findings and pin before scoring or reusing a saved score. The runner refreshes the copy in `receipts/` after publication when possible. A failed rerun leaves the published candidate and receipt copy in place. The summary counts published candidates awaiting judgment, including candidates that replaced a previously scored version. It uses the latest failed attempt for a case without a candidate. For older candidates without an attempt ID, the matcher and summary check the receipt copy against the saved hash in pinned runs.

```sh
"$run/reviewer/.venv/bin/python" "$run/run.py"
python3 "$run/judge.py" "$run"
python3 "$run/status.py"
```

For a two-tier smoke, pass `0` to `run.py` and `--first` to judge.py. Run `status.py` to see the paired denominator. It writes `results.json`, `results.md` and the per-PR ledger `assignments.csv` into the run directory, then reads the ledger back and fails if either precision or any count disagrees with the summary. Pass a run directory as its only argument to read one other than the script's own. Successful cases and matching judgments are checkpointed. Within a PR the historical matcher retains earlier batches in the conversation, so its input can grow with the number of comparisons. The judge runs sequentially and records each returned turn’s usage under `judge-attempts/` before validating the mapping. `judge.py` runs the matcher and its judge calls in one process group and stops the whole group when the matcher exits or is stopped. `run.py` runs each review the same way and stops it on timeout or shutdown. A call stopped that way returns no usage report, so its usage is not recorded. Interrupt with Ctrl-C, SIGTERM or SIGHUP, which kill those groups at once. A mirror fetch that fails or stalls past its timeout falls back to the original repository. Use a new run directory for an independent replicate. Differences in model outputs and CLI versions can change live results.

### Known limits of interruption

- An interrupt during a subscription quota read can leave its `codex app-server` running: the reader runs in its own process group, which the matcher's group stop does not reach.
- An interrupt at the instant a wrapper launches a child, between the launch and its registration, can leave that child (Node, a review or a quota reader) running unsupervised.
- Ctrl-Z suspends only the wrapper, not the groups it started. Git commands are not grouped; they are bounded by their own timeouts.
- Run the wrappers under a process that reaps orphans. When the wrapper is PID 1 in a container, pass `--init`.

After an interrupted run, check for leftover `node`, `codex` and `review.py` processes and stop them before resuming. A leftover matcher keeps the run's `judge.lock`.

## Recorded results

[Full Regular/Max report](results/results.md) · [Structured results](results/results.json) · [438 assignment rows with per-severity counts and what each receipt says the pipeline did](results/assignments.csv). Grounded precision counts matches to positive references among findings matched to a reviewed reference. Grounded recall counts positive reference defects covered. Strict precision counts every unmatched prediction as a false positive: TP over all findings. Actual input includes the cached portion.

Each ledger row also carries its receipt's accounting: `state` (`reviewed`, `degraded`, `over-budget` or `partial`), `dropped` with one `dropped_<reason>` column per reason, `omitted` and `omitted_files` (outside the review's coverage), `degraded_files` (left out by the token limit or a failed pass), `verification_state`, `verification_before` and `verification_after`, `unverified` findings, `unlabelled` findings (no status) and `cap_omitted` (removed by the tier's finding limit). A receipt without a field leaves its cell blank; the report's totals say how many receipts lack each field and never read a blank as zero. `python3 ../verify_results.py` recomputes both precisions and these counts from the committed ledger. The per-tier `receipts/`, `grounded/` and `findings/` directories that `status.py` reads are not committed and exist only in the run directory of the recorded run, so from a checkout `verify_results.py` checks the ledger against the summary rather than against the receipts, and the accounting columns cannot be regenerated without running the reviews and the judge again.

[Frontier comparison snapshot](results/cost-quality.md) and [upstream PR-Agent comparison snapshot](results/comparison.md) capture separate ongoing trials at their recorded timestamps and denominators. They are historical comparisons; this entry point runs the completed Regular/Max baseline. [Cross-experiment ledgers](../run-ledger/README.md)


After preparation, `python3 benchmarks/reviewbench-219/check_matcher.py "$run"` verifies cache reuse and failed-attempt metering with a stub judge. `python3 -m unittest discover -s benchmarks/reviewbench-219` runs the offline regression tests.
