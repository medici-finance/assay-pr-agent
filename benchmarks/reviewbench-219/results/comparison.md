# Upstream PR-Agent /review at 6k versus Assay regular and max

Updated 2026-12-01T21:05:42+00:00. Each review and the separate matching judge use Codex GPT-6.2 Sol through the ChatGPT subscription. The frozen roster contains 219 public ReviewBench PRs. Upstream PR-Agent v0.50.0 runs its native /review workflow with a 6,000-token budget.

| Arm | Reviews complete | PRs scored |
|---|---:|---:|
| Upstream PR-Agent 6k | 136 | 136 |
| Assay regular | 219 | 219 |
| Assay max | 219 | 219 |

Across the roster, the original reviewer called the model on 122/219 PRs. 14 completed without a reviewer model call. The scheduler reports 1 failed, blocked, or interrupted PRs. 82 other PRs await successful review. Genuine errors are excluded from scoring.

## All paired PRs, including completed zero-call reviews

Matched denominator **136/219 PRs**.

| Severity | Arm | Micro precision | Micro recall | Micro F1 | Reference defects found | Matched TP / matched |
|---|---|---:|---:|---:|---:|---:|
| high | Upstream PR-Agent 6k | 100.0% | 5.4% | 10.3% | 6/111 | 6/6 |
| high | Assay regular | 100.0% | 9.0% | 16.5% | 10/111 | 8/8 |
| high | Assay max | 95.5% | 21.6% | 35.3% | 24/111 | 21/22 |
| all | Upstream PR-Agent 6k | 78.5% | 3.9% | 7.4% | 63/1623 | 51/65 |
| all | Assay regular | 76.3% | 6.3% | 11.7% | 103/1623 | 87/114 |
| all | Assay max | 82.1% | 15.5% | 26.0% | 251/1623 | 224/273 |

| Severity | Gain over original | Δ precision (pp) | Δ recall (pp) | Δ F1 (pp) |
|---|---|---:|---:|---:|
| high | Assay regular | +0.0 | +3.6 | +6.3 |
| high | Assay max | -4.5 | +16.2 | +25.0 |
| all | Assay regular | -2.1 | +2.5 | +4.3 |
| all | Assay max | +3.6 | +11.6 | +18.6 |

| Arm | Findings | Unmatched | Calls | Input | Cached input | Output | Tokens/PR | Median seconds |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Upstream PR-Agent 6k | 133 | 68 | 122 | 3,243,866 | 2,089,984 | 52,027 | 24,234.5 | 16.1 |
| Assay regular | 235 | 121 | 135 | 2,725,501 | 1,771,264 | 56,568 | 20,456.4 | 19.6 |
| Assay max | 595 | 322 | 398 | 11,933,564 | 5,154,688 | 320,429 | 90,102.9 | 73.5 |

Upstream PR-Agent submitted 498,995 native prompt tokens over 122 called PRs. The largest native prompt was 4,952 tokens against the 6,000-token cap. Codex also meters its own turn context, so the provider’s reported input can exceed the native prompt size.

## Paired PRs on which the original reviewer called the model

Matched denominator **122/219 PRs**.

| Severity | Arm | Micro precision | Micro recall | Micro F1 | Reference defects found | Matched TP / matched |
|---|---|---:|---:|---:|---:|---:|
| high | Upstream PR-Agent 6k | 100.0% | 6.3% | 11.9% | 6/95 | 6/6 |
| high | Assay regular | 100.0% | 10.5% | 19.0% | 10/95 | 8/8 |
| high | Assay max | 95.2% | 24.2% | 38.6% | 23/95 | 20/21 |
| all | Upstream PR-Agent 6k | 78.5% | 4.5% | 8.6% | 63/1391 | 51/65 |
| all | Assay regular | 77.0% | 6.7% | 12.3% | 93/1391 | 77/100 |
| all | Assay max | 82.2% | 16.3% | 27.2% | 227/1391 | 203/247 |

| Severity | Gain over original | Δ precision (pp) | Δ recall (pp) | Δ F1 (pp) |
|---|---|---:|---:|---:|
| high | Assay regular | +0.0 | +4.2 | +7.2 |
| high | Assay max | -4.8 | +17.9 | +26.7 |
| all | Assay regular | -1.5 | +2.2 | +3.7 |
| all | Assay max | +3.7 | +11.8 | +18.7 |

| Arm | Findings | Unmatched | Calls | Input | Cached input | Output | Tokens/PR | Median seconds |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Upstream PR-Agent 6k | 133 | 68 | 122 | 3,243,866 | 2,089,984 | 52,027 | 27,015.5 | 16.9 |
| Assay regular | 208 | 108 | 121 | 2,434,041 | 1,575,936 | 50,051 | 20,361.4 | 19.2 |
| Assay max | 525 | 278 | 356 | 10,581,911 | 4,624,768 | 278,335 | 89,018.4 | 70.4 |

Upstream PR-Agent submitted 498,995 native prompt tokens over 122 called PRs. The largest native prompt was 4,952 tokens against the 6,000-token cap. Codex also meters its own turn context, so the provider’s reported input can exceed the native prompt size.

Grounded precision is the fraction of matched findings linked to true-positive references. Recall is the fraction of true-positive references detected. Micro scores pool counts over the identical PRs. A dash indicates an undefined ratio or missing measurement. The JSON also records macro scores and deltas, matched PR keys, per-arm counts and usage. Costs cover the final reviewer receipt for each paired PR. Earlier attempts can precede a saved Assay result. The JSON lists archived regular and max attempts separately. Token counts include cached input once and exclude judge work. This private round uses the published same-file matcher rubric and match-resolution code. The public leaderboard runs its own judge over three rounds. [ReviewBench methodology](https://github.com/review-bench/ReviewBench/blob/86b8fd643e7bbcf41d1cdddd54cc450a420075d1/docs/METHODOLOGY.md)
