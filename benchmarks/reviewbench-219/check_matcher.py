"""Run with python3 test_matcher.py PREPARED_RUN after prepare.sh. Uses a stub judge."""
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
    command = ["node", "--import", "tsx", "grounded-local.ts", str(run), "--first"]
    def judge(answer):
        result = json.dumps({"answer": answer, "usage": {"input_tokens": 100, "output_tokens": 10}})
        fixture.write_text("import sys\nsys.stdin.read()\nprint(" + repr(result) + ")\n")
        return subprocess.run(command, cwd=source, capture_output=True)
    if judge("invalid response").returncode == 0 or len(list((run / "judge-attempts").glob("*.json"))) != 1:
        raise AssertionError("invalid metered reply must have its own receipt and fail scoring")
    good = json.dumps({"candidateFindings": [{"index": 0, "matchedGoldenIndices": []}]})
    completed = judge(good)
    if completed.returncode:
        raise RuntimeError(completed.stderr.decode()[-500:])
    accepted = len(list((run / "judge/gpt-6.2-sol").glob("*.json")))
    attempts = len(list((run / "judge-attempts").glob("*.json")))
    if not accepted or attempts != accepted + 1:
        raise AssertionError("identical tier prompts must reuse accepted answers")
    print(f"Validated {accepted} shared answer(s) and a separately metered rejected answer")
