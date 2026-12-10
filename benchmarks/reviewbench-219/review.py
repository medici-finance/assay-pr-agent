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
# it. Set before anything is claimed. A request that
# comes while the claim is taken cannot be answered yet, as no account can be given for a claim
# that is not this review's: it is kept, and answered as soon as the claim is. One that comes
# before the lock is held is answered at once, as nothing is claimed yet.
# One that comes once the review is ending is dropped, as one that comes while its account is
# written is: raised into the steps before the account's own shelter is in place, it would end
# the review with its count kept for good.
claiming = False
accounting = False
kept = None


def terminate(number, frame):
    global kept
    if claiming and review_output.holding:
        kept = number
        return
    if not accounting:
        raise SystemExit(128 + number)


for _number in TERMINATIONS:
    signal.signal(_number, terminate)

# Before the pinned package is loaded or anything else is read: a review that is refused here
# has written nothing.
try:
    reviewer, case, login, tier, repo = review_setup(root, sys.argv[1:])
except ValueError as error:
    sys.exit(str(error))

pin = load_pin(root / "assay-pin.json")
if pin["tag"] is not None:
    verify_tree((root / "assay-source-repo").read_text().rstrip("\n"), pin)
commit = verify_package(pin)
# The checkout is a working checkout of the case at its head, so a path that is not one ties nothing.
if not checkout_holds(repo, case):
    sys.exit(f"{repo} is not a working checkout of this case at its head that holds its base")
# Before any model work, and after everything a review reads has been checked: one run directory
# holds the reviews of one reviewer. The first review to get here ties its run, and every review
# is counted among those of its reviewer running in it.
published = False
claimed = False
claiming = True
try:
    try:
        bind_reviewer(root, reviewer)
    except ValueError as error:
        sys.exit(str(error))
    # From the claim on, whatever ends the review gives its account of the claim back.
    claimed = True
    claiming = False
    if kept is not None:
        raise SystemExit(128 + kept)
    from cursor_pr import bench, cli, engine
    provider, model = reviewer["provider"], reviewer["model"]
    agent = agent_name(tier, model)
    key = f"{case['nwo'].replace('/', '_')}_{case['pr_number']}-{case['head'][:8]}"

    # The review runs on the operator's own provider login, not in the per-run login directory
    # the engine would otherwise create. Its child receives that narrow environment and runs in
    # a disposable checkout.
    state = Path(repo).parent / ("state-" + tier)
    settings, args = review_arguments(reviewer, tier, state, repo, case)
    os.environ.update(settings)
    output = io.StringIO()
    started = time.monotonic()
    with patch.object(sys, "argv", args), patch.object(engine, "login_env", subscription_env), bench.described({"title":case.get("title") or "", "description":case.get("body") or ""}), contextlib.redirect_stdout(output):
        code = cli.main()
    report = json.loads(output.getvalue())
    report.update(benchmark={"model": model, "provider": REVIEWERS[provider], "authentication": login,
                             "requested_tier": tier, "assay_commit": commit, "assay_tag": pin["tag"], "elapsed_seconds": round(time.monotonic()-started, 2)})
    pr = {name: case[name] for name in ("repo", "base", "head")} | {"pr_number": int(case["pr_number"])}
    # The run is checked again under the claim lock: a run whose tie moved while this review was
    # reviewing takes nothing from it.
    try:
        findings = publish_review(root, reviewer, root / tier, key, report, pr, agent)
    except ValueError as error:
        sys.exit(str(error))
    published = findings is not None
finally:
    # A review that published nothing, as the last of its reviewer's reviews running in a run that
    # holds none, gives the tie back, so a corrected reviewer can take the run. One that was killed
    # outright cannot, and its claim keeps the tie.
    # The review is ending from here on, so a request that comes now is dropped, as one is while
    # the account is written: before the account's own shelter is in place, it would cut short
    # the steps that give it. A request answered a step before that takes effect is raised into
    # these lines, so it is held: the account is given first, and the request ends the review
    # then. Each time the line is reached a request can be answered before it runs, so it is
    # reached again until it has, and the review ends with the last request held.
    ending = None
    while True:
        try:
            accounting = True
            if claimed:
                give_account(root, reviewer, published)
        except SystemExit as request:
            if accounting:
                raise
            ending = request
        else:
            break
    if ending is not None:
        raise ending
status = report.get("state")
if findings is None:
    print(f"{key} {tier}: {status}: {str(report.get('error',''))[:350]}", file=sys.stderr)
    sys.exit(2)
print(f"{key} {tier}: {status}, {findings} findings", flush=True)
