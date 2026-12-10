"""Write a Martian run's reviews in the benchmark's own data shape, one comment per finding."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
from review_output import agent_name, candidate_findings, verify_candidate
from roster import check_freeze

FIELDS = ("pr_title", "original_url", "source_repo", "golden_comments", "golden_source_file", "az_comment")


def tool_name(agent):
    """The benchmark names a tool with lowercase letters, digits and hyphens."""
    return re.sub(r"[^a-z0-9-]+", "-", agent.lower()).strip("-")


def key_of(case):
    return f"{case['nwo'].replace('/', '_')}_{case['pr_number']}-{case['head'][:8]}"


def golden_urls(run):
    """Each case's key in the benchmark's data, by manifest index; read from the scoring side only."""
    return {row["index"]: row["golden_url"] for row in json.loads((run / "golden.json").read_text())}


def benchmark_data(run, published, golden, tier, model, complete=True):
    """The benchmark's entries with this run's review in place of the published tools' reviews.

    A case without a published review reads as a review with no comments, so it counts against
    recall. `complete` refuses such a run unless the caller accepts a partial one.
    """
    agent = agent_name(tier, model)
    tool = tool_name(agent)
    pin = json.loads((run / "assay-pin.json").read_text())
    data, states, missing = {}, {}, []
    for case in json.loads((run / "manifest.json").read_text()):
        entry = published[golden[case["index"]]]
        key = key_of(case)
        path = run / tier / "findings" / (key + ".json")
        comments, state = [], None
        if path.exists():
            receipt, _, _ = verify_candidate(run / tier, key, path.read_bytes(), pin)
            # The same normalized findings the receipt's candidate publishes.
            comments = [{"path": finding["file"], "line": finding["start_line"], "body": finding["message"]}
                        for finding in candidate_findings(receipt["findings"], agent)]
            state = receipt.get("state")
        else:
            missing.append(key)
        data[golden[case["index"]]] = {name: entry[name] for name in FIELDS} | {"reviews": [
            {"tool": tool, "repo_name": case["nwo"], "pr_url": f"https://github.com/{case['nwo']}/pull/{case['pr_number']}",
             "review_comments": comments}]}
        states[key] = {"state": state, "comments": len(comments), "revision_source": case["revision_source"]}
    if missing and complete:
        raise ValueError(f"{len(missing)} cases have no published review; pass --allow-incomplete to export anyway")
    return tool, data, states


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--allow-incomplete", action="store_true", help="Export a run that lacks some reviews")
    args = parser.parse_args()
    run = args.run.resolve()
    # Before anything is read from the run: the roster, the golden links and the benchmark are the
    # frozen ones. Links changed while the run is exported would put each review under another
    # case's golden entry, and be restored before the scorer looked.
    try:
        freeze = check_freeze(run, run / "martian")
    except ValueError as error:
        sys.exit(f"cannot export this run: {error}")
    published = json.loads((run / "martian/offline/results/benchmark_data.json").read_text())
    try:
        tool, data, states = benchmark_data(run, published, golden_urls(run), freeze["tier"], freeze["reviewer"]["model"],
                                            complete=not args.allow_incomplete)
    except (ValueError, KeyError) as error:
        sys.exit(f"cannot export this run: {error}")
    out = run / "scoring/results"
    out.mkdir(parents=True, exist_ok=True)
    written = json.dumps(data, indent=2) + "\n"
    (out / "benchmark_data.json").write_text(written)
    reviewed = [key for key, row in states.items() if row["state"] is not None]
    summary = {"tool": tool, "tier": freeze["tier"], "max_input_tokens": freeze.get("max_input_tokens"),
               "cases": len(states), "reviewed": len(reviewed),
               "without_review": sorted(key for key, row in states.items() if row["state"] is None),
               "comments": sum(row["comments"] for row in states.values()),
               "review_states": {state: sum(row["state"] == state for row in states.values())
                                 for state in sorted({row["state"] for row in states.values()} - {None})},
               # What the export was made from, as verified above: the scorer refuses any other. And the
               # data written with it, as an export cut short leaves this record of the one before.
               "manifest_sha256": freeze["manifest_sha256"], "golden_sha256": freeze["golden_sha256"],
               "benchmark_sha256": freeze["benchmark_sha256"], "data_sha256": hashlib.sha256(written.encode()).hexdigest()}
    (run / "export.json").write_text(json.dumps(dict(summary, cases_by_key=states), indent=1) + "\n")
    print(f"{summary['reviewed']}/{summary['cases']} cases reviewed, {summary['comments']} comments as tool {tool}; "
          f"states {summary['review_states']}")


if __name__ == "__main__":
    main()
