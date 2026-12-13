"""Review each frozen Martian case once, in a disposable checkout of its head."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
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
try:
    import assay_pin
except ModuleNotFoundError:
    sys.path.append(str(Path(__file__).resolve().parent.parent))
    import assay_pin
import procgroup
from review_output import (FROZEN, NO_LIMIT, REVIEWERS, TIERS, Unreadable, check_run, kept_environment, load_reviewer,
                           signed_in, verify_candidate)
from roster import check_freeze, verify_receipt_prompt_limit

root = Path(__file__).resolve().parent
cases = []
stop = threading.Event()
_STOP_LOCK = threading.Lock()
# The reviewer, the tier and the prompt limit of a run, read once at startup so a resume cannot
# change them.
reviewer = None
tier = None
# The prompt limit each of a run's reviews runs within, where its freeze names one. None leaves each
# to the limit the pinned package reads from its own settings.
limit = None
# The run's verified Assay pin, read once at startup (and verified against freeze.json).
pin = None
# The same narrow environment the ReviewBench runner gives a review: no forge token or setting,
# and the settings a review invoked by hand keeps, so both find the provider's configuration.
env = kept_environment()
env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_LFS_SKIP_SMUDGE="1",
           PYTHONPATH=str(root / "reviewer/src"), PYTHONNOUSERSITE="1")
# The benchmark's repositories are large; a first fetch of one is the slowest Git command here.
FETCH_SECONDS = 900


_REPO_LOCKS = {}
_REPO_LOCKS_GUARD = threading.Lock()
_FORBIDDEN_METADATA_SUFFIXES = frozenset({".py", ".pyc", ".pyo", ".pth", ".so", ".pyd", ".dylib"})


def verify_reviewer_source(run_root, active_pin):
    """Verify the staged `reviewer/src` tree against `active_pin` (and against `assay-source-repo`
    when tagged or present locally) before `PYTHONPATH=reviewer/src` runs any review subprocess."""
    run_root = Path(run_root)
    if not isinstance(active_pin, dict):
        raise ValueError("assay-pin.json must be a JSON object")
    commit = active_pin.get("commit")
    if not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("assay-pin.json has an invalid commit SHA")
    blobs = active_pin.get("blobs")
    if not isinstance(blobs, dict) or "__init__.py" not in blobs:
        raise ValueError("assay-pin.json is missing staged reviewer package blobs")
    for rel, oid in blobs.items():
        if (not isinstance(rel, str) or not rel or rel.startswith("/") or "\x00" in rel
                or ".." in Path(rel).parts or not isinstance(oid, str) or not re.fullmatch(r"[a-f0-9]{40}", oid)):
            raise ValueError(f"assay-pin.json has an invalid blob entry for {rel!r}")
    tag = active_pin.get("tag")
    source_file = run_root / "assay-source-repo"
    if source_file.is_symlink():
        raise ValueError("assay-source-repo must not be a symlink")
    if tag is not None:
        if not source_file.is_file():
            raise ValueError("tagged run is missing assay-source-repo")
        source_repo = Path(source_file.read_text(encoding="utf-8").rstrip("\n"))
        assay_pin.verify_tree(source_repo, active_pin)
    elif source_file.is_file():
        source_repo = Path(source_file.read_text(encoding="utf-8").rstrip("\n"))
        if source_repo.is_dir():
            assay_pin.verify_tree(source_repo, active_pin)
    reviewer_dir = run_root / "reviewer"
    src_dir = reviewer_dir / "src"
    pkg_dir = src_dir / "cursor_pr"
    for directory in (reviewer_dir, src_dir, pkg_dir):
        if directory.is_symlink():
            raise ValueError(f"staged reviewer path uses a symlink: {directory.relative_to(run_root)}")
    if not src_dir.is_dir() or not pkg_dir.is_dir():
        raise ValueError("staged reviewer/src/cursor_pr directory is missing")
    if pkg_dir.resolve() != run_root.resolve() / "reviewer" / "src" / "cursor_pr":
        raise ValueError("staged reviewer/src/cursor_pr resolves outside this run directory")
    for entry in src_dir.iterdir():
        if entry.is_symlink():
            raise ValueError(f"staged reviewer/src contains symlink {entry.name}")
        if entry.name == "cursor_pr":
            continue
        if entry.is_dir() and (entry.name.endswith(".egg-info") or entry.name.endswith(".dist-info")):
            for meta_item in entry.rglob("*"):
                if meta_item.is_symlink():
                    raise ValueError(f"staged reviewer metadata contains symlink {meta_item.relative_to(src_dir)}")
                if meta_item.is_dir():
                    continue
                if not meta_item.is_file():
                    raise ValueError(f"staged reviewer metadata contains non-regular file {meta_item.relative_to(src_dir)}")
                if meta_item.suffix.lower() in _FORBIDDEN_METADATA_SUFFIXES:
                    raise ValueError(f"staged reviewer metadata contains executable Python file {meta_item.relative_to(src_dir)}")
            continue
        raise ValueError(f"unexpected entry in staged reviewer/src: {entry.name}")
    actual = {}
    for path in pkg_dir.rglob("*"):
        relative = path.relative_to(pkg_dir)
        if path.is_symlink():
            raise ValueError(f"staged reviewer source contains symlink {relative.as_posix()}")
        if "__pycache__" in relative.parts:
            if path.is_dir():
                continue
            if not path.is_file() or path.suffix != ".pyc":
                raise ValueError(f"unexpected file in staged reviewer __pycache__: {relative.as_posix()}")
            continue
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError(f"staged reviewer source contains non-regular file {relative.as_posix()}")
        data = path.read_bytes()
        actual[relative.as_posix()] = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
    if actual != blobs:
        raise ValueError(f"staged reviewer source at {src_dir} differs from pinned commit {commit}")
    return commit


def _signal_stop():
    """Set `stop` under `_STOP_LOCK` so no worker starts a new review or Git subprocess after it."""
    with _STOP_LOCK:
        stop.set()


def _run_cancellable(command, *, timeout, **kwargs):
    child_env = kwargs.get("env")
    if child_env is not None and child_env.get("PYTHONPATH") == str(root / "reviewer/src"):
        with TemporaryDirectory() as pycache_prefix:
            kwargs["env"] = dict(child_env, PYTHONPYCACHEPREFIX=pycache_prefix, PYTHONDONTWRITEBYTECODE="1")
            return _start_and_wait(command, timeout=timeout, **kwargs)
    return _start_and_wait(command, timeout=timeout, **kwargs)


def _start_and_wait(command, *, timeout, **kwargs):
    """Start `command` in its own process group atomically with `stop` under `_STOP_LOCK`, then wait.

    Returns None without starting `command` if `stop` is already set when `_STOP_LOCK` is acquired.
    `_STOP_LOCK` is released before waiting so a sibling failure can signal `stop` without blocking
    on another worker's running subprocess."""
    with _STOP_LOCK:
        if stop.is_set():
            return None
        child = procgroup.start(command, **kwargs)
    try:
        return child.wait(timeout)
    finally:
        try:
            procgroup.stop(child)
        finally:
            procgroup.forget(child)


def repo_url(nwo):
    """Upstream Git URL for a repository slug."""
    return f"https://github.com/{nwo}.git"


def repo_cache_slug(nwo):
    """Collision-free filesystem slug for a repository's shared bare cache."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", nwo)
    return f"{safe}-{hashlib.sha256(nwo.encode()).hexdigest()[:12]}"


@contextlib.contextmanager
def repo_cache_lock(cache_dir, slug):
    """Serialize bare-cache mutations and worktree registration per repository across threads and processes."""
    lock_key = (str(cache_dir.resolve()), slug)
    with _REPO_LOCKS_GUARD:
        tlock = _REPO_LOCKS.get(lock_key)
        if tlock is None:
            tlock = _REPO_LOCKS[lock_key] = threading.Lock()
    cache_dir.mkdir(parents=True, exist_ok=True)
    with tlock:
        with (cache_dir / f"{slug}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield


def commit_cached(git, sha, no_lazy_fetch):
    """Return True when `sha` is already cached locally without contacting `origin`."""
    if no_lazy_fetch:
        return git("--no-lazy-fetch", "cat-file", "-e", f"{sha}^{{commit}}", check=False) == 0
    return git("show-ref", "--verify", "-q", f"refs/cache/{sha}", check=False) == 0


def fetch(git, case, cached=False):
    """Ensure a repository cache has `origin` pointing at `case['nwo']` and holds both revisions,
    fetching only missing commits when reusing an existing cache and anchoring each commit under
    `refs/cache/<sha>` so subsequent fetches negotiate shared commit/tree history as deltas.
    Probes `--no-lazy-fetch` support explicitly and falls back to offline `show-ref` checks on
    older Git versions lacking `--no-lazy-fetch`."""
    url = repo_url(case["nwo"])
    revs = list(dict.fromkeys((case["base"], case["head"])))
    if cached:
        if git("remote", "get-url", "origin", check=False):
            git("remote", "add", "origin", url)
        else:
            git("remote", "set-url", "origin", url)
        no_lazy_fetch = git("--no-lazy-fetch", "rev-parse", "--git-dir", check=False) == 0
        missing = [sha for sha in revs if not commit_cached(git, sha, no_lazy_fetch)]
    else:
        git("remote", "add", "origin", url)
        missing = revs
    if missing:
        refspecs = [f"+{sha}:refs/cache/{sha}" for sha in missing]
        git("fetch", "--filter=blob:none", "--no-tags", "origin", *refspecs)


def _candidate_artifacts(tier_name, key, findings_path):
    """Best-effort list of the candidate and receipt paths needing recovery for a broken resume."""
    artifacts = [f"{tier_name}/findings/{key}.json"]
    try:
        cand = json.loads(findings_path.read_text())
    except (OSError, json.JSONDecodeError):
        return artifacts
    if isinstance(cand, dict) and "receipt_attempt" in cand:
        attempt = cand.get("receipt_attempt")
        if isinstance(attempt, str) and re.fullmatch(r"[a-f0-9]{32}", attempt):
            artifacts.append(f"{tier_name}/attempts/{key}/{attempt}.json")
        else:
            artifacts.append(f"{tier_name}/attempts/{key}/ (invalid receipt_attempt {attempt!r})")
    else:
        artifacts.append(f"{tier_name}/receipts/{key}.json")
    return artifacts


def verify_existing_candidate(index, key, findings_path, active_pin, model, expected_limit=None):
    """Verify an existing candidate before skipping it on resume. A surviving findings file whose
    receipt is missing, corrupted, or mismatched with the frozen pin, reviewer, or prompt limit is
    never silently skipped; the runner stops and reports the exact artifacts needing recovery."""
    try:
        receipt, _, _ = verify_candidate(root / tier, key, findings_path.read_bytes(), active_pin)
        if receipt["benchmark"].get("model") != model:
            raise ValueError(f"receipt records reviewer model {receipt['benchmark'].get('model')!r}, not {model!r}")
        verify_receipt_prompt_limit(key, receipt, tier, expected_limit)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        _signal_stop()
        artifacts = ", ".join(_candidate_artifacts(tier, key, findings_path))
        raise RuntimeError(
            f"case {index} ({key}) has an invalid existing candidate ({error}); artifacts needing recovery: "
            f"{artifacts}. Remove {tier}/findings/{key}.json to re-review this case, or restore the matching receipt."
        ) from None


def _review(index):
    case = cases[index]
    provider, model = reviewer["provider"], reviewer["model"]
    nwo, base, head = (case[k] for k in ("nwo", "base", "head"))
    if not (isinstance(nwo, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", nwo)
            and all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base, head))):
        raise ValueError(f"case {index} has invalid repository or revision: {nwo!r} {base!r} {head!r}")
    key = f"{nwo.replace('/', '_')}_{case['pr_number']}-{head[:8]}"
    if stop.is_set():
        return
    findings_path = root / tier / "findings" / (key + ".json")
    if findings_path.exists():
        active_pin = pin
        if active_pin is None:
            try:
                active_pin = json.loads((root / "assay-pin.json").read_text())
            except (OSError, json.JSONDecodeError) as error:
                _signal_stop()
                raise RuntimeError(f"assay-pin.json cannot be read while verifying existing candidate {key}: {error}") from None
        verify_existing_candidate(index, key, findings_path, active_pin, model, expected_limit=limit)
        return
    with TemporaryDirectory(prefix=f"martian-{index}-") as tmp:
        repo = Path(tmp) / "repo"
        err_path = Path(tmp) / "git.err"
        cache_dir = root / ".git-cache"
        slug = repo_cache_slug(nwo)
        cache = cache_dir / f"{slug}.git"

        def git(*args, check=True, target=cache):
            # Stop before starting further Git steps once another worker or shutdown has set `stop`.
            if stop.is_set():
                return 0
            cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0", "-C", str(target), *args]
            # Run Git inside procgroup (and redirect stderr to a file instead of a pipe) so
            # `procgroup.stop_all()` interrupts a slow fetch immediately without pipe deadlock.
            with err_path.open("wb") as err_file:
                code = _run_cancellable(cmd, env=env, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=err_file, timeout=FETCH_SECONDS)
            if code is None:
                return 0
            if check and code:
                detail = err_path.read_text(encoding="utf-8", errors="replace").strip()
                raise subprocess.CalledProcessError(code, cmd, stderr=detail[:400])
            return code

        worktree_started = False
        try:
            with repo_cache_lock(cache_dir, slug):
                try:
                    if stop.is_set():
                        return
                    cached = (cache / "HEAD").exists() and (cache / "objects").is_dir()
                    if not cached:
                        cache.mkdir(parents=True, exist_ok=True)
                        git("init", "--bare", "-q")
                    else:
                        git("worktree", "prune", check=False)
                    fetch(git, case, cached=cached)
                    git("merge-base", base, head)
                    worktree_started = True
                    git("worktree", "add", "-q", "--detach", str(repo), head)
                    # Pre-fault blobs for files changed between merge-base and head into the shared cache
                    # while holding the per-repo lock, so parallel reviews need no extra promisor fetches.
                    git("diff", "--numstat", f"{base}...{head}", check=False)
                except BaseException:
                    # Set `stop` before releasing the cache lock and before `finally` worktree cleanup runs.
                    _signal_stop()
                    raise
            if stop.is_set():
                return
            if pin is not None:
                try:
                    verify_reviewer_source(root, pin)
                except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                    raise RuntimeError(f"staged reviewer verification failed before case {index}: {error}") from None
            within = f" within {limit} tokens" if limit is not None else ""
            print(f"[{index + 1}/{len(cases)}] {key} {tier}{within} {REVIEWERS[provider]} {model}", flush=True)
            # Its own process group: a timeout or shutdown also stops the CLI processes it started.
            # The review asks the provider CLI for the login itself, so its receipt names what the CLI
            # reported before it. It is given the reviewer, the tier and the prompt limit this run was
            # frozen for, confirms the checkout holds both revisions of its case, and only then ties the
            # run. The limit is the freeze's, or `none` where the freeze names none, which leaves the
            # review to the pinned package's own. `frozen` follows, and says it is the run's own as
            # the runner read it once at startup.
            started = [str(provider), str(model), str(limit) if limit is not None else NO_LIMIT, FROZEN]
            code = _run_cancellable([sys.executable, str(root / "review.py"), str(index), tier, str(repo), *started],
                                    env=env, cwd=root, timeout=2000)
            if code is None:
                return
            if code:
                _signal_stop()
                raise RuntimeError(f"case {index} failed; see its attempt under {tier}/attempts")
        except BaseException:
            # Ensure `stop` is set before `finally` cleanup (e.g. cache lock / git worktree remove)
            # so another worker cannot start a paid review while cleanup waits.
            _signal_stop()
            raise
        finally:
            if worktree_started and (repo / ".git").exists():
                # Use subprocess.run directly so cleanup still runs after procgroup.stop_all() and
                # never masks an original worker or signal exception.
                try:
                    with repo_cache_lock(cache_dir, slug):
                        subprocess.run(
                            ["git", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0", "-C", str(cache),
                             "worktree", "remove", "--force", str(repo)],
                            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=30, check=False,
                        )
                except (OSError, subprocess.SubprocessError):
                    pass


def review(index):
    # Signal `stop` inside the worker on any failure (including Git fetch/checkout errors or timeouts)
    # before the executor can dispatch another queued case to a paid review.
    try:
        _review(index)
    except BaseException:
        _signal_stop()
        raise


def main():
    global reviewer, tier, limit, pin
    if not ((root / "freeze.json").exists() and (root / "assay-pin.json").exists()):
        sys.exit("This run has no frozen roster. Run prepare.sh in a new directory.")
    # The roster is read once: the cases and the bytes checked against the freeze's digest are the
    # same. Read twice, a manifest restored between the reads would pass the check with cases that
    # are not the frozen ones.
    manifest = (root / "manifest.json").read_bytes()
    cases.extend(json.loads(manifest))
    freeze = json.loads((root / "freeze.json").read_text())
    if len(cases) != freeze["cases"]:
        sys.exit("the manifest does not match the freeze")
    # The freeze holds the roster's digest. A manifest edited since would spend reviews on revisions
    # that were never frozen, and the run could not be scored.
    if hashlib.sha256(manifest).hexdigest() != freeze["manifest_sha256"]:
        sys.exit("the manifest differs from the frozen roster. Restore it, or prepare a new run directory.")
    # Verify golden links, overlap check, and every frozen benchmark file up front (passing the
    # already-read manifest bytes so manifest.json is still read once) before spending review quota.
    try:
        check_freeze(root, root / "martian", manifest_bytes=manifest, freeze=freeze)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        sys.exit(f"this run's freeze check failed ({error}). Restore the frozen inputs, or prepare a new run directory.")
    try:
        pin_bytes = (root / "assay-pin.json").read_bytes()
        pin = json.loads(pin_bytes)
    except (OSError, json.JSONDecodeError) as error:
        sys.exit(f"assay-pin.json in this run cannot be read ({error}). Prepare a new run directory.")
    if not isinstance(pin, dict):
        sys.exit("assay-pin.json in this run is not a JSON object. Prepare a new run directory.")
    if "assay_pin_sha256" in freeze and hashlib.sha256(pin_bytes).hexdigest() != freeze["assay_pin_sha256"]:
        sys.exit("assay-pin.json differs from the frozen Assay revision. Restore it, or prepare a new run directory.")
    if "assay_commit" in freeze:
        if pin.get("commit") != freeze["assay_commit"] or ("assay_tag" in freeze and pin.get("tag") != freeze["assay_tag"]):
            sys.exit("assay-pin.json differs from the frozen Assay revision. Restore it, or prepare a new run directory.")
    try:
        verify_reviewer_source(root, pin)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        sys.exit(f"staged reviewer source failed verification ({error}). Restore the staged reviewer, or prepare a new run directory.")
    # The tier and the prompt limit every review of this run runs within, read once here and given to
    # each, so that a freeze edited while the run goes on changes no review the runner starts.
    tier, limit = freeze.get("tier"), freeze.get("max_input_tokens")
    # JSON `true` reads as an int in Python, and is no number of tokens.
    if tier not in TIERS or (limit is not None and not (type(limit) is int and limit >= 1)):
        sys.exit("freeze.json in this run names a tier or a prompt limit no review can run within. "
                 "Prepare a new run directory.")
    try:
        reviewer = load_reviewer(root)
    except Unreadable as error:
        sys.exit(f"{error}. Fix it, or prepare a new run directory.")
    except ValueError as error:
        sys.exit(f"reviewer.json in this run is not a reviewer ({error}). Fix it, or prepare a new run directory.")
    provider = reviewer["provider"]
    # The freeze binds the reviewer. A resume by another one is refused before any review.
    if reviewer != freeze["reviewer"]:
        sys.exit(f"this run was frozen for {freeze['reviewer_label']} {freeze['reviewer']['model']}, and its reviewer is now "
                 f"{REVIEWERS[provider]} {reviewer['model']}. Prepare a new run directory for another reviewer.")
    # Before the provider is asked for its login, and before any checkout: read only. A resume
    # continues one run, whose reviews all come from one reviewer and run within one prompt limit.
    # The runner writes no tie. Each review ties its run once it has passed every other check, so a
    # run in which no review got that far can be taken by another reviewer; one that did is known by
    # its tie when it has one, else by the reviews it has published, and a run tied or published
    # within another limit than the freeze names is refused here as a review would refuse it.
    try:
        check_run(root, reviewer, limit)
    except ValueError as error:
        sys.exit(str(error))
    # An early refusal before any checkout; each review then asks the provider CLI itself.
    if signed_in(provider, env) is None:
        sys.exit(f"{REVIEWERS[provider]} subscription login required.")
    # Without indices every case is visited; a case already reviewed is skipped.
    args = sys.argv[1:]
    indices = [int(i) for i in args] if args else range(len(cases))
    indices = list(dict.fromkeys(indices))
    if not all(0 <= index < len(cases) for index in indices):
        sys.exit("case index outside frozen roster")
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
        _signal_stop()
        procgroup.stop_all()
        raise
    finally:
        _signal_stop()
        pool.shutdown(wait=True, cancel_futures=True)


if __name__ == "__main__":
    main()
