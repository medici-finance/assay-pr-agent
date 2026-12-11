"""Run the pinned Assay reviewer and write one normalized ReviewBench result."""
import contextlib
import io
import json
import os
from pathlib import Path
import signal
import sys
import time
import tempfile
from unittest.mock import patch

root = Path(__file__).resolve().parent
if not (root / "assay-pin.json").exists():
    sys.exit(
        "This run has no assay-pin.json. Resume a historical run with the scripts staged "
        "by its original preparation, or run prepare.sh in a new directory."
    )

import review_output
from assay_pin import load_pin, verify_package, verify_tree
from review_output import (REVIEWERS, TERMINATIONS, agent_name, bind_reviewer, checkout_holds, give_account,
                            publish_review, review_arguments, review_setup, subscription_env)
# A restored source tree can share mtimes with stale bytecode from a different revision.
_bytecode = tempfile.TemporaryDirectory(prefix="assay-imports-")
sys.pycache_prefix = _bytecode.name
sys.dont_write_bytecode = True

# A termination request (`SIGTERM`, `SIGHUP`, or the `SIGINT` of Ctrl-C) ends the review as an
# interrupted one, unwinding through the `finally` that gives its account of the run's tie back.
# Python's default handling would end the process where the first two found it, and unwind the
# third from wherever it arrived: either can leave a review that had claimed the tie, or had not
# yet noted that it had, keeping its count for good. Only a review killed outright still keeps
# it. Set before anything is claimed.
# Where a request is answered is read from the call stack, with nothing set first for it. The
# handler can run between any two steps of this script, before a line that would mark the review
# as ending has run, and a request answered in the cleanup would end the review with its count
# kept. Before the claim lock is held nothing of the review's is claimed, and a request ends the
# review at once. While the claim is written no account can be given for it yet, and the request
# is kept; a claim that is refused ends the review with the refusal said, whatever was kept.
# From the claim to the publication everything the review does is inside `steps`, and a
# request that finds it there is answered where it is: whatever ends the steps passes through the
# cleanup, which gives the account. Anywhere else the steps have ended and the review is ending,
# so a request is dropped.
claiming = False
claimed = False
published = False
kept = None


def terminate(number, frame):
    global kept
    if claiming and review_output.holding:
        kept = number
        return
    if claimed:
        while frame is not None and frame.f_code is not steps.__code__:
            frame = frame.f_back
        if frame is None:
            return
    raise SystemExit(128 + number)


for _number in TERMINATIONS:
    signal.signal(_number, terminate)


def steps(case, login, tier, repo, commit, key):
    """Claim the run's tie and review the case in it, from the claim to the publication. A request
    that ends the review is answered inside these frames, see `terminate`."""
    global claiming, claimed, published, kept
    try:
        bind_reviewer(root, reviewer, limit)
    except ValueError as error:
        sys.exit(str(error))
    # From the claim on, whatever ends the review gives its account of the claim back.
    claimed = True
    claiming = False
    if kept is not None:
        number, kept = kept, None
        raise SystemExit(128 + number)
    from cursor_pr import bench, cli, engine
    provider, model = reviewer["provider"], reviewer["model"]
    agent = agent_name(tier, model)

    # The review runs on the operator's own provider login, not in the per-run login directory
    # the engine would otherwise create. Its child receives that narrow environment and runs in
    # a disposable checkout.
    state = Path(repo).parent / ("state-" + tier)
    settings, args = review_arguments(reviewer, tier, state, repo, case, limit)
    os.environ.update(settings)
    output = io.StringIO()
    started = time.monotonic()
    with patch.object(sys, "argv", args), patch.object(engine, "login_env", subscription_env), bench.described({"title":case.get("title") or "", "description":case.get("body") or ""}), contextlib.redirect_stdout(output):
        code = cli.main()
    report = json.loads(output.getvalue())
    report.update(benchmark={"model": model, "provider": REVIEWERS[provider], "authentication": login,
                             "requested_tier": tier, "assay_commit": commit, "assay_tag": pin["tag"], "elapsed_seconds": round(time.monotonic()-started, 2),
                             # The limit this review was given, as its run's later reviews read it.
                             "prompt_limit": limit})
    pr = {name: case[name] for name in ("repo", "base", "head")} | {"pr_number": int(case["pr_number"])}
    # The run is checked again under the claim lock: a run whose tie moved while this review was
    # reviewing takes nothing from it.
    try:
        findings = publish_review(root, reviewer, root / tier, key, report, pr, agent, limit)
    except ValueError as error:
        sys.exit(str(error))
    published = findings is not None
    return report, findings


# Before the pinned package is loaded or anything else is read: a review that is refused here
# has written nothing.
try:
    reviewer, case, login, tier, repo, limit = review_setup(root, sys.argv[1:])
except ValueError as error:
    sys.exit(str(error))

pin = load_pin(root / "assay-pin.json")
if pin["tag"] is not None:
    verify_tree((root / "assay-source-repo").read_text().rstrip("\n"), pin)
commit = verify_package(pin)
# The checkout is a working checkout of the case at its head, so a path that is not one ties nothing.
if not checkout_holds(repo, case):
    sys.exit(f"{repo} is not a working checkout of this case at its head that holds its base")
key = f"{case['nwo'].replace('/', '_')}_{case['pr_number']}-{case['head'][:8]}"
# Before any model work, and after everything a review reads has been checked: one run directory
# holds the reviews of one reviewer within one prompt limit. The first review to get here ties its
# run, and every review is counted among those of its reviewer running in it.
claiming = True
try:
    report, findings = steps(case, login, tier, repo, commit, key)
finally:
    # A review that published nothing, as the last of its reviewer's reviews running in a run that
    # holds none, gives the tie back, so a corrected reviewer can take the run. One that was killed
    # outright cannot, and its claim keeps the tie.
    # No request is answered from here to the end of the review, see `terminate`, so the account is
    # given whatever ended the steps. A request that comes meanwhile is dropped.
    if claimed:
        if give_account(root, reviewer, published) is False:
            sys.exit(f"another review has held this run's claim lock for {review_output.CLAIM_WAIT:g} seconds without "
                     f"letting it go, so this review ends with its count kept. Once no "
                     f"{REVIEWERS[reviewer['provider']]} {reviewer['model']} review is running in the run, remove "
                     f"{review_output.BOUND} by hand.")
status = report.get("state")
if findings is None:
    print(f"{key} {tier}: {status}: {str(report.get('error',''))[:350]}", file=sys.stderr)
    sys.exit(2)
print(f"{key} {tier}: {status}, {findings} findings", flush=True)
