"""Freeze the Martian roster: the benchmark's PRs with the revisions and metadata each review reads.

Writes manifest.json, golden.json, overlap.json and freeze.json into a prepared run directory.
manifest.json is all a review reads; golden.json links each case to its golden entry for the
export and the scorer. Reads the benchmark's golden comments and PR metadata only; no model call.
"""
import argparse
import datetime
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

from review_output import REVIEWERS, load_reviewer

# The benchmark revision every file of this rig was read from.
MARTIAN_COMMIT = "74de5aed39912665aa93dd4921141e5af1d6b4ca"
# What the benchmark publishes at that revision.
CASES, GOLDEN_COMMENTS = 50, 173
# The benchmark's own organizations hold copies of the benchmark PRs, not the originals.
BENCHMARK_ORGS = {"code-review-benchmark", "ai-code-review-evaluation"}
PULL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)/?")
SHA = re.compile(r"[0-9a-f]{40}")
# The judges the benchmark publishes results for, by the model ID its gateway takes.
JUDGES = ("anthropic/claude-opus-4-5-20251101", "anthropic/claude-sonnet-4-5-20250929", "openai/gpt-5.2")
# The benchmark files a score depends on, hashed into the freeze.
SCORED_FILES = ("offline/golden_comments", "offline/results/benchmark_data.json", "offline/analysis/score_profiles.py",
                "offline/code_review_benchmark/step2_5_dedup_candidates.py",
                "offline/code_review_benchmark/step3_judge_comments.py")
FIELDS = ("pr_title", "original_url", "source_repo", "golden_comments", "golden_source_file", "az_comment")


def digest(path):
    """SHA-256 of a file, or of a directory's files in order of their relative paths."""
    path = Path(path)
    if not path.is_dir():
        return hashlib.sha256(path.read_bytes()).hexdigest()
    files = sorted(item for item in path.rglob("*") if item.is_file())
    return hashlib.sha256("\n".join(f"{item.relative_to(path)} {digest(item)}" for item in files).encode()).hexdigest()


def locate(entry):
    """The repository and PR number that hold a golden entry's revisions, and where they were read.

    An entry keyed by, or pointing at, a PR of the original repository is read from that PR.
    The rest were assembled in a benchmark repository and are read from its copy.
    """
    for url, source in ((entry.get("original_url"), "original-pr"), (entry.get("url"), "original-pr")):
        match = url and PULL.fullmatch(url)
        if match and match[1].split("/")[0].lower() not in BENCHMARK_ORGS:
            return match[1].lower(), int(match[2]), source
    match = PULL.fullmatch(entry.get("url") or "")
    if not match:
        raise ValueError(f"golden entry names no pull request: {entry.get('url')!r}")
    return match[1].lower(), int(match[2]), "benchmark-fork"


def golden_cases(martian):
    """Every golden entry in the benchmark's file and list order."""
    cases = []
    folder = martian / "offline/golden_comments"
    for path in sorted(folder.glob("*.json")):
        for entry in json.loads(path.read_text()):
            nwo, number, source = locate(entry)
            cases.append({"nwo": nwo, "pr_number": number, "revision_source": source, "golden_url": entry["url"],
                          "source_file": path.name, "az_comment": entry.get("az_comment"), "title": entry.get("pr_title") or ""})
    return cases


def pull(nwo, number):
    """The base and head revisions and the metadata of one PR, as GitHub reports them now."""
    result = subprocess.run(["gh", "api", f"repos/{nwo}/pulls/{number}"], capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise SystemExit(f"GitHub did not return {nwo}#{number}: {result.stderr.strip()[:200]}")
    data = json.loads(result.stdout)
    base, head = data["base"]["sha"], data["head"]["sha"]
    if not (SHA.fullmatch(base) and SHA.fullmatch(head)):
        raise SystemExit(f"{nwo}#{number} does not name full base and head commits")
    return {"base": base, "head": head, "title": data.get("title") or "", "body": data.get("body") or ""}


def roster_name(path):
    """A roster's file name, with its run directory in front when every run calls its roster manifest.json."""
    path = Path(path)
    return f"{path.parent.name}/{path.name}" if path.name == "manifest.json" else path.name


def roster_cases(path):
    """The cases of a development roster: a list, or an object holding one under `cases`."""
    value = json.loads(Path(path).read_text())
    if isinstance(value, dict) and not isinstance(value.get("cases"), list):
        raise SystemExit(f"{path} holds neither a list of cases nor a `cases` list")
    rows = value if isinstance(value, list) else value["cases"]
    if not all(isinstance(row, dict) for row in rows):
        raise SystemExit(f"{path} holds a case that is not an object")
    return rows


def overlap(case, row):
    """How a roster row names the same PR, or None when it names another.

    Two pull requests are not the same PR for being opened against one base commit: under another
    repository and number, only a shared head counts.
    """
    repository = str(row.get("nwo") or row.get("repo") or "").removeprefix("https://github.com/").removesuffix(".git").lower()
    number = row.get("pr_number", row.get("number"))
    if repository == case["nwo"] and str(number) == str(case["pr_number"]):
        return "repository and PR number"
    if row.get("head") and row["head"] == case["head"]:
        return "commit"
    return None


def build(run, martian, rosters, tier, judges):
    cases = golden_cases(martian)
    folder = martian / "offline/golden_comments"
    golden = sum(len(entry["comments"]) for path in sorted(folder.glob("*.json")) for entry in json.loads(path.read_text()))
    if len(cases) != CASES or golden != GOLDEN_COMMENTS:
        raise SystemExit(f"expected {CASES} cases and {GOLDEN_COMMENTS} golden comments, found {len(cases)} and {golden}")
    published = json.loads((martian / "offline/results/benchmark_data.json").read_text())
    if {case["golden_url"] for case in cases} != set(published):
        raise SystemExit("the golden entries are not the benchmark data's keys")
    for index, case in enumerate(cases):
        case.update(pull(case["nwo"], case["pr_number"]), index=index, repo=f"https://github.com/{case['nwo']}")
    keys = [(case["nwo"], case["pr_number"], case["head"]) for case in cases]
    if len(set(keys)) != len(keys):
        raise SystemExit("two cases review the same PR revision")
    checked, overlapping = [], []
    for path in rosters:
        rows = roster_cases(path)
        name = roster_name(path)
        checked.append({"name": roster_name(path), "sha256": digest(path), "cases": len(rows)})
        for case in cases:
            for row in rows:
                how = overlap(case, row)
                if how:
                    overlapping.append({"index": case["index"], "nwo": case["nwo"], "pr_number": case["pr_number"],
                                        "head": case["head"], "roster": name, "how": how})
    touched = {row["index"] for row in overlapping}
    # The review side learns nothing of the golden side beyond the case's revisions and description.
    golden_side = [{"index": case["index"]} | {name: case.pop(name) for name in ("golden_url", "source_file", "az_comment")}
                   for case in cases]
    manifest, golden_rows = json.dumps(cases, indent=1) + "\n", json.dumps(golden_side, indent=1) + "\n"
    (run / "manifest.json").write_text(manifest)
    (run / "golden.json").write_text(golden_rows)
    (run / "overlap.json").write_text(json.dumps({
        "rosters": checked, "overlapping": overlapping, "overlap_free": [case["index"] for case in cases if case["index"] not in touched]},
        indent=1) + "\n")
    pin = json.loads((run / "assay-pin.json").read_text())
    freeze = {
        "created_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "assay_commit": pin["commit"], "assay_tag": pin["tag"],
        "reviewer": load_reviewer(run), "reviewer_label": REVIEWERS[load_reviewer(run)["provider"]], "tier": tier,
        "martian_commit": MARTIAN_COMMIT, "manifest_sha256": hashlib.sha256(manifest.encode()).hexdigest(),
        "golden_sha256": hashlib.sha256(golden_rows.encode()).hexdigest(),
        "benchmark_sha256": {name: digest(martian / name) if (martian / name).exists() else None for name in SCORED_FILES},
        "cases": len(cases), "golden_comments": golden,
        "revision_sources": {source: sum(case["revision_source"] == source for case in cases)
                             for source in sorted({case["revision_source"] for case in cases})},
        "judges": list(judges), "profiles": ["strict", "core", "all"], "beta": 1.0,
        "rosters_checked": len(checked), "overlapping_cases": len(touched)}
    (run / "freeze.json").write_text(json.dumps(freeze, indent=1) + "\n")
    return freeze


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--roster", action="append", default=[], type=Path,
                        help="A development roster to compare against; repeatable")
    parser.add_argument("--tier", choices=("regular", "max"), default="regular")
    parser.add_argument("--judge", action="append", default=[], dest="judges", metavar="MODEL",
                        help="A judge model ID for the benchmark's gateway; repeatable")
    args = parser.parse_args()
    judges = args.judges or list(JUDGES)
    if any(not re.fullmatch(r"[\w.\-\[\]/]+", judge) for judge in judges):
        parser.error("a judge is a plain model ID")
    freeze = build(args.run, args.run / "martian", args.roster, args.tier, judges)
    print(f"{freeze['cases']} cases, {freeze['golden_comments']} golden comments, Martian {MARTIAN_COMMIT[:8]}, "
          f"reviewer {freeze['reviewer_label']} {freeze['reviewer']['model']} on the {freeze['tier']} tier")
    print(f"revision sources: {freeze['revision_sources']}")
    print(f"{freeze['rosters_checked']} rosters checked; {freeze['overlapping_cases']} cases overlap")


if __name__ == "__main__":
    sys.exit(main())
