"""Write the paired ReviewBench comparison using only PRs scored in both arms."""
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
from statistics import mean, median
from zoneinfo import ZoneInfo

root=Path(__file__).resolve().parent
def rows(tier,kind):
    return {p.stem:json.loads(p.read_text()) for p in (root/tier/kind).glob("*.json")}
def ratio(n,d):
    return n/d if d else None
def harmonic(p,r):
    return None if p is None or r is None else 2*p*r/(p+r) if p+r else 0.0
def percent(value):
    return "—" if value is None else f"{100*value:.1f}%"

tiers=("regular","max")
scores={t:rows(t,"grounded") for t in tiers}
receipts={t:rows(t,"receipts") for t in tiers}
candidates={t:{p.stem for p in (root/t/"findings").glob("*.json")} for t in tiers}
paired=sorted(set(scores["regular"]) & set(scores["max"]))
manifest=json.loads((root/"manifest.json").read_text())
expected={f"{p['nwo'].replace('/','_')}_{p['pr_number']}-{p['head'][:8]}" for p in manifest}
assert len(expected)==219 and set(paired)<=expected
legacy = "14d0db62bfb9"
pin_path = root / "assay-pin.json"
pin = json.loads(pin_path.read_bytes()) if pin_path.exists() else {"commit": legacy, "tag": None}
def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

for tier in tiers:
    if pin["tag"] is not None:
        for key, score in scores[tier].items():
            candidate = root / tier / "findings" / (key + ".json")
            receipt_path = root / tier / "receipts" / (key + ".json")
            if (score.get("candidate_sha256") != file_hash(candidate)
                    or json.loads(candidate.read_bytes()).get("receipt_sha256") != file_hash(receipt_path)):
                raise ValueError("score, candidate, and reviewer receipt do not match")
    for receipt in receipts[tier].values():
        meta = receipt["benchmark"]
        if meta["assay_commit"] != pin["commit"] or meta.get("assay_tag") != pin["tag"]:
            raise ValueError("review receipt differs from run's Assay pin")
stamp=datetime.now(ZoneInfo("America/Chicago")).strftime("%Y-%m-%d %H:%M %Z")
summary={"updated":stamp,"public_prs":219,"paired_scored":len(paired),"reviewer_model":"Codex GPT-6.2 Sol","judge_model":"Codex GPT-6.2 Sol","reviewbench_commit":"86b8fd643e7bbcf41d1cdddd54cc450a420075d1","assay_commit":pin["commit"],"tiers":{}}
if pin["tag"] is not None:
    summary["assay_tag"] = pin["tag"]
lines=["# Assay on ReviewBench","",f"Updated {stamp}. Both tiers have grounded scores on **{len(paired)} of 219 PRs**.","",
       "Assay regular and max use Codex GPT-6.2 Sol through the ChatGPT subscription. Both tiers see the same frozen pull requests and run with fresh caches. The separate, tool-free matching judge also uses Codex GPT-6.2 Sol.","",
       "| Tier | Reviews completed | PRs scored | Paired findings | Model calls on paired PRs | Median review time on paired PRs |",
       "|---|---:|---:|---:|---:|---:|"]
scorelines=["| Severity | Tier | Grounded precision | Grounded recall | Grounded F1 | Golden findings detected |","|---|---|---:|---:|---:|---:|"]
for t in tiers:
    recorded=[receipts[t][k] for k in paired]
    duration=[r["benchmark"]["elapsed_seconds"] for r in recorded]
    d={"completed":len(candidates[t]),"scored":len(scores[t]),"paired_findings":sum(scores[t][k]["findings"] for k in paired),
       "paired_model_calls":sum(r.get("model_invocations",0) for r in recorded),
       "paired_outcomes":dict(Counter(r["state"] for r in recorded)),"delivered_tiers":dict(Counter(str(r.get("delivered")) for r in recorded)),
       "median_seconds":median(duration) if duration else None,
       "reported_tokens":{field:sum((r.get("model_usage") or {}).get(field,0) for r in recorded) for field in ("input_tokens","cached_input_tokens","output_tokens")},"grounded":{}}
    summary["tiers"][t]=d
    seconds=f'{d["median_seconds"]:.1f} s' if duration else "—"
    lines.append(f'| {t} | {d["completed"]}/219 | {d["scored"]}/219 | {d["paired_findings"]} | {d["paired_model_calls"]} | {seconds} |')
    for severity in ("all","high","medium","low"):
        subset=[scores[t][k]["strata"][severity] for k in paired]
        total={c:sum(r[c] for r in subset) for c in ("goldenTP","coveredTP","matched","matchedTP")}
        p=ratio(total["matchedTP"],total["matched"])
        rec=ratio(total["coveredTP"],total["goldenTP"])
        per_p=[r["matchedTP"]/r["matched"] for r in subset if r["matched"]]
        per_r=[r["coveredTP"]/r["goldenTP"] for r in subset if r["goldenTP"]]
        mp=mean(per_p) if per_p else None
        mr=mean(per_r) if per_r else None
        d["grounded"][severity]={**total,"micro":{"precision":p,"recall":rec,"f1":harmonic(p,rec)},"macro":{"precision":mp,"recall":mr,"f1":harmonic(mp,mr)}}
for severity in ("high","all","medium","low"):
    for t in tiers:
        m=summary["tiers"][t]["grounded"][severity]
        v=m["micro"]
        scorelines.append(f'| {severity} | {t} | {percent(v["precision"])} | {percent(v["recall"])} | {percent(v["f1"])} | {m["coveredTP"]}/{m["goldenTP"]} |')
lines+=["","## Grounded scores","",f"These figures pool findings across the same {len(paired)} paired PRs. Grounded recall counts the reference defects Assay identified. Grounded precision uses findings the judge matched to a human-reviewed reference. Unmatched findings are reported separately in each PR’s results.",""]+scorelines
lines+=["","## Reproducibility","",f"ReviewBench revision `86b8fd6` covers 219 public PRs from 187 repositories. The Assay reviewer was frozen at `{pin['commit']}`. Reviews ran locally against the published base and head using the PR title and description. Per-tier receipts record coverage, delivered tier, and provider-reported token usage.","","This private evaluation uses one pass per tier and a subscription-based Codex judge with ReviewBench’s published matcher prompt, same-file matching, and match-resolution code. The official leaderboard uses three rounds and its own judge. [ReviewBench methodology](https://github.com/review-bench/ReviewBench/blob/86b8fd643e7bbcf41d1cdddd54cc450a420075d1/docs/METHODOLOGY.md) · [Leaderboard](https://review-bench.ai/)"]
for name,data in (("results.json",json.dumps(summary,indent=2)),("results.md","\n".join(lines))):
    temp=root/(name+f".{os.getpid()}.tmp")
    temp.write_text(data+"\n")
    temp.replace(root/name)
print(f"{len(paired)}/219 paired scores | "+", ".join(f"{t} {len(candidates[t])} reviewed/{len(scores[t])} scored" for t in tiers))
