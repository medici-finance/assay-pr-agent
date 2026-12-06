"""Native scanner summaries and opt-in, anchored rule IDs for Regular."""
from collections import Counter, defaultdict, deque
import atexit
import contextlib
import ctypes
import json
import multiprocessing
import multiprocessing.util  # Registers multiprocessing's exit handler now: see _await_finishing.
import os
from pathlib import Path, PurePosixPath
import pickle
import re
import secrets
import select
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unicodedata
from urllib.parse import unquote, urlsplit
import zipfile
import zlib

import httpx

from . import scan_cache
from .more_findings import plural
from .artifacts import LIMIT, fetch_report
from .source import ReviewError, base_line, child_env, git, hunks

TOOLS = ("hadolint", "zizmor", "osv-scanner")
# The opt-in type check of a Python project takes a whole tree, not one file: it is not of TOOLS.
TY_TOOL = "ty"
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


# Seconds a recovery of both revisions (see _Lane) may take with no base scan beside it, within the deadline.
RECOVERY_SECONDS = 30
# Seconds between two looks at whether a recovery was told to end, as when the review is interrupted.
POLL_SECONDS = 0.05
# Seconds a comparison that is abandoned waits for its running recovery to end its process group.
STOP_SECONDS = 0.5
# Seconds a reviewer that exits waits, in all, for a recovery still being ended and for the removals of
# recovery directories still running.
EXIT_SECONDS = 2
# Seconds reserved before a deadline to kill a recovery's group and reap its process.
REAP_SECONDS = 0.25
# Seconds a recovery's own process takes at most to reap its killed group before it exits.
GROUP_SECONDS = 2
# Seconds reserved, before that, for checking a result that arrived just in time.
PARSE_SECONDS = 0.25
# Of that, what is kept back for returning on time once the child is reaped.
REAP_MARGIN = 0.05
# Largest recovery result read back, in bytes of JSON.
RESULT_LIMIT = 8 * 1024 * 1024
# Most memory, as _size estimates it, of the recovery results a comparison holds before the reviewer takes
# them. Past it, a further result is refused and its baseline stays unavailable; the first is always kept.
RESULT_BACKLOG = RESULT_LIMIT
# What a decoded row costs beyond its strings, which _size counts on their own: its dict and line number.
ROW_BYTES = 260


def recover(head_root, head, base_root, base, tool, path, old_path, cache, base_profile=None):
    """Scan the head again offline, and the base unless base_profile is the rescan's own profile.

    Runs in a child process. Returns the head findings, their profile and the baseline (None when the
    caller's base scan of base_profile stands), or None. The caller checks that every head occurrence
    is kept.
    """
    # Probed here, in the bounded child: a profile that cannot be reached ends the recovery at once.
    if not scan_cache.reachable(tool, cache):
        return None
    again = local(head_root, head, tool, path, cache, offline=True)
    if again["state"] != "complete" or not again.get("profile"):
        return None
    if base_profile and base_profile == again["profile"]:
        return {"findings": again["findings"], "profile": again["profile"], "baseline": None}
    # No base scan, or one of another snapshot (the archive moved again): scan the base here as well.
    before = local(base_root, base, tool, old_path, cache, offline=True)
    if before["state"] != "complete" or before.get("profile") != again["profile"]:
        return None
    return {"findings": again["findings"], "profile": again["profile"], "baseline": before["findings"]}


def _group_running(group):
    """Whether a live process is left in the group. Zombies, which a PID 1 that does not reap may keep,
    write nothing: where /proc exists they do not count."""
    if os.path.isdir("/proc/self"):
        for entry in os.listdir("/proc"):
            try:
                with open("/proc/%s/stat" % entry) as stream:
                    fields = stream.read().rsplit(")", 1)[1].split()
            except (OSError, ValueError, IndexError):
                continue
            if fields[2] == str(group) and fields[0] != "Z":
                return True
        return False
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _remove_after_group(scratch, group):
    end = time.monotonic() + 10
    while _group_running(group) and time.monotonic() < end:
        time.sleep(0.05)
    shutil.rmtree(scratch, ignore_errors=True)


def _reap_group(group, deadline):
    """Reap this process's children in a killed group until none is left, or the deadline."""
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            pid, _ = os.waitpid(-group, os.WNOHANG)
        except ChildProcessError:
            return
        if not pid:
            time.sleep(min(0.01, remaining))


# Set in the recovery's own process once it has killed its group and only reaps it. A plain flag, not a
# threading.Event: it is read in signal handlers, which must never wait for a lock the code they
# interrupted holds.
_ending = False


def _end_group(group):
    """SIGKILL the recovery's group and exit. Its worker, a member, dies here. The recovery's own process
    is outside the group: it then reaps the group, GROUP_SECONDS at most, so that no zombie is left to
    a PID 1 that does not reap, and exits."""
    global _ending
    # The limit no longer applies, however the ending started: the reaping has its own bound and is not
    # cut short by it.
    with contextlib.suppress(Exception):
        signal.setitimer(signal.ITIMER_REAL, 0)
    with contextlib.suppress(OSError):
        os.killpg(group, signal.SIGKILL)
    _ending = True  # Only after the kill: a signal before it starts the ending over, and so still kills.
    _reap_group(group, time.monotonic() + GROUP_SECONDS)
    os._exit(1)


def _hand_over(scratch, group, held=()):
    """Fork a helper outside the group that removes the scratch directory once the group is gone, and
    wait for it to be out of the group, 1 s at most. The helper closes the descriptors in held."""
    with contextlib.suppress(OSError):
        ready, told = os.pipe()
        if os.fork() == 0:
            try:
                os.setsid()
                os.write(told, b"x")  # Out of the group: a kill of the group cannot reach it now.
                # Nor the reviewer's output: a supervisor that reads it to its end must not wait for this
                # helper.
                with contextlib.suppress(OSError):
                    null = os.open(os.devnull, os.O_RDWR)
                    for fd in (0, 1, 2):
                        os.dup2(null, fd)
                    if null > 2:
                        os.close(null)
                # Not the result pipe: the reviewer must see it close when the recovery ends, not when
                # this helper does. Only the named descriptors, which takes no time whatever the limit.
                for fd in held:
                    if fd != told:
                        with contextlib.suppress(OSError):
                            os.close(fd)
                _remove_after_group(scratch, group)
            finally:
                os._exit(0)
        os.close(told)
        select.select([ready], [], [], 1)
        os.close(ready)


def _abandoned(scratch, group, waited=True, held=()):
    """The reviewer is gone, or the limit passed while scanners may still run: a helper outside the group
    removes the scratch directory once the group is gone, then the group is ended."""
    if _ending:
        # Told again while it reaps a group it has already ended. The directory is handed over, since the
        # reviewer that would remove it may be gone. If someone waits for this process, as a reviewer that
        # exits does after its SIGTERM, it exits at once; if not (the reviewer is gone), the reaping
        # goes on to its own bound.
        try:
            _hand_over(scratch, group, held)
        finally:
            if waited:
                os._exit(1)
        return
    try:
        _hand_over(scratch, group, held)
    finally:
        _end_group(group)


def _watch(parent, scratch, group, held=()):
    """End the recovery as soon as this process's parent is gone."""
    def watch():
        while os.getppid() == parent:
            time.sleep(0.1)
        _abandoned(scratch, group, waited=False, held=held)

    threading.Thread(target=watch, daemon=True).start()


def _subreaper():
    """On Linux, have this process, the recovery's own, adopt the descendants its scanners orphan. It is
    set in no other process: the reviewer adopts nothing, whatever its base scans leave behind."""
    if sys.platform.startswith("linux"):
        with contextlib.suppress(Exception):
            ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER


def _bounded_child(send, work, args, limit, scratch, parent):
    """The recovery's own process. It makes a process group, named by its process ID, for a worker it
    forks and the scanners and Git commands that worker runs, and then leaves the group itself.

    So it outlives the group's end. It ends the group when the worker is done or fails, at its limit, on
    SIGTERM, and as soon as the reviewer is gone, and the reviewer may end the group at any time. Each
    time it reaps what the group leaves, the worker and, as a subreaper on Linux, the orphans of its
    scanners, and exits; the reviewer reaps only this process. At its limit, on SIGTERM and when the
    reviewer is gone, a helper outside the group first takes over the removal of the temporary directory
    (after 10 s at most). The worker ends the group in the same way if this process is gone.
    """
    home = os.getpgrp()
    os.setpgid(0, 0)
    group = os.getpid()
    try:
        _subreaper()
        worker = os.fork()
        if worker == 0:
            _recovery_work(send, work, args, scratch, group)
        # Back to the reviewer's group, at once: a kill of the recovery's group no longer reaches this
        # process. If that fails, or the kill comes before it, this process dies with the group and
        # reaps nothing. So too where the reviewer's group cannot be named (it reads as 0 when its
        # leader is outside this PID namespace): 0 names this process's own group, so the call changes
        # nothing. That is a known limit, not handled: there, ending the group ends this process too, and
        # the worker and the scanners' orphans go to the nearest subreaper or the namespace's PID 1, which
        # may be the reviewer itself and may not reap them. Likewise, a kill of
        # the reviewer's whole group that comes after the worker has exited and before this process ends
        # the group can leave a scanner helper running. Keeping this process out of both groups would
        # need the reviewer to learn the worker's group, which is more code than it saves.
        with contextlib.suppress(OSError):
            os.setpgid(0, home)
        send.close()
        # The reviewer handles its own interrupt, and ends the group; this process then reaps it.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        # SIGTERM too: multiprocessing sends it to a child still alive when the reviewer exits normally.
        for number in (signal.SIGALRM, signal.SIGTERM):
            signal.signal(number, lambda *_: _abandoned(scratch, group))
        signal.setitimer(signal.ITIMER_REAL, max(0.01, limit - time.monotonic()))
        _watch(parent, scratch, group)
        os.waitpid(worker, 0)
    finally:
        # The worker is done, failed or was killed: end whatever a scanner left behind, and reap.
        _end_group(group)


def _recovery_work(send, work, args, scratch, group):
    """The recovery's worker, in the group: it runs work(*args) and writes the result. Its temporary files
    go to an unpredictable directory the reviewer named. It never returns."""
    try:
        _watch(group, scratch, group, (send.fileno(),))  # The group is named by the process ID of the worker's parent.
        os.mkdir(scratch, 0o700)
        os.environ["TMPDIR"] = scratch
        tempfile.tempdir = scratch
        try:
            data = json.dumps(work(*args)).encode()
        except Exception:
            with contextlib.suppress(Exception):
                traceback.print_exc()
            data = b"null"
        # Raw bytes, read by the reviewer with its own deadline; it never waits on a framed message.
        view = memoryview(data)
        while view:
            view = view[os.write(send.fileno(), view):]
    finally:
        # Done or failed: remove scratch and exit; the recovery's own process then ends the group. A
        # scanner helper that outlived a subprocess.run timeout may still write here; the reviewer
        # removes the directory again once the group is gone.
        try:
            with contextlib.suppress(Exception):
                send.close()
            shutil.rmtree(scratch, ignore_errors=True)
        finally:
            os._exit(0)


def _end_session(child):
    """SIGKILL the recovery's process group, or the recovery's own process if there is no such group, not
    yet or no more. Called only while that process is not yet reaped, so its process ID, which names
    the group, cannot belong to anyone else. Outside the group, it survives the kill, reaps the group
    and exits."""
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except OSError:
        with contextlib.suppress(OSError):
            child.kill()
        # The child may have made its group between the two calls; its ID is still held.
        with contextlib.suppress(OSError):
            os.killpg(child.pid, signal.SIGKILL)


def _rows(rows):
    return isinstance(rows, list) and all(
        isinstance(row, dict) and {"rule", "message", "line"} <= row.keys() <= {"rule", "message", "line", "advisory_summary"}
        and isinstance(row["rule"], str) and isinstance(row["message"], str)
        and (row["line"] is None or type(row["line"]) is int)
        and isinstance(row.get("advisory_summary", ""), str) for row in rows)


def _result(data):
    """The recovery result, if small and of the expected shape: JSON, checked, never code."""
    if len(data) > RESULT_LIMIT:
        print(f"cursor-review: a scanner recovery result over {RESULT_LIMIT} bytes was not read", file=sys.stderr)
        return None
    value = json.loads(data)
    if value is None:
        return None  # The recovery found nothing to compare, or failed and said why.
    if (not isinstance(value, dict) or not isinstance(value.get("profile"), str) or not _rows(value.get("findings"))
            or "baseline" not in value or not (value["baseline"] is None or _rows(value["baseline"]))):
        print("cursor-review: a scanner recovery result of an unexpected shape was not used", file=sys.stderr)
        return None
    return value


def _read(fd, deadline, ended=None):
    """Everything written to fd until it closes, or None at the deadline or once ended() says so, which
    is asked every POLL_SECONDS. Reading stops once more than RESULT_LIMIT bytes arrived; the caller
    rejects such a result by its length."""
    os.set_blocking(fd, False)
    chunks, size = [], 0
    # A selector, not select(): it has no limit on the descriptor's number.
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (ended is not None and ended()):
                return None
            if not selector.select(remaining if ended is None else min(remaining, POLL_SECONDS)):
                continue
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
            size += len(chunk)
            if size > RESULT_LIMIT:
                return b"".join(chunks)


# Threads a reviewer that exits waits for, EXIT_SECONDS in all: a lane still ending its recovery, and the
# removals of recovery directories still running.
_FINISHING = set()


def _remove_later(scratch, group):
    """Remove a recovery's directory once its group is gone, on a thread of its own: whoever waits for
    the recovery never waits for the removal."""
    def remove():
        try:
            _remove_after_group(scratch, group)
        finally:
            _FINISHING.discard(threading.current_thread())

    thread = threading.Thread(target=remove, name="scanner-recovery-removal", daemon=True)
    _FINISHING.add(thread)
    try:
        thread.start()
    except RuntimeError:
        # No thread to be had, as when the reviewer is exiting: removed here, after the kill. The caller
        # is the recovery lane, not the reviewer's own thread.
        _FINISHING.discard(thread)
        _remove_after_group(scratch, group)


def _await_finishing():
    """At exit: a lane still ending its recovery and the removals still running get EXIT_SECONDS in all.
    The threads are daemons, so one that is stuck (a group that will not die, a file system that hangs)
    cannot make this wait longer. It runs before multiprocessing's exit handler, which was registered
    first (exit handlers run last in, first out): a lane ends its recovery itself, the whole group, before
    multiprocessing sends SIGTERM to a child still alive and reaps it."""
    end = time.monotonic() + EXIT_SECONDS
    # Looked at again after each wait: a lane that ends its recovery hands its directory to a removal.
    while (threads := list(_FINISHING)) and (remaining := end - time.monotonic()) > 0:
        try:
            threads[0].join(remaining)
        except RuntimeError:
            time.sleep(min(remaining, 0.01))  # Not started yet.


atexit.register(_await_finishing)


def bounded(work, args, deadline, ended=None):
    """work(*args) in a spawned child process, or None; it returns before the absolute deadline, and
    within POLL_SECONDS + REAP_SECONDS of ended() turning true, if that is given.

    Only small arguments go to the child, and its result comes back as raw bytes the caller reads until
    REAP_SECONDS + PARSE_SECONDS before the deadline (no child starts with less time than that left).
    Whatever still runs then is killed: the recovery's process group, which holds its worker and the
    scanners and Git commands that started. The recovery's own process reaps the group and the caller
    reaps that process, and no other. The recovery's directory is removed on another thread (_remove_later).
    """
    cutoff = deadline - REAP_SECONDS - PARSE_SECONDS
    if cutoff - time.monotonic() <= 0:
        return None
    child = receive = send = None
    try:
        # Named here, without touching the disk, so the reviewer can remove it; unpredictable, so no
        # other user of the temporary directory can claim it first.
        scratch = os.path.join(tempfile.gettempdir(), "review-recovery-" + secrets.token_hex(16))
        context = multiprocessing.get_context("spawn")
        receive, send = context.Pipe(duplex=False)
        child = context.Process(target=_bounded_child, daemon=True,
                                # The child's own timer fires at the deadline: a bound for a reviewer that
                                # is alive but late. A reviewer that is gone is seen by its watch thread.
                                args=(send, work, args, deadline, scratch, os.getpid()))
        child.start()
        send.close()
        data = _read(receive.fileno(), cutoff, ended)
        return None if data is None else _result(data)
    except (OSError, ValueError, TypeError, pickle.PickleError, AttributeError, RecursionError, AssertionError):
        # AssertionError: multiprocessing refuses to start a child from a daemonic process.
        return None
    finally:
        # Also on an interrupt, even one that came while the child was starting.
        try:
            if child is not None and child.pid is not None:
                try:
                    # Not yet reaped (returncode is set only by reaping), so the group ID is still held: kill
                    # the group whether the child is running or already dead. The child reaps the group
                    # and exits, and is reaped here: this process adopts and reaps nothing else.
                    if child._popen.returncode is None:
                        _end_session(child)
                    # A stuck process (uninterruptible I/O) holds the caller no longer than REAP_SECONDS.
                    reap = min(deadline - REAP_MARGIN, time.monotonic() + REAP_SECONDS)
                    child.join(max(0, reap - time.monotonic()))
                finally:
                    # Whatever interrupted the kill or the reaping: the directory is never left to nobody.
                    _remove_later(scratch, child.pid)
        finally:
            for end in (receive, send):
                if end is not None:
                    end.close()


def _size(result):
    """What holding a decoded recovery result costs, roughly, in bytes: the size of its strings, which take
    1, 2 or 4 bytes a character by the widest one, and ROW_BYTES a row. The rows were checked by _result:
    their values are strings."""
    if not isinstance(result, dict):
        return 0
    return sum(sum(sys.getsizeof(row.get(key, "")) for key in ("rule", "message", "advisory_summary")) + ROW_BYTES
               for rows in (result.get("findings"), result.get("baseline")) if isinstance(rows, list)
               for row in rows if isinstance(row, dict))


class _Lane:
    """The recoveries of one comparison, beside its base scans.

    One background thread runs them in the order they are handed over, each in a child process of its
    own (see bounded), one at a time: a recovery, once started, is never ended to make room for another.
    The reviewer's own thread hands a recovery over and goes on with its base scans; when those are done
    it takes the results as they come and waits for them until the deadline at most. A result that is
    there by then is still applied, which is labelling and no scan. It runs no step of a recovery, so no
    recovery can hold a base scan up or hold the review past the deadline, and a recovery waits for no
    base scan, only for the recoveries handed over before it. Base scans and recoveries all scan
    offline: neither changes the advisory archive the other reads. What the two do share is the
    machine: one recovery's scanner can run beside one base scan's, and where there is no processor
    to spare for it, each is slowed by the other for as long as both run.

    A recovery of both revisions, for a head without a profile, has RECOVERY_SECONDS, counted from the
    end of the base scans if it started beside them: that long with no base scan beside it. One that
    scans the head alone, for a base scan already made, may run until the deadline. The first kind is
    handed over before any base scan starts (see _base_scans) and so runs first.
    """

    def __init__(self, deadline):
        self.deadline = deadline
        self.state = threading.Condition()
        self.waiting, self.done = deque(), deque()
        self.closed = self.stopped = self.ended = False
        self.failure = self.thread = self.closed_at = None
        self.held = 0  # What the results in done cost (see _size).

    def add(self, job, args):
        """Hand a recovery over: recover(*args), whose result results() yields with job."""
        if self.deadline - time.monotonic() <= 0:
            return
        if self.thread is None:
            thread = threading.Thread(target=self._run, name="scanner-recoveries", daemon=True)
            # A reviewer that exits waits for the lane to end its recovery and hand its directory on.
            _FINISHING.add(thread)
            try:
                thread.start()
                self.thread = thread
            except RuntimeError:
                return  # No thread to be had: the baselines stay unavailable.
            finally:
                # Also on an interrupt, which may or may not have left a thread running: one that never
                # started would be waited for at exit in vain, and one that did has no recovery yet.
                if self.thread is None:
                    _FINISHING.discard(thread)
        # Only a lane that stop() and the exit wait know of is given a recovery to run.
        with self.state:
            self.waiting.append((job, args))
            self.state.notify_all()

    def _run(self):
        try:
            while True:
                with self.state:
                    while not (self.waiting or self.closed or self.stopped):
                        self.state.wait()
                    if self.stopped or not self.waiting:
                        return
                    job, args = self.waiting.popleft()
                result = bounded(recover, args, self.deadline, lambda started=time.monotonic(), args=args: (
                    self.stopped or self._had_its_time(started, args)))
                size = _size(result)
                with self.state:
                    # The results not yet taken are bounded, whatever the number of recoveries: past
                    # RESULT_BACKLOG a result is refused, as one that failed, and its baseline stays
                    # unavailable, which the summary shows. No notice is written, on this thread or any
                    # other: a write to a full stderr has no bound, as late as the interpreter's shutdown.
                    if self.held and self.held + size > RESULT_BACKLOG:
                        result, size = None, 0
                    self.held += size
                    self.done.append((job, result, size))
                    self.state.notify_all()
        except Exception as error:
            # A defect, not a recovery that failed: raised in the reviewer's thread by results().
            with self.state:
                self.failure = error
        finally:
            _FINISHING.discard(threading.current_thread())
            with self.state:
                self.ended = True
                self.state.notify_all()

    def _had_its_time(self, started, args):
        """Whether a recovery of both revisions has had its time: RECOVERY_SECONDS since the later of its
        start and the end of the base scans, less what bounded keeps back before any limit, so the lane
        is free again within RECOVERY_SECONDS. The last argument is the profile of a base scan already
        made: with one, the recovery scans the head alone and has until the deadline."""
        closed_at = self.closed_at
        return (not args[-1] and closed_at is not None and time.monotonic() - max(started, closed_at)
                >= RECOVERY_SECONDS - REAP_SECONDS - PARSE_SECONDS)

    def results(self):
        """The base scans are done: yield each recovery's job and result as it finishes, waiting until
        none is left or the deadline has come; what has finished by then is yielded all the same. A result
        is given away as it is yielded: the lane keeps only those not yet taken, which are the ones that
        finished while the base scans still ran or while an earlier result was being applied. Those are
        bounded by RESULT_BACKLOG."""
        with self.state:
            self.closed_at = time.monotonic()
            self.closed = True
            self.state.notify_all()
        while True:
            with self.state:
                while (not self.done and self.thread is not None and not self.ended
                       and (remaining := self.deadline - time.monotonic()) > 0):
                    self.state.wait(remaining)
                finished = not self.done
                if finished:
                    failure = self.failure
                else:
                    job, result, size = self.done.popleft()
                    self.held -= size
            if not finished:
                yield job, result
                continue
            # What finished before a defect is applied first, as when recoveries ran one after another.
            if failure is not None:
                raise failure
            return

    def stop(self):
        """Start no further recovery and end the one that runs. Waits for that only while the deadline
        has time left, and STOP_SECONDS at most: its child also ends itself, at its limit or once the
        reviewer is gone."""
        with self.state:
            self.stopped = True
            self.state.notify_all()
        if self.thread is not None:
            self.thread.join(max(0, min(STOP_SECONDS, self.deadline - time.monotonic())))


def compare_base(checks, files, head_root, base_root, base, cache, deadline, *, head=""):
    """Compare diagnostic inventories from identical scanner profiles, preserving all head evidence.

    Each profiled local scan is compared with one base scan while the deadline has time left. A local
    head scan without a profile, or one whose profile moved before its base scan (an advisory refresh in
    between), is recovered beside the base scans (see _Lane), in a child process ended at its limit
    (see bounded): the head is rescanned, and the base too unless the base scan already made read the
    same archive. A recovery that does not finish, or loses a head occurrence, leaves the head's findings
    unchanged with the baseline unavailable.
    """
    lane = _Lane(deadline)
    try:
        _base_scans(checks, files, head_root, base_root, base, cache, deadline, head, lane)
        for (tool, file, check, base_scan), result in lane.results():
            # The rescan must keep every head occurrence: it aligns snapshots, it never drops a finding.
            if result is None or (Counter((r["rule"], r["message"], r["line"]) for r in check["findings"])
                                  - Counter((r["rule"], r["message"], r["line"]) for r in result["findings"])):
                continue
            # Reuse the saved base scan only for the very snapshot the rescan read.
            if result["baseline"] is None and base_scan and base_scan["profile"] == result["profile"]:
                baseline = base_scan["findings"]
            else:
                baseline = result["baseline"]
            if baseline is None:
                continue
            check["findings"], check["profile"] = result["findings"], result["profile"]
            label(tool, file, check, baseline)
    finally:
        # However the comparison ends: an interrupt leaves no recovery running.
        lane.stop()


def _base_scans(checks, files, head_root, base_root, base, cache, deadline, head, lane):
    """The reviewer's own pass: classify each check, scan the base of each profiled one, and hand every
    recovery to the lane without waiting for it."""
    files = {file.path: file for file in files}
    # Local heads without a profile first: no base scan is needed to know they must be recovered, so their
    # recoveries, the ones of both revisions, are handed over before any base scan starts.
    for (tool, path), check in sorted(checks.items(), key=lambda item: (
            item[1].get("source") != "local" or bool(item[1].get("profile")), item[0])):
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
                # No base scan can match it: both revisions are recovered beside the base scans that follow,
                # which read the advisory archive offline as the recovery does.
                # Only small arguments go over: paths, revisions and, below, the base scan's profile.
                if head:
                    lane.add((tool, file, check, None), (head_root, head, root, base, tool, path, old_path, cache, None))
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
                    lane.add((tool, file, check, before), (head_root, head, root, base, tool, path, old_path, cache,
                                                           before["profile"]))
                continue
            baseline = before["findings"]
        else:
            # A CI artifact attests the head, but does not identify its rule set or advisory DB.
            continue
        label(tool, file, check, baseline)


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


REDACTED = "[withheld]"


def redact(text, names=()):
    """`text` on one line, as `fence` shows it, with each personal-data shape the forge helper refuses, and
    each of `names` (the identifiers the project's visibility withholds), replaced by `[withheld]`.

    Shapes go first, so a name inside an address (its domain) takes the whole address with it. The address shape
    admits `]` in its local part, so a replacement can end one: shapes are replaced again until none is left,
    also after the names. Each pass takes an `@` or a `+` away, so it ends."""
    def shapes(value):
        while REFUSED_SHAPES.search(value):
            value = REFUSED_SHAPES.sub(REDACTED, value)
        return value

    text = shapes(" ".join(str(text).splitlines()))
    if found := sorted({name.strip() for name in names if name.strip()}, key=len, reverse=True):
        text = shapes(re.sub("|".join(map(re.escape, found)), REDACTED, text, flags=re.IGNORECASE))
    return text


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


# --- ty: the opt-in, project-wide type check of the reviewed head and its patch base -----------------
# Wall time one revision's scan may take, within the review's static-check deadline.
TY_SECONDS = 60
# Largest tree, as the sum of its blobs, that is materialized for a scan, and the most entries (files and
# links alike) it may hold: both are counted as the tree is read, never after it is held.
TY_TREE_LIMIT = 256 * 1024 * 1024
TY_ENTRIES_LIMIT = 20000
# Wall time one Git command that reads a tree may take, within the scan's own budget.
TY_GIT_SECONDS = 30
# Most directories a path may be nested in, the most directories and the most path text, folded for the
# collision check, the reviewer keeps of a tree: what it holds of the tree grows with each. The count
# is of directories, for each costs its two entries whatever the length of its name.
TY_PATH_DEPTH = 64
TY_DIRECTORIES = 50000
TY_PATHS_LIMIT = 16 * 1024 * 1024
# Threads ty may use: a scan takes a fixed share of the reviewer, not every core it finds. ty has no
# option for it; this is the variable its thread pool reads.
TY_THREADS = 2
# The Git the tree is read with.
GIT_PROGRAM = "git"
# Address space ty may have, so a tree of generated code cannot take the reviewer's memory with it: past it
# ty fails to allocate and exits, which is a scan that could not check. Linux enforces it (the image);
# macOS does not accept the limit, where the wall time is the only bound.
TY_MEMORY = 4 * 1024 * 1024 * 1024
# Processor time, all threads together, ty may use: a second clock behind the wall time, for a reviewer
# that cannot watch. The kernel sends SIGXCPU at the soft limit and ends ty by SIGKILL at the hard one a
# second later; so a kill from elsewhere, such as the memory pressure of the reviewer's own cgroup, is
# not mistaken for the clock.
TY_CPU_SECONDS = TY_THREADS * TY_SECONDS
# The hard limit is a second above the clock, so that a scanner that goes on past SIGXCPU is ended
# there and not at a hard limit of the reviewer's own that may be far higher. A reviewer started with
# a hard CPU limit below the bound keeps its own, stricter one: the bound is clamped to it rather than
# refused, as raising a hard limit is what a process may not do.
TY_LIMIT = ("import os, resource, sys\n"
            "try:\n"
            "    cpu = int(sys.argv[2])\n"
            "    hard = resource.getrlimit(resource.RLIMIT_CPU)[1]\n"
            "    soft = min(cpu, hard) if hard != resource.RLIM_INFINITY else cpu\n"
            "    hard = min(hard, soft + 1) if hard != resource.RLIM_INFINITY else soft + 1\n"
            # Clamped to the reviewer's own hard limit, the soft one stays a second below it where it can.
            "    soft = hard - 1 if soft == hard and soft > 0 else soft\n"
            "    resource.setrlimit(resource.RLIMIT_CPU, (soft, hard))\n"
            "except (ValueError, OSError):\n"
            "    # Without the bound the scanner would run on the kernel's clocks alone: refused, and named.\n"
            "    os.write(2, b\"ty: could not bound its processor time\\n\")\n"
            "    os._exit(125)\n"
            "try:\n"
            "    resource.setrlimit(resource.RLIMIT_AS, (int(sys.argv[1]),) * 2)\n"
            "except (ValueError, OSError):\n"
            "    pass  # A kernel without the limit, such as macOS: the clocks are the only bounds there.\n"
            "os.environ.pop(\"LC_CTYPE\", None)  # Python's own locale coercion, not the reviewer's setting.\n"
            "os.execvp(sys.argv[3], sys.argv[3:])")
# Most diagnostics one scan may report; past it the scan is unusable, not a report without end.
TY_FINDINGS_LIMIT = 5000
# A row of ty's concise output, whose path is relative to the working directory the reviewer chose.
TY_LINE = re.compile(r"^(?P<path>.+?):(?P<line>[0-9]+):(?P<column>[0-9]+): "
                     r"(?P<severity>error|warning)\[(?P<rule>[a-z0-9-]+)\] (?P<message>.*)$")
# ty's last line: the count of what it printed, or its word that it found nothing to check.
TY_TRAILER = re.compile(r"^Found ([0-9]+) diagnostics?$")
TY_PASSED = "All checks passed!"
# A notice ty prints before its results, such as that a path holds no Python file: the scan then checked
# nothing, so it is not a pass. Any line that is neither a diagnostic, a notice nor a summary makes the
# scan unusable.
TY_NOTICE = re.compile(r"^WARN ")
TY_SETTINGS = ("root", "python", "python_version", "exclude")


def ty_settings(value):
    """The per-project opt-in, validated: the Python project's root inside the repository, the Python
    environment on the reviewer that ty resolves imports against, the Python version it targets, and
    exclusions. The environment and the version are explicit so both revisions are checked alike."""
    if not isinstance(value, dict) or value.keys() - set(TY_SETTINGS):
        raise ValueError("ty must map ty settings (root, python, python_version, exclude)")
    row = {"root": ".", "python_version": "3.12", "exclude": []}
    row.update(value)
    if not isinstance(row["root"], str) or (row["root"] != "." and not safe_path(row["root"])):
        raise ValueError("ty root must be a repository-relative directory")
    # One argument to ty, spaces and all; only an absolute path of printable characters.
    python = row.get("python")
    if not isinstance(python, str) or not python.startswith("/") or len(python) > 4096 or not python.isprintable():
        raise ValueError("ty python must be an absolute path on the reviewer")
    if not isinstance(row["python_version"], str) or not re.fullmatch(r"3\.(?:[7-9]|1[0-5])", row["python_version"]):
        raise ValueError("ty python_version must be a supported Python version such as 3.12")
    exclude = row["exclude"]
    if (not isinstance(exclude, list) or len(exclude) > 50
            or any(not isinstance(pattern, str) or not pattern or len(pattern) > 255 or not pattern.isprintable()
                   or ".." in pattern.split("/") for pattern in exclude)):
        raise ValueError("ty exclude must list short glob patterns without a .. path")
    return row


class _Refused(Exception):
    """A scan that cannot run, carrying the reason the report shows: the reviewer's own words."""


def _end_scan(proc):
    """Kill the scanner's whole process group, started for it alone, and reap the scanner."""
    with contextlib.suppress(OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        proc.kill()
    proc.wait()


class _Bytes:
    """A process's stdout read in pieces under a deadline: each read waits no longer than the deadline,
    what is read is counted against a limit, and a stream that ends early or a record too long to be one
    is refused. Nothing it reads is held past the record being parsed."""

    def __init__(self, proc, deadline, limit, overflow):
        self.proc, self.deadline, self.limit, self.overflow = proc, deadline, limit, overflow
        self.total, self.pending, self.eof = 0, b"", False
        self.ready = selectors.DefaultSelector()
        self.ready.register(proc.stdout, selectors.EVENT_READ)

    def close(self):
        self.ready.close()
        with contextlib.suppress(OSError):
            self.proc.stdout.close()

    def more(self):
        """Read one piece; False once the stream ended."""
        if self.eof:
            return False
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or not self.ready.select(remaining):
            raise _Refused("timed out")
        chunk = os.read(self.proc.stdout.fileno(), 65536)
        if not chunk:
            self.eof = True
            return False
        self.total += len(chunk)
        if self.total > self.limit:
            raise _Refused(self.overflow)
        self.pending += chunk
        return True

    def until(self, separator, cap):
        """The bytes up to the next `separator`, which is consumed; refused past `cap`, and None at the end
        of the stream, which may only fall between records."""
        while (found := self.pending.find(separator)) < 0:
            if len(self.pending) > cap:
                raise _Refused("unusable source tree")
            if not self.more():
                if self.pending:
                    raise _Refused("source unavailable")
                return None
        if found > cap:
            raise _Refused("unusable source tree")
        record, self.pending = self.pending[:found], self.pending[found + len(separator):]
        return record

    def take(self, size, sink):
        """Write the next `size` bytes to `sink` as they come."""
        while size:
            if not self.pending and not self.more():
                raise _Refused("source unavailable")
            chunk, self.pending = self.pending[:size], self.pending[min(size, len(self.pending)):]
            sink.write(chunk)
            size -= len(chunk)

    def rest(self):
        """Everything to the end of the stream, which must come before the deadline."""
        parts = [self.pending]
        self.pending = b""
        while self.more():
            parts.append(self.pending)
            self.pending = b""
        return b"".join(parts)


def _feed(stdin, lines):
    """Hand git the object IDs it is asked for, from a thread of its own: git's output is read meanwhile."""
    try:
        for line in lines:
            stdin.write(line)
        stdin.close()
    except (OSError, ValueError):
        pass  # The read ended the command: nothing more is asked of it.


@contextlib.contextmanager
def _git(root, arguments, deadline, feed=None):
    """One Git command of a materialization, its stdout a _Bytes under the deadline. It runs in a process
    group of its own, ended whichever way the step ends; it must have exited well by the deadline. A
    partial clone's missing object is not fetched: where Git knows the variable, the command fails."""
    deadline = min(deadline, time.monotonic() + TY_GIT_SECONDS)
    if deadline <= time.monotonic():
        raise _Refused("static check time budget exhausted")
    try:
        proc = subprocess.Popen([GIT_PROGRAM, "--literal-pathspecs", "--no-replace-objects", "-C", str(root), *arguments],
                                env=dict(child_env(), GIT_NO_LAZY_FETCH="1"),
                                stdin=subprocess.PIPE if feed else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        raise _Refused("source unavailable") from None
    writer = None
    try:
        if feed:
            writer = threading.Thread(target=_feed, args=(proc.stdin, feed), daemon=True)
            writer.start()
        out = _Bytes(proc, deadline, TY_TREE_LIMIT + 4 * 1024 * 1024, "source tree exceeds size limit")
        try:
            yield out
        finally:
            out.close()
        try:
            status = proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise _Refused("timed out") from None
        if status:
            raise _Refused("source unavailable")
    finally:
        if proc.poll() is None:
            _end_scan(proc)
        if writer is not None:
            writer.join(timeout=5)
            if proc.stdin is not None:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
                proc.stdin = None


def _materialize(root, revision, tree, deadline):
    """The exact tree of `revision` under `tree`, read-only and without links, from Git's object store
    alone: `ls-tree -l` lists the commit's entries with their sizes and `cat-file --batch` streams each
    blob, so no attribute of the repository (`export-ignore`, `export-subst`, filters), no working tree and
    no link is consulted. Both are read in pieces under the deadline, and the entries, the bytes and the
    paths, directories and bytes are bounded as they come: the size is known from the listing before a byte is written. Returns {path: blob id} of the files written. The read-only bits are undone by
    the removal of the directory the tree is in (tempfile's own, from Python 3.12)."""
    entries, files, directories, walked, counted, total, sizes, held = [], set(), {}, {}, 0, 0, {}, 0
    with _git(root, ["ls-tree", "-z", "-r", "-l", "--full-tree", revision], deadline) as out:
        while (record := out.until(b"\0", 4196)) is not None:
            counted += 1
            if counted > TY_ENTRIES_LIMIT:
                raise _Refused("source tree has too many entries")
            meta, _, path = record.partition(b"\t")
            fields = meta.split()
            if len(fields) != 4:
                raise _Refused("source unavailable")
            mode, kind, oid, size = fields
            # A link is followed by nothing, out of the tree or in it; a submodule is not here. Neither is materialized.
            if mode in (b"120000", b"160000"):
                continue
            # A regular file is 100644 or 100755, and ls-tree prints a file's mode in that form. Should any
            # other mode come for a blob, the file is refused rather than left out of the check.
            if kind != b"blob" or mode not in (b"100644", b"100755"):
                raise _Refused("source tree has an unusable path")
            # Known from the listing, the size is refused before a byte of the tree is written. An object a
            # partial clone lacks has none (`-`): it is not fetched, so the tree cannot be read.
            if not size.isdigit():
                raise _Refused("source unavailable")
            total += int(size)
            if total > TY_TREE_LIMIT:
                raise _Refused("source tree exceeds size limit")
            sizes[oid] = int(size)
            try:
                name = path.decode("utf-8")
            except UnicodeDecodeError:
                raise _Refused("source tree has an unusable path") from None
            parts = name.split("/")
            if not safe_path(name) or len(parts) > TY_PATH_DEPTH or any(part.lower() == ".git" for part in parts):
                raise _Refused("source tree has an unusable path")
            # On a file system that ignores case or Unicode form, two names are one file and two spellings
            # of a directory are one directory: refuse rather than let a later blob overwrite an earlier
            # one, a directory be written where a file is, or two directories be checked as one. What is
            # kept is each directory's folded name to its first spelling, bounded as it comes. A prefix
            # compared since the last directory was added was compared with every directory there is and
            # is not folded again; any other is, for a spelling of it may have arrived in between.
            full = unicodedata.normalize("NFC", name).casefold()
            if full in files or full in directories:
                raise _Refused("source tree has an unusable path")
            prefix = ""
            for part in parts[:-1]:
                prefix = f"{prefix}/{part}" if prefix else part
                if walked.get(prefix) == len(directories):
                    continue
                folded = unicodedata.normalize("NFC", prefix).casefold()
                if folded in directories:
                    if directories[folded] != prefix:
                        raise _Refused("source tree has an unusable path")
                elif folded in files:
                    raise _Refused("source tree has an unusable path")
                else:
                    directories[folded] = prefix
                    if len(directories) > TY_DIRECTORIES:
                        raise _Refused("source tree has too many directories")
                    held += len(folded)
                walked[prefix] = len(directories)
            files.add(full)
            held += len(full)
            if held > TY_PATHS_LIMIT:
                raise _Refused("source tree has too many directories")
            entries.append((oid, mode == b"100755", name))
    tree.mkdir()
    if entries:
        with _git(root, ["cat-file", "--batch"], deadline, feed=[oid + b"\n" for oid, _, _ in entries]) as out:
            for oid, executable, name in entries:
                header = out.until(b"\n", 4096)
                if header is None:
                    raise _Refused("source unavailable")
                header = header.split()
                if len(header) != 3 or header[0] != oid or header[1] != b"blob" or not header[2].isdigit():
                    raise _Refused("source unavailable")
                # The streamed blob is the listed one; so the bytes read stay within what was counted.
                if int(header[2]) != sizes[oid]:
                    raise _Refused("source unavailable")
                target = tree.joinpath(*name.split("/"))
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(target, "wb") as sink:
                    out.take(int(header[2]), sink)
                if out.until(b"\n", 1) != b"":
                    raise _Refused("source unavailable")
                os.chmod(target, 0o555 if executable else 0o444)
            out.rest()
    for base, directories, names in os.walk(tree):
        os.chmod(base, 0o555)
    return {name: oid.decode("ascii") for oid, _, name in entries}


def ty_scan(root, revision, settings, *, timeout):
    """ty over the whole tree of `revision`, under `settings` (see ty_settings), within `timeout` seconds
    of wall time, the materialization of the tree included.

    The tree is materialized from Git into a private scratch directory (see _materialize), and ty runs
    there with an environment of only `PATH`, `HOME` and `TMPDIR`, which point into that directory, and
    `RAYON_NUM_THREADS`, which caps its threads: no forge or model credential, no other setting of the
    reviewer. It resolves imports against the reviewer-side Python environment the project names, for the
    Python version it names. Its configuration comes from outside the tree, the operator's REVIEW_TY_CONFIG
    or the reviewer's own minimal file, and is always passed as --config-file, so no `[tool.ty]` table or
    `ty.toml` that the change supplies is read; nor are its ignore files. The scan is bounded in time, in
    memory (TY_MEMORY of address space, set by a wrapper that then becomes ty), in the size of its report
    and in the diagnostics it may list.

    Returns {"state": "complete", "findings": {path: [rows]}} keyed by repository-relative path, with
    "blobs", {path: blob id} of the files ty saw, or {"state": "could-not-check", "reason": ...}.
    """
    settings = ty_settings(settings)
    result = {"state": "could-not-check", "findings": {}}
    try:
        program = scan_cache.executable(TY_TOOL)
        if not program:
            raise _Refused("scanner unavailable")
        if not os.path.exists(settings["python"]):
            result["reason"] = "Python environment unavailable"
            return result
        try:
            config = scan_cache.ty_config()
        except OSError:
            result["reason"] = "REVIEW_TY_CONFIG is unreadable or over 64 KiB"
            return result
        end = time.monotonic() + timeout
        prefix = "" if settings["root"] == "." else settings["root"] + "/"
        with tempfile.TemporaryDirectory(prefix="review-ty-") as tmp:
            home = Path(tmp).resolve()
            (home / "tmp").mkdir()
            tree = home / "src"
            blobs = _materialize(root, revision, tree, end)
            if end <= time.monotonic():
                raise _Refused("static check time budget exhausted")
            if config is None:
                config = f'[environment]\npython-version = "{settings["python_version"]}"\n'.encode()
            (home / "ty.toml").write_bytes(config)
            argv = [program, "check", "--project", str(tree / prefix), "--python", settings["python"],
                    "--python-version", settings["python_version"], "--config-file", str(home / "ty.toml"),
                    "--output-format", "concise", "--no-progress", "--color", "never", "--no-respect-ignore-files"]
            for pattern in settings["exclude"]:
                argv.extend(["--exclude", pattern])
            env = {"PATH": os.environ["PATH"], "HOME": tmp, "TMPDIR": str(home / "tmp"),
                   "RAYON_NUM_THREADS": str(TY_THREADS)}
            # ty's notices, such as that there is no Python file to check, are on stderr: both streams are
            # read, as one, so a notice is seen; a line of either stream that is neither a diagnostic, a
            # notice nor a summary makes the scan unusable.
            argv = [sys.executable, "-I", "-c", TY_LIMIT, str(TY_MEMORY), str(TY_CPU_SECONDS), argv[0], *argv[1:]]
            proc = subprocess.Popen(argv, cwd=tree, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, start_new_session=True)
            try:
                out = _Bytes(proc, end, LIMIT, "report exceeds size limit")
                try:
                    report = out.rest().decode("utf-8", "replace")
                    proc.wait(timeout=max(0, end - time.monotonic()))
                except subprocess.TimeoutExpired:
                    raise _Refused("timed out") from None
                finally:
                    out.close()
                if proc.returncode == 125:
                    raise _Refused("could not bound the scanner")
                # The kernel's processor-time clock: SIGXCPU at the soft limit, which ends ty. A SIGKILL is
                # something else, such as memory pressure in the reviewer's own cgroup, and is not blamed
                # on the clock.
                if proc.returncode == -signal.SIGXCPU:
                    raise _Refused("scanner exceeded its processor time")
                if proc.returncode == -signal.SIGKILL:
                    raise _Refused("scanner was killed")
                if proc.returncode not in (0, 1):
                    raise _Refused(f"scanner exited with status {proc.returncode}")
            finally:
                if proc.poll() is None:
                    _end_scan(proc)
    except (*READ_ERRORS, _Refused, MemoryError) as error:
        # A defect, an unreadable source or a failed Git command says no more than that it failed.
        result["reason"] = str(error) if isinstance(error, _Refused) else "source unavailable or scanner failed"
        return result
    notices = []
    findings, count, trailer = defaultdict(list), 0, None
    try:
        for line in report.splitlines():
            if not line.strip():
                continue
            if TY_NOTICE.match(line):
                notices.append(line)
                continue
            if line == TY_PASSED:
                trailer = 0
                continue
            if (counted := TY_TRAILER.match(line)):
                trailer = int(counted[1])
                continue
            match = TY_LINE.match(line)
            # Paths are relative to the working directory, so to the repository: the root is kept.
            if not match or not match["path"].startswith(prefix) or not safe_path(path := match["path"]):
                raise ValueError("Unusable scanner output")
            count += 1
            if count > TY_FINDINGS_LIMIT:
                raise ValueError("Too many diagnostics")
            findings[path].append({"rule": match["rule"], "line": int(match["line"]),
                                   "column": int(match["column"]),
                                   "message": f'{match["severity"]}: {match["message"]}'})
        # ty ends every report with its count, or with its word that it found nothing: without either, the
        # report is not ty's, whatever exited in its place with status 0 or 1.
        if trailer is None:
            raise ValueError("Unusable scanner output")
        if trailer != count:
            raise ValueError("Diagnostic count disagrees with the report")
    except (ValueError, TypeError, AttributeError, IndexError):
        return {"state": "could-not-check", "reason": "unusable scan", "findings": {}}
    # A notice is ty's word that it could not check what was asked, such as a root without a Python file.
    if notices:
        return {"state": "could-not-check", "reason": f"scanner notice: {notices[0][5:].strip()[:200]}", "findings": {}}
    return {"state": "complete", "findings": dict(findings), "blobs": blobs}


class _Unchanged:
    """What label() needs of a file outside the change: no patch, so its rows are compared by count."""
    patch = None
    absent = False
    previous = ""


def _placed(check, baseline):
    """Mark each head row of a file whose blob is the base's, so of the same lines on both revisions: a
    diagnostic the base reports on its line and column is the base's, and any other is introduced. A count
    cannot tell one diagnostic from another of the same rule and message, so one fixed here and another
    added there would pass as the base's; here the position can."""
    old = Counter((row["rule"], row["message"], row["line"], row["column"]) for row in baseline)
    for row in check["findings"]:
        key = row["rule"], row["message"], row["line"], row["column"]
        if old[key]:
            old[key] -= 1
            row["change"] = "also reported on base"
        else:
            row["change"] = "introduced"
    check["comparison"] = "complete"


def ty_unrun(settings):
    """The row of an opt-in that was asked for by name and has nothing to check: the change has no Python
    file. Not a pass, and named, where a project's own opt-in on such a change adds no row at all."""
    return {"tool": TY_TOOL, "path": settings["root"], "source": "local", "state": "could-not-check", "findings": [],
            "reason": "the change has no Python file"}


def ty_checks(root, head, base_root, base, settings, files, deadline):
    """The ty checks of one review: the head's tree, and the patch base's under the same settings.

    Each file with a diagnostic the base does not explain is one check, labelled against the base as
    the other scanners' are: a diagnostic in an unchanged caller of a changed signature is introduced,
    and one on both revisions is the base's, left out as a whole project has many of them. A file the
    change leaves as the base has it is compared line by line. A scan that cannot run is one
    could-not-check check for the project root. A base that cannot be scanned keeps only the diagnostics
    in the files the change touches, each with its baseline unavailable, and adds a could-not-check row
    for itself, so the review is reported incomplete while the rest of it goes on. A head without a
    diagnostic needs no base scan, and its one check says so.
    """
    settings = ty_settings(settings)
    where = settings["root"]

    def failed(path, reason):
        return {"tool": TY_TOOL, "path": path, "source": "local", "state": "could-not-check", "findings": [],
                "reason": reason}

    def scan(root, revision):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"state": "could-not-check", "reason": "static check time budget exhausted"}
        return ty_scan(root, revision, settings, timeout=min(TY_SECONDS, remaining))

    head_scan = scan(root, head)
    if head_scan["state"] != "complete":
        return {(TY_TOOL, where): failed(where, head_scan["reason"])}
    if not head_scan["findings"]:
        return {(TY_TOOL, where): {"tool": TY_TOOL, "path": where, "source": "local", "state": "complete",
                                   "findings": [], "comparison": "complete",
                                   "note": "The head reports no diagnostic, so the base was not scanned."}}
    base_scan = scan(base_root, base) if base else None
    compared = base_scan is not None and base_scan["state"] == "complete"
    files = {file.path: file for file in files}
    # What the change leaves as the base has it, whatever file list the review scans.
    same = ({path for path, oid in head_scan.get("blobs", {}).items()
             if oid == base_scan.get("blobs", {}).get(path)} if compared else set())
    checks = {}
    for path, rows in sorted(head_scan["findings"].items()):
        file = files.get(path, _Unchanged)
        if compared:
            check = completed(TY_TOOL, path, "local", rows)
            # A renamed file keeps its diagnostics: they are compared with its former path.
            baseline = base_scan["findings"].get(path) or base_scan["findings"].get(file.previous or "")
            if path in same:
                _placed(check, base_scan["findings"].get(path, []))
            else:
                label(TY_TOOL, file, check, baseline or [])
            # What the base explains is not news; were it kept, a project's old diagnostics would fill
            # the summary, the SARIF log and the review ledger.
            check["findings"] = [row for row in check["findings"] if row.get("change") != "also reported on base"]
            if check["findings"]:
                checks[TY_TOOL, path] = check
        elif file is not _Unchanged:
            checks[TY_TOOL, path] = dict(completed(TY_TOOL, path, "local", rows), comparison="unavailable")
    if not checks:
        checks[TY_TOOL, where] = dict(completed(TY_TOOL, where, "local", []), comparison="complete" if compared else "unavailable")
    if not compared:
        why = "base unavailable" if base_scan is None else f"base revision: {base_scan['reason']}"
        checks[TY_TOOL, f"base of {where}"] = failed(f"base of {where}", why)
    return checks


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
    for tool in (*TOOLS, TY_TOOL):
        group = [c for c in checks if c["tool"] == tool]
        if group:
            ci = sum(c["source"] == "ci" for c in group)
            count = sum(len(c["findings"]) for c in group)
            incomplete = sum(c["state"] != "complete" for c in group)
            lines.append(f"- {tool}: {ci} CI, {len(group)-ci} local, {plural(count, 'finding')}, {incomplete} incomplete.")
    # Dependency advisories come before lint, as without a baseline; rows the head adds lead each group.
    entries = unavailable + introduced_advisories + advisories + introduced + findings
    for finding in entries[:30]:
        lines.append(f"- {fence(finding, ROW_LIMIT)}")
    if len(entries) > 30:
        lines.append(f"{plural(len(entries) - 30, 'additional entry', 'additional entries')} omitted.")
    return lines
