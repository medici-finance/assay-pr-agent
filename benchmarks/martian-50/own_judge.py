"""Judge a Martian run's reviews with a Claude Code subscription, then score them with the
benchmark's own scorer. The judge calls are ours; the arithmetic stays the benchmark's.

The benchmark's judges are called by key through an OpenAI-compatible endpoint. This one runs the
benchmark's two pipeline steps as they are, with only their model call replaced by a Claude Code
CLI call on the operator's subscription, so their saved groups and judgments keep the benchmark's
schema and its scorer reads them unchanged. A run is judged only after the checks its export is
scored with, so the roster, the golden links, the benchmark and the export's data are the frozen
and recorded ones.

    python3 own_judge.py RUN [--model MODEL] [--concurrency 6] [--timeout 180] [--rescore]

The judge is fixed before the first review: `roster.py --own-judge` freezes the models that may judge
the run, and a command naming another is refused before it judges or rescores. The judge's folder is
beside the endpoint judges' folders under `scoring/results`, and the model that made its judgments is
recorded in it as theirs is. `own-results.json` and `own-results.md` in the judge's folder hold its
scores, and the same pair is at the run's root where the run froze at most one subscription judge.
"""
import argparse
import asyncio
import contextlib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from roster import OWN_JUDGES, STEP_DEDUP, STEP_JUDGE, check_freeze, judge_names, load_verified_module
from score import (SAVED, candidates, candidate_digests, check_current_export, checked_export, copy_golden, forget_stale,
                   holding, judged_digests, link_report_pair, load_scorer, load_verified_scoring, publish, publish_pair,
                   publishing, report_generation, saved_digests, scopes, shared_publishing, staged_export, stale_cases,
                   summarise, verified_pipeline_sources)

# What a judge call keeps from the operator's environment: the login's own settings, and no key.
KEPT = ("PATH", "LANG", "LC_ALL", "HOME", "USER", "CLAUDE_CONFIG_DIR", "TMPDIR", "SSL_CERT_FILE", "HTTPS_PROXY", "NO_PROXY")


class _Evaluations(dict):
    """Parsed evaluations dict carrying the SHA-256 of the exact `evaluations.json` bytes read."""


def environment():
    """What a judge call keeps from the operator's environment: the login's own settings, no key."""
    return {name: os.environ[name] for name in KEPT if name in os.environ}


# Maximum UTF-8 size passed via `--system-prompt=` on argv; larger leading system prompts use `--system-prompt-file=`.
MAX_SYSTEM_ARG_BYTES = 32768


def _message_text(content):
    """Extract text from an OpenAI chat message's content (string, text-part list, or None)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type", "text") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
            else:
                raise ValueError(f"unsupported message content part: {item!r}")
        return "\n".join(parts)
    raise ValueError(f"unsupported message content: {type(content).__name__}")


def render_messages(messages):
    """Split an OpenAI-style `messages` sequence into `(system_prompt, prompt)` for the Claude CLI,
    preserving every message and its role in order.

    Leading `system`/`developer` messages stay in `system_prompt` (passed via `--system-prompt` on
    argv up to `MAX_SYSTEM_ARG_BYTES` and via `--system-prompt-file` above that, never demoted to
    user text on stdin). System-only requests without a following non-system turn and leading system
    prompts containing a NUL byte both raise `ValueError` rather than demoting system instructions
    to user-message priority. When a single `user` turn remains after leading system messages, stdin
    carries its text directly; multiple turns or non-`user` roles carry `[role]` headers so earlier
    turns and roles are never dropped."""
    if not isinstance(messages, (list, tuple)) or not messages:
        raise ValueError("messages must be a non-empty sequence")
    normalized = []
    for msg in messages:
        if not isinstance(msg, dict) or not isinstance(msg.get("role"), str) or not msg["role"].strip():
            raise ValueError(f"invalid chat message: {msg!r}")
        normalized.append((msg["role"].strip(), _message_text(msg.get("content"))))
    split = 0
    while split < len(normalized) and normalized[split][0].lower() in ("system", "developer"):
        split += 1
    leading_system = normalized[:split]
    rest = normalized[split:]
    if not rest:
        raise ValueError("system-only chat messages require a non-system turn to preserve system role in the Claude CLI")
    system_prompt = None
    if leading_system:
        candidate = "\n\n".join(text for _, text in leading_system if text)
        if candidate:
            if "\x00" in candidate:
                raise ValueError("leading system prompt contains a NUL byte and cannot preserve system role")
            system_prompt = candidate
    if len(rest) == 1 and rest[0][0].lower() == "user":
        prompt = rest[0][1]
    else:
        prompt = "\n\n".join(f"[{role}]\n{text}" for role, text in rest)
    return system_prompt, prompt


def ask(prompt, model, timeout, system_prompt=None):
    """One answer from the Claude Code CLI, on the subscription its configuration directory holds."""
    command = ["claude", "-p", "--safe-mode", "--output-format", "json", "--tools", "", "--strict-mcp-config",
               "--no-session-persistence", "--max-turns", "1", "--model", model]
    with contextlib.ExitStack() as stack:
        if system_prompt is not None:
            if "\x00" in system_prompt:
                raise ValueError("system prompt contains a NUL byte and cannot preserve system role")
            if len(system_prompt.encode("utf-8")) <= MAX_SYSTEM_ARG_BYTES:
                command.append(f"--system-prompt={system_prompt}")
            else:
                tmp_dir = stack.enter_context(tempfile.TemporaryDirectory(prefix="martian-sysprompt-"))
                sys_file = Path(tmp_dir) / "system-prompt.txt"
                sys_file.write_text(system_prompt, encoding="utf-8")
                command.append(f"--system-prompt-file={sys_file}")
        result = subprocess.run(command, input=prompt, env=environment(), capture_output=True, text=True, encoding="utf-8", timeout=timeout)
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
        system_prompt, prompt = render_messages(messages)
        # The pipeline's own batching gathers many calls; the gate keeps the CLI processes few.
        async with self.gate:
            answer = await asyncio.to_thread(ask, prompt, self.model, self.timeout, system_prompt)
        # The shape the pipeline reads: an OpenAI-compatible response with one choice.
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=answer))])


class Client:
    def __init__(self, model, timeout, gate):
        self.chat = SimpleNamespace(completions=Completions(model, timeout, gate))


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


def check_frozen(freeze, model):
    """Refuse a model the run's freeze does not name among its subscription judges. The judge is fixed
    before the first review, as the endpoint judges are: one chosen after the reviews were seen would be
    chosen for its verdicts, and its score would stand as the run's. A run prepared before the judge was
    frozen in it names none, and is judged by the model the command names; its report says so."""
    frozen = freeze.get("own_judges")
    if frozen is not None and model not in frozen:
        sys.exit(f"this run froze {', '.join(frozen)} to judge its reviews, and this command names {model}. The run is not judged by a "
                 f"model chosen after its reviews: score it with {' or '.join(frozen)}, or prepare another run directory, which makes "
                 f"no model call, with --own-judge {model}.")


def load_pipeline_steps(stage, step_sources):
    """Load both Martian judging pipeline modules directly from their verified staged bytes
    without adding the live checkout to `sys.path` or re-reading them from disk."""
    dedup_name, judge_name = Path(STEP_DEDUP).name, Path(STEP_JUDGE).name
    pkg = Path(stage) / "code_review_benchmark"
    dedup = load_verified_module("code_review_benchmark.step2_5_dedup_candidates",
                                 pkg / dedup_name, step_sources[dedup_name])
    judge_comments = load_verified_module("code_review_benchmark.step3_judge_comments",
                                          pkg / judge_name, step_sources[judge_name])
    return dedup, judge_comments


def judge(run, martian, model, tool, data, args, exported=None, freeze=None):
    """Group and judge the export's comments with the CLI in place of the endpoint, in the judge's
    own folder, from its provenance check to its last write. What the steps left is read under the
    judge's lock and returned: the report is built from that, not from a later read of the folder."""
    folder = run / "scoring/results" / judge_names([model])[0]
    folder.mkdir(parents=True, exist_ok=True)
    # One command at a time scores a judge in a run (`score.holding`), from its check of the folder to
    # it: two would each pass the check on a folder that held nothing saved, and would then write over
    # each other's groups and judgments.
    with holding(folder, model):
        # Revalidate the export under the judge lock before mutating saved judgments or metadata so a
        # paused scorer for an earlier export never deletes newer paid judgments.
        if exported is not None:
            with shared_publishing(run):
                check_current_export(run, exported)
        if freeze is None:
            try:
                freeze = json.loads((Path(run) / "freeze.json").read_text())
            except (OSError, json.JSONDecodeError) as error:
                raise ValueError(f"freeze.json cannot be read: {error}") from None
        if exported is not None and freeze.get("benchmark_sha256") != exported.get("benchmark_sha256"):
            raise ValueError("the freeze's benchmark digests do not match the export")
        step_sources = verified_pipeline_sources(martian, freeze)
        golden_entries = copy_golden(martian, run, freeze=freeze)
        check_model(folder, model)
        fresh = candidate_digests(data, tool)
        # What an earlier call saved for a case whose exported comments have changed since is dropped
        # before anything is recorded, as the endpoint scorer drops it. The pipeline resumes from what
        # the folder holds: left in place, the judgment would be kept for candidates it was not made
        # for, and judged.json, written next, would say it was made for these.
        forget_stale(folder, saved_digests(folder), fresh, tool)
        publish(folder / "candidates.json", json.dumps(candidates(data, tool), indent=2) + "\n")
        # Written first, atomically, so that a call that is interrupted keeps the judgments it did make.
        publish(folder / "judged.json", json.dumps(fresh, indent=2) + "\n")
        # Written before the first call, atomically, so that an interrupted call leaves the judge its
        # judgments came from.
        publish(folder / "judge.json", json.dumps({"provider": "claude", "model": model}, indent=2) + "\n")
        # Run both stages from a private staging directory holding immutable snapshots of `data`,
        # verified golden comments, and verified step sources while symlinking this judge's folder,
        # so neither a concurrent `export.py` nor an edited scoring/checkout file can alter inputs or step code.
        prev_cwd = os.getcwd()
        with staged_export(run, folder, folder.name, data, step_sources=step_sources, golden_entries=golden_entries) as stage:
            os.chdir(stage)
            try:
                dedup, judge_comments = load_pipeline_steps(stage, step_sources)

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
                has_bd = hasattr(judge_comments, "BENCHMARK_DATA_FILE")
                prev_bd = getattr(judge_comments, "BENCHMARK_DATA_FILE", None)
                if has_bd:
                    judge_comments.BENCHMARK_DATA_FILE = stage / "results/benchmark_data.json"
                try:
                    sys.argv = ["step", "--tool", tool]
                    asyncio.run(dedup.main())
                    asyncio.run(judge_comments.main())
                finally:
                    if has_bd:
                        judge_comments.BENCHMARK_DATA_FILE = prev_bd
            finally:
                os.chdir(prev_cwd)
        eval_bytes = (folder / "evaluations.json").read_bytes()
        state = _Evaluations(json.loads(eval_bytes))
        state.sha256 = hashlib.sha256(eval_bytes).hexdigest()
        publish(folder / "judged.json", json.dumps(judged_digests(folder, fresh, tool), indent=2) + "\n")
        return state


def saved(folder, model, data, tool, run=None, exported=None):
    """The judge's saved judgments for `--rescore`. The folder is read under the judge's lock, from its
    check of who made the judgments to the read of them, as `judge` holds it: a command judging this
    judge in another process could otherwise replace the judgments, or the candidates they were made
    for, between the check and the read."""
    if not folder.exists():
        sys.exit(f"this run holds no judgments of {model} to score; run own_judge.py without --rescore to judge it")
    with holding(folder, model):
        if run is not None and exported is not None:
            with shared_publishing(run):
                check_current_export(run, exported)
        check_model(folder, model)
        path = folder / "evaluations.json"
        if not path.exists():
            sys.exit(f"this run holds no judgments of {model} to score; run own_judge.py without --rescore to judge it")
        eval_bytes = path.read_bytes()
        evaluations = _Evaluations(json.loads(eval_bytes))
        evaluations.sha256 = hashlib.sha256(eval_bytes).hexdigest()
        # Saved judgments are reused unread. One made for another export of its case would be scored
        # beside the export's counts.
        stale = stale_cases(evaluations, saved_digests(folder), candidate_digests(data, tool), tool)
        if stale:
            sys.exit(f"{model} judged {len(stale)} of this export's cases as they were in another export. "
                     "Run own_judge.py without --rescore to judge those cases again.")
        return evaluations


def one_judge(freeze):
    """Whether the run froze at most one subscription judge, where a judge's report is written at the
    run's root beside its folder. A run prepared before one was frozen in it names none, and is judged
    by the model the command names. A run that froze several keeps each judge's report in its own
    folder: one pair at the run's root would be written over by each judge judged after the first."""
    return len(freeze.get("own_judges") or []) <= 1


def score(run, folder, model, tool, evaluations, frozen, alone, exported, freeze=None, evaluations_sha256=None):
    """The judge's scores by the benchmark's scorer, as `own-results.json` and `own-results.md` in the
    judge's folder: over the whole set, and over the overlap-free cases, by the frozen selection the
    endpoint report is read by, so that a development roster's overlap is seen to change the score or
    not to. They are read from the judgments given, as the judge or `--rescore` read them under the
    judge's lock, and bound to `export_digests` (`data_sha256`, `reviews_sha256`) and
    `evaluations_sha256`. The scorer and golden-comment categories are loaded directly from verified bytes
    pinned in the freeze. A case of the export the judge left no judgment for, or skipped, is one of its
    unjudged. Where `alone` is true (`one_judge`) the same pair is written at the run's root. Each
    pair is written under the run's report lock (`score.publishing`), each file whole: two commands
    writing reports for this run leave no page of one beside the other's counts."""
    if freeze is None:
        freeze = check_freeze(run, run / "martian")
    scorer, categories = load_verified_scoring(run / "martian", freeze, run=run)
    urls, free = scopes(run, freeze=freeze)
    eval_sha = evaluations_sha256 if evaluations_sha256 is not None else getattr(evaluations, "sha256", None)
    if eval_sha is None and (folder / "evaluations.json").exists():
        eval_sha = hashlib.sha256((folder / "evaluations.json").read_bytes()).hexdigest()
    results = {
        "tool": tool,
        "judge": {"provider": "claude", "model": model, "frozen": frozen},
        "export_digests": {"data_sha256": exported.get("data_sha256"), "reviews_sha256": exported.get("reviews_sha256")},
    }
    if eval_sha is not None:
        results["evaluations_sha256"] = eval_sha
    results |= summarise(evaluations, scorer, categories, tool, urls)
    if free is None:
        results |= {"overlap_checked": False, "overlap_free_cases": None}
        overlap_line = "Overlap-free cases: not checked (no development roster was passed)."
    else:
        results |= {"overlap_checked": True, "overlap_free_cases": len(free),
                    "overlap_free": summarise(evaluations, scorer, categories, tool, free)}
        overlap_line = (f"Overlap-free cases: {len(free)}, which is the whole set." if len(free) == len(urls)
                        else f"Overlap-free cases: {len(free)} of {len(urls)}.")
    table = ["| Profile | TP | FP | FN | Precision | Recall | F1 |", "|---|---|---|---|---|---|---|"]
    lines = [f"# Martian offline: {tool}, judged by Claude Code {model}", "",
             f"{results['cases']} cases judged, {results['unjudged']} unjudged; cases with judge errors: "
             f"{len(results['with_judge_errors'])}.",
             # Whether the run fixed this judge before its first review, or the command named it.
             "The judge is a model the run froze before its first review." if frozen else
             "The run's freeze names no subscription judge, as it was prepared before one was frozen in it: this model was named "
             "with the command.",
             overlap_line, "", *table]
    lines += [f"| {profile} | {row['tp']} | {row['fp']} | {row['fn']} | {row['precision']:.1%} | {row['recall']:.1%} | "
              f"{row['f1']:.1%} |" for profile, row in results["profiles"].items() if row]
    if free is not None and len(free) < len(urls):
        subset = results["overlap_free"]
        lines += [
            "",
            f"Overlap-free cases ({subset['cases']} cases judged, {subset['unjudged']} unjudged; "
            f"cases with judge errors: {len(subset['with_judge_errors'])}):",
            "",
            *table,
        ]
        lines += [f"| {profile} | {row['tp']} | {row['fp']} | {row['fn']} | {row['precision']:.1%} | {row['recall']:.1%} | "
                  f"{row['f1']:.1%} |" for profile, row in subset["profiles"].items() if row]
    page = "\n".join(lines) + "\n"
    generation = report_generation(results, page)
    results["report_generation"] = generation
    record = json.dumps(results, indent=1) + "\n"
    page = page + f"\nReport generation: `{generation}`\n"
    with holding(folder, model), publishing(run):
        check_current_export(run, exported)
        publish_pair(folder, "own-results", record, page, generation)
        if alone:
            if folder.is_relative_to(run):
                link_report_pair(run, "own-results", f"{folder.relative_to(run).as_posix()}/.own-results.current")
            else:
                publish_pair(run, "own-results", record, page, generation)
    print(page, end="")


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
    parser.add_argument("--model", default=OWN_JUDGES[0], metavar="MODEL",
                        help=f"The Claude Code model that judges, one the run froze (default: {OWN_JUDGES[0]})")
    parser.add_argument("--concurrency", type=positive, default=6, help="Claude CLI processes at once")
    parser.add_argument("--timeout", type=positive, default=180, help="Seconds for one judge call")
    parser.add_argument("--rescore", action="store_true", help="Score saved judgments without calling a judge")
    args = parser.parse_args()
    # Children run from the run's scoring directory, so no path built from it can be relative.
    run = args.run.resolve()
    freeze = check_freeze(run, run / "martian")
    # Validate the model ID before using it as a directory name (even on legacy runs with no frozen
    # own_judges list), then confirm it is in the freeze when the freeze names one.
    folder_name = judge_names([args.model])[0]
    check_frozen(freeze, args.model)
    frozen = freeze.get("own_judges") is not None
    data, tool, exported = checked_export(run, freeze)
    os.environ["MARTIAN_MODEL"] = args.model
    folder = run / "scoring/results" / folder_name
    if args.rescore:
        if not folder.exists():
            sys.exit(f"this run holds no judgments of {args.model} to score; run own_judge.py without --rescore to judge it")
    else:
        folder.mkdir(parents=True, exist_ok=True)
    # Hold the judge lock continuously from reading/judging through report publication (always before
    # `results.lock`), so a paused `--rescore` cannot overwrite a fuller report for the same export.
    with holding(folder, args.model):
        if args.rescore:
            evaluations = saved(folder, args.model, data, tool, run=run, exported=exported)
        else:
            evaluations = judge(run, run / "martian", args.model, tool, data, args, exported=exported, freeze=freeze)
        score(run, folder, args.model, tool, evaluations, frozen, one_judge(freeze), exported, freeze=freeze,
              evaluations_sha256=getattr(evaluations, "sha256", None))


if __name__ == "__main__":
    main()
