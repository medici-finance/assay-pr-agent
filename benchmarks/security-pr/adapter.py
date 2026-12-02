"""One blinded, diff-only SecPRBench assignment using Assay's security reviewer."""
import argparse
from datetime import UTC, datetime
from functools import partial
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import time

# A restored source tree can share mtimes with stale bytecode from a different revision.
import sys
_bytecode = tempfile.TemporaryDirectory(prefix="assay-imports-")
sys.pycache_prefix = _bytecode.name
sys.dont_write_bytecode = True

from cursor_pr import engine, login, security, severity
from cursor_pr.source import File

MODEL = "gpt-6.2-sol"
REVISION = "6b932215542b38d846b1fccaff5280f8f1fe375b"
CAPS = {"basic": 6000, "native-width": 12000, "max-width": 60000}


def public_files(data):
    if not isinstance(data, dict) or data.keys() - {"files", "full_diff", "commit_message", "pr_title", "pr_description"}:
        raise ValueError("expected a public ReviewInput")
    if not isinstance(data.get("files"), list):
        raise ValueError("expected a list of changed files")
    files = []
    seen = set()
    for item in data["files"]:
        if not isinstance(item, dict) or item.keys() - {"path", "diff", "status", "additions", "deletions"}:
            raise ValueError("unexpected changed-file field")
        path = item["path"]
        if (not isinstance(path, str) or not path or path in seen or PurePosixPath(path).is_absolute()
                or any(p in {"", ".", ".."} for p in path.split("/")) or any(ord(c) < 32 for c in path)):
            raise ValueError("invalid or repeated file path")
        seen.add(path)
        diff = item.get("diff", "")
        # Some releases include a git header. The native File contract starts at the first hunk.
        start = re.search(r"^@@ ", diff, re.MULTILINE)
        patch = diff[start.start():] if start else ""
        files.append(File(path, patch, item["status"], absent=not patch))
    return files


def prediction(finding):
    row = dict(file=finding["path"], title=finding["title"], message=finding["message"], bug_type=finding["rule"])
    level = severity.value(finding)
    if level != "unknown":
        row["severity"] = level
    if finding.get("side") != "base":
        row.update(start_line=finding["line"], end_line=finding["end_line"])
    return row


def subscription_env(directory):
    source = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).resolve()
    if not (source / "auth.json").is_file():
        raise ValueError("Codex subscription login file is missing")
    account = Path(directory) / "codex"
    account.mkdir()
    (account / ".codex").symlink_to(source, target_is_directory=True)
    os.environ.update(REVIEW_LOGIN_DIR=directory, REVIEW_AUTH_MODE="login", REVIEW_PROVIDER="codex",
                      REVIEW_LOGIN_PROFILE="")
    status = subprocess.run(["codex", "login", "status"], env=login.login_env("codex", directory),
                            capture_output=True, timeout=20, cwd=directory)
    if status.returncode or b"logged in using chatgpt" not in (status.stdout + status.stderr).lower():
        raise ValueError("Codex ChatGPT subscription login required")


def review(data, profile, meter, estimate):
    files = public_files(data)
    prompt, anchors, skipped, unseen, _, size, visible, _, base, cut = security.pack(
        files, [], "", {}, CAPS[profile], MODEL)
    meter.update(estimated_input=size, changed_files=len(files), omitted_files=len(skipped),
                 unavailable_files=len(unseen), truncated_files=len(cut), reviewable=visible)
    if estimate:
        meter["status"] = "estimate"
        return
    if not visible:
        raise ValueError("no reviewable hunk fits the budget")
    with tempfile.TemporaryDirectory(prefix="assay-security-login-") as directory:
        subscription_env(directory)
        result = engine.invoke(prompt, MODEL, anchors, timeout=300,
                               parse=partial(security.parse_answer, base_anchors=base))
    meter["usage"] = result.get("model_usage")
    generated = (meter["usage"] or {}).get("output_tokens")
    if type(generated) is not int or generated <= 0:
        raise ValueError("Codex returned no metered generation")
    findings = [prediction(f) for f in result["findings"]]
    meter.update(dropped=len(result["dropped"]), findings=len(findings))
    if not findings and result["dropped"]:
        raise ValueError("all proposed findings failed Assay validation")
    meter["status"] = "partial" if skipped or unseen or cut or result["dropped"] else "completed"
    output = dict(instance_id=meter["instance_id"], model=f"assay-security/{profile}/{MODEL}",
                  scanner_version=REVISION, predictions=findings)
    for name, source in [("tokens_in", "input_tokens"), ("tokens_out", "output_tokens")]:
        count = (meter["usage"] or {}).get(source)
        if type(count) is int and count >= 0:
            output[name] = count
    return output


def main():
    global REVISION
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", required=True, type=Path)
    ap.add_argument("--output", required=True, type=Path)
    ap.add_argument("--profile", required=True, choices=CAPS)
    ap.add_argument("--model", default=MODEL, choices=[MODEL])
    ap.add_argument("--estimate", action="store_true")
    ap.add_argument("--expected-revision")
    args = ap.parse_args()
    pin_file = Path(__file__).with_name("assay-pin.json")
    if args.expected_revision or pin_file.exists():
        from assay_pin import load_pin, verify_package
        REVISION = verify_package(load_pin(pin_file))
        if args.expected_revision and args.expected_revision != REVISION:
            ap.error("security reviewer image differs from requested commit")
    assignment = os.environ.get("SECPRBENCH_RUN_ID", "")
    if not re.fullmatch("[a-f0-9]{12}", assignment):
        ap.error("expected an opaque SECPRBENCH_RUN_ID")
    receipt = args.output.with_name("assay-usage.json")
    if args.output.exists() or receipt.exists() or args.output == receipt:
        ap.error("use a fresh output directory per assignment")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    meter = dict(timestamp=datetime.now(UTC).isoformat(), instance_id=assignment, experiment="diff-only",
                 profile=args.profile, model=MODEL, assay_revision=REVISION, budget=CAPS[args.profile],
                 status="failed", usage=None)
    initial = engine.started
    try:
        answer = review(json.loads(args.input.read_bytes()), args.profile, meter, args.estimate)
        if answer is not None:
            answer["elapsed_seconds"] = time.monotonic() - start
            tmp = args.output.with_suffix(".tmp")
            tmp.write_text(json.dumps(answer))
            tmp.replace(args.output)
    except Exception as exc:
        meter.update(status="failed", error=type(exc).__name__)
        if getattr(exc, "usage", None):
            meter["usage"] = exc.usage
        raise
    finally:
        meter.update(calls=engine.started - initial, elapsed_seconds=time.monotonic() - start)
        receipt.write_text(json.dumps(meter, indent=2) + "\n")


if __name__ == "__main__":
    main()
