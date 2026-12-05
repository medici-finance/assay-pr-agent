"""Reusable results for the isolated, single-blob invocation of a native scanner."""
from functools import lru_cache
import contextlib
import hashlib
import json
import os
import random
from pathlib import Path
import shutil
import stat
import tempfile
import time

# Entries orphaned by a new advisory archive or release are removed after this many seconds. A live one
# removed with them is only scanned again.
RETENTION = 30 * 86400
SWEEP_INTERVAL = 86400
# The daily sweep runs inside a review: it stops after this many seconds and visits shards in random
# order, so later sweeps reach the rest.
SWEEP_SECONDS = 2
_clock = time.monotonic


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@lru_cache(maxsize=128)
def _file_digest(path, identity):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def file_digest(path):
    stat = path.stat()
    return _file_digest(path, (stat.st_dev, stat.st_ino, stat.st_size, stat.st_ctime_ns, stat.st_mtime_ns))


# The code that runs a scanner and normalizes its report. A deployment that changes it starts a new cache.
SOURCES = (Path(__file__).with_name("scanners.py"), Path(__file__))


def _code_version(sources):
    return digest([file_digest(path) for path in sources])


# Bound on an operator's Hadolint configuration file.
CONFIG_LIMIT = 64 * 1024


def operator_config(variable, what):
    """The operator's configuration file named by the environment variable `variable`, as bytes, or None
    when it names none. A regular file of at most CONFIG_LIMIT bytes, or OSError."""
    configured = os.getenv(variable, "")
    if not configured:
        return None
    # Nonblocking, so a FIFO cannot stall the review before any scanner timeout applies.
    descriptor = os.open(configured, os.O_RDONLY | os.O_NONBLOCK)
    try:
        regular = stat.S_ISREG(os.fstat(descriptor).st_mode)
    except BaseException:
        os.close(descriptor)
        raise
    if not regular:
        os.close(descriptor)
        raise OSError(f"{what} is not a regular file")
    # fdopen owns the descriptor from here, and closes it itself if it fails.
    with os.fdopen(descriptor, "rb") as stream:
        data = stream.read(CONFIG_LIMIT + 1)
    if len(data) > CONFIG_LIMIT:
        raise OSError(f"{what} exceeds size limit")
    return data


def hadolint_config():
    """The configuration Hadolint runs with: the operator's REVIEW_HADOLINT_CONFIG, or built-in rules only."""
    return operator_config("REVIEW_HADOLINT_CONFIG", "Hadolint configuration") or b"{}"


def ty_config():
    """The ty.toml ty runs with: the operator's REVIEW_TY_CONFIG, or None for the reviewer's own minimal file.
    Always passed as --config-file, which keeps ty from reading any [tool.ty] table or ty.toml of the tree
    under review (verified with ty 1.2.0)."""
    return operator_config("REVIEW_TY_CONFIG", "REVIEW_TY_CONFIG")


def hadolint_discovery(home, cwd):
    """Files Hadolint 2.15 looks for when it gets no --config, in its order (Config/Configfile.hs):
    the working directory, the XDG config directory, its app data directory and the documents directory,
    resolved for a run whose environment holds only PATH and HOME."""
    hidden, visible, more = (".hadolint.yaml", ".hadolint.yml"), ("hadolint.yaml", "hadolint.yml"), ("config.yaml", "config.yml")
    return ([cwd / name for name in hidden] + [home / ".config" / name for name in visible]
            + [home / ".hadolint" / name for name in visible + more] + [home / name for name in hidden])


def executable(tool):
    """The absolute path of the scanner the reviewer runs, used for both the fingerprint and the command.

    Only absolute PATH entries are searched: a relative or empty entry would resolve against whatever
    directory the reviewer runs in, which can be a checkout of the change under review.
    """
    search = os.pathsep.join(entry for entry in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(entry))
    return shutil.which(tool, path=search) or None


def reachable(tool, db):
    """Whether profile() could succeed: the scanner is installed and, for OSV-Scanner, an advisory
    archive exists. Nothing is hashed."""
    try:
        return bool(executable(tool)) and (tool != "osv-scanner" or any((db / "osv-scalibr").glob("*/all.zip")))
    except OSError:
        return False


def profile(tool, db, *, program=None):
    """The local runner supplies one file and built-in rules. CI profiles are unknown."""
    program = program or executable(tool)
    if not program:
        return None
    try:
        archives = []
        if tool == "osv-scanner":
            for path in sorted((db / "osv-scalibr").glob("*/all.zip")):
                archives.append((path.parent.name, file_digest(path)))
            if not archives:
                return None
        elif tool == "hadolint" and os.getenv("REVIEW_HADOLINT_CONFIG"):
            archives.append(("hadolint-config", hashlib.sha256(hadolint_config()).hexdigest()))
        return digest(["isolated-scan-v1", _code_version(SOURCES), tool, file_digest(Path(program)), archives,
                       os.getenv("REVIEW_WITHHELD_IDENTIFIERS", ""),
                       os.getenv("REVIEW_PRIVATE_REPOSITORIES", "")])
    except OSError:
        # The scanner can still run directly if its inputs can't be fingerprinted.
        return None


def load(path):
    try:
        data = json.loads(path.read_bytes())
        rows = data["findings"]
        if data["key"] == path.stem and isinstance(rows, list) and all(
                isinstance(row, dict) and isinstance(row.get("rule"), str) and isinstance(row.get("message"), str)
                and "line" in row and (row["line"] is None or type(row["line"]) is int) for row in rows):
            return rows
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


def store(path, findings):
    tmp = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", suffix=".tmp") as stream:
            tmp = Path(stream.name)
            json.dump({"key": path.stem, "findings": findings}, stream)
        os.replace(tmp, path)
        # Prune the shard just written to, and every shard at most once a day, tracked by a marker file.
        now = time.time()
        shards = [path.parent]
        marker = path.parent.parent / ".swept"
        try:
            due = marker.stat().st_mtime < now - SWEEP_INTERVAL
        except FileNotFoundError:
            due = True
        if due:
            marker.touch()
            os.utime(marker, (now, now))
            others = [entry for entry in path.parent.parent.iterdir()
                      if entry.is_dir() and not entry.is_symlink() and entry != path.parent]
            random.shuffle(others)
            shards += others
        stop = _clock() + SWEEP_SECONDS
        for index, shard in enumerate(shards):
            # The shard just written to is always pruned; the others stop at the sweep's time limit.
            if index and _clock() >= stop:
                break
            with contextlib.suppress(OSError), os.scandir(shard) as entries:
                for entry in entries:
                    if index and _clock() >= stop:
                        break
                    # A write cut off by a hard kill leaves a .tmp file behind; it expires the same way.
                    if entry.name.endswith((".json", ".tmp")):
                        with contextlib.suppress(OSError):
                            if entry.stat(follow_symlinks=False).st_mtime < now - RETENTION:
                                os.unlink(entry.path)
    except OSError:
        pass
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
