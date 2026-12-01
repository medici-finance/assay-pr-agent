"""Native scanner summaries and opt-in, anchored rule IDs for Regular."""
from collections import Counter, defaultdict
import contextlib
import json
import multiprocessing
import os
from pathlib import Path, PurePosixPath
import pickle
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import traceback
from urllib.parse import unquote, urlsplit
import zipfile
import zlib

import httpx

from . import scan_cache
from .artifacts import LIMIT, fetch_report
from .source import ReviewError, base_line, git, hunks

TOOLS = ("hadolint", "zizmor", "osv-scanner")
ADVISORY_SUMMARY_LIMIT = 300
# Characters of one static-check row in the posted comment.
ROW_LIMIT = 450
LOCKFILES = set("""conan.lock package_config.json pubspec.lock cabal.project.freeze mix.lock go.mod gradle.lockfile buildscript-gradle.lockfile
package-lock.json pnpm-lock.yaml yarn.lock bun.lock packages.lock.json packages.config pom.xml composer.lock Pipfile.lock
poetry.lock requirements.txt pdm.lock pylock.toml uv.lock Gemfile.lock gems.locked Cargo.lock
renv.lock stack.yaml.lock""".split())


def tool_for(path):
    name = PurePosixPath(path).name
    if re.fullmatch(r"(Dockerfile|Containerfile)(\..+)?|.+\.(dockerfile|containerfile)", name, re.I):
        return "hadolint"
    if re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", path) or name in ("action.yaml", "action.yml"):
        return "zizmor"
    if (name in LOCKFILES or name == "deps.json" or name.endswith(".deps.json")
            or path.endswith("/gradle/verification-metadata.xml") or path == "gradle/verification-metadata.xml"):
        return "osv-scanner"


def inputs(files):
    return {(tool, f.path) for f in files if f.status not in ("removed", "deleted", "D")
            and (tool := tool_for(f.path))}


def ci_config(settings, provider):
    if not isinstance(settings, dict) or settings.keys() - set(TOOLS):
        raise ValueError("scanner_ci must map scanner names to CI artifact settings")
    config = {}
    for tool in TOOLS:
        row = {"producer": tool + (".yml" if provider == "github" else ""),
               "artifact": tool, "report": tool + (".sarif" if tool == "zizmor" else ".json"),
               "all_paths": False, "source_root": ""}
        custom = settings.get(tool, {})
        if not isinstance(custom, dict) or custom.keys() - row.keys():
            raise ValueError("Unknown scanner CI setting")
        row.update(custom)
        if any(not isinstance(row[k], str) or not row[k].isprintable() or len(row[k]) > 255
               for k in ("producer", "artifact", "report")) or type(row["all_paths"]) is not bool:
            raise ValueError("Invalid scanner CI setting")
        if provider == "github" and not re.fullmatch(r"[\w.-]+\.ya?ml|[1-9][0-9]*", row["producer"]):
            raise ValueError("Expected a GitHub scanner workflow filename or ID")
        prefix = row["source_root"]
        if not isinstance(prefix, str) or (prefix and (not prefix.startswith("/") or prefix == "/"
                or not safe_path(prefix.strip("/")))):
            raise ValueError("Expected an absolute CI checkout prefix")
        if not safe_path(row["report"]):
            raise ValueError("Expected a repository-relative scanner report path")
        config[tool] = row
    return config


def safe_path(value):
    return (isinstance(value, str) and bool(value) and value.isprintable()
            and all(part not in ("", ".", "..") for part in value.split("/")))


def array(value):
    if not isinstance(value, list):
        raise ValueError("Invalid scanner report array")
    return value


def native_report(tool, value):
    """Map actual source paths to findings. An absent path has no implied coverage."""
    result = defaultdict(list)

    def add(path, rule, message, line=None, *, advisory_summary=""):
        if not all(isinstance(v, str) and v.strip() for v in (path, rule, message)):
            raise ValueError("Invalid scanner finding")
        if line is not None and (type(line) is not int or line < 1):
            raise ValueError("Invalid scanner finding line")
        row = {"rule": rule, "message": message, "line": line}
        if advisory_summary:
            row["advisory_summary"] = advisory_summary
        result[path].append(row)

    if tool == "hadolint":
        for r in array(value):
            add(r["file"], r["code"], r["message"], r["line"])
    elif tool == "zizmor":
        runs = array(value["runs"])
        if value["version"] != "2.1.0" or not runs:
            raise ValueError("Invalid SARIF")
        for run in runs:
            if (run["tool"]["driver"]["name"].lower() != "zizmor" or
                    any(i.get("executionSuccessful") is not True for i in run.get("invocations", []))):
                raise ValueError("Unsuccessful zizmor report")
            for r in array(run["results"]):
                loc = r["locations"][0]["physicalLocation"]
                add(unquote(loc["artifactLocation"]["uri"]), r["ruleId"], r["message"]["text"],
                    loc.get("region", {}).get("startLine"))
    else:
        for entry in array(value["results"]):
            path = entry["source"]["path"]
            result.setdefault(path, [])  # --all-packages can explicitly cover a clean file.
            for item in array(entry["packages"]):
                package = item["package"]
                for vuln in array(item.get("vulnerabilities", [])):
                    text = ""
                    for field in ("summary", "details"):
                        value = vuln.get(field)
                        if isinstance(value, str) and (text := " ".join(value.split(maxsplit=ADVISORY_SUMMARY_LIMIT))):
                            # Checked whole, before clipping: a refused name cut at the limit would no
                            # longer match, and its prefix would be published.
                            if withheld(text):
                                text = ""
                            elif len(text) > ADVISORY_SUMMARY_LIMIT:
                                text = text[:ADVISORY_SUMMARY_LIMIT - 1].rstrip() + "…"
                            break
                    add(path, vuln["id"], f"{package['name']} {package['version']}", advisory_summary=text)
    return result


READ_ERRORS = (ReviewError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError,
               RecursionError, EOFError, NotImplementedError, httpx.HTTPError, httpx.InvalidURL,
               zipfile.BadZipFile, zlib.error, subprocess.SubprocessError)


def ci_path(path, url, configured_root):
    if path.startswith("file:///"):
        path = urlsplit(path).path
    slug = "/".join(urlsplit(url).path.split("/-/merge_requests/")[0].split("/pull/")[0].split("/")[-2:])
    repo = slug.split("/")[1]
    roots = [configured_root] if configured_root else (
        [f"/home/runner/work/{repo}/{repo}", f"/__w/{repo}/{repo}"] if "/-/merge_requests/" not in url
        else [f"/builds/{slug}"])
    for root in roots:
        prefix = root.rstrip("/") + "/"
        if path.startswith(prefix):
            path = path[len(prefix):]
            break
    path = path.removeprefix("./")
    if not safe_path(path):
        raise ValueError("Cannot map report location to the repository")
    return path


def ci_results(url, head, root, wanted, settings):
    results = {}
    if not url or not wanted:
        return results
    provider = "gitlab" if "/-/merge_requests/" in url else "github"
    config = ci_config(settings, provider)
    for tool in sorted({t for t, _ in wanted}):
        row = config[tool]
        try:
            raw, success = fetch_report(url, row["producer"], head, root, scanner=row)
            native = native_report(tool, json.loads(raw))
            by_path = defaultdict(list)
            skipped, unmapped = False, False
            for path, findings in native.items():
                try:
                    path = ci_path(path, url, row["source_root"])
                except ValueError:
                    # A file outside the checkout, such as a tool cache, can never be a wanted path.
                    # It may also be a changed file under an unexpected checkout root, so the report
                    # then covers no file it does not list, and none at all once that path has
                    # findings, as from a failed producer.
                    skipped, unmapped = True, unmapped or bool(findings)
                    continue
                by_path[path].extend(findings)
            vouches = success and not unmapped
            for t, path in wanted:
                if t == tool and ((vouches and row["all_paths"] and not skipped) or
                                  (path in by_path and (vouches or by_path[path]))):
                    results[t, path] = completed(tool, path, "ci", by_path[path])
        except READ_ERRORS:
            continue
    return results


def completed(tool, path, origin, findings):
    return {"tool": tool, "path": path, "source": origin, "state": "complete", "findings": findings}


def local(root, head, tool, path, cache, *, timeout=90, offline=False):
    result = {"tool": tool, "path": path, "source": "local", "state": "could-not-check", "findings": []}
    started = time.monotonic()
    try:
        if not safe_path(path):
            raise ValueError("Invalid input path")
        # Reject links/submodules; never read a working-tree path or follow a PR-supplied link.
        tree = git(root, "ls-tree", "-z", head, "--", path)
        if not tree.startswith((b"100644 blob ", b"100755 blob ")):
            raise ValueError("Missing regular blob")
        spec = head + ":" + path
        if int(git(root, "cat-file", "-s", spec)) > LIMIT:
            raise ValueError("Input exceeds size limit")
        refresh = tool == "osv-scanner" and not offline and os.getenv("REVIEW_OSV_DOWNLOAD_DATABASES", "1") == "1"
        program = scan_cache.executable(tool)
        if not program:
            raise ValueError("Scanner unavailable")
        profile = scan_cache.profile(tool, cache, program=program)
        fingerprint = scan_cache.digest([profile, path, tree.split(b"\t", 1)[0].split()[-1].decode()])
        cached = cache.parent / "scanner-results" / fingerprint[:2] / (fingerprint + ".json")
        if profile and not refresh:
            rows = scan_cache.load(cached)
            if rows is not None:
                return dict(completed(tool, path, "local", rows), profile=profile, cache_hit=True)
        blob = git(root, "cat-file", "blob", spec)
        with tempfile.TemporaryDirectory(prefix="review-scan-") as tmp:
            home = Path(tmp).resolve()
            base = home / "src"
            target = base / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob)
            # TMPDIR too, so a scanner's own temporary files stay in the directory removed after the scan.
            env = {"PATH": os.environ["PATH"], "HOME": tmp, "TMPDIR": tmp, "XDG_CONFIG_HOME": tmp, "XDG_CONFIG_DIRS": tmp}
            if tool == "hadolint":
                env = {"PATH": os.environ["PATH"], "HOME": tmp, "TMPDIR": tmp}
                argv = [tool, "--format", "json", "--no-fail", "./" + path]
                if os.getenv("REVIEW_HADOLINT_CONFIG"):
                    # The operator's policy file; the profile carries its digest.
                    config = home / "hadolint.yaml"
                    try:
                        config.write_bytes(scan_cache.hadolint_config())
                    except OSError:
                        result["reason"] = "REVIEW_HADOLINT_CONFIG is unreadable or over 64 KiB"
                        return result
                    argv[1:1] = ["--config", str(config)]
            elif tool == "zizmor":
                argv = [tool, "--offline", "--no-exit-codes", "--format", "sarif", "./" + path]
            else:
                cache.mkdir(parents=True, exist_ok=True)
                env["OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY"] = str(cache.resolve())
                argv = [tool, "scan", "source", "--offline", "--format", "json", "--lockfile", "./" + path]
                if refresh:
                    argv.append("--download-offline-databases")
            argv[0] = program
            with tempfile.TemporaryFile() as out:
                proc = subprocess.run(argv, cwd=base, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                      stderr=subprocess.DEVNULL, timeout=timeout)
                if proc.returncode != 0 and not (tool == "osv-scanner" and proc.returncode == 1):
                    raise ValueError("Scanner did not complete")
                if out.tell() > LIMIT:
                    raise ValueError("Report exceeds size limit")
                out.seek(0)
                native = native_report(tool, json.load(out))
            findings = []
            for source, rows in native.items():
                if (base / source).resolve() != target:
                    raise ValueError("Unexpected scanner location")
                findings.extend(rows)
            if proc.returncode and not findings:
                raise ValueError("Unclassified scanner exit")
            # Without --config, Hadolint discovers a configuration file on its own. Any file it could
            # have read is part of the profile, and such a result is never stored under the plain key.
            discovered = [] if tool != "hadolint" or "--config" in argv else [
                (str(candidate.relative_to(home)), scan_cache.file_digest(candidate))
                for candidate in scan_cache.hadolint_discovery(home, base) if candidate.is_file()]
        result = completed(tool, path, "local", findings)
        after = scan_cache.profile(tool, cache, program=program)
        if profile and profile == after:
            if discovered:
                result["profile"] = scan_cache.digest([profile, discovered])
            else:
                result["profile"] = profile
                scan_cache.store(cached, findings)
        elif refresh and after and (remaining := timeout - (time.monotonic() - started)) > 0:
            # The refresh changed the archive. Scan again offline against the snapshot it left, so this
            # result carries a profile the base scan can match. The retry is used only if it read that
            # same snapshot and kept every live finding; otherwise the live findings stand.
            again = local(root, head, tool, path, cache, timeout=remaining, offline=True)
            live = {(row["rule"], row["message"]) for row in findings}
            if (again["state"] == "complete" and again.get("profile") == after
                    and live <= {(row["rule"], row["message"]) for row in again["findings"]}):
                return again
        return result
    except READ_ERRORS:
        result["reason"] = "source, scanner or advisory database unavailable" if tool == "osv-scanner" else "source unavailable or scanner failed"
        return result


# Seconds a recovery that rescans head and base (see compare_base) may take, within the deadline.
RECOVERY_SECONDS = 30
# Seconds reserved before a deadline to kill and reap a recovery child.
REAP_SECONDS = 0.25
# Of that, seconds left for reading the result and starting the cleaner.
CLEANUP_SECONDS = 0.1


def recover(head_root, head, base_root, base, tool, path, old_path, cache, findings, base_scan=None):
    """Scan the head again offline and, unless a base scan is given, its base.

    Runs in a child process. Returns the head findings, their profile and the baseline, or None. The
    rescan must report every head occurrence, and both sides must share one profile (scanner, rules and
    archive fingerprint).
    """
    again = local(head_root, head, tool, path, cache, offline=True)
    if (again["state"] != "complete" or not again.get("profile")
            or Counter((r["rule"], r["message"], r["line"]) for r in findings)
            - Counter((r["rule"], r["message"], r["line"]) for r in again["findings"])):
        return None
    # Given a base scan, only the head is rescanned: the caller lifted the 30-second cap on that basis.
    before = base_scan or local(base_root, base, tool, old_path, cache, offline=True)
    if before["state"] != "complete" or before.get("profile") != again["profile"]:
        return None
    return {"findings": again["findings"], "profile": again["profile"], "baseline": before["findings"]}


# Largest recovery result read back, in bytes of JSON.
RESULT_LIMIT = 2 * 1024 * 1024

# Runs in the recovery session, apart from the child's interpreter, so it needs nothing from it: at the
# deadline, or once the reviewer is gone, it has the scratch directory removed and ends the session.
WATCHER = """
import os, signal, subprocess, sys, time
reviewer, deadline, scratch, cleaner = int(sys.argv[1]), float(sys.argv[2]), sys.argv[3], sys.argv[4]
child = os.getppid()
def reviewer_alive():
    # A dead reviewer's children are reparented at once, even while it is an unreaped zombie, so the
    # child's parent is the signal; a reused reviewer PID cannot fake it.
    if os.getppid() != child:
        return False  # The child itself is gone.
    try:
        with open("/proc/%d/stat" % child) as stream:
            return int(stream.read().rsplit(")", 1)[1].split()[1]) == reviewer
    except OSError:
        pass
    try:
        os.kill(reviewer, 0)  # No /proc: the best signal there is.
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True
while reviewer_alive() and time.monotonic() < deadline:
    time.sleep(0.1)
try:
    # Its own session from the start: the kill below must not reach it.
    subprocess.Popen([sys.executable, "-I", "-c", cleaner, scratch, str(os.getpgrp())], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
except OSError:
    pass
os.killpg(0, signal.SIGKILL)
"""

# Leaves the recovery session, waits until no process of it is left (a while at most), then removes
# the scratch directory: removed earlier, it could gain files from a scanner that is still dying.
CLEANER = """
import os, shutil, sys, time
try:
    os.setsid()
except OSError:
    pass  # Already in a session of its own.
scratch, group = sys.argv[1], int(sys.argv[2])
def running():
    # Zombies, left for a PID 1 that does not reap, write nothing: only live members count.
    if os.path.isdir("/proc/self"):
        for entry in os.listdir("/proc"):
            try:
                with open("/proc/%s/stat" % entry) as stream:
                    fields = stream.read().rsplit(")", 1)[1].split()
            except (OSError, ValueError):
                continue
            if int(fields[2]) == group and fields[0] != "Z":
                return True
        return False
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True
end = time.monotonic() + 30
while running() and time.monotonic() < end:
    time.sleep(0.1)
shutil.rmtree(scratch, ignore_errors=True)
"""


def _bounded_child(work, scratch, parent, deadline):
    # A session of its own, so every scanner or Git process this starts can be killed with it. Its
    # temporary files go below the scratch directory, which is removed once the session is gone.
    # time.monotonic is system-wide, so the deadline means the same here as in the parent.
    os.setsid()
    tmp = os.path.join(scratch, "tmp")
    os.mkdir(tmp)
    os.environ["TMPDIR"] = tmp
    tempfile.tempdir = tmp
    try:
        subprocess.Popen([sys.executable, "-I", "-c", WATCHER, str(parent), repr(deadline), scratch, CLEANER],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # Arguments and result pass through files, never a pipe: neither side can block on the other.
        with open(os.path.join(scratch, "args.pickle"), "rb") as stream:
            result = work(*pickle.load(stream))
        partial = os.path.join(scratch, "result.partial")
        with os.fdopen(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w") as stream:
            json.dump(result, stream)
        # Complete or absent: a child killed while writing leaves only the partial file.
        os.replace(partial, os.path.join(scratch, "result.json"))
    except BaseException:
        # Reported before the session ends, which would otherwise swallow it.
        traceback.print_exc()
    finally:
        # Done or failed: end the whole session, this process, the watcher and anything a scanner left.
        os.killpg(0, signal.SIGKILL)


def _end_session(child):
    """SIGKILL the child's process group, or the child if it has no group yet. Called only while the
    child is not yet reaped, so its process ID cannot belong to anyone else."""
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except OSError:
        with contextlib.suppress(OSError):
            child.kill()
        # The child may have started its session between the two calls; its ID is still held.
        with contextlib.suppress(OSError):
            os.killpg(child.pid, signal.SIGKILL)


def _remove_later(scratch, group, deadline):
    """Have a detached cleaner remove scratch once no live process of the group is left (it gives up
    waiting after 30 s). Started through a shell that exits at once; it is waited for only until the
    deadline, and a shell still starting then is reaped by a later subprocess call."""
    try:
        # A session of its own from the start, so a group kill of the review cannot reach the cleaner.
        shell = subprocess.Popen(["sh", "-c", '"$@" &', "sh", sys.executable, "-I", "-c", CLEANER, scratch, str(group)],
                                 start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        # Nothing can wait for the group: removing now may race a dying scanner, which is the lesser leak.
        shutil.rmtree(scratch, ignore_errors=True)
        return
    with contextlib.suppress(subprocess.TimeoutExpired):
        shell.wait(max(0, deadline - time.monotonic()))


def _rows(rows):
    return isinstance(rows, list) and all(
        isinstance(row, dict) and {"rule", "message", "line"} <= row.keys() <= {"rule", "message", "line", "advisory_summary"}
        and isinstance(row["rule"], str) and isinstance(row["message"], str)
        and (row["line"] is None or type(row["line"]) is int)
        and isinstance(row.get("advisory_summary", ""), str) for row in rows)


def _result(path):
    """The recovery result, if whole, small and of the expected shape. A scanner in the session can
    write to this directory, so the file is checked data: JSON, never pickle, a regular file only (no
    link, FIFO or device), and read no further than RESULT_LIMIT."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        data = stream.read(RESULT_LIMIT + 1)
    if len(data) > RESULT_LIMIT:
        print(f"cursor-review: a scanner recovery result over {RESULT_LIMIT} bytes was not read", file=sys.stderr)
        return None
    value = json.loads(data)
    if value is None:
        return None
    if (not isinstance(value, dict) or not isinstance(value.get("profile"), str)
            or not _rows(value.get("findings")) or not _rows(value.get("baseline"))):
        return None
    return value


def bounded(work, args, deadline):
    """work(*args) in a spawned child process, or None if it has not finished by the absolute deadline.

    The parent only waits for the child to exit, until REAP_SECONDS before the deadline. The child ends
    its own process group when it is done; a child still running at the cutoff has the group killed,
    the scanners and Git commands it started included. The result is read from a JSON file the child
    renamed into place.
    """
    if deadline - REAP_SECONDS - time.monotonic() <= 0:
        return None
    child = scratch = None
    try:
        context = multiprocessing.get_context("spawn")
        scratch = tempfile.mkdtemp(prefix="review-recovery-")
        with open(os.path.join(scratch, "args.pickle"), "wb") as stream:
            pickle.dump(args, stream)
        child = context.Process(target=_bounded_child, daemon=True,
                                args=(work, scratch, os.getpid(), deadline))
        child.start()
        child.join(max(0, deadline - REAP_SECONDS - time.monotonic()))
        if child.exitcode is None:
            _end_session(child)
            # Bounded by the deadline itself, so reading a small file is all that follows it.
            child.join(max(0, min(REAP_SECONDS, deadline - CLEANUP_SECONDS - time.monotonic())))
        return _result(os.path.join(scratch, "result.json"))
    except (OSError, ValueError, TypeError, pickle.PickleError, AttributeError, RecursionError, AssertionError):
        # AssertionError: multiprocessing refuses to start a child from a daemonic process.
        return None
    finally:
        # Also on an interrupt, even one that came while the child was starting.
        started = child is not None and child.pid is not None
        if started and child.exitcode is None:
            _end_session(child)
            # Reaped if possible, so the group the cleaner waits on can empty; never past the deadline.
            child.join(max(0, deadline - CLEANUP_SECONDS - time.monotonic()))
        if scratch is not None:
            if started:
                _remove_later(scratch, child.pid, deadline)
            else:
                shutil.rmtree(scratch, ignore_errors=True)


def compare_base(checks, files, head_root, base_root, base, cache, deadline, *, head=""):
    """Compare diagnostic inventories from identical scanner profiles, preserving all head evidence.

    Profiled local scans are compared first, each with one base scan while the deadline has time left.
    Then recoveries, each in a child process ended at its limit (see bounded): a local head scan without
    a profile has its head and base rescanned, within RECOVERY_SECONDS; then a head whose profile moved
    before its base scan (an advisory refresh in between) has only the head rescanned against that base
    scan, with what is left of the deadline. A recovery that does not finish, or loses a head
    occurrence, leaves the head's findings unchanged with the baseline unavailable.
    """
    files = {file.path: file for file in files}
    recoveries = []
    for (tool, path), check in sorted(checks.items()):
        if check["state"] != "complete" or not check["findings"]:
            continue
        check["comparison"] = "unavailable"
        file = files[path]
        if not base:
            continue
        # A copy is a new path: its source still exists, so its findings are new occurrences.
        copied = file.status in ("copied", "C")
        old_path = path if copied else file.previous or path
        if not safe_path(old_path) or (not file.previous and file.status in ("renamed", "R")):
            continue
        for root in dict.fromkeys((base_root, head_root)):
            try:
                # A tree lookup is cheap: an added, copied or renamed-in file is still classified after
                # the deadline. Only a base scan needs the remaining budget.
                entry = git(root, "ls-tree", "-z", "--full-tree", base, "--", old_path,
                            timeout=max(2, deadline - time.monotonic()))
                break
            except READ_ERRORS:
                continue
        else:
            continue
        if not entry and ((file.status in ("added", "A") and not file.previous) or copied):
            baseline = []
        elif entry.startswith((b"100644 blob ", b"100755 blob ")) and file.previous and tool_for(old_path) != tool:
            # Renamed into this scanner's scope from a path it does not check: nothing was reported before.
            baseline = []
        elif entry and not entry.startswith((b"100644 blob ", b"100755 blob ")) and check["source"] == "local":
            # A symlink, submodule or directory on base, at this path or renamed from another: the local
            # scanners refuse anything but a regular file, so nothing was reported there before.
            baseline = []
        elif entry.startswith((b"100644 blob ", b"100755 blob ")) and tool_for(old_path) == tool and check["source"] == "local":
            if not check.get("profile"):
                # Only when a profile could be reached at all, and only while there is time: the probe
                # reads no file contents, but it does touch the advisory store.
                if head and deadline - time.monotonic() > 0 and scan_cache.reachable(tool, cache):
                    recoveries.append((tool, path, check, file, old_path, root, None))
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                continue
            before = local(root, base, tool, old_path, cache, timeout=min(90, remaining), offline=True)
            if before["state"] != "complete":
                continue
            if before.get("profile") != check["profile"]:
                # A base scan without a profile cannot be matched however often it runs.
                if head and before.get("profile"):
                    # The base is done: the recovery rescans only the head, if its snapshot matches.
                    recoveries.append((tool, path, check, file, old_path, root, before))
                continue
            baseline = before["findings"]
        else:
            # A CI artifact attests the head, but does not identify its rule set or advisory DB.
            continue
        label(tool, file, check, baseline)
    # Capped recoveries first: a head-only one may use all that is left of the budget.
    for tool, path, check, file, old_path, root, base_scan in sorted(recoveries, key=lambda r: r[6] is not None):
        # With the base scan done, the head rescan may use what is left of the review's budget.
        limit = deadline if base_scan else min(deadline, time.monotonic() + RECOVERY_SECONDS)
        result = bounded(recover, (head_root, head, root, base, tool, path, old_path, cache, check["findings"],
                                   base_scan), limit)
        # Checked here too: the result file is data a process in the recovery session could rewrite.
        if result is None or (Counter((r["rule"], r["message"], r["line"]) for r in check["findings"])
                              - Counter((r["rule"], r["message"], r["line"]) for r in result["findings"])):
            continue
        check["findings"], check["profile"] = result["findings"], result["profile"]
        label(tool, file, check, result["baseline"])


def label(tool, file, check, baseline):
    """Mark each head finding against the baseline and the comparison complete."""
    def identity(row):
        # An advisory affecting the same dependency before and after a version bump is already present.
        message = row["message"].rsplit(" ", 1)[0] if tool == "osv-scanner" else row["message"]
        return row["rule"], message

    pending = located(file, baseline, check["findings"], identity)
    by_issue = Counter(identity(r) for r in baseline if pending is None or id(r) in pending)
    head_counts = Counter(identity(r) for r in check["findings"] if "change" not in r)
    for row in check["findings"]:
        if "change" in row:
            continue
        issue = identity(row)
        if issue not in by_issue:
            row["change"] = "introduced"
        elif head_counts[issue] > by_issue[issue]:
            # At least one extra occurrence, but line numbers alone cannot identify it.
            row["change"] = "increased count"
        else:
            row["change"] = "also reported on base"
    check["comparison"] = "complete"


def located(file, baseline, rows, identity):
    """Pair head and base occurrences that the patch keeps on the same line or edits in place.

    A line the patch leaves unchanged pairs with its base line. An edited line pairs within its change
    region: the removed and added lines between two context lines. Paired head rows are marked as also
    reported on base. Returns the ids of the base rows left to compare by count: only those without a
    line. A line-anchored base occurrence the head does not report at the mapped line was fixed, and does
    not account for one elsewhere. None when the patch cannot map lines; then every row is counted.
    """
    for row in rows:
        row.pop("change", None)
    if not file.patch or file.absent:
        return None
    try:
        patch = hunks(file)
        removed, added, region = {}, {}, 0
        for hunk in patch:
            region += 1
            for line in hunk:
                if line.is_context:
                    region += 1
                elif line.is_removed:
                    removed[line.source_line_no] = region
                elif line.is_added:
                    added[line.target_line_no] = region
        places, edited = defaultdict(list), defaultdict(list)
        for row in baseline:
            if type(row["line"]) is int:
                if row["line"] in removed:
                    edited[removed[row["line"]], identity(row)].append(row)
                else:
                    places[row["line"], identity(row)].append(row)
        paired = set()
        for row in rows:
            if type(row["line"]) is not int or row["line"] < 1:
                continue
            if row["line"] in added:
                candidates = edited[added[row["line"]], identity(row)]
            else:
                candidates = places[base_line(patch, row["line"]), identity(row)]
            if candidates:
                paired.add(id(candidates.pop(0)))
                row["change"] = "also reported on base"
    except (ReviewError, ValueError, TypeError, AttributeError, IndexError):
        for row in rows:
            row.pop("change", None)
        return None
    return {id(row) for row in baseline if id(row) not in paired and type(row["line"]) is not int}


def model_checks(checks):
    """Only local, introduced, line-anchored rule IDs; pack() applies the final shown-line mask."""
    findings = []
    for (tool, path), check in sorted(checks.items()):
        if check["source"] != "local" or check.get("comparison") != "complete":
            continue
        for row in check["findings"]:
            if (row.get("change") == "introduced" and type(row["line"]) is int and row["line"] > 0
                    and re.fullmatch(r"[A-Za-z0-9_./-]{1,80}", row["rule"]) and not withheld(row["rule"])):
                findings.append(dict(path=path, line=row["line"], rule=row["rule"],
                                     message=f"{tool} reports this rule on the head only; check its impact."))
    return [{"findings": findings}] if findings else []


def fence(value, limit=None):
    """Quote attacker-influenced text as code so Markdown and @mentions stay literal."""
    text = " ".join(str(value).splitlines())
    if limit:
        text = text[:limit]
    if not text:
        return ""
    marks = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    return f"{marks} {text} {marks}"


# The personal-data shapes Assay's forge library refuses (personaldata.go): an e-mail address and a
# telephone number in international shape. Its allow-list is not mirrored, so this errs toward leaving out.
REFUSED_SHAPES = re.compile(r"[A-Za-z0-9._%+\[\]-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|\+[0-9](?:[ .()-]?[0-9]){5,20}")


def withheld(text):
    """Whether text holds what the forge helper refuses to publish.

    A configured withheld identifier or private repository (refused on an internal or public project),
    or a personal-data shape (refused everywhere). A description holding one would make the helper refuse
    the whole comment, so the description is left out instead.
    """
    names = [*os.getenv("REVIEW_WITHHELD_IDENTIFIERS", "").split(","),
             *os.getenv("REVIEW_PRIVATE_REPOSITORIES", "").split(",")]
    lowered = text.lower()
    return bool(REFUSED_SHAPES.search(text)) or any(name.strip() and name.strip().lower() in lowered for name in names)


def with_description(finding, text):
    """An advisory row with its description in the room the row cap leaves, cut visibly if it must be.

    The advisory ID, package and version come first and are never shortened for the description.
    """
    room = ROW_LIMIT - len(finding) - len(" — ")
    if not text or room < 2 or withheld(text):
        return finding
    if len(text) > room:
        text = text[:room - 1].rstrip() + "…"
    return f"{finding} — {text}"


def summary(checks):
    lines = ["Static checks"]
    introduced, introduced_advisories, unavailable, advisories, findings = [], [], [], [], []
    new = ("introduced", "increased count")
    for check in checks:
        label = f"{check['tool']} ({check['source']})"
        if check["state"] != "complete":
            unavailable.append(f"{label} {check['path']} — could not check: {check['reason']}")
        for row in check["findings"]:
            location = check["path"] + (f":{row['line']}" if row["line"] else "")
            change = row.get("change") or ("baseline unavailable" if check.get("comparison") == "unavailable" else "")
            scope = f" [{change}]" if change else ""
            finding = f"{label}{scope} {location} — {row['rule']} {row['message']}"
            if check["tool"] == "osv-scanner":
                group = introduced_advisories if row.get("change") in new else advisories
                group.append(with_description(finding, row.get("advisory_summary")))
            elif row.get("change") in new:
                introduced.append(finding)
            else:
                findings.append(finding)
    for tool in TOOLS:
        group = [c for c in checks if c["tool"] == tool]
        if group:
            ci = sum(c["source"] == "ci" for c in group)
            count = sum(len(c["findings"]) for c in group)
            incomplete = sum(c["state"] != "complete" for c in group)
            lines.append(f"- {tool}: {ci} CI, {len(group)-ci} local, {count} findings, {incomplete} incomplete.")
    # Dependency advisories come before lint, as without a baseline; rows the head adds lead each group.
    entries = unavailable + introduced_advisories + advisories + introduced + findings
    for finding in entries[:30]:
        lines.append(f"- {fence(finding, ROW_LIMIT)}")
    if len(entries) > 30:
        lines.append(f"{len(entries)-30} additional entries omitted.")
    return lines
