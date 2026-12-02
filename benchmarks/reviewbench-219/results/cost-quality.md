# Frontier cost and quality on ReviewBench

Updated 2026-12-01 15:04 CST. The selected roster has 219 PRs. Both skills and the matching judge use Codex GPT-6.2 Sol through the ChatGPT subscription.

| Arm | Reviews available | PRs scored |
|---|---:|---:|
| Assay regular | 219 | 219 |
| Assay max | 219 | 219 |
| A · General | 120 | 120 |
| B · Contracts | 120 | 120 |
| A+B · Union | 120 | 120 |
| A+B+V · Verified | 120 | 120 |

A is the general review skill. B checks contracts independently. A+B combines their findings. A+B+V applies a third verification turn to that combination. Each cumulative point includes the actual reviewer work used by its component stages.

A point is dominated when another point on the same cases uses no more reported input plus output tokens and has at least as high a pooled high-severity grounded F1, with one strict improvement. Input includes cached tokens once. Token counts measure subscription usage volume. Sequential seconds sum stage times even when A and B ran in parallel. Judge usage is excluded from reviewer cost.

## Standalone review skills

Paired PRs: **120**. 0 scored pairs await receipts.

| Arm | Calls | Input | Cached input | Output | Tokens/PR | Median sequential seconds | Tool calls | Dominated by |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| A · General | 120 | 132,658,954 | 120,994,048 | 1,207,737 | 1,115,555.8 | 250.1 | 21,672 | None |
| B · Contracts | 120 | 150,346,604 | 138,587,776 | 1,311,784 | 1,263,819.9 | 267.9 | 23,277 | None |

| Severity | Arm | Micro precision | Micro recall | Micro F1 | Found / reference | Macro precision | Macro recall | Macro F1 |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| high | A · General | 95.7% | 49.1% | 64.9% | 52 / 106 | 97.8% | 60.8% | 75.0% |
| high | B · Contracts | 97.9% | 50.9% | 67.0% | 54 / 106 | 98.3% | 60.5% | 74.9% |
| all | A · General | 88.3% | 30.4% | 45.2% | 441 / 1450 | 85.8% | 30.1% | 44.6% |
| all | B · Contracts | 85.4% | 31.4% | 45.9% | 455 / 1450 | 80.7% | 31.3% | 45.1% |

## Standalone and cumulative review paths

Paired PRs: **120**. 0 scored pairs await receipts.

| Arm | Calls | Input | Cached input | Output | Tokens/PR | Median sequential seconds | Tool calls | Dominated by |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| A · General | 120 | 132,658,954 | 120,994,048 | 1,207,737 | 1,115,555.8 | 250.1 | 21,672 | None |
| B · Contracts | 120 | 150,346,604 | 138,587,776 | 1,311,784 | 1,263,819.9 | 267.9 | 23,277 | None |
| A+B · Union | 240 | 283,005,558 | 259,581,824 | 2,519,521 | 2,379,375.7 | 513.1 | 44,949 | None |
| A+B+V · Verified | 360 | 358,634,496 | 326,034,816 | 3,423,201 | 3,017,147.5 | 698.6 | 59,961 | A+B · Union |

| Severity | Arm | Micro precision | Micro recall | Micro F1 | Found / reference | Macro precision | Macro recall | Macro F1 |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| high | A · General | 95.7% | 49.1% | 64.9% | 52 / 106 | 97.8% | 60.8% | 75.0% |
| high | B · Contracts | 97.9% | 50.9% | 67.0% | 54 / 106 | 98.3% | 60.5% | 74.9% |
| high | A+B · Union | 94.8% | 53.8% | 68.6% | 57 / 106 | 97.5% | 62.6% | 76.3% |
| high | A+B+V · Verified | 95.9% | 51.9% | 67.3% | 55 / 106 | 97.6% | 58.6% | 73.2% |
| all | A · General | 88.3% | 30.4% | 45.2% | 441 / 1450 | 85.8% | 30.1% | 44.6% |
| all | B · Contracts | 85.4% | 31.4% | 45.9% | 455 / 1450 | 80.7% | 31.3% | 45.1% |
| all | A+B · Union | 87.0% | 35.5% | 50.4% | 515 / 1450 | 83.8% | 34.6% | 49.0% |
| all | A+B+V · Verified | 87.3% | 33.5% | 48.4% | 486 / 1450 | 83.8% | 32.6% | 46.9% |

## Comparison with the existing regular and max results

Paired PRs: **120**. 0 scored pairs await receipts.

| Arm | Calls | Input | Cached input | Output | Tokens/PR | Median sequential seconds | Tool calls | Dominated by |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| Assay regular | 119 | — | — | — | — | 20.3 | — | — |
| Assay max | 352 | 10,678,238 | 4,526,080 | 292,669 | 91,424.2 | 76.2 | — | None |
| A · General | 120 | 132,658,954 | 120,994,048 | 1,207,737 | 1,115,555.8 | 250.1 | 21,672 | None |
| B · Contracts | 120 | 150,346,604 | 138,587,776 | 1,311,784 | 1,263,819.9 | 267.9 | 23,277 | None |
| A+B · Union | 240 | 283,005,558 | 259,581,824 | 2,519,521 | 2,379,375.7 | 513.1 | 44,949 | None |
| A+B+V · Verified | 360 | 358,634,496 | 326,034,816 | 3,423,201 | 3,017,147.5 | 698.6 | 59,961 | A+B · Union |

| Severity | Arm | Micro precision | Micro recall | Micro F1 | Found / reference | Macro precision | Macro recall | Macro F1 |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| high | Assay regular | 100.0% | 9.4% | 17.2% | 10 / 106 | 100.0% | 14.6% | 25.5% |
| high | Assay max | 95.2% | 21.7% | 35.3% | 23 / 106 | 96.9% | 28.0% | 43.4% |
| high | A · General | 95.7% | 49.1% | 64.9% | 52 / 106 | 97.8% | 60.8% | 75.0% |
| high | B · Contracts | 97.9% | 50.9% | 67.0% | 54 / 106 | 98.3% | 60.5% | 74.9% |
| high | A+B · Union | 94.8% | 53.8% | 68.6% | 57 / 106 | 97.5% | 62.6% | 76.3% |
| high | A+B+V · Verified | 95.9% | 51.9% | 67.3% | 55 / 106 | 97.6% | 58.6% | 73.2% |
| all | Assay regular | 76.0% | 6.3% | 11.7% | 92 / 1450 | 73.2% | 9.1% | 16.1% |
| all | Assay max | 81.3% | 15.0% | 25.4% | 218 / 1450 | 78.3% | 17.6% | 28.8% |
| all | A · General | 88.3% | 30.4% | 45.2% | 441 / 1450 | 85.8% | 30.1% | 44.6% |
| all | B · Contracts | 85.4% | 31.4% | 45.9% | 455 / 1450 | 80.7% | 31.3% | 45.1% |
| all | A+B · Union | 87.0% | 35.5% | 50.4% | 515 / 1450 | 83.8% | 34.6% | 49.0% |
| all | A+B+V · Verified | 87.3% | 33.5% | 48.4% | 486 / 1450 | 83.8% | 32.6% | 46.9% |

Grounded precision uses findings the judge matched to a human-reviewed reference. Recall uses the labeled true-positive references. Micro scores pool counts across PRs. Macro precision and recall average defined per-PR values, then macro F1 takes their harmonic mean. Each table uses the intersection of its arms’ scored PRs and receipts. Missing measurements appear as a dash. Scores come from one private round. [ReviewBench methodology](https://github.com/review-bench/ReviewBench/blob/86b8fd643e7bbcf41d1cdddd54cc450a420075d1/docs/METHODOLOGY.md)
