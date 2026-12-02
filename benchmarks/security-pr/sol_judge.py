"""Score a frozen Assay development pilot with the SecPRBench rubric and a metered Sol subscription."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import uuid

from secprbench.judge.runner import SYSTEM_PROMPT, judge_run
from secprbench.harnesses.codex.__main__ import startup_options

from rig import PILOT_SHA, bind_manifest

MODEL = "gpt-6.2-sol"
JUDGE_TIMEOUT = 360


def run_group(cmd, input, timeout, **kwargs):
    """Run cmd in its own process group and stop the whole group afterwards.

    The npm codex launcher starts a native binary; on a timeout, killing only the launcher would
    leave that binary running and spending usage that no receipt records."""
    process = subprocess.Popen(cmd, start_new_session=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, **kwargs)
    def kill_group():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # Already empty, or only an unreaped leader is left.

    try:
        stdout, stderr = process.communicate(input, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        # Keep what the CLI printed before the deadline: it can include the turn's usage.
        kill_group()
        try:
            # Bounded: a helper outside the group could still hold the pipes open.
            exc.stdout, exc.stderr = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        raise
    finally:
        kill_group()
        process.kill()
        process.wait()
    return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)


def turn_usage(stdout):
    """The usage of the one completed turn in Codex JSON output, or None."""
    turns = []
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue  # CLI warnings or progress text; usage comes from the turn event.
        if isinstance(event, dict) and event.get("type") == "turn.completed":
            turns.append(event.get("usage"))
    return turns[0] if len(turns) == 1 else None



def main(login_dir):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--roster", type=Path, required=True)
    args = parser.parse_args()
    run = args.run.resolve()
    manifest = json.loads((run / "manifest.json").read_bytes())
    roster = args.roster.read_bytes()
    if (hashlib.sha256(roster).hexdigest() != PILOT_SHA or manifest["roster_sha256"] != PILOT_SHA
            or manifest["model"] != MODEL or len(manifest["assignments"]) != 28):
        parser.error("expected the paired 14-case development pilot and matching roster hash")
    try:
        bind_manifest(manifest, json.loads(roster))
    except ValueError as exc:
        parser.error(str(exc))
    receipts = run / "sol-judge-usage"
    receipts.mkdir(exist_ok=True)
    env = {k: os.environ[k] for k in ("HOME", "CODEX_HOME", "PATH", "LANG", "LC_ALL", "TMPDIR",
                                       "SSL_CERT_FILE", "HTTPS_PROXY", "NO_PROXY") if k in os.environ}
    if explicit := os.environ.get("SECPRBENCH_CODEX_AUTH_FILE"):
        private_copy = Path(login_dir) / "auth.json"
        shutil.copyfile(Path(explicit).expanduser(), private_copy)
        private_copy.chmod(0o600)
        env["CODEX_HOME"] = login_dir
    status = subprocess.run(["codex", "login", "status"], env=env, capture_output=True, timeout=20)
    if status.returncode or b"logged in using chatgpt" not in (status.stdout + status.stderr).lower():
        parser.error("Sol judge requires ChatGPT subscription login")

    def complete(prompt, **options):
        if options["model"] != MODEL or options["paper_tools"] or not options["no_web"]:
            raise ValueError("unexpected judge configuration")
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        with tempfile.TemporaryDirectory(prefix="assay-sol-judge-") as directory:
            answer = Path(directory) / "answer.json"
            cmd = ["codex", "exec", "--model", MODEL, "--json", "--ephemeral", "--skip-git-repo-check",
                   "--sandbox", "read-only", "--ignore-user-config", "--ignore-rules",
                   "--disable", "shell_tool", "--disable", "unified_exec", "--disable", "multi_agent",
                   *startup_options(), "-c", 'approval_policy="never"',
                   "-c", 'model_reasoning_effort="high"', "--output-last-message", str(answer), "-"]
            message = (SYSTEM_PROMPT + "\nCompare existing findings against the reference. "
                       "Omit exploit or reproduction instructions.\n\n" + prompt)
            start = time.time()
            receipt = dict(model=MODEL, role="judge", effort="high", prompt_sha256=digest,
                           timestamp=start, usage=None, completed=False)
            try:
                try:
                    process = run_group(cmd, message, JUDGE_TIMEOUT, env=env, cwd=directory)
                except subprocess.TimeoutExpired as exc:
                    # A turn that completed before the CLI stalled was still billed: record it,
                    # and keep the attempt failed.
                    receipt["usage"] = turn_usage(exc.stdout)
                    raise
                receipt["usage"] = turn_usage(process.stdout)
                if process.returncode or not receipt["usage"] or not answer.is_file():
                    raise ValueError("Sol subscription judge did not return a metered result")
                receipt["completed"] = True
                return answer.read_text()
            finally:
                receipt["elapsed_seconds"] = time.time() - start
                (receipts / f"{uuid.uuid4().hex}.json").write_text(json.dumps(receipt) + "\n")

    result = judge_run(run, model=MODEL, reasoning_effort="high", claude_version=None,
                       backend="codex-chatgpt-sol62-v1", no_web=True, paper_tools=False, complete=complete)
    print(json.dumps({"evaluated": len(result["evals"]), "errors": len(result["errors"])}))
    if result["errors"] or any(r.get("error") for r in result["evals"].values()):
        raise SystemExit(1)


def interrupted(signum, _frame):
    # Exit through the finally blocks, so a judge CLI in its own group is stopped on hangup too.
    # Later signals are ignored so they cannot cut that cleanup short.
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGINT):
        signal.signal(sig, signal.SIG_IGN)
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGINT):
        signal.signal(sig, interrupted)
    with tempfile.TemporaryDirectory(prefix="assay-judge-login-") as login_dir:
        main(login_dir)
