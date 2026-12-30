# External code-review benchmarks

Run `python3 benchmarks/verify_results.py` from a fresh checkout to recompute both published baselines from the committed assignment-level counts (the receipts stay in the run directory of the recorded run), ReviewBench's strict precision beside its grounded one, the dropped, omitted and verification counts, and to compare their metered usage with the saved totals. This uses the Python standard library and makes no model calls.

| Rig | Frozen experiment | Live reproduction |
|---|---|---|
| [ReviewBench-219](reviewbench-219/README.md) | Regular and Max, 219 public PRs per tier; grounded and strict precision, recall, F1, and the findings dropped, omitted, verified and capped along the way | Fetch the pinned reviewer and benchmark, run the two reviewers, then the matching judge |
| [Security PR](security-pr/README.md) | Basic 6k, 14 introducing changes and 14 repairs; target recall and target-match F1 | Stage the development roster, check the Docker sandbox, run Basic and the Sol-only judge |
| [Martian-50](martian-50/README.md) | 50 public pull requests with 173 human-verified golden comments; precision, recall and F1 per judge under the benchmark's scoring profiles, with an overlap check against earlier rosters | Freeze the roster, review each case once, export, then judge and score by key with the pinned Martian pipeline |

Both historical baselines used Codex Sol 6.2 via ChatGPT subscription. Fresh live replicates have their own model outputs and usage. The [experiment ledgers](run-ledger/README.md) preserve older experiments and spend. For an offline test of the shipped commands with local fixtures, use the separate [native benchmark suite](../bench/development/suite.json).
