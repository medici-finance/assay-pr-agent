"""Run with python3 check_matcher.py PREPARED_RUN after prepare.sh. Uses a stub judge."""
import fcntl
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid

from review_output import agent_name, candidate_findings

source = Path(sys.argv[1]).resolve() / "judge-source"
case = json.loads((source / "corpus/manifest.json").read_bytes())[0]
key = f"{case['nwo'].replace('/', '_')}_{case['pr_number']}-{case['head'][:8]}"
gold = json.loads((source / "golden" / (key + ".json")).read_bytes())
with tempfile.TemporaryDirectory() as tmp:
    run = Path(tmp)
    (run / "manifest.json").write_text(json.dumps([case]))
    def artifacts(tier, message, pin=None, *, legacy=False):
        agent = agent_name(tier, "fixture-model")
        findings = [dict(path=gold["findings"][0]["file"], line=1, title="Fixture", message=message)]
        report = dict(state="reviewed", findings=findings)
        if pin is not None:
            report["benchmark"] = dict(assay_commit=pin["commit"], assay_tag=pin["tag"],
                                       requested_tier=tier, model="fixture-model")
        receipt = json.dumps(report).encode()
        candidate = dict(pr=gold["pr"], receipt_sha256=hashlib.sha256(receipt).hexdigest(),
                         agent=agent, findings=candidate_findings(findings, agent))
        directory = run / tier
        receipt_path = directory / "receipts" / (key + ".json")
        if pin is not None and not legacy:
            candidate["receipt_attempt"] = uuid.uuid4().hex
            receipt_path = directory / "attempts" / key / (candidate["receipt_attempt"] + ".json")
        return {receipt_path: receipt, directory / "findings" / (key + ".json"): json.dumps(candidate).encode()}
    def write_candidate(tier, message, **options):
        for path, raw in artifacts(tier, message, **options).items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
    for tier in ("regular", "max"):
        write_candidate(tier, "A synthetic test finding")
    fixture = run / "judge_call.py"
    (run / "judge-source").symlink_to(source, target_is_directory=True)
    scripts = Path(__file__).resolve().parent
    tools = run / "tools"
    tools.mkdir()
    for name in ("judge.py", "procgroup.py"):
        shutil.copyfile(scripts / name, tools / name)
    verifications = run / "verifications.log"
    (tools / "review_output.py").write_text("import runpy\nfrom pathlib import Path\n"
                                           f"with Path({str(verifications)!r}).open('a') as log:\n"
                                           "    print('verified', file=log)\n"
                                           f"runpy.run_path({str(scripts / 'review_output.py')!r}, run_name='__main__')\n")
    command = [sys.executable, str(tools / "judge.py"), str(run), "--first"]
    def judge(answer, failed=False, updates=None, remove=None):
        result = json.dumps({"answer": answer, "failed": failed, "usage": {"input_tokens": 100, "output_tokens": 10}})
        writes = "".join(f"Path({str(path)!r}).write_bytes({raw!r})\n" for path, raw in (updates or {}).items())
        fixture.write_text("import sys\nfrom pathlib import Path\n"
                           "assert 'Obsolete fixture finding' not in sys.stdin.read()\n"
                           + writes + (f"Path({str(remove)!r}).unlink(missing_ok=True)\n" if remove else "")
                           + f"print({result!r})\n")
        return subprocess.run(command, cwd=source, capture_output=True)
    if judge("invalid response").returncode == 0 or len(list((run / "judge-attempts").glob("*.json"))) != 1:
        raise AssertionError("invalid metered reply must have its own receipt and fail scoring")
    with (run / "judge.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if b"already using" not in judge("").stderr:
            raise AssertionError("concurrent judges must fail before calling the model")
    if judge("", failed=True).returncode == 0:
        raise AssertionError("failed CLI turn must stop scoring")
    receipts = [json.loads(p.read_text()) for p in (run / "judge-attempts").glob("*.json")]
    if not any(row.get("failed") and row["usage"]["output_tokens"] == 10 for row in receipts):
        raise AssertionError("metered CLI failure must survive a retry")
    good = json.dumps({"candidateFindings": [{"index": 0, "matchedGoldenIndices": []}]})
    completed = judge(good)
    if completed.returncode:
        raise RuntimeError(completed.stderr.decode()[-500:])
    accepted = len(list((run / "judge/gpt-6.2-sol").glob("*.json")))
    attempts = len(list((run / "judge-attempts").glob("*.json")))
    if not accepted or attempts != accepted + 2:
        raise AssertionError("identical tier prompts must reuse accepted answers")
    candidate_file = run / "regular/findings" / (key + ".json")
    candidate_file.unlink()
    resumed = judge(good)
    if resumed.returncode or len(list((run / "judge-attempts").glob("*.json"))) != attempts:
        raise AssertionError("a legacy run can resume with only its saved score")
    score_file = run / "regular/grounded" / (key + ".json")
    original_score = score_file.read_bytes()
    historical_score = json.loads(original_score)
    del historical_score["candidate_sha256"]
    hashless_score = json.dumps(historical_score).encode()
    score_file.write_bytes(hashless_score)
    write_candidate("regular", "Fixture finding alongside a legacy score without a hash")
    resumed = judge(good)
    if (resumed.returncode or score_file.read_bytes() != hashless_score
            or len(list((run / "judge-attempts").glob("*.json"))) != attempts):
        raise AssertionError("an unpinned hashless score must be reused without invoking the judge")
    score_file.write_bytes(original_score)
    write_candidate("regular", "A changed synthetic finding")
    completed = judge(good)
    if completed.returncode:
        raise RuntimeError(completed.stderr.decode()[-500:])
    score = json.loads((run / "regular/grounded" / (key + ".json")).read_bytes())
    if score["candidate_sha256"] != hashlib.sha256(candidate_file.read_bytes()).hexdigest():
        raise AssertionError("a changed candidate must replace its stale score")
    write_candidate("regular", "Earlier fixture finding")
    write_candidate("max", "Obsolete fixture finding")
    completed = judge(good, updates=artifacts("max", "Latest fixture finding"))
    if completed.returncode:
        raise RuntimeError(completed.stderr.decode()[-500:])
    pin = dict(commit="a" * 40, tag="v1")
    (run / "assay-pin.json").write_text(json.dumps(pin))
    write_candidate("regular", "Wrong pinned reviewer", pin=dict(pin, commit="b" * 40))
    write_candidate("max", "Verified historical receipt", pin=pin, legacy=True)
    attempts = len(list((run / "judge-attempts").glob("*.json")))
    rejected = judge(good)
    if rejected.returncode == 0 or b"review receipt differs from run's Assay pin" not in rejected.stderr:
        raise AssertionError("a receipt for another pin must be rejected")
    if len(list((run / "judge-attempts").glob("*.json"))) != attempts:
        raise AssertionError("rejecting the invalid receipt must not call the judge")
    write_candidate("regular", "Verified pinned reviewer", pin=pin)
    previous_verifications = len(verifications.read_text().splitlines())
    completed = judge(good)
    if completed.returncode:
        raise RuntimeError(completed.stderr.decode()[-500:])
    if len(verifications.read_text().splitlines()) - previous_verifications != 2:
        raise AssertionError("unchanged pinned artifacts must reuse verification on the next scan")
    attempts = len(list((run / "judge-attempts").glob("*.json")))
    scored = judge(good)
    if scored.returncode:
        raise RuntimeError(scored.stderr.decode()[-500:])
    candidate = json.loads(candidate_file.read_bytes())
    (run / "regular" / "attempts" / key / (candidate["receipt_attempt"] + ".json")).unlink()
    rejected = judge(good)
    if rejected.returncode == 0 or b"reviewer receipt attempt is missing" not in rejected.stderr:
        raise AssertionError("a saved score cannot be reused without its pinned receipt")
    if len(list((run / "judge-attempts").glob("*.json"))) != attempts:
        raise AssertionError("reusing or rejecting saved scores must not call the judge")
    write_candidate("regular", "Verified pinned reviewer", pin=pin)
    candidate = json.loads(candidate_file.read_bytes())
    receipt = run / "regular" / "attempts" / key / (candidate["receipt_attempt"] + ".json")
    write_candidate("max", "New later-tier fixture finding", pin=pin)
    rejected = judge(good, remove=receipt)
    if rejected.returncode == 0 or b"reviewer receipt attempt is missing" not in rejected.stderr:
        raise AssertionError("deleting a receipt during an active scan must invalidate cached verification")
    print(f"Validated {accepted} shared answer(s), score-only resume, and bounded verification with invalidation")
