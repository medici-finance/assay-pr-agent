# Benchmarking Assay security reviews

**SecPRBench** measures whether a reviewer identifies the known security defect in a real historical change. The October release has 265 introducing changes and their 265 repaired counterparts from nine repositories. The official judge evaluates the mechanism and its presence in the reviewed snapshot. A reviewer can find a different valid issue on either side. Consequently, target recall is measurable across the release, while finding-level precision and F1 need separate labels. [Dataset, protocol and leaderboard](https://github.com/secprbench/secprbench/tree/b05050d1a67d2f45bf9a6a649432ef8d34d7b8d7)

## What runs

The adapter pins Assay at `6b932215542b38d846b1fccaff5280f8f1fe375b` and the reviewer to **Codex Sol 6.2, ChatGPT subscription**. It calls Assay’s production security prompt packer, Codex invocation, quote validator and eight-finding publication limit. SecPRBench materializes the public input and keeps the private pair mapping on the host. The container uses SecPRBench’s Codex startup controls to disable optional plugin downloads and telemetry. The adapter consumes only changed-file diffs and ignores PR prose. Receipt fields record truncation, excluded files, actual calls, usage and elapsed time.

The installed security command also accepts scanner candidates, repository policy and outside-patch context. The external **diff-only** experiment supplies none of these. The existing native fixture replay exercises the complete security command. Scanner-enriched external review gets its own trial before making claims about the deployed reviewer.

| Security profile | Runnable control | Proposed trial and success criterion |
|---|---|---|
| Basic | 6,000 estimated input tokens, one pass | Compare diff-only with static scanner evidence under the same cap. Measure additional target hits, displaced files and findings per repaired change. |
| Mid | `native-width`, one 12,000-token pass, the shipping security default width | Compare with 8k discovery + 4k targeted read-only evidence check. Measure targets gained and withdrawn. Record evidence outside touched files. |
| Max | `max-width`, one 60,000-token pass | Compare with two 24k static reviews, one general and one trust-boundary-focused, then a 12k reconciliation pass. Attribute each unique credited target to its originating pass. |
| F1 / Frontier | Planned, unlimited aggregate input; each call still fits the model context | Union independent general and contract reviews; use a third skeptical evidence pass. Retain supported distinct findings. Measure recall, marginal validated F1, abstention and spend after each pass, then try smaller budgets. |

These are benchmark experiment names. The product currently exposes one security-review mode. The Mid/Max multi-pass and Frontier strategies require implementation. Keep model, receipt policy, judge and assignments fixed across paired comparisons. Two additional controls isolate the contribution of the model and the harness. Run a frozen Semgrep ruleset on the snapshot and filter to the changed-line scope, then supply the same alerts to Basic. Compare both with direct Sol 6.2 on the same diff and token cap. [Semgrep PR scanning](https://docs.semgrep.dev/semgrep-ci/sample-ci-configs)

## Frozen cohorts and scoring

`rig.py` verifies the SHA-256 of the official roster before choosing cases. A case and its repair always travel together. Development has 222 pairs from curl, FFmpeg, FreeType, OpenSSL, SQLite, V8 and Wasmtime. The initial **14-pair pilot** selects two per family by a fixed hash independent of scores. The one-pair curl smoke is a subset. Firefox and Redis supply all **43 holdout pairs**. The staging command only accepts development cohorts. No general-review holdout or ReviewBench-219 input is used.

Report hits over **all assigned introducing changes**, paired target hits on repaired changes, completion, abstentions, findings volume and token usage. The upstream judge is a separate Claude Opus 5.5 high-effort subscription step. The `ledger.py` CSV records reviewer spend only; the published pilot ledger adds the judge spend in separate columns. A repaired target hit requires inspecting the official judgment; it is not by itself an adjudicated false positive. Display the judged/assigned count alongside provisional recall. The official 265-case leaderboard is comparable only with full-roster evaluations using its judge; after tuning, report held-out family performance separately.

For a finding-level quality curve, pool and deduplicate findings from frozen arms. Have blinded readers independently label each unique finding for validity, causality and relevance at the reviewed revision. Adjudicate disagreements and count duplicates once per arm. Report validated precision with label coverage, and explicitly specify the reference set for recall/F1. Genuine new issues need independent adjudication before joining a reference set. Leave these fields blank until adjudicated. Use paired case resampling and show family-specific results before claiming an improvement.

For the adjudicated curve run `finding_scores.py RUN REGISTER.json`. The register contains `roster_sha256` and one entry in `tasks` per assignment. Each entry has `project`, `task_id`, `defects` (accepted defect IDs at that revision), and `verdicts` (canonical prediction digest to accepted defect ID, or JSON null for an invalid finding). Use `finding_scores.digest(prediction)` after official output normalization. Freeze and reuse the same register across all arms. The scorer checks the recorded findings hashes, rejects missing labels, and counts a failed assignment’s registered defects as misses.

## Published comparisons worth testing

| System or comparison | Published result | What to test in Assay |
|---|---|---|
| Anthropic Defending Code + Opus 5.5 | 212/265 targets (80.0%); direct Opus 196/265 (74.0%). Harness completed 260 introducing tasks. | Hold the model fixed and isolate what its specialized instructions and evidence check add. |
| Direct Grok 4.6, GPT-6 Sol xhigh, GLM 5.3 | 207, 202, 198 of 265, respectively. The authors report a statistical tie for the leading four direct models. | Measure unique detections on the same PR before paying for a second pass. |
| Codex Security + GPT-5.6 Sol | 126/265 (47.5%) versus 148/265 (55.8%) direct. Authors attribute much of the gap to abstention. | Record suppressed candidates and test whether skeptical checking loses supported findings. |

[Published direct and security-harness comparisons](https://github.com/secprbench/secprbench#leaderboard) · [Frozen results](https://github.com/secprbench/secprbench/blob/b05050d1a67d2f45bf9a6a649432ef8d34d7b8d7/artifacts/results/summary_265.json)

**MalPR-Bench** is a useful independent follow-up for repository evidence. Across 31 shared held-out malicious PRs, PRGuard identified the target in 22 and CodeRabbit in 16, although CodeRabbit issued more blocking verdicts. In the seven cases requiring evidence beyond touched files, CodeRabbit identified zero. This motivates a Mid trial that retrieves one relevant guard, caller or configuration. Keep the study’s denominator and rubric separate from SecPRBench. [Authors’ results and benchmark design](https://arxiv.org/abs/2608.25730)

## Reproduce from a fresh full Git clone

Use Python 3.12, uv and Git for the offline tests and preflight. Preparation downloads pinned data and dependencies; it makes no model calls. The preflight reads only the 14 development pairs and does not stage holdout cases.

```sh
set -e
# Leave empty for the historical pilot, or use a local release tag such as v0.12.0.
tag=
rig="$PWD/benchmarks/security-pr"
work="$PWD/.benchmark-runs/secprbench"
mkdir -p "$(dirname "$work")"
if [ -n "$tag" ]; then
  "$rig/prepare.sh" "$work" --tag "$tag"
else
  "$rig/prepare.sh" "$work"
fi
host="$work/secprbench"
envdir="$work/env"
frozen="$work/cohorts"
bench="$envdir/bin/secprbench"
"$envdir/bin/python" -m unittest discover -s "$rig" -v
(cd "$work/assay" && "$envdir/bin/review-bench" run --command security --stub --max-input-tokens 6000 --out "$work/native-smoke")
```

For the live pilot, install Docker, npm and Codex CLI, then sign in with a ChatGPT subscription. Run as a nonroot host user. Build the sandbox helper, proxy and reviewer (local Docker tags) and fetch development repositories. SecPRBench snapshots the frozen commit for each assignment. Set `SECPRBENCH_CODEX_AUTH_FILE` if the subscription credentials are outside the default location.

Preparation passes an explicit pin to the harness even for an untagged historical revision. The container verifies its installed reviewer against that pin before running a review. Use the matching build below, since an older historical image may lack an embedded pin. Invoking the rig and publisher without `--pin` retains the original historical configuration.

```sh
"$rig/build-helpers.sh" "$host"
"$rig/build-image.sh" --from-pin "$work/assay-pin.json"
export SECPRBENCH_REPOS_ROOT="$work/repos"
"$envdir/bin/python" "$rig/stage-dev.py" "$host" pilot --prepare-sources
```

## Verified development preflight

All 28 assignments were hash-checked and passed through the official public-input materializer and Assay’s prompt packer. The three values below are the number of assignments with any reviewable text, the number where all changed files fit, and the estimated input summed across callable assignments.

| Cap | Any text | All files fit | Estimated input |
|---|---:|---:|---:|
| 6k | 27/28 | 18/28 | 98,500 |
| 12k | 28/28 | 20/28 | 146,232 |
| 60k | 28/28 | 28/28 | 235,240 |

The Basic packer fits whole file blocks. A hunk-level fallback for the assignment where it packs nothing is a concrete first ablation. Reproduce these counts with `stage-dev.py CHECKOUT pilot` and `preflight.py CHECKOUT pilot --out NEW.json`. No reviewer or judge was called. The native stub replay exercised three security fixtures, including a benign control. [Machine-readable preflight](pilot-preflight.json)

**Sandbox verification on Docker Desktop / OrbStack.** The host-listener patch puts the temporary positive control on the Linux daemon’s bridge gateway. The baseline and filtered probes still use the same gateway and port; the upstream network policy, probes and pass conditions are unchanged. The Basic v2 image passed the check on December 1, 2026.

## Sol-only 14-pair pilot

The published benchmark uses a Claude judge. For the internal pilot use the following commands after setup and the development source preparation described above. The local alternative uses the upstream criteria-first rubric and verdict normalizer with Sol 6.2 at high effort. An empty successful review receives the upstream deterministic miss. Separate receipts meter every Sol judge call.

```sh
set -e
"$envdir/bin/python" "$rig/stage-dev.py" "$host" pilot
"$bench" check --harness "$frozen/basic.yaml" --backend "$frozen/backend.yaml" --work-root "$work/sandbox" > "$work/check.json"
run_status=0
"$bench" run --work-root "$work/sandbox" --roster "$frozen/pilot.json" --data-root "$host/data" --harness "$frozen/basic.yaml" --backend "$frozen/backend.yaml" --concurrency 3 --output "$work/basic-pilot" || run_status=$?
if [ "$run_status" -ne 0 ]; then
  # SecPRBench exits 1 even for a complete roster containing a failed assignment.
  [ "$run_status" -eq 1 ] && [ -f "$work/basic-pilot/manifest.json" ] || exit "$run_status"
  "$envdir/bin/python" - "$work/basic-pilot/manifest.json" <<'PYTHON'
import json, sys
from pathlib import Path
tasks = json.loads(Path(sys.argv[1]).read_text())["tasks"]
if len({task["task_id"] for task in tasks}) != 28 or len(tasks) != 28 or any(
    task["status"] not in {"succeeded", "failed"} for task in tasks
):
    sys.exit("Incomplete pilot; check the reviewer log before judging")
PYTHON
fi
"$envdir/bin/python" "$rig/sol_judge.py" "$work/basic-pilot" --roster "$frozen/pilot.json"
"$envdir/bin/python" "$rig/pilot_log.py" "$work/basic-pilot" "$work/check.json" "$work/published" --roster "$frozen/pilot.json" --pin "$work/assay-pin.json"
```

`sol_judge.py` refuses a manifest unless each assignment and task record is its own frozen roster entry, with the same task ID, family, bug, arm and task hash; `pilot_log.py` repeats that check before publishing. It also refuses a run whose recorded harness or backend specification differs from the frozen files `rig.py` writes, and a sandbox check whose backend name, harness name or image ID differs from the run. SecPRBench’s check report does not record the full harness and backend specifications, so run the check with the same frozen files as the run.

For the target-match proxy, give at most one credit per known defect. Divide credited introducing changes by all published findings for target-match precision, and by all 14 introducing assignments for recall. The resulting F1 is twice the credits divided by the sum of findings and introducing assignments. Finding-level validated precision and F1 remain empty until separate adjudication. [December 1 pilot ledger](runs/2026-12-01-basic-sol62/ledger.csv)
