"""Judge a Martian run's reviews with the pinned Martian pipeline, then score them with its scorer."""
import argparse
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from export import golden_urls, reviews_digest, tool_of
from roster import (BENCHMARK_DATA, GOLDEN_COMMENTS_DIR, PULL, REPORTS as REPORTS, SCORE_PROFILES, STEP_DEDUP, STEP_JUDGE,
                    check_freeze, frozen_benchmark_bytes, frozen_benchmark_directory, frozen_json, judge_names,
                    link_report_pair as link_report_pair, load_verified_module, parse_golden_categories,
                    publish as publish, publish_pair, published_evaluations_file, publishing,
                    read_report_pair as read_report_pair, report_generation, shared_publishing, snapshot_directory,
                    verify_report_pair as verify_report_pair)

PROFILES = ("strict", "core", "all")
# The pipeline steps a tool with discrete findings still goes through: grouping duplicates, then judging.
STEPS = ("code_review_benchmark.step2_5_dedup_candidates", "code_review_benchmark.step3_judge_comments")
# What the two leave in a judge's folder: the groups the first makes, and the judgments the second makes.
SAVED = ("dedup_groups.json", "evaluations.json")
# Held by the one command scoring a judge in a run, from its endpoint check to its last write.
LOCK = "scoring.lock"
# Held by the command writing a run's reports, from its first write to its last.
# The endpoint the benchmark's own pipeline calls its judges through, as its steps and its `.env.example`
# name it: where the results it publishes for a judge were made.
PUBLISHED_GATEWAY = "https://api.withmartian.com/v1"
# What a judge process keeps from the operator's environment, besides the three settings the pipeline reads.
KEPT = ("PATH", "LANG", "LC_ALL", "HOME", "TMPDIR", "SSL_CERT_FILE", "HTTPS_PROXY", "NO_PROXY")


def candidates(data, tool):
    """Each finding is one issue already, so it goes to the judge as written, without an extraction call."""
    return {url: {tool: [{"text": comment["body"], "path": comment["path"], "line": comment["line"], "source": "direct"}
                         for review in entry["reviews"] if review["tool"] == tool
                         for comment in review["review_comments"]]}
            for url, entry in data.items()}


def candidate_digests(data, tool):
    """What each case puts to the judge, by a digest of its comments, so that a saved judgment can
    be told from the candidates it was made for."""
    return {url: hashlib.sha256(json.dumps(comments, sort_keys=True).encode()).hexdigest()
            for url, comments in candidates(data, tool).items()}


def saved_digests(folder):
    """The candidates each of a judge's saved judgments was made for, by case. A run scored before
    they were recorded has none, so none of its judgments is trusted."""
    path = folder / "judged.json"
    return json.loads(path.read_text()) if path.exists() else {}


def stale_cases(state, saved, fresh, tool):
    """The cases a judge's saved judgments hold this tool's entries for that were made for other
    candidates than the export's now."""
    return [url for url, row in state.items() if isinstance(row, dict) and tool in row and saved.get(url) != fresh.get(url)]


def forget_stale(folder, saved, fresh, tool):
    """Drop what an earlier call saved for a case whose candidates have changed since, so the
    pipeline judges and groups that case again and keeps the rest."""
    for name in ("evaluations.json", "dedup_groups.json"):
        path = folder / name
        if not path.exists():
            continue
        state = json.loads(path.read_text())
        stale = stale_cases(state, saved, fresh, tool)
        for url in stale:
            del state[url][tool]
            if not state[url]:
                del state[url]
        if stale:
            publish(path, json.dumps(state, indent=2))


def load_scorer(martian, freeze=None):
    """The benchmark's own scorer, executed from verified bytes when `freeze` is supplied."""
    path = Path(martian) / SCORE_PROFILES
    raw = frozen_benchmark_bytes(martian, SCORE_PROFILES, freeze) if freeze is not None else path.read_bytes()
    return load_verified_module("martian_score_profiles", path, raw)


def load_verified_scoring(martian, freeze, benchmark_data=None, *, run=None):
    """Load `score_profiles.py` and golden comment categories directly from single-read bytes
    verified against `freeze['benchmark_sha256']`, never re-reading either from disk after
    validation. Falls back to verified `benchmark_data` only if `golden_comments` yields none."""
    scorer = load_scorer(martian, freeze=freeze)
    entries = frozen_benchmark_directory(martian, GOLDEN_COMMENTS_DIR, freeze)
    categories = parse_golden_categories(entries, benchmark_data=benchmark_data)
    if not categories and benchmark_data is None and run is not None:
        categories = parse_golden_categories((), benchmark_data=frozen_json(run, martian, BENCHMARK_DATA, freeze=freeze))
    return scorer, categories


def verified_pipeline_sources(martian, freeze):
    """Read and verify both benchmark judging pipeline step files once against `freeze['benchmark_sha256']`."""
    return {
        Path(STEP_DEDUP).name: frozen_benchmark_bytes(martian, STEP_DEDUP, freeze),
        Path(STEP_JUDGE).name: frozen_benchmark_bytes(martian, STEP_JUDGE, freeze),
    }


def judge_env(model):
    try:
        key, base = os.environ["MARTIAN_API_KEY"], os.environ["MARTIAN_BASE_URL"]
    except KeyError as missing:
        raise SystemExit(f"{missing} is not set; the judge needs its gateway key and address") from None
    env = {name: os.environ[name] for name in KEPT if name in os.environ}
    env.update(MARTIAN_API_KEY=key, MARTIAN_BASE_URL=base, MARTIAN_MODEL=model, PYTHONNOUSERSITE="1")
    return env


def maker(recorded):
    """Who made a folder's saved judgments, where its `judge.json` names no endpoint: our own judge
    names its provider and its model, and an endpoint judge names its model and its address."""
    if recorded.get("provider") == "claude":
        return f"our own judge (Claude Code {recorded.get('model')})"
    return f"another judge ({json.dumps(recorded, sort_keys=True)})"


def check_endpoint(folder, model, base):
    """Refuse to add a judge's call to saved judgments that came from another endpoint, or from one
    not recorded: the same model ID at two addresses may be two models, and one report would hold
    both. The endpoint each saved judgment came from is in the folder's `judge.json`. Saved output is
    what either step left: a call that stopped after the first saved its groups resumes from them, so
    they are not reused by a call through another endpoint either."""
    saved = folder / "judge.json"
    if not any((folder / name).exists() for name in SAVED):
        return
    recorded = json.loads(saved.read_text()) if saved.exists() else None
    if recorded == {"model": model, "base_url": base}:
        return
    if recorded is None:
        sys.exit(f"{model} judged part of this run before its endpoint was recorded, and MARTIAN_BASE_URL now names {base}. "
                 f"The saved judgments are not mixed with a call to this one: remove {folder} to judge every case again through it.")
    if "base_url" not in recorded:
        sys.exit(f"the folder {folder.name} holds judgments that {maker(recorded)} made, and no endpoint judge did. They are not "
                 f"mixed with a call to {model} through {base}, nor reported as that judge's: score them with own_judge.py, or "
                 f"remove {folder} to judge every case again through this endpoint.")
    if recorded.get("model") != model:
        sys.exit(f"{recorded.get('model')} judged part of this run through {recorded.get('base_url')}, and this judge is now "
                 f"{model}. The saved judgments are not mixed with a call to another model: remove {folder} to judge every "
                 f"case again with it.")
    sys.exit(f"{model} judged part of this run through {recorded['base_url']}, and MARTIAN_BASE_URL now names {base}. The saved "
             f"judgments are not mixed with a call to this one: remove {folder} to judge every case again through it, or point "
             f"MARTIAN_BASE_URL at the endpoint they came from.")


def check_rescored(folder, model):
    """`--rescore` reads a judge's saved judgments without calling its endpoint, so it has no address to
    check them against. It checks what is left: that an endpoint judge made them, and this model. Our
    own judge keeps its judgments in a folder named for its model, as an endpoint judge of that ID
    keeps its own, and names its provider in `judge.json`. Read by this command they would be reported
    under the endpoint judge's name, beside the benchmark's published results for a judge of it."""
    if not any((folder / name).exists() for name in SAVED):
        return
    saved = folder / "judge.json"
    recorded = json.loads(saved.read_text()) if saved.exists() else None
    if recorded is None:
        sys.exit(f"{model} judged part of this run before its endpoint was recorded. Its saved judgments are scored as no "
                 f"judge's: remove {folder} to judge every case again through it.")
    if "base_url" not in recorded:
        sys.exit(f"the folder {folder.name} holds judgments that {maker(recorded)} made, and no endpoint judge did. They are "
                 f"not reported as {model}'s through a gateway: score them with own_judge.py --rescore.")
    if recorded.get("model") != model:
        sys.exit(f"{recorded['model']} judged part of this run through {recorded['base_url']}, and this judge is now {model}. "
                 f"The saved judgments are not reported as another model's.")


def replace(source, target, staging):
    """Write one of the benchmark's files over the run's copy where the two differ, and whole: into a
    temporary file in `staging` (outside `golden_comments`, on the same filesystem), which is renamed
    over the last. A reader of the file gets the copy that stood or this one, and never one part of
    each; another judge scanning `golden_comments` for unexpected files never sees a staging file
    there, and an interrupted copy leaves none behind to block a retry. A file that is the benchmark's
    already is not written again."""
    _replace_bytes(source.read_bytes(), target, staging)


def _replace_bytes(fresh, target, staging):
    if target.exists() and target.read_bytes() == fresh:
        return
    staging.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{target.name}.{os.getpid()}.", suffix=".copying", dir=staging)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(fresh)
        os.replace(temp, target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def copy_golden(martian, run, freeze=None):
    """The pinned benchmark's golden comments in the run's scoring directory, where the pipeline's
    steps read them and take their categories from. The copy is the benchmark's and nothing else: a
    file left there by an earlier scoring, of another benchmark's, would be judged and scored with
    its own, and could give a golden comment another category. The command refuses while one is.
    Each file is written as `replace` writes it, staged outside `golden_comments`. Two judges score
    one run under two locks, and each writes these files before its steps run: a step of one judge can
    open a file as the other writes it, and reads the benchmark's file whole, or an earlier whole copy
    of it, never one truncated for the copying; and neither judge sees the other's temporary file when
    checking for unexpected golden files."""
    source, target = Path(martian) / GOLDEN_COMMENTS_DIR, Path(run) / "scoring/golden_comments"
    staging = Path(run) / "scoring/.golden-staging"
    if target.exists() and not target.is_dir():
        sys.exit(f"{target} is not a directory, where the pipeline reads the benchmark's golden comments. Move it aside and run "
                 f"this again.")
    if freeze is not None:
        entries = frozen_benchmark_directory(martian, GOLDEN_COMMENTS_DIR, freeze)
    else:
        if not source.is_dir():
            raise FileNotFoundError(source)
        _, entries = snapshot_directory(source)
    target.mkdir(parents=True, exist_ok=True)
    if target.resolve() != source.resolve():
        for rel, raw in entries:
            dest = target / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            _replace_bytes(raw, dest, staging)
    allowed_top = {rel.parts[0] for rel, _ in entries}
    extra = sorted(path.name for path in target.iterdir() if path.name not in allowed_top)
    if extra:
        sys.exit(f"the run's scoring directory holds golden comment files that the pinned benchmark does not, which would be "
                 f"judged and scored with its own: {', '.join(extra)}. Remove {target} and run this again to have it written "
                 f"from the benchmark.")
    return entries


_HELD_LOCKS = threading.local()


@contextlib.contextmanager
def holding(folder, model):
    """Hold the judge's lock in a run, from the check of who made its saved judgments through report
    publication. Re-entrant on the same thread for the same lock path so `main()` can hold the lock
    continuously across `judge()`/`rescored()`/`saved()` and report publication while another thread
    or process is still refused immediately with `BlockingIOError`. The lock's open file is yielded
    for `pass_fds` so a step that outlives this command keeps the lock until it stops."""
    held = getattr(_HELD_LOCKS, "locks", None)
    if held is None:
        held = _HELD_LOCKS.locks = {}
    key = (Path(folder) / LOCK).resolve()
    existing = held.get(key)
    if existing is not None:
        yield existing
        return
    with (Path(folder) / LOCK).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(f"another command is scoring {model} in this run; wait for it to end and run this again.")
        held[key] = lock
        try:
            yield lock
        finally:
            held.pop(key, None)


def judged_digests(folder, fresh, tool):
    """Candidate digests for every case with saved evaluations or saved deduplication groups for
    `tool`, so a retry after deduplication succeeds but judging omits a case keeps its valid groups."""
    kept = set()
    for filename in SAVED:
        path = Path(folder) / filename
        if not path.exists():
            continue
        saved = json.loads(path.read_text())
        kept.update(url for url, row in saved.items() if isinstance(row, dict) and tool in row and url in fresh)
    return {url: fresh[url] for url in sorted(kept)}


def check_current_export(run, exported):
    """Under the run's report lock, check that the run's export on disk is still the one these scores
    were made for. A scorer that paused after reading judgments for an earlier export could otherwise
    write its older report over the report a second scorer published for a newer export."""
    try:
        current = json.loads((run / "export.json").read_text())
        data = (run / "scoring/results/benchmark_data.json").read_bytes()
    except (OSError, json.JSONDecodeError):
        sys.exit("the run's export changed before its report was written; the report was not replaced. "
                 "Score the current export instead.")
    keys = ("tool", "tier", "max_input_tokens", "assay_commit", "manifest_sha256", "golden_sha256",
            "benchmark_sha256", "data_sha256", "reviews_sha256")
    if (any(current.get(key) != exported.get(key) for key in keys)
            or hashlib.sha256(data).hexdigest() != exported.get("data_sha256")):
        sys.exit("another export was written while this run was being scored; the report was not replaced. "
                 "Score the current export instead.")
    if exported.get("reviews_sha256") and exported.get("tier") and (run / "freeze.json").exists():
        try:
            current_reviews = reviews_digest(run, exported["tier"],
                                             freeze=exported if "manifest_sha256" in exported else None)
        except (OSError, ValueError, KeyError, json.JSONDecodeError):
            sys.exit("the run's reviews or freeze changed while this run was being scored; nothing was replaced. "
                     "Run export.py and score the current export instead.")
        if current_reviews != exported.get("reviews_sha256"):
            sys.exit("the run's reviews changed while this run was being scored; nothing was replaced. "
                     "Run export.py and score the current export instead.")


def scopes(run, freeze=None):
    """The run's cases, and those of them that no development roster named (or None when no
    development roster was checked): the frozen selection the endpoint report is read by, so that our
    own judge's report is read by the same one. The overlap check, the manifest and the golden links
    are parsed from the bytes the freeze holds digests of."""
    run = Path(run)
    if freeze is None:
        freeze = json.loads((run / "freeze.json").read_text())
    overlap = frozen_json(run, run / "martian", "overlap.json", freeze=freeze)
    golden = golden_urls(run, freeze=freeze)
    cases = [golden[case["index"]] for case in frozen_json(run, run / "martian", "manifest.json", freeze=freeze)]
    rosters = overlap.get("rosters") or []
    if overlap.get("checked") is False or not rosters:
        return cases, None
    touched = {row["index"] for row in overlap["overlapping"]}
    return cases, [url for index, url in enumerate(cases) if index not in touched]


@contextlib.contextmanager
def staged_export(run, folder, name, data, step_sources=None, golden_entries=None):
    """Stage immutable snapshots of the verified export `data`, verified golden comments, and
    verified benchmark pipeline step sources in a private temporary directory under `scoring/`
    while routing the judge folder directly to `folder`, so a concurrent `export.py` or an edit
    under `scoring/golden_comments` or the checkout cannot alter inputs or step code between
    deduplication and judging."""
    scoring = Path(run).resolve() / "scoring"
    scoring.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scoring, prefix=f".stage-{name}-") as tmp:
        stage = Path(tmp)
        (stage / "results").mkdir()
        (stage / "results/benchmark_data.json").write_text(json.dumps(data, indent=2) + "\n")
        (stage / "results" / name).symlink_to(Path(folder).resolve())
        if step_sources:
            pkg = stage / "code_review_benchmark"
            pkg.mkdir()
            (pkg / "__init__.py").write_bytes(b"")
            for filename, raw in step_sources.items():
                (pkg / filename).write_bytes(raw)
        if golden_entries is not None:
            golden_stage = stage / "golden_comments"
            golden_stage.mkdir()
            for rel, raw in golden_entries:
                dest = golden_stage / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
        else:
            golden = scoring / "golden_comments"
            if golden.exists():
                (stage / "golden_comments").symlink_to(golden)
        env_file = scoring / ".env"
        if env_file.exists():
            (stage / ".env").symlink_to(env_file)
        yield stage


def judge(run, martian, model, tool, data, exported=None, freeze=None):
    """Run the pipeline's two steps for one judge model over the export's data as it was checked; it
    resumes from what an earlier run judged. A child runs from the run's scoring directory, so no path
    built from it can be relative. Each step is given the lock's open file and holds the lock while it
    runs: a step that outlives this command, as one does after a SIGTERM to this process alone, keeps
    a second command refused until it has stopped, and does not write beside it. What the steps left
    is read under the judge's lock, and is returned with the endpoint it came from: the report is built
    from that, not from a later read of the folder."""
    run, martian = Path(run).resolve(), Path(martian).resolve()
    name = judge_names([model])[0]
    folder = run / "scoring/results" / name
    folder.mkdir(parents=True, exist_ok=True)
    if not (run / "export.json").exists():
        sys.exit("this run has no export; run export.py before scoring it")
    base = judge_env(model)["MARTIAN_BASE_URL"]
    with holding(folder, model) as lock:
        # Revalidate the export under the judge lock before mutating saved judgments or metadata so a
        # paused scorer for an earlier export never deletes newer paid judgments.
        if exported is not None:
            with shared_publishing(run):
                check_current_export(run, exported)
        if freeze is None and (run / "freeze.json").exists():
            freeze = json.loads((run / "freeze.json").read_text())
        if exported is not None and freeze is not None and freeze.get("benchmark_sha256") != exported.get("benchmark_sha256"):
            raise ValueError("the freeze's benchmark digests do not match the export")
        step_sources = verified_pipeline_sources(martian, freeze) if freeze is not None else None
        golden_entries = copy_golden(martian, run, freeze=freeze)
        check_endpoint(folder, model, base)
        fresh = candidate_digests(data, tool)
        forget_stale(folder, saved_digests(folder), fresh, tool)
        publish(folder / "candidates.json", json.dumps(candidates(data, tool), indent=2) + "\n")
        # Written first, atomically, so that a call that is interrupted keeps the judgments it did make.
        publish(folder / "judged.json", json.dumps(fresh, indent=2) + "\n")
        # Written before the first call, atomically, so that an interrupted call leaves the endpoint its
        # judgments came from.
        publish(folder / "judge.json", json.dumps({"model": model, "base_url": base}, indent=2) + "\n")
        python = martian / "offline/.venv/bin/python"
        with staged_export(run, folder, name, data, step_sources=step_sources, golden_entries=golden_entries) as stage:
            with (run / "scoring" / f"{name}.log").open("a") as log:
                for step in STEPS:
                    subprocess.run([str(python), "-m", step, "--tool", tool], cwd=stage, env=judge_env(model),
                                   stdout=log, stderr=subprocess.STDOUT, check=True, pass_fds=(lock.fileno(),))
        eval_bytes = (folder / "evaluations.json").read_bytes()
        state = json.loads(eval_bytes)
        publish(folder / "judged.json", json.dumps(judged_digests(folder, fresh, tool), indent=2) + "\n")
        return state, {"model": model, "base_url": base, "evaluations_sha256": hashlib.sha256(eval_bytes).hexdigest()}


def rescored(folder, model, data, tool, run=None, exported=None, locks=None):
    """A judge's saved judgments for `--rescore`, or None where it has none. The folder is read under
    the judge's lock, from the check of who made its judgments to the read of them, as `judge` holds
    it: a command judging this judge in another process could otherwise replace the judgments, or the
    candidates they were made for, between the check and the read. When `locks` (an `ExitStack`) is
    supplied, the judge's lock is entered onto `locks` so it stays held through report publication
    even if the folder appeared after the initial lock sweep. The endpoint the judgments came from
    is returned with them, as `judge` returns it."""
    if not folder.exists():
        return None
    with contextlib.ExitStack() as local:
        (locks if locks is not None else local).enter_context(holding(folder, model))
        if run is not None and exported is not None:
            with shared_publishing(run):
                check_current_export(run, exported)
        check_rescored(folder, model)
        path = folder / "evaluations.json"
        if not path.exists():
            return None
        eval_bytes = path.read_bytes()
        state = json.loads(eval_bytes)
        stale = stale_cases(state, saved_digests(folder), candidate_digests(data, tool), tool)
        if stale:
            sys.exit(f"{model} judged {len(stale)} of this export's cases as they were in another export. "
                     "Run score.py without --rescore to judge those cases again.")
        recorded = json.loads((folder / "judge.json").read_text())
        return state, dict(recorded, evaluations_sha256=hashlib.sha256(eval_bytes).hexdigest())


def summarise(evaluations, scorer, categories, tool, urls):
    """Per-profile counts and F1 over the given cases, with the cases a judge left in doubt."""
    subset = {url: {tool: evaluations[url][tool]} for url in urls if tool in evaluations.get(url, {})}
    judged = [url for url in subset if not subset[url][tool].get("skipped")]
    return {"cases": len(judged), "unjudged": len(urls) - len(judged),
            "with_judge_errors": sorted(url for url in judged if subset[url][tool].get("errors_count")),
            "profiles": {profile: scorer.score_tools(subset, categories, profile, 1.0).get(tool) for profile in PROFILES}}


def _is_nonneg_int(value):
    return type(value) is int and value >= 0


def _valid_copy_audit(copies):
    """Whether `freeze['copies']` carries a complete per-tool published-copy revision audit."""
    if not isinstance(copies, dict):
        return False
    for key in ("named", "gone", "as_record", "another_head", "another_base"):
        if not _is_nonneg_int(copies.get(key)):
            return False
    for key in ("gone_by_tool", "another_base_by_tool"):
        mapping = copies.get(key)
        if not isinstance(mapping, dict) or not all(isinstance(k, str) and _is_nonneg_int(v) for k, v in mapping.items()):
            return False
    on_head = copies.get("on_another_head")
    if not isinstance(on_head, list) or not all(
        isinstance(entry, dict) and isinstance(entry.get("tools"), list) and all(isinstance(t, str) for t in entry["tools"])
        for entry in on_head
    ):
        return False
    if copies["gone"] > 0 and not any(v > 0 for v in copies["gone_by_tool"].values()):
        return False
    if copies["another_base"] > 0 and not any(v > 0 for v in copies["another_base_by_tool"].values()):
        return False
    if copies["another_head"] != len(on_head) or (copies["another_head"] > 0 and not all(entry["tools"] for entry in on_head)):
        return False
    return True


def published_revision_caveats(copies, benchmark_data=None, evaluated_tools=None):
    """Per-tool revision caveats from the freeze's published-copy audit (and frozen benchmark data):
    reviews made on a different head or base, copies gone from GitHub, or reviews without a
    verifiable PR URL."""
    caveats = {}
    def bump(tool_name, key, delta=1):
        if delta:
            bucket = caveats.setdefault(tool_name, {})
            bucket[key] = bucket.get(key, 0) + delta
    for tool_name, count in copies["gone_by_tool"].items():
        bump(tool_name, "gone", count)
    for tool_name, count in copies["another_base_by_tool"].items():
        bump(tool_name, "another_base", count)
    for entry in copies["on_another_head"]:
        for tool_name in entry["tools"]:
            bump(tool_name, "another_head", 1)
    if benchmark_data is not None:
        seen_tools = set()
        for url, entry in benchmark_data.items():
            rec = PULL.fullmatch(url)
            for review in entry.get("reviews") or []:
                rev_tool = review.get("tool")
                if not isinstance(rev_tool, str) or not rev_tool:
                    continue
                seen_tools.add(rev_tool)
                match = PULL.fullmatch(review.get("pr_url") or "")
                if not match or (rec and match[1].lower() == rec[1].lower() and int(match[2]) != int(rec[2])):
                    bump(rev_tool, "unverified_url", 1)
        for tool_name in evaluated_tools or ():
            if tool_name not in seen_tools:
                caveats.setdefault(tool_name, {})["unverified_reviews"] = True
    return caveats


def _caveat_label(caveats):
    parts = []
    if caveats.get("another_head"):
        parts.append(f"{caveats['another_head']} different head")
    if caveats.get("another_base"):
        parts.append(f"{caveats['another_base']} different base")
    if caveats.get("gone"):
        n = caveats["gone"]
        parts.append(f"{n} unverified {'copy' if n == 1 else 'copies'}")
    if caveats.get("unverified_url"):
        parts.append(f"{caveats['unverified_url']} missing PR URL")
    if caveats.get("unverified_reviews"):
        parts.append("revisions unverified")
    return ", ".join(parts)


def published_core(martian, name, scorer, categories, recorded, copies=None, benchmark_data=None,
                   benchmark_sha256=None):
    """The benchmark's published tools under the core profile, for context only: none, where the
    benchmark publishes no results for this judge; none, with the reason, where this run's judge was
    not called through the benchmark's gateway, its freeze lacks a complete published-copy audit, or
    its freeze did not pin the published evaluations file. When pinned, the evaluations file is
    hashed and parsed from the same bytes so a replacement after `check_freeze` is refused. Tools
    whose audited published reviews used a different base/head or unverified copy carry explicit
    `revision_caveats` so they are never placed unmarked beside Assay's frozen-roster scores."""
    rel = published_evaluations_file(name)
    published = Path(martian) / rel
    pinned = isinstance(benchmark_sha256, dict) and rel in benchmark_sha256
    expected = benchmark_sha256.get(rel) if pinned else None
    try:
        raw = published.read_bytes()
    except FileNotFoundError:
        if expected is not None:
            raise ValueError(f"the benchmark file {rel} differs from the freeze") from None
        return {}, None
    if pinned:
        if not isinstance(expected, str) or not expected or hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError(f"the benchmark file {rel} differs from the freeze")
    base = (recorded or {}).get("base_url")
    if not isinstance(base, str) or base.rstrip("/") != PUBLISHED_GATEWAY:
        return {}, (f"the benchmark publishes results for this judge as it is called through {PUBLISHED_GATEWAY}, "
                    f"and this run called it through {base}")
    if copies is None:
        return {}, "this run's freeze did not audit the benchmark's published copies against the frozen roster"
    if not _valid_copy_audit(copies):
        return {}, "this run's freeze has an incomplete published-copy audit"
    if not pinned:
        return {}, f"this run's freeze did not pin the benchmark's published evaluations ({rel})"
    scored = scorer.score_tools(json.loads(raw), categories, "core", 1.0)
    caveats = published_revision_caveats(copies, benchmark_data=benchmark_data, evaluated_tools=scored.keys())
    annotated = {}
    for other, row in scored.items():
        if other in caveats:
            annotated[other] = dict(row, revision_caveats=caveats[other])
        else:
            annotated[other] = row
    return annotated, None


def results_for(run, martian, tool, models, exported, states, freeze=None):
    """The report, read by the export's record as it was checked, by each judge's judgments as they
    were read under the judge's lock, and by the scorer and golden-comment categories loaded directly
    from verified bytes pinned in the freeze. `states` holds each judge's judgments and the endpoint
    metadata they came from by the judge's folder name, or None where the judge was not scored."""
    if freeze is None:
        freeze = check_freeze(run, martian)
    benchmark_data = frozen_json(run, martian, BENCHMARK_DATA, freeze=freeze)
    scorer, categories = load_verified_scoring(martian, freeze, benchmark_data=benchmark_data)
    urls, free = scopes(run, freeze=freeze)
    judges = {}
    for model, name in zip(models, judge_names(models)):
        if states.get(name) is None:
            judges[name] = {"model": model, "scored": False}
            continue
        evaluations, recorded = states[name]
        # The benchmark's published tools under the same judge and scorer, for context only. The
        # benchmark publishes results for its own judges, as it calls them; a frozen custom judge has
        # none, a judge called through another endpoint is omitted, and published tools whose copies
        # differed in base/head or could not be verified carry explicit revision caveats.
        published, omitted = published_core(martian, name, scorer, categories, recorded,
                                            copies=freeze.get("copies"), benchmark_data=benchmark_data,
                                            benchmark_sha256=freeze.get("benchmark_sha256"))
        row = {"model": model, "scored": True, "endpoint": recorded.get("base_url"),
               "all_cases": summarise(evaluations, scorer, categories, tool, urls),
               "published_core": published}
        eval_sha = recorded.get("evaluations_sha256") if isinstance(recorded, dict) else None
        if isinstance(eval_sha, str) and eval_sha:
            row["evaluations_sha256"] = eval_sha
        if free is not None:
            row["overlap_free"] = summarise(evaluations, scorer, categories, tool, free)
        if omitted:
            row["published_core_omitted"] = omitted
        judges[name] = row
    return {"tool": tool, "freeze": freeze, "export": {k: exported[k] for k in ("cases", "reviewed", "comments", "review_states")},
            "export_digests": {"data_sha256": exported.get("data_sha256"), "reviews_sha256": exported.get("reviews_sha256")},
            "overlap_checked": free is not None, "overlap_free_cases": len(free) if free is not None else None, "judges": judges}


def merge_existing_judges(run, results, freeze, selected_names):
    """For a filtered `--judge` invocation, preserve previously scored frozen judges recorded in
    `results.json` for this exact export (under the run's publication lock) so scoring one judge
    does not erase other judges' scores from the run report."""
    all_models = freeze["judges"]
    all_names = judge_names(all_models)
    selected_set = set(selected_names)
    if selected_set == set(all_names):
        return results
    path = Path(run) / "results.json"
    try:
        prev = json.loads(path.read_bytes())
    except (OSError, json.JSONDecodeError):
        return results
    if not isinstance(prev, dict) or not isinstance(prev.get("judges"), dict):
        return results
    digests = results.get("export_digests")
    if (not isinstance(digests, dict)
            or not isinstance(digests.get("data_sha256"), str) or not digests["data_sha256"]
            or not isinstance(digests.get("reviews_sha256"), str) or not digests["reviews_sha256"]):
        return results
    if any(prev.get(k) != results.get(k) for k in ("tool", "freeze", "export", "export_digests",
                                                   "overlap_checked", "overlap_free_cases")):
        return results
    merged = {}
    for model, name in zip(all_models, all_names):
        if name in selected_set:
            merged[name] = results["judges"][name]
        else:
            prev_row = prev["judges"].get(name)
            folder = Path(run) / "scoring/results" / name
            endpoint = prev_row.get("endpoint") if isinstance(prev_row, dict) else None
            eval_sha = prev_row.get("evaluations_sha256") if isinstance(prev_row, dict) else None
            if (isinstance(prev_row, dict) and prev_row.get("model") == model
                    and prev_row.get("scored") is True
                    and isinstance(endpoint, str) and endpoint
                    and isinstance(eval_sha, str) and eval_sha):
                try:
                    live_eval_sha = hashlib.sha256((folder / "evaluations.json").read_bytes()).hexdigest()
                    recorded = json.loads((folder / "judge.json").read_bytes())
                except (OSError, json.JSONDecodeError):
                    live_eval_sha, recorded = None, None
                if (live_eval_sha == eval_sha
                        and isinstance(recorded, dict) and recorded.get("model") == model
                        and recorded.get("base_url") == endpoint and "provider" not in recorded):
                    merged[name] = prev_row
    return dict(results, judges=merged)


def markdown(results):
    overlap_text = (f"Overlap-free cases: {results['overlap_free_cases']}."
                    if results.get("overlap_free_cases") is not None
                    else "Overlap-free cases: not checked (no development roster was passed).")
    lines = [f"# Martian offline: {results['tool']}", "",
             f"{results['export']['reviewed']}/{results['export']['cases']} cases reviewed, {results['export']['comments']} comments. "
             f"Review states: {results['export']['review_states']}. {overlap_text}", "",
             "| Judge | Cases | Unjudged | Judge errors | Profile | TP | FP | FN | Precision | Recall | F1 |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for name, judge in results["judges"].items():
        if not judge["scored"]:
            lines.append(f"| {name} | not scored | | | | | | | | | |")
            continue
        scopes_to_show = ("all_cases", "overlap_free") if judge.get("overlap_free") is not None else ("all_cases",)
        for scope in scopes_to_show:
            scope_data = judge[scope]
            scope_label = f"{scope_data['cases']}{' (overlap-free)' if scope == 'overlap_free' else ''}"
            unjudged = scope_data.get("unjudged", 0)
            judge_errors = len(scope_data.get("with_judge_errors") or ())
            emitted = False
            for profile, row in scope_data["profiles"].items():
                if row:
                    emitted = True
                    lines.append(f"| {name} | {scope_label} | {unjudged} | {judge_errors} | {profile} "
                                 f"| {row['tp']} | {row['fp']} | {row['fn']} | {row['precision']:.1%} | {row['recall']:.1%} | {row['f1']:.1%} |")
            if not emitted:
                lines.append(f"| {name} | {scope_label} | {unjudged} | {judge_errors} | | | | | | | |")
    compared = [name for name, judge in results["judges"].items() if judge["scored"] and judge["published_core"]]
    lines += ["", "## Published tools, core profile, as the benchmark's own calls of these judges scored them", ""]
    for name, judge in results["judges"].items():
        if judge["scored"] and not judge["published_core"]:
            lines += [f"{name}: {judge.get('published_core_omitted') or 'the benchmark publishes no results for this judge'}.", ""]
    if compared:
        tools = sorted({tool for name in compared for tool in results["judges"][name]["published_core"]})
        tool_caveats = {}
        for other in tools:
            for name in compared:
                cav = results["judges"][name]["published_core"].get(other, {}).get("revision_caveats")
                if cav:
                    tool_caveats[other] = cav
                    break
        lines += [f"Each judge compared was called through {PUBLISHED_GATEWAY}, where the benchmark made the results it publishes "
                  "for it. `results.json` holds each judge's endpoint.", ""]
        if tool_caveats:
            lines += ["Note: tools labeled below had published reviews on another base or head, or on copies whose revisions could not "
                      "be verified when this run was frozen; those scores are not from the same diffs as Assay's frozen-roster scores.", ""]
        lines += ["| Tool | " + " | ".join(compared) + " |", "|---|" + "---|" * len(compared)]
        for other in tools:
            label = f"{other} ({_caveat_label(tool_caveats[other])})" if other in tool_caveats else other
            lines.append(f"| {label} | " + " | ".join(
                f"{results['judges'][name]['published_core'].get(other, {}).get('f1', float('nan')):.1%}" for name in compared) + " |")
    return "\n".join(lines) + "\n"


def checked_export(run, freeze):
    """The export's data, its tool and its record, once the export is checked against the freeze,
    against this run and its data against the export: one made from anything else, as another run's
    copied in, or cut short, is neither judged nor scored. What is returned is what was checked: an
    export published after the check replaces the files and not these, so the judge judges the data
    that passed and the report counts the record that passed."""
    # Hold the shared publication lock across the read of export.json, benchmark_data.json and
    # reviews_digest so a concurrent export.py publication never splits the pair across generations.
    with shared_publishing(run):
        if not (run / "export.json").exists():
            sys.exit("this run has no export; run export.py before scoring it")
        # The export names the roster, the golden links and the benchmark it was verified against and
        # made from. One made from any other, as another run's copied in, is not scored.
        exported = json.loads((run / "export.json").read_text())
        if any(exported.get(name) != freeze[name] for name in ("manifest_sha256", "golden_sha256", "benchmark_sha256")):
            sys.exit("the export was not made from this run's frozen roster, golden links and benchmark; run export.py again")
        # Those three are the same in every run of a configuration, so an export copied in from another of
        # its runs, with its data, passes the check above, and its reviews, another reviewer's, tier's or
        # prompt limit's, would be scored under this run's name. The export names the tool, the tier, the
        # prompt limit and the Assay revision of the run it was made in, as this run froze them.
        named = {"tool": tool_of(freeze["tier"], freeze["reviewer"]["model"]), "tier": freeze["tier"],
                 "max_input_tokens": freeze.get("max_input_tokens"), "assay_commit": freeze.get("assay_commit")}
        if any(exported.get(name) != value for name, value in named.items()):
            sys.exit("the export was made for another tool, tier, prompt limit or Assay revision than this run froze; "
                     "run export.py again")
        # The export's record is bound to the data written with it. An export cut short after it replaced
        # the data leaves the record of the export before, whose counts would be reported of the new data.
        data = (run / "scoring/results/benchmark_data.json").read_bytes()
        if hashlib.sha256(data).hexdigest() != exported.get("data_sha256"):
            sys.exit("the export's data is not the data its record was made with, as after an export cut short; run export.py again")
        # And its record holds a digest of the reviews the export read. Two runs of one configuration name
        # the same four and still review differently, so the export is bound to this run's reviews as they
        # stand: one copied in from another run, with its data, one made before the run's last review, and
        # one from before the digest was recorded are each refused.
        if exported.get("reviews_sha256") != reviews_digest(run, freeze["tier"], freeze=freeze):
            sys.exit("the export was not made from this run's reviews as they stand, as one copied in from another run "
                     "or made before the run's last review; run export.py again")
    data = json.loads(data)
    return data, data[next(iter(data))]["reviews"][0]["tool"], exported


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--judge", action="append", default=[], metavar="MODEL",
                        help="Score with this judge model ID only; repeatable")
    parser.add_argument("--rescore", action="store_true", help="Score saved judgments without calling a judge")
    args = parser.parse_args()
    # Children run from the run's scoring directory, so no path built from it can be relative.
    run, martian = args.run.resolve(), args.run / "martian"
    freeze = check_freeze(run, martian)
    models = list(dict.fromkeys(args.judge)) or freeze["judges"]
    if any(model not in freeze["judges"] for model in models):
        sys.exit("a judge is not in the freeze")
    names = judge_names(models)
    data, tool, exported = checked_export(run, freeze)
    # Each judge's judgments are read under the judge's lock, and the report is built from what was
    # read: a command judging the same judge cannot put its judgments, made for another export, under
    # this export's counts.
    # Acquire judge lock(s) in sorted folder-name order and hold them continuously through report
    # publication (always before `results.lock`), so a paused `--rescore` cannot overwrite a fuller
    # report published by a concurrent judging run for the same export.
    with contextlib.ExitStack() as locks:
        for name, model in sorted(zip(names, models)):
            folder = run / "scoring/results" / name
            if not args.rescore:
                folder.mkdir(parents=True, exist_ok=True)
            if folder.exists():
                locks.enter_context(holding(folder, model))
        states = {}
        for name, model in sorted(zip(names, models)):
            if args.rescore:
                # Saved judgments are reused unread. One made for another export of its case would be scored
                # beside the export's counts, and our own judge's under an endpoint judge's name.
                states[name] = rescored(run / "scoring/results" / name, model, data, tool, run=run, exported=exported, locks=locks)
            else:
                states[name] = judge(run, martian, model, tool, data, exported=exported, freeze=freeze)
        results = results_for(run, martian, tool, models, exported, states, freeze=freeze)
        # Both files share a deterministic generation ID and are switched together through one atomic
        # generation symlink under the run's publication lock, so an interruption or concurrent reader
        # never sees a new results.json paired with a previous results.md. Under that lock, a filtered
        # `--judge` run also merges previously scored judges from this exact export's existing report.
        with publishing(run):
            check_current_export(run, exported)
            for model, name in zip(models, names):
                if states.get(name) is None and (run / "scoring/results" / name / "evaluations.json").exists():
                    sys.exit(f"{model}'s saved judgments appeared while scoring this run; the report was not replaced. "
                             "Run score.py again.")
            results = merge_existing_judges(run, results, freeze, names)
            page = markdown(results)
            generation = report_generation(results, page)
            results["report_generation"] = generation
            record = json.dumps(results, indent=1) + "\n"
            page = page + f"\nReport generation: `{generation}`\n"
            publish_pair(run, "results", record, page, generation)
    print(page)


if __name__ == "__main__":
    main()
