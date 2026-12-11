"""Judge a Martian run's reviews with a Claude Code subscription, then score them with the
benchmark's own scorer. The judge calls are ours; the arithmetic stays the benchmark's.

The benchmark's judges are called by key through an OpenAI-compatible endpoint. This one runs the
benchmark's two pipeline steps as they are, with only their model call replaced by a Claude Code
CLI call on the operator's subscription, so their saved groups and judgments keep the benchmark's
schema and its scorer reads them unchanged. A run is judged only after the checks its export is
scored with, so the roster, the golden links, the benchmark and the export's data are the frozen
and recorded ones.

    python3 own_judge.py RUN [--model claude-sonnet-5-5] [--concurrency 6] [--timeout 180] [--rescore]

The judge's folder is beside the endpoint judges' folders under `scoring/results`, and the model
that made its judgments is recorded in it as theirs is. `own-results.json` and `own-results.md`
hold its scores.
"""
import argparse
import asyncio
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

from roster import check_freeze
from score import LOCK, PROFILES, SAVED, candidate_digests, checked_export, forget_stale, load_scorer, saved_digests, stale_cases

# What a judge call keeps from the operator's environment: the login's own settings, and no key.
KEPT = ("PATH", "LANG", "LC_ALL", "HOME", "USER", "CLAUDE_CONFIG_DIR", "TMPDIR", "SSL_CERT_FILE", "HTTPS_PROXY", "NO_PROXY")


def environment():
    """What a judge call keeps from the operator's environment: the login's own settings, no key."""
    return {name: os.environ[name] for name in KEPT if name in os.environ}


def ask(prompt, model, timeout):
    """One answer from the Claude Code CLI, on the subscription its configuration directory holds."""
    command = ["claude", "-p", "--safe-mode", "--output-format", "json", "--tools", "", "--strict-mcp-config",
               "--no-session-persistence", "--max-turns", "1", "--model", model]
    result = subprocess.run(command, input=prompt, env=environment(), capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"claude exited {result.returncode}: {result.stderr[:200]}")
    try:
        answer = json.loads(result.stdout)
    except ValueError:
        raise RuntimeError(f"claude did not print JSON: {result.stdout[:200]}") from None
    if answer.get("is_error"):
        raise RuntimeError(f"claude reported an error: {str(answer.get('result'))[:200]}")
    return answer.get("result", "")


class Completions:
    """The pipeline's model call, made by the CLI."""

    def __init__(self, model, timeout, gate):
        self.model, self.timeout, self.gate = model, timeout, gate

    async def create(self, model, messages, temperature=0.0, **settings):
        # The pipeline's own batching gathers many calls; the gate keeps the CLI processes few.
        async with self.gate:
            answer = await asyncio.to_thread(ask, messages[-1]["content"], self.model, self.timeout)
        # The shape the pipeline reads: an OpenAI-compatible response with one choice.
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=answer))])


class Client:
    def __init__(self, model, timeout, gate):
        self.chat = SimpleNamespace(completions=Completions(model, timeout, gate))


def candidates(data, tool):
    """The export's comments as the judge's candidates, one issue each; no extraction call."""
    return {url: {tool: [{"text": comment["body"], "path": comment["path"], "line": comment["line"], "source": "direct"}
                         for review in entry["reviews"] if review["tool"] == tool
                         for comment in review["review_comments"]]}
            for url, entry in data.items()}


def check_model(folder, model):
    """Refuse a folder that holds saved judgments another model made, or ones that name no judge:
    its scores would be reported of this model."""
    if not any((folder / name).exists() for name in SAVED):
        return
    recorded = folder / "judge.json"
    found = json.loads(recorded.read_text()) if recorded.exists() else None
    if found != {"provider": "claude", "model": model}:
        sys.exit(f"this run holds judgments under {folder.name} that another judge made, or that name no judge; "
                 "score them with the judge that made them, or remove that folder.")


def judge(run, martian, model, tool, data, args):
    """Group and judge the export's comments with the CLI in place of the endpoint, in the judge's
    own folder, from its provenance check to its last write."""
    folder = run / "scoring/results" / model.replace("/", "_")
    folder.mkdir(parents=True, exist_ok=True)
    # One command at a time scores a judge in a run, from its check of the folder to its last write, as
    # the endpoint scorer holds it. Two would each pass the check on a folder that held nothing saved,
    # and would then write over each other's groups and judgments. A second is refused, not made to wait.
    with (folder / LOCK).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(f"another command is scoring {model} in this run; wait for it to end and run this again.")
        check_model(folder, model)
        fresh = candidate_digests(data, tool)
        # What an earlier call saved for a case whose exported comments have changed since is dropped
        # before anything is recorded, as the endpoint scorer drops it. The pipeline resumes from what
        # the folder holds: left in place, the judgment would be kept for candidates it was not made
        # for, and judged.json, written next, would say it was made for these.
        forget_stale(folder, saved_digests(folder), fresh, tool)
        (folder / "candidates.json").write_text(json.dumps(candidates(data, tool), indent=2) + "\n")
        # Written first, so that a call that is interrupted keeps the judgments it did make.
        (folder / "judged.json").write_text(json.dumps(fresh, indent=2) + "\n")
        # Written before the first call, so that a call that is interrupted leaves the judge its
        # judgments came from.
        (folder / "judge.json").write_text(json.dumps({"provider": "claude", "model": model}, indent=2) + "\n")
        shutil.copytree(martian / "offline/golden_comments", run / "scoring/golden_comments", dirs_exist_ok=True)
        # Children run from the run's scoring directory, so no path built from it can be relative.
        os.chdir(run / "scoring")
        sys.path.insert(0, str(martian / "offline"))
        import code_review_benchmark.step2_5_dedup_candidates as dedup
        import code_review_benchmark.step3_judge_comments as judge_comments

        class CliDedup(dedup.DedupLLM):
            def __init__(self):
                self.client = Client(model, args.timeout, asyncio.Semaphore(args.concurrency))
                self.model = model

        class CliJudge(judge_comments.LLMJudge):
            def __init__(self, structured_output=False):
                self.client = Client(model, args.timeout, asyncio.Semaphore(args.concurrency))
                self.model = model
                self.structured_output = False

        dedup.DedupLLM = CliDedup
        judge_comments.LLMJudge = CliJudge
        sys.argv = ["step", "--tool", tool]
        asyncio.run(dedup.main())
        asyncio.run(judge_comments.main())


def score(run, model, tool, cases):
    """The judge's scores by the benchmark's scorer, as `own-results.json` and `own-results.md`.
    A case of the export the judge left no judgment for, or skipped, is one of its unjudged."""
    folder = run / "scoring/results" / model.replace("/", "_")
    scorer = load_scorer(run / "martian")
    categories = scorer._load_golden_categories(run / "scoring/results")
    evaluations = json.loads((folder / "evaluations.json").read_text())
    subset = {url: {tool: row[tool]} for url, row in evaluations.items() if tool in row}
    judged = [url for url, row in subset.items() if not row[tool].get("skipped")]
    results = {"tool": tool, "judge": {"provider": "claude", "model": model},
               "cases": len(judged), "unjudged": cases - len(judged),
               "with_judge_errors": sorted(url for url in judged if subset[url][tool].get("errors_count")),
               "profiles": {profile: scorer.score_tools(subset, categories, profile, 1.0).get(tool) for profile in PROFILES}}
    (run / "own-results.json").write_text(json.dumps(results, indent=1) + "\n")
    lines = [f"# Martian offline: {tool}, judged by Claude Code {model}", "",
             f"{results['cases']} cases judged, {results['unjudged']} unjudged; cases with judge errors: "
             f"{len(results['with_judge_errors'])}.", "", "| Profile | TP | FP | FN | Precision | Recall | F1 |", "|---|---|---|---|---|---|---|"]
    for profile, row in results["profiles"].items():
        if row:
            lines.append(f"| {profile} | {row['tp']} | {row['fp']} | {row['fn']} | {row['precision']:.1%} | "
                         f"{row['recall']:.1%} | {row['f1']:.1%} |")
    (run / "own-results.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


def positive(text):
    """A whole number of one at least: a concurrency of none would wait on a permit that never comes."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is a whole number of one at least") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is a whole number of one at least")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--model", default="claude-sonnet-5-5", help="The Claude Code model that judges")
    parser.add_argument("--concurrency", type=positive, default=6, help="Claude CLI processes at once")
    parser.add_argument("--timeout", type=positive, default=180, help="Seconds for one judge call")
    parser.add_argument("--rescore", action="store_true", help="Score saved judgments without calling a judge")
    args = parser.parse_args()
    # Children run from the run's scoring directory, so no path built from it can be relative.
    run = args.run.resolve()
    freeze = check_freeze(run, run / "martian")
    data, tool = checked_export(run, freeze)
    os.environ["MARTIAN_MODEL"] = args.model
    folder = run / "scoring/results" / args.model.replace("/", "_")
    check_model(folder, args.model)
    if args.rescore:
        # Saved judgments are reused unread. One made for another export of its case would be scored
        # beside the export's counts.
        path = folder / "evaluations.json"
        if path.exists():
            stale = stale_cases(path, saved_digests(folder), candidate_digests(data, tool), tool)
            if stale:
                sys.exit(f"{args.model} judged {len(stale)} of this export's cases as they were in another export. "
                         "Run own_judge.py without --rescore to judge those cases again.")
    else:
        judge(run, run / "martian", args.model, tool, data, args)
    score(run, args.model, tool, len(data))


if __name__ == "__main__":
    main()
