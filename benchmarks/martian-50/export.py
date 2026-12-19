"""Write a Martian run's reviews in the benchmark's own data shape, one comment per finding."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
from review_output import REVIEWERS, agent_name, candidate_findings, verify_candidate
from roster import BENCHMARK_DATA, check_freeze, frozen_json, publish_export_pair, publishing, verify_receipt_prompt_limit

FIELDS = ("pr_title", "original_url", "source_repo", "golden_comments", "golden_source_file", "az_comment")


def tool_name(agent):
    """The benchmark names a tool with lowercase letters, digits and hyphens."""
    return re.sub(r"[^a-z0-9-]+", "-", agent.lower()).strip("-")


def key_of(case):
    return f"{case['nwo'].replace('/', '_')}_{case['pr_number']}-{case['head'][:8]}"


def tool_of(tier, model):
    """The name the benchmark's data gives a run's reviews: its tier's and its reviewer model's."""
    return tool_name(agent_name(tier, model))


def reviews_digest(run, tier, freeze=None):
    """What an export reads of a run's reviews: each case's findings file as it stands, by case, in
    the manifest's order, a missing one named. Every run of a configuration shares its roster, its
    golden links and its benchmark, so an export copied in from another of its runs would pass the
    checks against the freeze; this digest does not match another run's reviews, nor this run's
    reviews as they stood before or after the ones it was made from. The manifest is parsed from the
    bytes the freeze holds the digest of, as the scorer parses it."""
    rows = []
    for case in frozen_json(run, run / "martian", "manifest.json", freeze=freeze):
        key = key_of(case)
        path = run / tier / "findings" / (key + ".json")
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            rows.append(f"{key} none")
        else:
            rows.append(f"{key} {hashlib.sha256(raw).hexdigest()}")
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()


def golden_urls(run, freeze=None):
    """Each case's key in the benchmark's data, by manifest index; read from the scoring side only,
    from the bytes the freeze holds the digest of."""
    return {row["index"]: row["golden_url"] for row in frozen_json(run, run / "martian", "golden.json", freeze=freeze)}


def verified_pin(run, freeze):
    """Read `assay-pin.json` once and require its bytes digest (when frozen), pinned commit, and
    tag (when frozen) to match `freeze`, so replacement review artifacts and a replacement pin from
    another Assay revision are never verified under the replacement pin and then labeled with the
    freeze's commit."""
    try:
        pin_bytes = (run / "assay-pin.json").read_bytes()
        pin = json.loads(pin_bytes)
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"assay-pin.json cannot be read: {error}") from None
    if not isinstance(pin, dict):
        raise ValueError("assay-pin.json must be a JSON object")
    if "assay_pin_sha256" in freeze and hashlib.sha256(pin_bytes).hexdigest() != freeze["assay_pin_sha256"]:
        raise ValueError("assay-pin.json bytes differ from the freeze's assay_pin_sha256")
    if pin.get("commit") != freeze.get("assay_commit"):
        raise ValueError(f"assay-pin.json pins {pin.get('commit')!r}, not the frozen Assay revision "
                         f"{freeze.get('assay_commit')!r}")
    if "assay_tag" in freeze and pin.get("tag") != freeze.get("assay_tag"):
        raise ValueError(f"assay-pin.json pins tag {pin.get('tag')!r}, not the frozen Assay tag "
                         f"{freeze.get('assay_tag')!r}")
    return pin


def benchmark_data(run, published, golden, tier, model, complete=True, freeze=None, *, return_digest=False):
    """The benchmark's entries with this run's review in place of the published tools' reviews.

    A case without a published review reads as a review with no comments, so it counts against
    recall. `complete` refuses such a run unless the caller accepts a partial one. The manifest is
    parsed from the bytes the freeze holds the digest of, as `reviews_digest` reads it. When
    `return_digest=True`, also returns `reviews_sha256` computed from the exact candidate bytes
    passed to `verify_candidate` so a swap-and-restore during export cannot match the digest.
    """
    agent = agent_name(tier, model)
    tool = tool_name(agent)
    if freeze is None:
        try:
            freeze = json.loads((run / "freeze.json").read_text())
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(f"freeze.json cannot be read: {error}") from None
    pin = verified_pin(run, freeze)
    frozen_limit = freeze.get("max_input_tokens")
    reviewer_cfg = freeze.get("reviewer") if isinstance(freeze, dict) else None
    expected_provider = REVIEWERS.get(reviewer_cfg.get("provider")) if isinstance(reviewer_cfg, dict) else None
    data, states, missing, digest_rows, base_limits = {}, {}, [], [], []
    for case in frozen_json(run, run / "martian", "manifest.json", freeze=freeze):
        entry = published[golden[case["index"]]]
        key = key_of(case)
        path = run / tier / "findings" / (key + ".json")
        comments, state = [], None
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raw = None
        if raw is not None:
            receipt, _, _ = verify_candidate(run / tier, key, raw, pin)
            if receipt["benchmark"].get("model") != model:
                raise ValueError(f"review for {key} was made by {receipt['benchmark'].get('model')!r}, "
                                 f"not the frozen reviewer {model!r}")
            if (expected_provider is not None and "provider" in receipt["benchmark"]
                    and receipt["benchmark"].get("provider") != expected_provider):
                raise ValueError(f"review for {key} was made by provider {receipt['benchmark'].get('provider')!r}, "
                                 f"not the frozen reviewer provider {expected_provider!r}")
            base_limits.append(verify_receipt_prompt_limit(key, receipt, tier, frozen_limit))
            # The same normalized findings the receipt's candidate publishes.
            comments = [{"path": finding["file"], "line": finding["start_line"], "body": finding["message"]}
                        for finding in candidate_findings(receipt["findings"], agent)]
            state = receipt.get("state")
            digest_rows.append(f"{key} {hashlib.sha256(raw).hexdigest()}")
        else:
            missing.append(key)
            digest_rows.append(f"{key} none")
        data[golden[case["index"]]] = {name: entry[name] for name in FIELDS} | {"reviews": [
            {"tool": tool, "repo_name": case["nwo"], "pr_url": f"https://github.com/{case['nwo']}/pull/{case['pr_number']}",
             "review_comments": comments}]}
        states[key] = {"state": state, "comments": len(comments), "revision_source": case["revision_source"]}
    recorded_limits = {val for val in base_limits if val is not None}
    if len(recorded_limits) > 1:
        raise ValueError(f"reviews record conflicting base prompt limits {sorted(recorded_limits)}")
    if recorded_limits and any(val is None for val in base_limits):
        raise ValueError(
            f"some reviews record base prompt limit {next(iter(recorded_limits))} while others record none"
        )
    if missing and complete:
        raise ValueError(f"{len(missing)} cases have no published review; pass --allow-incomplete to export anyway")
    reviews = hashlib.sha256("\n".join(digest_rows).encode()).hexdigest()
    return (tool, data, states, reviews) if return_digest else (tool, data, states)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--allow-incomplete", action="store_true", help="Export a run that lacks some reviews")
    args = parser.parse_args()
    run = args.run.resolve()
    # Before anything is read from the run: the roster, the golden links and the benchmark are the
    # frozen ones. Links changed while the run is exported would put each review under another
    # case's golden entry, and be restored before the scorer looked. Each of the three is hashed and
    # parsed from the same bytes, so one put in its place after the check, to be restored before the
    # scorer looked, is refused as one changed before the check is.
    try:
        freeze = check_freeze(run, run / "martian")
        published = frozen_json(run, run / "martian", BENCHMARK_DATA, freeze=freeze)
        # Compute reviews_sha256 from the exact candidate bytes verified and exported, then compare
        # against the live files under the publication lock so a swap-and-restore cannot slip through.
        tool, data, states, reviews = benchmark_data(
            run, published, golden_urls(run, freeze=freeze), freeze["tier"], freeze["reviewer"]["model"],
            complete=not args.allow_incomplete, freeze=freeze, return_digest=True,
        )
    except (ValueError, KeyError, OSError, json.JSONDecodeError) as error:
        sys.exit(f"cannot export this run: {error}")
    written = json.dumps(data, indent=2) + "\n"
    reviewed = [key for key, row in states.items() if row["state"] is not None]
    # The export names the tool, the tier, the prompt limit and the Assay revision of the run it was made
    # in, as the run froze them: every run of a configuration shares the three digests below, so another
    # reviewer's, tier's or limit's export copied in, with its data, would pass the scorer's check of
    # them and be scored under this run's name.
    summary = {"tool": tool, "tier": freeze["tier"], "max_input_tokens": freeze.get("max_input_tokens"),
               "assay_commit": freeze["assay_commit"],
               "cases": len(states), "reviewed": len(reviewed),
               "without_review": sorted(key for key, row in states.items() if row["state"] is None),
               "comments": sum(row["comments"] for row in states.values()),
               "review_states": {state: sum(row["state"] == state for row in states.values())
                                 for state in sorted({row["state"] for row in states.values()} - {None})},
               # What the export was made from, as verified above: the scorer refuses any other. And the
               # data written with it, as an export cut short leaves this record of the one before.
               "manifest_sha256": freeze["manifest_sha256"], "golden_sha256": freeze["golden_sha256"],
               "benchmark_sha256": freeze["benchmark_sha256"], "data_sha256": hashlib.sha256(written.encode()).hexdigest(),
               # The reviews the export read, as they stood.
               "reviews_sha256": reviews}
    summary_text = json.dumps(dict(summary, cases_by_key=states), indent=1) + "\n"
    # Serialize publication of benchmark_data.json and export.json under the run's publication lock,
    # and recheck both the freeze and the current reviews digest under that lock so an older or
    # partial export can never overwrite a newer export or interleave its two files with another.
    with publishing(run):
        try:
            fresh = check_freeze(run, run / "martian")
            verified_pin(run, fresh)
        except (ValueError, KeyError, OSError, json.JSONDecodeError) as error:
            sys.exit(f"cannot export this run: {error}")
        keys = ("manifest_sha256", "golden_sha256", "benchmark_sha256", "tier", "max_input_tokens",
                "assay_commit", "reviewer")
        if any(fresh.get(k) != freeze.get(k) for k in keys):
            sys.exit("cannot export this run: the freeze changed while this export was being built; "
                     "nothing was written. Run export.py again.")
        try:
            fresh_reviews = reviews_digest(run, freeze["tier"], freeze=freeze)
        except (ValueError, KeyError, OSError, json.JSONDecodeError) as error:
            sys.exit(f"cannot export this run: {error}")
        if fresh_reviews != reviews:
            sys.exit("cannot export this run: the run's reviews changed while this export was being built; "
                     "nothing was written. Run export.py again.")
        generation = hashlib.sha256((summary_text + "\n" + written).encode("utf-8")).hexdigest()
        publish_export_pair(run, summary_text, written, generation)
    print(f"{summary['reviewed']}/{summary['cases']} cases reviewed, {summary['comments']} comments as tool {tool}; "
          f"states {summary['review_states']}")


if __name__ == "__main__":
    main()
