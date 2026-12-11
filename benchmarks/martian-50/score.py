"""Judge a Martian run's reviews with the pinned Martian pipeline, then score them with its scorer."""
import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from export import golden_urls, reviews_digest, tool_of
from roster import check_freeze, judge_names

PROFILES = ("strict", "core", "all")
# The pipeline steps a tool with discrete findings still goes through: grouping duplicates, then judging.
STEPS = ("code_review_benchmark.step2_5_dedup_candidates", "code_review_benchmark.step3_judge_comments")
# What the two leave in a judge's folder: the groups the first makes, and the judgments the second makes.
SAVED = ("dedup_groups.json", "evaluations.json")
# Held by the one command scoring a judge in a run, from its endpoint check to its last write.
LOCK = "scoring.lock"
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


def stale_cases(path, saved, fresh, tool):
    """The cases a judge's saved file holds this tool's entries for that were made for other
    candidates than the export's now."""
    state = json.loads(path.read_text())
    return [url for url, row in state.items() if isinstance(row, dict) and tool in row and saved.get(url) != fresh.get(url)]


def forget_stale(folder, saved, fresh, tool):
    """Drop what an earlier call saved for a case whose candidates have changed since, so the
    pipeline judges and groups that case again and keeps the rest."""
    for name in ("evaluations.json", "dedup_groups.json"):
        path = folder / name
        if not path.exists():
            continue
        state = json.loads(path.read_text())
        stale = stale_cases(path, saved, fresh, tool)
        for url in stale:
            del state[url][tool]
            if not state[url]:
                del state[url]
        if stale:
            path.write_text(json.dumps(state, indent=2))


def load_scorer(martian):
    """The benchmark's own scorer, read from the pinned checkout."""
    spec = importlib.util.spec_from_file_location("martian_score_profiles", martian / "offline/analysis/score_profiles.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def judge_env(model):
    try:
        key, base = os.environ["MARTIAN_API_KEY"], os.environ["MARTIAN_BASE_URL"]
    except KeyError as missing:
        raise SystemExit(f"{missing} is not set; the judge needs its gateway key and address") from None
    env = {name: os.environ[name] for name in KEPT if name in os.environ}
    env.update(MARTIAN_API_KEY=key, MARTIAN_BASE_URL=base, MARTIAN_MODEL=model, PYTHONNOUSERSITE="1")
    return env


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
    if recorded.get("model") != model:
        sys.exit(f"{recorded.get('model')} judged part of this run through {recorded.get('base_url')}, and this judge is now "
                 f"{model}. The saved judgments are not mixed with a call to another model: remove {folder} to judge every "
                 f"case again with it.")
    sys.exit(f"{model} judged part of this run through {recorded['base_url']}, and MARTIAN_BASE_URL now names {base}. The saved "
             f"judgments are not mixed with a call to this one: remove {folder} to judge every case again through it, or point "
             f"MARTIAN_BASE_URL at the endpoint they came from.")


def judge(run, martian, model, tool):
    """Run the pipeline's two steps for one judge model; it resumes from what an earlier run judged.
    A child runs from the run's scoring directory, so no path built from it can be relative."""
    run, martian = Path(run).resolve(), Path(martian).resolve()
    name = judge_names([model])[0]
    folder = run / "scoring/results" / name
    folder.mkdir(parents=True, exist_ok=True)
    if not (run / "export.json").exists():
        sys.exit("this run has no export; run export.py before scoring it")
    base = judge_env(model)["MARTIAN_BASE_URL"]
    # One command at a time scores a judge in a run, from its endpoint check to its last write. Two
    # would each pass the check on a folder that held nothing saved, and the endpoint recorded last
    # would then name judgments the other made. A second command is refused rather than made to wait:
    # the rig scores its judges one after another, so one is a mistake for the operator to see.
    with (folder / LOCK).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(f"another command is scoring {model} in this run; wait for it to end and run this again.")
        check_endpoint(folder, model, base)
        data = json.loads((run / "scoring/results/benchmark_data.json").read_text())
        fresh = candidate_digests(data, tool)
        forget_stale(folder, saved_digests(folder), fresh, tool)
        (folder / "candidates.json").write_text(json.dumps(candidates(data, tool), indent=2) + "\n")
        # Written first, so that a call that is interrupted keeps the judgments it did make.
        (folder / "judged.json").write_text(json.dumps(fresh, indent=2) + "\n")
        # Written before the first call, so that a call that is interrupted leaves the endpoint its
        # judgments came from.
        (folder / "judge.json").write_text(json.dumps({"model": model, "base_url": base}, indent=2) + "\n")
        shutil.copytree(martian / "offline/golden_comments", run / "scoring/golden_comments", dirs_exist_ok=True)
        python = martian / "offline/.venv/bin/python"
        with (run / "scoring" / f"{name}.log").open("a") as log:
            for step in STEPS:
                subprocess.run([str(python), "-m", step, "--tool", tool], cwd=run / "scoring", env=judge_env(model),
                               stdout=log, stderr=subprocess.STDOUT, check=True)
        state = json.loads((folder / "evaluations.json").read_text())
        (folder / "judged.json").write_text(json.dumps({url: fresh[url] for url, row in state.items() if tool in row}, indent=2) + "\n")
        return name, state


def summarise(evaluations, scorer, categories, tool, urls):
    """Per-profile counts and F1 over the given cases, with the cases a judge left in doubt."""
    subset = {url: {tool: evaluations[url][tool]} for url in urls if tool in evaluations.get(url, {})}
    judged = [url for url in subset if not subset[url][tool].get("skipped")]
    return {"cases": len(judged), "unjudged": len(urls) - len(judged),
            "with_judge_errors": sorted(url for url in judged if subset[url][tool].get("errors_count")),
            "profiles": {profile: scorer.score_tools(subset, categories, profile, 1.0).get(tool) for profile in PROFILES}}


def results_for(run, martian, tool, models):
    freeze = check_freeze(run, martian)
    scorer = load_scorer(martian)
    categories = scorer._load_golden_categories(run / "scoring/results")
    overlap = json.loads((run / "overlap.json").read_text())
    touched = {row["index"] for row in overlap["overlapping"]}
    manifest = json.loads((run / "manifest.json").read_text())
    golden = golden_urls(run)
    urls = [golden[case["index"]] for case in manifest]
    free = [golden[case["index"]] for case in manifest if case["index"] not in touched]
    report = json.loads((run / "export.json").read_text())
    judges = {}
    for model, name in zip(models, judge_names(models)):
        path = run / "scoring/results" / name / "evaluations.json"
        if not path.exists():
            judges[name] = {"model": model, "scored": False}
            continue
        evaluations = json.loads(path.read_text())
        # The benchmark's published tools under the same judge and scorer, for context only. The
        # benchmark publishes results for its own judges; a frozen custom judge has none.
        published = martian / "offline/results" / name / "evaluations.json"
        judges[name] = {"model": model, "scored": True, "all_cases": summarise(evaluations, scorer, categories, tool, urls),
                        "overlap_free": summarise(evaluations, scorer, categories, tool, free),
                        "published_core": scorer.score_tools(json.loads(published.read_text()), categories, "core", 1.0)
                        if published.exists() else {}}
    return {"tool": tool, "freeze": freeze, "export": {k: report[k] for k in ("cases", "reviewed", "comments", "review_states")},
            "overlap_free_cases": len(free), "judges": judges}


def markdown(results):
    lines = [f"# Martian offline: {results['tool']}", "",
             f"{results['export']['reviewed']}/{results['export']['cases']} cases reviewed, {results['export']['comments']} comments. "
             f"Review states: {results['export']['review_states']}. Overlap-free cases: {results['overlap_free_cases']}.", "",
             "| Judge | Cases | Profile | TP | FP | FN | Precision | Recall | F1 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for name, judge in results["judges"].items():
        if not judge["scored"]:
            lines.append(f"| {name} | not scored | | | | | | | |")
            continue
        for scope in ("all_cases", "overlap_free"):
            for profile, row in judge[scope]["profiles"].items():
                if row:
                    lines.append(f"| {name} | {judge[scope]['cases']}{' (overlap-free)' if scope == 'overlap_free' else ''} | {profile} "
                                 f"| {row['tp']} | {row['fp']} | {row['fn']} | {row['precision']:.1%} | {row['recall']:.1%} | {row['f1']:.1%} |")
    lines += ["", "## Published tools, core profile, same judges and scorer", "",
              "| Tool | " + " | ".join(results["judges"]) + " |", "|---|" + "---|" * len(results["judges"])]
    tools = sorted({tool for judge in results["judges"].values() if judge["scored"] for tool in judge["published_core"]})
    for other in tools:
        cells = [f"{judge['published_core'].get(other, {}).get('f1', float('nan')):.1%}" if judge["scored"] else ""
                 for judge in results["judges"].values()]
        lines.append(f"| {other} | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def checked_export(run, freeze):
    """The export's data and its tool, once the export is checked against the freeze, against this run
    and its data against the export: one made from anything else, as another run's copied in, or cut
    short, is neither judged nor scored."""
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
    if exported.get("reviews_sha256") != reviews_digest(run, freeze["tier"]):
        sys.exit("the export was not made from this run's reviews as they stand, as one copied in from another run "
                 "or made before the run's last review; run export.py again")
    data = json.loads(data)
    return data, data[next(iter(data))]["reviews"][0]["tool"]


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
    models = args.judge or freeze["judges"]
    if any(model not in freeze["judges"] for model in models):
        sys.exit("a judge is not in the freeze")
    names = judge_names(models)
    data, tool = checked_export(run, freeze)
    if args.rescore:
        # Saved judgments are reused unread. One made for another export of its case would be scored
        # beside the export's counts.
        fresh = candidate_digests(data, tool)
        for model, name in zip(models, names):
            path = run / "scoring/results" / name / "evaluations.json"
            if path.exists():
                stale = stale_cases(path, saved_digests(path.parent), fresh, tool)
                if stale:
                    sys.exit(f"{model} judged {len(stale)} of this export's cases as they were in another export. "
                             "Run score.py without --rescore to judge those cases again.")
    else:
        for model in models:
            judge(run, martian, model, tool)
    results = results_for(run, martian, tool, models)
    (run / "results.json").write_text(json.dumps(results, indent=1) + "\n")
    (run / "results.md").write_text(markdown(results))
    print((run / "results.md").read_text())


if __name__ == "__main__":
    main()
