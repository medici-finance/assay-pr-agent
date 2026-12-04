"""Write the paired ReviewBench comparison and its per-PR ledger, then check that the two agree.

With an argument, that is the run directory to read; the default is the one holding this script. The
results are written beside the manifest: results.json, results.md and assignments.csv."""
import csv
from collections import Counter
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
from statistics import mean, median
import sys
from zoneinfo import ZoneInfo

from review_output import agent_name, candidate_findings, digest, scoreable

root=Path(sys.argv[1]).resolve() if len(sys.argv)>1 else Path(__file__).resolve().parent
tiers=("regular","max")
severities=("all","high","medium","low")
def rows(tier,kind):
    return {p.stem:json.loads(p.read_text()) for p in (root/tier/kind).glob("*.json")}
def receipt_rows(tier):
    receipts, hashes = {}, {}
    for path in (root/tier/"receipts").glob("*.json"):
        raw = path.read_bytes()
        receipts[path.stem] = json.loads(raw)
        hashes[path.stem] = digest(raw)
    return receipts, hashes
def candidate_receipt(tier, key, candidate, receipts, hashes):
    receipt_hash = candidate.get("receipt_sha256")
    if "receipt_attempt" not in candidate:
        if key in hashes and hashes[key] == receipt_hash:
            return receipts[key]
    else:
        attempt = candidate["receipt_attempt"]
        if not isinstance(attempt, str) or not re.fullmatch("[a-f0-9]{32}", attempt):
            raise ValueError("invalid reviewer receipt attempt ID")
        path = root / tier / "attempts" / key / (attempt + ".json")
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raise ValueError("reviewer receipt attempt is missing") from None
        if digest(raw) == receipt_hash:
            return json.loads(raw)
    raise ValueError("score, candidate, and reviewer receipt do not match")
def last_failed_attempt(tier, key):
    paths = (root / tier / "attempts" / key).glob("*.json")
    for path in sorted(paths, key=lambda path: (path.stat().st_mtime_ns, path.name), reverse=True):
        receipt = json.loads(path.read_bytes())
        if not scoreable(receipt):
            return receipt
    return None
def ratio(n,d):
    return n/d if d else None
def harmonic(p,r):
    return None if p is None or r is None else 2*p*r/(p+r) if p+r else 0.0
def percent(value):
    return "—" if value is None else f"{100*value:.1f}%"
def length(value):
    """The size of a list a receipt recorded, or None where it recorded no such list."""
    return None if not isinstance(value,list) else len(value)
def accounted(receipt):
    """What one receipt says the pipeline did to its findings. None wherever the receipt says nothing,
    which is never read as zero."""
    dropped=receipt.get("dropped")
    check=receipt.get("verification")
    check=check if isinstance(check,dict) else {}
    omitted=receipt.get("omitted")
    findings=receipt.get("findings")
    labelled=isinstance(findings,list)
    return {"dropped":length(dropped),
            "dropped_by_reason":dict(Counter(row["reason"] for row in dropped)) if isinstance(dropped,list) else None,
            "omitted":length(omitted),"omitted_files":None if not isinstance(omitted,list) else ";".join(omitted),
            "degraded_files":length(receipt.get("degraded")),
            # The state is a fixed word; a receipt without the field gets the empty one the ledger writes.
            "verification_state":check.get("state") if isinstance(check.get("state"),str) else "",
            "verification_before":check.get("before"),
            "verification_after":check.get("after"),
            # A status is the verifier's where a verification pass ran and the review model's own label
            # where none did; findings without one are counted apart.
            "unverified":sum(finding.get("verification_status")=="unverified" for finding in findings) if labelled else None,
            "unlabelled":sum("verification_status" not in finding for finding in findings) if labelled else None,
            "cap_omitted":receipt.get("omitted_findings")}
def total(values):
    """The sum of what the receipts recorded, and how many of them recorded nothing."""
    known=[value for value in values if value is not None]
    return {"total":sum(known) if known else None,"without":len(values)-len(known)}
def counted(values):
    """`2 (3 PRs without the field)`, or `—` where no receipt has the field."""
    if values["total"] is None:
        return "—"
    return f"{values['total']}"+(f" ({values['without']} PRs without the field)" if values["without"] else "")
def write(path,text):
    temp=path.with_name(path.name+f".{os.getpid()}.tmp")
    temp.write_text(text)
    temp.replace(path)
def agree(actual,expected,label):
    same=(actual==expected) if not isinstance(expected,float) else (actual is not None and math.isclose(actual,expected,rel_tol=1e-12))
    if not same:
        raise ValueError(f"{label}: ledger {actual}, summary {expected}")

def check(summary,reasons):
    """Recompute both precisions and the accounting from the ledger just written, and refuse to
    disagree with the summary."""
    with (root/"assignments.csv").open(newline="") as stream:
        ledger=list(csv.DictReader(stream))
    for t in tiers:
        selected=[row for row in ledger if row["tier"]==t]
        published=summary["tiers"][t]
        a=published["accounting"]
        for column,expected in (("findings",published["paired_findings"]),("unmatched",a["unmatched"]),
                                ("all_matchedTP",a["matchedTP"])):
            agree(sum(int(row[column]) for row in selected),expected,f"{t}/{column}")
        for severity in severities:
            for key in ("matchedTP","matched","coveredTP","goldenTP"):
                agree(sum(int(row[f"{severity}_{key}"]) for row in selected),published["grounded"][severity][key],f"{t}/{severity}/{key}")
        grounded=published["grounded"]["all"]
        agree(grounded["micro"]["precision"],ratio(grounded["matchedTP"],grounded["matched"]),f"{t}/grounded precision")
        agree(a["strict_precision"],ratio(a["matchedTP"],a["findings"]),f"{t}/strict precision")
        agree(grounded["micro"]["recall"],ratio(grounded["coveredTP"],grounded["goldenTP"]),f"{t}/recall")
        sums={column:sum(int(row[column]) for row in selected if row[column]) for column in
              ("dropped","omitted","degraded_files","unverified","unlabelled","cap_omitted","verification_before","verification_after")}
        for column,expected in (("dropped",a["dropped"]),("omitted",a["omitted"]),("degraded_files",a["degraded_files"]),
                                ("unverified",a["unverified"]),("unlabelled",a["unlabelled"]),("cap_omitted",a["cap_omitted"]),
                                ("verification_before",a["verification"]["verification_before"]),
                                ("verification_after",a["verification"]["verification_after"])):
            recorded=[row for row in selected if row[column]]
            agree(sums[column] if recorded else None,expected["total"],f"{t}/{column}")
            agree(len(selected)-len(recorded),expected["without"],f"{t}/{column} without")
        reason_columns=[f"dropped_{reason.replace(' ','_')}" for reason in reasons]
        agree(sum(int(row[column] or 0) for row in selected if row["dropped"] for column in reason_columns),
              sums["dropped"],f"{t}/dropped by reason")
        for column,reason in zip(reason_columns,reasons):
            recorded=[row for row in selected if row[column]]
            expected=a["dropped_by_reason"][reason]
            agree(sum(int(row[column]) for row in recorded) if recorded else None,expected["total"],f"{t}/dropped/{reason}")
            agree(len(selected)-len(recorded),expected["without"],f"{t}/dropped/{reason} without")
        agree(a["verification"]["states"],dict(Counter(row["verification_state"] for row in selected)),f"{t}/verification states")

scores={t:rows(t,"grounded") for t in tiers}
receipts, receipt_hashes = {}, {}
for tier in tiers:
    receipts[tier], receipt_hashes[tier] = receipt_rows(tier)
candidates={t:{p.stem for p in (root/t/"findings").glob("*.json")} for t in tiers}
manifest=json.loads((root/"manifest.json").read_text())
expected={f"{p['nwo'].replace('/','_')}_{p['pr_number']}-{p['head'][:8]}" for p in manifest}
assert len(expected)==219
legacy = "14d0db62bfb9"
pin_path = root / "assay-pin.json"
try:
    raw_pin = pin_path.read_bytes()
except FileNotFoundError:
    raw_pin = None
pin = json.loads(raw_pin) if raw_pin is not None else {"commit": legacy, "tag": None}

for tier in tiers:
    if raw_pin is not None:
        if set(scores[tier]) - candidates[tier]:
            raise ValueError("score has no published candidate")
        for key in sorted(candidates[tier]):
            raw_candidate = (root / tier / "findings" / (key + ".json")).read_bytes()
            candidate = json.loads(raw_candidate)
            receipt = candidate_receipt(tier, key, candidate, receipts[tier], receipt_hashes[tier])
            agent = agent_name(tier, receipt["benchmark"]["model"])
            expected_findings = candidate_findings(receipt["findings"], agent)
            if (not scoreable(receipt) or receipt["benchmark"]["requested_tier"] != tier or candidate.get("agent") != agent
                    or json.dumps(candidate.get("findings"), sort_keys=True) != json.dumps(expected_findings, sort_keys=True)):
                raise ValueError("candidate findings differ from the normalized reviewer receipt")
            receipts[tier][key] = receipt
            if key in scores[tier]:
                scored_hash = scores[tier][key].get("candidate_sha256")
                if not isinstance(scored_hash, str) or not re.fullmatch("[a-f0-9]{64}", scored_hash):
                    raise ValueError("invalid score candidate hash")
                if scored_hash != digest(raw_candidate):
                    # A replacement candidate needs a fresh judgment even if the earlier score still exists.
                    del scores[tier][key]
        for key in sorted(expected - candidates[tier]):
            failed = last_failed_attempt(tier, key)
            if failed is not None:
                if failed["benchmark"]["requested_tier"] != tier:
                    raise ValueError("failed reviewer receipt belongs to another tier")
                receipts[tier][key] = failed
    for receipt in receipts[tier].values():
        meta = receipt["benchmark"]
        if meta["assay_commit"] != pin["commit"] or meta.get("assay_tag") != pin["tag"]:
            raise ValueError("review receipt differs from run's Assay pin")
paired=sorted(set(scores["regular"]) & set(scores["max"]))
assert set(paired)<=expected
stamp=datetime.now(ZoneInfo("America/Chicago")).strftime("%Y-%m-%d %H:%M %Z")
summary={"updated":stamp,"public_prs":219,"paired_scored":len(paired),"reviewer_model":"Codex GPT-6.2 Sol","judge_model":"Codex GPT-6.2 Sol","reviewbench_commit":"86b8fd643e7bbcf41d1cdddd54cc450a420075d1","assay_commit":pin["commit"],"tiers":{}}
if pin["tag"] is not None:
    summary["assay_tag"] = pin["tag"]
lines=["# Assay on ReviewBench","",f"Updated {stamp}. Both tiers have grounded scores on **{len(paired)} of 219 PRs**.","",
       "Assay regular and max use Codex GPT-6.2 Sol through the ChatGPT subscription. Both tiers see the same frozen pull requests and run with fresh caches. The separate, tool-free matching judge also uses Codex GPT-6.2 Sol.","",
       "| Tier | Reviews completed | Awaiting judgment | Failed without a candidate | PRs scored | Paired findings | Model calls on paired PRs | Median review time on paired PRs |",
       "|---|---:|---:|---:|---:|---:|---:|---:|"]
scorelines=["| Severity | Tier | Grounded precision | Strict precision | Grounded recall | Grounded F1 | Golden findings detected |","|---|---|---:|---:|---:|---:|---:|"]
# One ledger row per PR and tier: the judge's counts, the receipt's usage, and what the receipt says the
# pipeline did to the findings. A receipt without a field leaves its cell blank.
ledger=[]
reasons=set()
for t in tiers:
    recorded=[receipts[t][k] for k in paired]
    duration=[r["benchmark"]["elapsed_seconds"] for r in recorded]
    d={"completed":len(candidates[t]),"scored":len(scores[t]),"paired_findings":sum(scores[t][k]["findings"] for k in paired),
       "awaiting_judgment":len(candidates[t] - scores[t].keys()),
       "failed_without_candidate":sum(not scoreable(r) for key,r in receipts[t].items() if key not in candidates[t]),
       "review_outcomes":dict(Counter(r.get("state") or "unknown" for r in receipts[t].values())),
       "paired_model_calls":sum(r.get("model_invocations",0) for r in recorded),
       "paired_outcomes":dict(Counter(r["state"] for r in recorded)),"delivered_tiers":dict(Counter(str(r.get("delivered")) for r in recorded)),
       "median_seconds":median(duration) if duration else None,
       "reported_tokens":{field:sum((r.get("model_usage") or {}).get(field,0) for r in recorded) for field in ("input_tokens","cached_input_tokens","output_tokens")},"grounded":{}}
    summary["tiers"][t]=d
    seconds=f'{d["median_seconds"]:.1f} s' if duration else "—"
    lines.append(f'| {t} | {d["completed"]}/219 | {d["awaiting_judgment"]} | {d["failed_without_candidate"]} | {d["scored"]}/219 | {d["paired_findings"]} | {d["paired_model_calls"]} | {seconds} |')
    for severity in severities:
        subset=[scores[t][k]["strata"][severity] for k in paired]
        counts={c:sum(r[c] for r in subset) for c in ("goldenTP","coveredTP","matched","matchedTP")}
        p=ratio(counts["matchedTP"],counts["matched"])
        rec=ratio(counts["coveredTP"],counts["goldenTP"])
        per_p=[r["matchedTP"]/r["matched"] for r in subset if r["matched"]]
        per_r=[r["coveredTP"]/r["goldenTP"] for r in subset if r["goldenTP"]]
        mp=mean(per_p) if per_p else None
        mr=mean(per_r) if per_r else None
        d["grounded"][severity]={**counts,"micro":{"precision":p,"recall":rec,"f1":harmonic(p,rec)},"macro":{"precision":mp,"recall":mr,"f1":harmonic(mp,mr)}}
    for k in paired:
        receipt,score=receipts[t][k],scores[t][k]
        row={"tier":t,"case":k,"state":receipt["state"],"delivered":receipt.get("delivered"),
             "seconds":receipt["benchmark"]["elapsed_seconds"],"calls":receipt.get("model_invocations",0),
             "findings":score["findings"],"unmatched":score["unmatched"],
             **{field:(receipt.get("model_usage") or {}).get(field) for field in ("input_tokens","cached_input_tokens","output_tokens")}}
        for severity in severities:
            row.update({f"{severity}_{c}":score["strata"][severity][c] for c in ("goldenTP","coveredTP","matched","matchedTP")})
        row.update(accounted(receipt))
        reasons.update(row["dropped_by_reason"] or {})
        ledger.append(row)
reasons=sorted(reasons)
columns=["tier","case","state","delivered","seconds","calls","findings","unmatched","input_tokens","cached_input_tokens","output_tokens"]
columns+=[f"{severity}_{c}" for severity in severities for c in ("goldenTP","coveredTP","matched","matchedTP")]
columns+=["dropped",*[f"dropped_{reason.replace(' ','_')}" for reason in reasons],
          "omitted","omitted_files","degraded_files","verification_state","verification_before","verification_after","unverified","unlabelled","cap_omitted"]
def cell(row,column):
    if column.startswith("dropped_"):
        # A receipt with a dropped list and no row of this reason dropped none for it; one without the list
        # says nothing.
        reason=row["dropped_by_reason"]
        return None if reason is None else reason.get(column[len("dropped_"):].replace("_"," "),0)
    return row.get(column)
for t in tiers:
    selected=[row for row in ledger if row["tier"]==t]
    published=summary["tiers"][t]
    verification={key:total([row[key] for row in selected]) for key in ("verification_before","verification_after")}
    verification["states"]=dict(Counter(row["verification_state"] for row in selected))
    published["accounting"]={"findings":published["paired_findings"],"matchedTP":published["grounded"]["all"]["matchedTP"],
        "unmatched":sum(row["unmatched"] for row in selected),
        "strict_precision":ratio(published["grounded"]["all"]["matchedTP"],published["paired_findings"]),
        "dropped":total([row["dropped"] for row in selected]),
        "dropped_by_reason":{reason:total([None if row["dropped_by_reason"] is None else row["dropped_by_reason"].get(reason,0)
                                          for row in selected]) for reason in reasons},
        "omitted":total([row["omitted"] for row in selected]),"degraded_files":total([row["degraded_files"] for row in selected]),
        "verification":verification,"unverified":total([row["unverified"] for row in selected]),
        "unlabelled":total([row["unlabelled"] for row in selected]),
        "cap_omitted":total([row["cap_omitted"] for row in selected])}
for severity in ("high","all","medium","low"):
    for t in tiers:
        m=summary["tiers"][t]["grounded"][severity]
        v=m["micro"]
        strict=summary["tiers"][t]["accounting"]["strict_precision"] if severity=="all" else None
        scorelines.append(f'| {severity} | {t} | {percent(v["precision"])} | {percent(strict)} | {percent(v["recall"])} | {percent(v["f1"])} | {m["coveredTP"]}/{m["goldenTP"]} |')
lines+=["","## Grounded scores","",f"These figures pool findings across the same {len(paired)} paired PRs. Grounded recall counts the reference defects Assay identified. Grounded precision uses findings the judge matched to a human-reviewed reference, so an unmatched finding leaves its denominator. Strict precision counts every unmatched finding as a false positive: TP over all findings. It is defined over all findings, so the severity rows have none. Unmatched findings are reported per PR in each PR’s results.",""]+scorelines
cap=summary["tiers"]["max"]["accounting"]
after,omitted=cap["verification"]["verification_after"]["total"],cap["cap_omitted"]["total"]
# The cap acts after verification and before scoring. A receipt without the cap field omitted nothing only
# if every PR carries that count itself: what verification kept, less what the cap removed, is what was
# scored (a PR with no verification pass kept nothing to omit). Said only when each PR does.
def closes(row):
    kept,removed,scored=row["verification_after"],row["cap_omitted"] or 0,row["findings"]
    return kept-removed==scored if kept is not None else scored==0 and row["cap_omitted"] is None
broken=[row["case"] for row in ledger if row["tier"]=="max" and not closes(row)]
closure=(f" On max, {after} kept by verification less {omitted} omitted by the cap is the {cap['findings']} findings scored, and every PR carries that count, so the {cap['cap_omitted']['without']} receipts without the field omitted none."
         if not broken and after is not None and omitted is not None and after-omitted==cap["findings"] else
         f" On max, {after} kept by verification, {cap['findings']} findings scored and {omitted} cap omissions recorded on {len(paired)-cap['cap_omitted']['without']} receipts; the counts do not close on {len(broken)} PRs, so a receipt without the field cannot be read as having omitted none.")
lines+=["","## What the pipeline did to the findings","",
        "Read from the per-PR receipts and summed per tier; the per-PR cells are in `assignments.csv`. A receipt without a field is counted as such, never as zero. Degraded files are reviewable files that the token limit or a failed pass left out of a review that ran; omitted files are outside the review’s coverage. Verification runs on the max tier only: `before` is the finding count ahead of the verification pass and `after` what it kept. Unverified findings stayed without a confirmation; where no verification pass ran, that is the review model’s own label, and the findings without a status are counted apart. Cap omissions are the findings the tier’s finding limit removed after verification; a receipt records them only when its limit removed something."+closure,"",
        "| Tier | Findings | TP | Unmatched | Grounded precision | Strict precision | Dropped | Omitted files | Degraded files | Verification before → after | Unverified findings | Cap omissions |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|"]
for t in tiers:
    a=summary["tiers"][t]["accounting"]
    verification=a["verification"]
    verified=(f"{verification['verification_before']['total']} → {verification['verification_after']['total']} on {verification['states'].get('filtered',0)} PRs"
              if verification["verification_before"]["total"] is not None else "—")
    passed,without=verification["states"].get("filtered",0),verification["states"].get("",0)
    if without==len(paired)-passed and without:
        verified+=f" ({without} PRs without the field)"  # A blank state is not read as a pass that did not run.
    elif without:
        verified+=f" ({len(paired)-passed-without} PRs with no verification pass, {without} without the field)"
    elif passed!=len(paired):
        verified+=f" ({len(paired)-passed} PRs with no verification pass)"
    unverified=counted(a["unverified"])
    if a["unverified"]["total"] and not verification["states"].get("filtered"):
        unverified+=f" (self-labelled; {a['unlabelled']['total']} unlabelled)"
    lines.append(f"| {t} | {a['findings']} | {a['matchedTP']} | {a['unmatched']} | {percent(summary['tiers'][t]['grounded']['all']['micro']['precision'])} | {percent(a['strict_precision'])} | {counted(a['dropped'])} | {counted(a['omitted'])} | {counted(a['degraded_files'])} | {verified} | {unverified} | {counted(a['cap_omitted'])} |")
lines+=["","| Dropped by reason | regular | max |","|---|---:|---:|"]
lines+=[f"| {reason} | "+" | ".join(counted(summary["tiers"][t]["accounting"]["dropped_by_reason"][reason]) for t in tiers)+" |" for reason in reasons]
lines+=["","A dropped row names its reason only; the receipts do not say whether a dropped finding would have matched a reference.","",
        "## Reproducibility","",f"ReviewBench revision `86b8fd6` covers 219 public PRs from 187 repositories. The Assay reviewer was frozen at `{pin['commit']}`. Reviews ran locally against the published base and head using the PR title and description. Per-tier receipts record coverage, delivered tier, and provider-reported token usage.","","This private evaluation uses one pass per tier and a subscription-based Codex judge with ReviewBench’s published matcher prompt, same-file matching, and match-resolution code. The official leaderboard uses three rounds and its own judge. [ReviewBench methodology](https://github.com/review-bench/ReviewBench/blob/86b8fd643e7bbcf41d1cdddd54cc450a420075d1/docs/METHODOLOGY.md) · [Leaderboard](https://review-bench.ai/)"]
write(root/"results.json",json.dumps(summary,indent=2)+"\n")
write(root/"results.md","\n".join(lines)+"\n")
temp=root/f"assignments.csv.{os.getpid()}.tmp"
with temp.open("w",newline="") as stream:
    writer=csv.DictWriter(stream,fieldnames=columns,lineterminator="\n")
    writer.writeheader()
    writer.writerows({column:cell(row,column) for column in columns} for row in ledger)
temp.replace(root/"assignments.csv")
check(summary,reasons)
print(f"{len(paired)}/219 paired scores | "+", ".join(f"{t} {len(candidates[t])} reviewed/{len(scores[t])} scored" for t in tiers))
