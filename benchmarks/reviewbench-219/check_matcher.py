"""Run with python3 check_matcher.py PREPARED_RUN after prepare.sh. Uses a stub judge."""
import fcntl
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

source = Path(sys.argv[1]).resolve() / "judge-source"
case = json.loads((source / "corpus/manifest.json").read_bytes())[0]
key = f"{case['nwo'].replace('/', '_')}_{case['pr_number']}-{case['head'][:8]}"
gold = json.loads((source / "golden" / (key + ".json")).read_bytes())
with tempfile.TemporaryDirectory() as tmp:
    run = Path(tmp)
    (run / "manifest.json").write_text(json.dumps([case]))
    candidate = dict(pr=gold["pr"], findings=[dict(file=gold["findings"][0]["file"], start_line=1,
                                                  end_line=1, message="A synthetic test finding")])
    for tier in ("regular", "max"):
        dest = run / tier / "findings"
        dest.mkdir(parents=True)
        (dest / (key + ".json")).write_text(json.dumps(candidate))
    fixture = run / "judge_call.py"
    (run / "judge-source").symlink_to(source, target_is_directory=True)
    command = [sys.executable, str(Path(__file__).with_name("judge.py").resolve()), str(run), "--first"]
    def judge(answer, failed=False):
        result = json.dumps({"answer": answer, "failed": failed, "usage": {"input_tokens": 100, "output_tokens": 10}})
        fixture.write_text("import sys\nsys.stdin.read()\nprint(" + repr(result) + ")\n")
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
    candidate["findings"][0]["message"] = "A changed synthetic finding"
    candidate_file.write_text(json.dumps(candidate))
    completed = judge(good)
    if completed.returncode:
        raise RuntimeError(completed.stderr.decode()[-500:])
    score = json.loads((run / "regular/grounded" / (key + ".json")).read_bytes())
    if score["candidate_sha256"] != hashlib.sha256(candidate_file.read_bytes()).hexdigest():
        raise AssertionError("a changed candidate must replace its stale score")
    print(f"Validated {accepted} shared answer(s), separate failed-turn receipts and stale-score replacement")
