"""Replay both tiers on frozen public PRs. Each PR has a disposable checkout, and each review runs
within the prompt limit the run froze where it froze one."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import procgroup
from quota import read_quota
from review_output import REVIEWERS, NO_LIMIT, FROZEN, Unreadable, check_run, kept_environment, load_limit, load_reviewer, signed_in

root = Path(__file__).resolve().parent
cases = []
# The same settings a review started by hand keeps, so both find the provider's configuration.
env = kept_environment()
env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_LFS_SKIP_SMUDGE="1",
           PYTHONPATH=str(root / "reviewer/src"), PYTHONNOUSERSITE="1")
stop = threading.Event()
# The reviewer a run was prepared with, read once at startup so a resume cannot change it.
reviewer = None
# The prompt limit its preparation froze, read at the same time. None leaves each review to the limit
# the pinned package reads from its own settings. Each review is told which of the two it was, and that
# the runner read it, so that a limit file added to the run since is not adopted and ends no review.
limit = None
quota_lock = threading.Lock()
quota_until = 0

def wait_for_subscription():
    global quota_until
    with quota_lock:
        while time.monotonic() >= quota_until and not stop.is_set():
            snapshot = read_quota()
            windows = [snapshot[k] for k in ("primary", "secondary") if snapshot.get(k)]
            if not windows:
                raise RuntimeError("No included subscription usage window was reported")
            limited = [w for w in windows if w["usedPercent"] >= 98]
            if not limited:
                quota_until = time.monotonic() + 45
                return
            reset = max(w["resetsAt"] for w in limited)
            print(f"Waiting for included subscription usage; reset epoch {reset}", flush=True)
            stop.wait(min(300, max(15, reset-time.time()+5)))

def fetch(git, nwo, base, head):
    """Fetch both revisions from the benchmark mirror, falling back to the original repository
    when the mirror fails or stalls past the git timeout."""
    for url in (f"https://github.com/review-bench/{nwo.replace('/','_')}.git", f"https://github.com/{nwo}.git"):
        git("remote","remove","origin",check=False)
        git("remote","add","origin",url)
        try:
            if git("fetch","--filter=blob:none","--no-tags","origin",base,head,check=False).returncode == 0:
                return
        except subprocess.TimeoutExpired:
            continue
    raise RuntimeError(f"could not fetch {nwo} at {base[:8]}..{head[:8]}")

def review(index):
    case = cases[index]
    provider, model = reviewer["provider"], reviewer["model"]
    nwo, base, head = (case[k] for k in ("nwo","base","head"))
    assert re.fullmatch(r"[\w.-]+/[\w.-]+", nwo) and all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base,head))
    key = f"{nwo.replace('/', '_')}_{case['pr_number']}-{head[:8]}"
    tiers = [t for t in ("regular","max") if not (root/t/"findings"/(key+".json")).exists()]
    if not tiers or stop.is_set():
        return
    with TemporaryDirectory(prefix=f"rb-{index}-") as tmp:
        repo = Path(tmp)/"repo"
        repo.mkdir()
        def git(*args, check=True):
            return subprocess.run(["git","-c","core.hooksPath=/dev/null","-C",str(repo),*args], env=env, check=check, capture_output=True, timeout=420)
        git("init","-q")
        fetch(git, nwo, base, head)
        git("merge-base",base,head)
        git("checkout","-q","--detach",head)
        for tier in tiers:
            # Only the Codex CLI reports its subscription windows here.
            if provider == "codex":
                wait_for_subscription()
            if stop.is_set():
                return
            within = f" within {limit} tokens" if limit is not None else ""
            print(f"[{index + 1}/{len(cases)}] {key} {tier}{within} {REVIEWERS[provider]} {model}",flush=True)
            # Its own process group: a timeout or shutdown also stops the CLI processes it started.
            # The review asks the provider CLI for the login itself, so its receipt names what the CLI
            # reported before it. It is given the reviewer this run started with and the prompt limit
            # the run froze, or `none` where it froze none when the runner started, each followed by
            # `frozen` as this run's reading at startup, which the review keeps whatever the limit file
            # says by then, and refuses a reviewer.json changed since.
            started = [str(provider), str(model), limit if limit is not None else NO_LIMIT, FROZEN]
            code = procgroup.run([sys.executable, str(root/"review.py"),str(index),tier,str(repo),*started], env=env, cwd=root,
                                 timeout=2000)
            if code:
                stop.set()
                raise RuntimeError(f"case {index}, tier {tier} failed; see receipt")

def main():
    global reviewer, limit
    if not (root / "assay-pin.json").exists():
        sys.exit(
            "This run has no assay-pin.json. Resume a historical run with the scripts staged "
            "by its original preparation, or run prepare.sh in a new directory."
        )
    cases.extend(json.loads((root / "manifest.json").read_text()))
    assert len(cases) == 219
    try:
        reviewer = load_reviewer(root)
    except Unreadable as error:
        sys.exit(f"{error}. Fix it, or prepare a new run directory.")
    except ValueError as error:
        sys.exit(f"reviewer.json in this run is not a reviewer ({error}). Fix it, or prepare a new run directory.")
    # Read once with the reviewer, and refused before any checkout or login, as a file that is not a
    # reviewer is.
    try:
        limit = load_limit(root)
    except ValueError as error:
        sys.exit(f"{error}. Fix it, or prepare a new run directory.")
    # Before the provider is asked for its login, and before any checkout: a resume continues one run,
    # whose reviews all come from one reviewer and run within one prompt limit. So a run that belongs
    # to another reviewer, or to another limit, ends here in that one sentence, on a host signed in to
    # either provider, to both or to neither.
    # Read only. A run is known by its tie when it has one, else by its published reviews. A run is
    # tied by the first review that gets as far as reviewing; a run whose every fetch failed has no
    # tie, and one whose last review ended without publishing gives it back, so another reviewer
    # may take either.
    try:
        check_run(root, reviewer, None if limit is None else int(limit))
    except ValueError as error:
        sys.exit(str(error))
    # An early refusal before any checkout, asked of a run that may be resumed; each review then asks
    # the provider CLI itself.
    if signed_in(reviewer["provider"], env) is None:
        sys.exit(f"{REVIEWERS[reviewer['provider']]} subscription login required.")
    args = sys.argv[1:]
    indices = range(1, len(cases)) if args == ["--remaining"] else ([int(i) for i in args] if args else range(len(cases)))
    indices = list(dict.fromkeys(indices))
    if not all(0 <= index < len(cases) for index in indices):
        sys.exit("case index outside frozen roster")
    lock = (root / "review.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("a reviewer is already using this run directory")
    procgroup.exit_on_signals()
    pool = ThreadPoolExecutor(max_workers=3)
    try:
        futures = [pool.submit(review, i) for i in indices]
        for future in as_completed(futures):
            future.result()
    except (SystemExit, KeyboardInterrupt):
        # Interrupted: stop the reviews in flight (a signal during the shutdown below kills them from
        # the handler). After an ordinary case failure they finish instead, so their receipts record
        # the usage they already spent.
        stop.set()
        procgroup.stop_all()
        raise
    finally:
        stop.set()
        pool.shutdown(wait=True, cancel_futures=True)


if __name__ == "__main__":
    main()
