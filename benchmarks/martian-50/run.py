"""Review each frozen Martian case once, in a disposable checkout of its head."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import procgroup
from review_output import REVIEWERS, check_tie, kept_environment, load_reviewer, signed_in

root = Path(__file__).resolve().parent
cases = []
stop = threading.Event()
# The reviewer of a run, read once at startup so a resume cannot change it.
reviewer = None
# The same narrow environment the ReviewBench runner gives a review: no forge token or setting,
# and the settings a review invoked by hand keeps, so both find the provider's configuration.
env = kept_environment()
env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_LFS_SKIP_SMUDGE="1",
           PYTHONPATH=str(root / "reviewer/src"), PYTHONNOUSERSITE="1")
# The benchmark's repositories are large; a first fetch of one is the slowest Git command here.
FETCH_SECONDS = 900


def fetch(git, case):
    """Fetch both revisions of a case from the repository that holds them."""
    git("remote", "add", "origin", f"https://github.com/{case['nwo']}.git")
    git("fetch", "--filter=blob:none", "--no-tags", "origin", case["base"], case["head"])


def review(index):
    case = cases[index]
    provider, model = reviewer["provider"], reviewer["model"]
    nwo, base, head = (case[k] for k in ("nwo", "base", "head"))
    assert re.fullmatch(r"[\w.-]+/[\w.-]+", nwo) and all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base, head))
    freeze = json.loads((root / "freeze.json").read_text())
    tier, limit = freeze["tier"], freeze.get("max_input_tokens")
    key = f"{nwo.replace('/', '_')}_{case['pr_number']}-{head[:8]}"
    if (root / tier / "findings" / (key + ".json")).exists() or stop.is_set():
        return
    with TemporaryDirectory(prefix=f"martian-{index}-") as tmp:
        repo = Path(tmp) / "repo"
        repo.mkdir()
        def git(*args, check=True):
            return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args], env=env, check=check,
                                  capture_output=True, timeout=FETCH_SECONDS)
        git("init", "-q")
        fetch(git, case)
        git("merge-base", base, head)
        git("checkout", "-q", "--detach", head)
        if stop.is_set():
            return
        within = f" within {limit} tokens" if limit is not None else ""
        print(f"[{index + 1}/{len(cases)}] {key} {tier}{within} {REVIEWERS[provider]} {model}", flush=True)
        # Its own process group: a timeout or shutdown also stops the CLI processes it started.
        # The review asks the provider CLI for the login itself, so its receipt names what the CLI
        # reported before it. It is given the reviewer this run was frozen for, confirms the checkout
        # holds both revisions of its case, and only then ties the run.
        # A run that froze a prompt limit has its reviews run within it; without one, the pinned
        # package reads its own.
        started = [str(provider), str(model)] + ([str(limit)] if limit is not None else [])
        code = procgroup.run([sys.executable, str(root / "review.py"), str(index), tier, str(repo), *started], env=env, cwd=root,
                             timeout=2000)
        if code:
            stop.set()
            raise RuntimeError(f"case {index} failed; see its attempt under {tier}/attempts")


def main():
    global reviewer
    if not ((root / "freeze.json").exists() and (root / "assay-pin.json").exists()):
        sys.exit("This run has no frozen roster. Run prepare.sh in a new directory.")
    cases.extend(json.loads((root / "manifest.json").read_text()))
    freeze = json.loads((root / "freeze.json").read_text())
    if len(cases) != freeze["cases"]:
        sys.exit("the manifest does not match the freeze")
    # The freeze holds the roster's digest. A manifest edited since would spend reviews on revisions
    # that were never frozen, and the run could not be scored.
    if hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest() != freeze["manifest_sha256"]:
        sys.exit("the manifest differs from the frozen roster. Restore it, or prepare a new run directory.")
    try:
        reviewer = load_reviewer(root)
    except ValueError as error:
        sys.exit(f"reviewer.json in this run is not a reviewer ({error}). Fix it, or prepare a new run directory.")
    provider = reviewer["provider"]
    # An early refusal before any checkout; each review then asks the provider CLI itself.
    if signed_in(provider, env) is None:
        sys.exit(f"{REVIEWERS[provider]} subscription login required.")
    # The freeze binds the reviewer. A resume by another one is refused before any review.
    if reviewer != freeze["reviewer"]:
        sys.exit(f"this run was frozen for {freeze['reviewer_label']} {freeze['reviewer']['model']}, and its reviewer is now "
                 f"{REVIEWERS[provider]} {reviewer['model']}. Prepare a new run directory for another reviewer.")
    # Without indices every case is visited; a case already reviewed is skipped.
    args = sys.argv[1:]
    indices = [int(i) for i in args] if args else range(len(cases))
    indices = list(dict.fromkeys(indices))
    if not all(0 <= index < len(cases) for index in indices):
        sys.exit("case index outside frozen roster")
    # Before any checkout, read only: a run that a review has tied to another reviewer is refused.
    # The runner writes no tie. Each review ties its run once it has passed every other check, so a
    # run in which no review got that far can be taken by another reviewer.
    try:
        check_tie(root, reviewer)
    except ValueError as error:
        sys.exit(str(error))
    lock = (root / "review.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("a reviewer is already using this run directory")
    procgroup.exit_on_signals()
    pool = ThreadPoolExecutor(max_workers=2)
    try:
        futures = [pool.submit(review, i) for i in indices]
        for future in as_completed(futures):
            future.result()
    except (SystemExit, KeyboardInterrupt):
        # Interrupted: stop the reviews in flight. After an ordinary case failure they finish
        # instead, so their receipts record the usage they already spent.
        stop.set()
        procgroup.stop_all()
        raise
    finally:
        stop.set()
        pool.shutdown(wait=True, cancel_futures=True)


if __name__ == "__main__":
    main()
