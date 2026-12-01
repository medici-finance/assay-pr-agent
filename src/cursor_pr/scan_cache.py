"""Reusable results for the isolated, single-blob invocation of a native scanner."""
from functools import lru_cache
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import time

# Entries orphaned by a new advisory archive or release are removed after this many seconds. A live one
# removed with them is only scanned again.
RETENTION = 30 * 86400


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


def profile(tool, db):
    """The local runner supplies one file and built-in rules. CI profiles are unknown."""
    executable = shutil.which(tool)
    if not executable:
        return None
    try:
        archives = []
        if tool == "osv-scanner":
            for path in sorted((db / "osv-scalibr").glob("*/all.zip")):
                archives.append((path.parent.name, file_digest(path)))
            if not archives:
                return None
        return digest(["isolated-scan-v1", _code_version(SOURCES), tool, file_digest(Path(executable)), archives,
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
        # Prune the shard just written to: every shard receives writes, so the whole cache stays bounded.
        cutoff = time.time() - RETENTION
        # A write cut off by a hard kill leaves a .tmp file behind; it expires the same way.
        for entry in [*path.parent.glob("*.json"), *path.parent.glob("*.tmp")]:
            with contextlib.suppress(OSError):
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()
    except OSError:
        pass
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
