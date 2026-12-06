# Assay Basic security benchmark, December 1, 2026

**Target-match F1 was 37.5%.** The 6,000-token diff-only reviewer found 9 of the 14 known security defects (64.3% target recall). It published 34 findings across the introducing and repaired changes, yielding 26.5% target-match precision. This metric gives one credit per reference defect. The benchmark did not independently adjudicate the validity of every other finding.

All 28 frozen development assignments ran. The judge credited zero recurrences of the target across 13 reviewed repairs. One repaired OpenSSL change required 6,582 estimated input tokens for the smallest file block and made zero model calls. Seven successful reviews returned empty findings lists and received deterministic negative judgments. The separate Firefox/Redis holdout stayed sealed.

| Phase | Calls | Input | Cached portion of input | Output | Input + output |
|---|---:|---:|---:|---:|---:|
| Scored reviewer | 27 | 424,851 | 135,424 | 12,836 | 437,687 |
| Sol criteria-first judge | 20 | 336,145 | 54,656 | 9,051 | 345,196 |
| Excluded setup attempt | 8 | 118,670 | 67,712 | 3,505 | 122,175 |
| Total | 55 | 879,666 | 257,792 | 25,392 | 905,058 |

Both roles used Codex Sol 6.2 via ChatGPT subscription. The 6k cap applies to the Assay-packed prompt. The 27 prompts sent totaled 98,500 estimated tokens; the table reports the CLI’s actual usage, including its additional context. The internal judge used the upstream criteria-first rubric with high reasoning effort. The published leaderboard uses an Opus judge.

The OrbStack gateway positive control and the filtered probes passed for the scored reviewer image. An earlier attempt incurred subscription usage when the CLI requested optional plugin assets and telemetry. Its results were excluded. The scored image disabled those requests while retaining the same egress policy. Eight earlier calls had complete receipts.

[Aggregate ledger](ledger.csv) · [Per-assignment receipts](assignments.csv) · [Metrics and sandbox checks](summary.json)
