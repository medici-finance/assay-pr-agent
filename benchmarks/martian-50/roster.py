"""Freeze the Martian roster: the benchmark's PRs with the revisions and metadata each review reads.

Writes manifest.json, golden.json, overlap.json and freeze.json into a prepared run directory.
manifest.json is all a review reads; golden.json links each case to its golden entry for the
export and the scorer. Reads the benchmark's golden comments and PR metadata only; no model call.
Also holds what the export and the scorer check a frozen run against, and the judges' folders.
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
    """The pull request a golden entry is keyed by, as (repository, number, source, original).

    That pull request is the benchmark's record of the case: the revisions its golden comments and
    its published reviews describe. It is an original pull request, or a copy in one of the
    benchmark's organizations. It is read as it stands: the original a copy was taken from may
    have been changed since, and is named in `original` when the entry does, for the overlap check.
    """
    match = PULL.fullmatch(entry.get("url") or "")
    if not match:
        raise ValueError(f"golden entry names no pull request: {entry.get('url')!r}")
    nwo = match[1].lower()
    origin = PULL.fullmatch(entry.get("original_url") or "")
    original = {"nwo": origin[1].lower(), "pr_number": int(origin[2])} if origin else None
    return nwo, int(match[2]), "benchmark-copy" if nwo.split("/")[0] in BENCHMARK_ORGS else "original-pr", original


def copies_of(published, url, record):
    """The copies the benchmark made of a case for the tools it published, as its reviews name
    them: the earliest and the latest by the date in a copy's name."""
    found = {PULL.fullmatch(review["pr_url"]) for review in published[url]["reviews"] if review.get("pr_url")} - {None}
    copies = [{"url": match[0], "nwo": match[1].lower(), "number": int(match[2])}
              for match in found if match[1].lower() != record]
    copies.sort(key=lambda copy: (copy["nwo"].split("/")[1].rsplit("__", 1)[-1] if "__" in copy["nwo"] else "", copy["nwo"], copy["number"]))
    return copies[:1] if len(copies) < 2 else copies[:1] + copies[-1:]


def golden_cases(martian):
    """Every golden entry in the benchmark's file and list order."""
    cases = []
    folder = martian / "offline/golden_comments"
    for path in sorted(folder.glob("*.json")):
        for entry in json.loads(path.read_text()):
            nwo, number, source, original = locate(entry)
            cases.append({"nwo": nwo, "pr_number": number, "revision_source": source, "original": original,
                          "golden_url": entry["url"],
                          "source_file": path.name, "az_comment": entry.get("az_comment"), "title": entry.get("pr_title") or ""})
    return cases


def pull(nwo, number):
    """The base and head revisions and the metadata of one PR, as GitHub reports them now."""
    # github.com by name, where each review fetches from: with GH_HOST set to an Enterprise instance,
    # `gh api` would ask it, and read a same-named repository's pull request there.
    result = subprocess.run(["gh", "api", "--hostname", "github.com", f"repos/{nwo}/pulls/{number}"], capture_output=True,
                            text=True, timeout=60)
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

    A case is its record's pull request, and the original pull request its record was copied from.
    Two pull requests are not the same PR for being opened against one base commit: under another
    repository and number, only a shared head counts.
    """
    repository = str(row.get("nwo") or row.get("repo") or "").removeprefix("https://github.com/").removesuffix(".git").lower()
    number = row.get("pr_number", row.get("number"))
    named = [(case["nwo"], case["pr_number"])] + ([(case["original"]["nwo"], case["original"]["pr_number"])] if case["original"] else [])
    if any(repository == nwo and str(number) == str(pr) for nwo, pr in named):
        return "repository and PR number"
    if row.get("head") and row["head"] == case["head"]:
        return "commit"
    return None


def check_freeze(run, martian):
    """Refuse to score, or to export, against a benchmark, a roster or an overlap check other than the
    frozen one."""
    freeze = json.loads((run / "freeze.json").read_text())
    if digest(run / "manifest.json") != freeze["manifest_sha256"]:
        raise ValueError("the roster differs from the frozen manifest")
    if digest(run / "golden.json") != freeze["golden_sha256"]:
        raise ValueError("the golden links differ from the freeze")
    # One made for another run of the roster, as another run's copied in, would leave cases out of the
    # overlap-free score that the frozen roster overlaps, so it is refused as an unfrozen roster is.
    try:
        found = digest(run / "overlap.json")
    except OSError:
        found = None
    if found != freeze.get("overlap_sha256"):
        raise ValueError("the overlap check differs from the freeze")
    for name, expected in freeze["benchmark_sha256"].items():
        if digest(martian / name) != expected:
            raise ValueError(f"the benchmark file {name} differs from the freeze")
    return freeze


def judge_names(models):
    """Each judge's folder under the scoring results, named for its model ID. Two IDs that differ
    only in a slash and an underscore would share a folder, and one judge the other's saved
    judgments, so that is refused."""
    names = [model.replace("/", "_") for model in models]
    shared = sorted({name for name in names if names.count(name) > 1})
    if shared:
        clash = " and ".join(model for model, name in zip(models, names) if name in shared)
        raise SystemExit(f"judges share a results folder, so would share saved judgments: {clash}")
    return names


def build(run, martian, rosters, tier, judges, max_input_tokens=None):
    judge_names(judges)
    cases = golden_cases(martian)
    folder = martian / "offline/golden_comments"
    golden = sum(len(entry["comments"]) for path in sorted(folder.glob("*.json")) for entry in json.loads(path.read_text()))
    if len(cases) != CASES or golden != GOLDEN_COMMENTS:
        raise SystemExit(f"expected {CASES} cases and {GOLDEN_COMMENTS} golden comments, found {len(cases)} and {golden}")
    published = json.loads((martian / "offline/results/benchmark_data.json").read_text())
    if {case["golden_url"] for case in cases} != set(published):
        raise SystemExit("the golden entries are not the benchmark data's keys")
    checked = 0
    for index, case in enumerate(cases):
        record = pull(case["nwo"], case["pr_number"])
        # The benchmark's published reviews were made on copies of the record. A record that does
        # not hold what they hold has changed since, or never was the revisions they describe:
        # neither is guessed at.
        held = {copy["url"]: pull(copy["nwo"], copy["number"]) for copy in copies_of(published, case["golden_url"], case["nwo"])}
        moved = [copy for copy, revisions in held.items() if (revisions["base"], revisions["head"]) != (record["base"], record["head"])]
        if moved:
            other = held[moved[0]]
            raise SystemExit(f"{case['nwo']}#{case['pr_number']}, the benchmark's record of a case, holds {record['head'][:8]} now, "
                             f"and its published reviews were made on a copy holding {other['head'][:8]}: "
                             f"{moved[0]}. The revisions its golden comments describe cannot be told from these.")
        checked += bool(held)
        case.update(record, index=index, repo=f"https://github.com/{case['nwo']}")
    keys = [(case["nwo"], case["pr_number"], case["head"]) for case in cases]
    if len(set(keys)) != len(keys):
        raise SystemExit("two cases review the same PR revision")
    rosters_checked, overlapping = [], []
    for path in rosters:
        rows = roster_cases(path)
        name = roster_name(path)
        rosters_checked.append({"name": roster_name(path), "sha256": digest(path), "cases": len(rows)})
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
    overlap_rows = json.dumps({
        "rosters": rosters_checked, "overlapping": overlapping, "overlap_free": [case["index"] for case in cases if case["index"] not in touched]},
        indent=1) + "\n"
    (run / "golden.json").write_text(golden_rows)
    (run / "overlap.json").write_text(overlap_rows)
    pin = json.loads((run / "assay-pin.json").read_text())
    freeze = {
        "created_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "assay_commit": pin["commit"], "assay_tag": pin["tag"],
        "reviewer": load_reviewer(run), "reviewer_label": REVIEWERS[load_reviewer(run)["provider"]], "tier": tier,
        # The prompt limit each review runs within, where the run froze one: a tier's budget is a multiple of it.
        "max_input_tokens": max_input_tokens,
        "martian_commit": MARTIAN_COMMIT, "manifest_sha256": hashlib.sha256(manifest.encode()).hexdigest(),
        "golden_sha256": hashlib.sha256(golden_rows.encode()).hexdigest(),
        # The overlap-free score is taken over the cases the overlap check leaves, so it is frozen with the roster.
        "overlap_sha256": hashlib.sha256(overlap_rows.encode()).hexdigest(),
        "benchmark_sha256": {name: digest(martian / name) if (martian / name).exists() else None for name in SCORED_FILES},
        "cases": len(cases), "golden_comments": golden,
        "revision_sources": {source: sum(case["revision_source"] == source for case in cases)
                             for source in sorted({case["revision_source"] for case in cases})},
        "judges": list(judges), "profiles": ["strict", "core", "all"], "beta": 1.0,
        "records_checked_against_copies": checked, "rosters_checked": len(rosters_checked), "overlapping_cases": len(touched)}
    (run / "freeze.json").write_text(json.dumps(freeze, indent=1) + "\n")
    return freeze


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--roster", action="append", default=[], type=Path,
                        help="A development roster to compare against; repeatable")
    parser.add_argument("--tier", choices=("regular", "mid", "max"), default="regular")
    parser.add_argument("--max-input-tokens", type=int, default=None, metavar="N",
                        help="The prompt limit each review runs within, in place of the one the pinned package reads")
    parser.add_argument("--judge", action="append", default=[], dest="judges", metavar="MODEL",
                        help="A judge model ID for the benchmark's gateway; repeatable")
    args = parser.parse_args()
    judges = args.judges or list(JUDGES)
    if any(not re.fullmatch(r"[\w.\-\[\]/]+", judge) for judge in judges):
        parser.error("a judge is a plain model ID")
    if args.max_input_tokens is not None and args.max_input_tokens < 1:
        parser.error("--max-input-tokens is a whole number of tokens, one at the least")
    freeze = build(args.run, args.run / "martian", args.roster, args.tier, judges, args.max_input_tokens)
    within = f" within {freeze['max_input_tokens']} tokens" if freeze["max_input_tokens"] else ""
    print(f"{freeze['cases']} cases, {freeze['golden_comments']} golden comments, Martian {MARTIAN_COMMIT[:8]}, "
          f"reviewer {freeze['reviewer_label']} {freeze['reviewer']['model']} on the {freeze['tier']} tier{within}")
    print(f"revision sources: {freeze['revision_sources']}; {freeze['records_checked_against_copies']} records hold what the "
          f"benchmark's copies of them hold")
    print(f"{freeze['rosters_checked']} rosters checked; {freeze['overlapping_cases']} cases overlap")


if __name__ == "__main__":
    sys.exit(main())
