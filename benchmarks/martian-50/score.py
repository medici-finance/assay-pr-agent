"""Judge a Martian run's reviews with the pinned Martian pipeline, then score them with its scorer."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from export import golden_urls
from roster import SCORED_FILES, digest

PROFILES = ("strict", "core", "all")
# The pipeline steps a tool with discrete findings still goes through: grouping duplicates, then judging.
STEPS = ("code_review_benchmark.step2_5_dedup_candidates", "code_review_benchmark.step3_judge_comments")
# What a judge process keeps from the operator's environment, besides the three settings the pipeline reads.
KEPT = ("PATH", "LANG", "LC_ALL", "HOME", "TMPDIR", "SSL_CERT_FILE", "HTTPS_PROXY", "NO_PROXY")


def check_freeze(run, martian):
    """Refuse to score against a benchmark or roster other than the frozen one."""
    freeze = json.loads((run / "freeze.json").read_text())
    if digest(run / "manifest.json") != freeze["manifest_sha256"]:
        raise ValueError("the roster differs from the frozen manifest")
    if digest(run / "golden.json") != freeze["golden_sha256"]:
        raise ValueError("the golden links differ from the freeze")
    for name, expected in freeze["benchmark_sha256"].items():
        if digest(martian / name) != expected:
            raise ValueError(f"the benchmark file {name} differs from the freeze")
    return freeze


def candidates(data, tool):
    """Each finding is one issue already, so it goes to the judge as written, without an extraction call."""
    return {url: {tool: [{"text": comment["body"], "path": comment["path"], "line": comment["line"], "source": "direct"}
                         for review in entry["reviews"] if review["tool"] == tool
                         for comment in review["review_comments"]]}
            for url, entry in data.items()}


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


def judge(run, martian, model, tool):
    """Run the pipeline's two steps for one judge model; it resumes from what an earlier run judged."""
    name = model.replace("/", "_")
    folder = run / "scoring/results" / name
    folder.mkdir(parents=True, exist_ok=True)
    if not (run / "export.json").exists():
        sys.exit("this run has no export; run export.py before scoring it")
    data = json.loads((run / "scoring/results/benchmark_data.json").read_text())
    (folder / "candidates.json").write_text(json.dumps(candidates(data, tool), indent=2) + "\n")
    shutil.copytree(martian / "offline/golden_comments", run / "scoring/golden_comments", dirs_exist_ok=True)
    python = martian / "offline/.venv/bin/python"
    with (run / "scoring" / f"{name}.log").open("a") as log:
        for step in STEPS:
            subprocess.run([str(python), "-m", step, "--tool", tool], cwd=run / "scoring", env=judge_env(model),
                           stdout=log, stderr=subprocess.STDOUT, check=True)
    return name, json.loads((folder / "evaluations.json").read_text())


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
    for model in models:
        name = model.replace("/", "_")
        path = run / "scoring/results" / name / "evaluations.json"
        if not path.exists():
            judges[name] = {"model": model, "scored": False}
            continue
        evaluations = json.loads(path.read_text())
        published = json.loads((martian / "offline/results" / name / "evaluations.json").read_text())
        judges[name] = {"model": model, "scored": True, "all_cases": summarise(evaluations, scorer, categories, tool, urls),
                        "overlap_free": summarise(evaluations, scorer, categories, tool, free),
                        # The benchmark's published tools under the same judge and scorer, for context only.
                        "published_core": scorer.score_tools(published, categories, "core", 1.0)}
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--judge", action="append", default=[], metavar="MODEL",
                        help="Score with this judge model ID only; repeatable")
    parser.add_argument("--rescore", action="store_true", help="Score saved judgments without calling a judge")
    args = parser.parse_args()
    run, martian = args.run, args.run / "martian"
    freeze = check_freeze(run, martian)
    models = args.judge or freeze["judges"]
    if any(model not in freeze["judges"] for model in models):
        sys.exit("a judge is not in the freeze")
    if not (run / "export.json").exists():
        sys.exit("this run has no export; run export.py before scoring it")
    data = json.loads((run / "scoring/results/benchmark_data.json").read_text())
    tool = data[next(iter(data))]["reviews"][0]["tool"]
    if not args.rescore:
        for model in models:
            judge(run, martian, model, tool)
    results = results_for(run, martian, tool, models)
    (run / "results.json").write_text(json.dumps(results, indent=1) + "\n")
    (run / "results.md").write_text(markdown(results))
    print((run / "results.md").read_text())


if __name__ == "__main__":
    main()
