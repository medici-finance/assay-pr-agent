# Historical run ledgers

These CSV snapshots support comparisons and charting without a provider login. Each row retains the cohort, score definition and budget from its original experiment. Comparisons can reuse a saved review or judge call; summing experiment rows double-counts that work. The `source` fields are historical provenance labels. Each original workspace is replaced by a neutral run ID (`run-001`, `run-002`), followed by the file's path within that run.

| File | Contents |
|---|---|
| [runs.csv](runs.csv) | Experiment arms, exact cohorts, scores, input and output usage, calls and paired deltas. `strict_precision_pct` is TP over all findings, with every unmatched finding a false positive; it is filled only for the arms whose strict precision the ReviewBench results publish |
| [experiment-timeline.csv](experiment-timeline.csv) | Time, reviewer family, experiment, budget, tokens and quality for plotting, with `strict_precision_pct` where the ReviewBench results publish it |

Two larger files are published as assets of the [benchmark ledger release](https://github.com/medici-finance/assay-pr-agent/releases/tag/benchmark-ledgers-2026-12-01) rather than kept in the repository. They use the same run IDs. The rigs and `verify_results.py` do not read them.

| Release asset | Contents |
|---|---|
| `history.csv` | Earlier snapshots, including partially completed runs |
| `spend.csv` | Physical reviewer and judge receipts, including recorded failures and missing-metering states |

Use the recorded PR count and timestamp for each row. Regular and Max reached 219 paired PRs. The additional PR-Agent and Frontier reports under [ReviewBench results](../reviewbench-219/results/) were captured later than this ledger and include their own progress counts. The [security ledger](../security-pr/runs/2026-12-01-basic-sol62/ledger.csv) uses a different metric and cohort.
