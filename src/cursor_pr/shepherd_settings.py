"""Versioned operating limits shared by the reviewer and shepherd."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

MAX_BYTES = 16384
FIELDS = {"schema", "revision", "enabled", "requester_ids", "max_input_tokens", "max_total_tokens", "max_attempts"}
CHECKPOINT = "shepherd-settings.checkpoint"
MAX_REVISION = 2**64


class SettingsUnavailable(ValueError):
    """The runtime cannot authorize work using its current projection."""


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def document(raw, *, limit=MAX_BYTES):
    if len(raw) > limit:
        raise ValueError("JSON document exceeds its size limit")
    return json.loads(raw, object_pairs_hook=_unique)


def revision(value):
    # An explicit ceiling far below the decoder's integer-length limit: any accepted revision
    # can be saved, reread and checkpointed, and the editor names the limit it refuses.
    return type(value) is int and 0 < value < MAX_REVISION


def positive(value):
    return type(value) is int and 0 < value < 2**63


@dataclass(frozen=True)
class Settings:
    revision: int
    identity: str
    enabled: bool
    requester_ids: frozenset | None
    max_input_tokens: int | None
    max_total_tokens: int | None
    max_attempts: int | None

    def permits(self, actor):
        return self.enabled and positive(actor) and (self.requester_ids is None or actor in self.requester_ids)

    def limits(self, base, total, attempts):
        return (min(base, self.max_input_tokens or base), min(total, self.max_total_tokens or total),
                min(attempts, self.max_attempts or attempts))


def parse(value):
    if not isinstance(value, dict) or value.keys() - FIELDS:
        raise ValueError("Unknown settings field")
    if (type(value.get("schema")) is not int or value["schema"] != 1 or not revision(value.get("revision"))
            or type(value.get("enabled")) is not bool):
        raise ValueError("Expected schema 1, a positive revision and a boolean enabled flag")
    ids = value.get("requester_ids")
    if "requester_ids" in value and (not isinstance(ids, list) or not all(positive(i) for i in ids)):
        raise ValueError("requester_ids must list positive numeric identities")
    caps = [value.get(key) for key in ("max_input_tokens", "max_total_tokens", "max_attempts")]
    for key in ("max_input_tokens", "max_total_tokens", "max_attempts"):
        if key in value and not positive(value[key]):
            raise ValueError(f"{key} must be a positive integer")
    if caps[-1] is not None and caps[-1] > 5:
        raise ValueError("max_attempts cannot exceed five")
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return Settings(value["revision"], hashlib.sha256(canonical).hexdigest(), value["enabled"],
                    None if ids is None else frozenset(ids), *caps)


def read_settings():
    with locked_settings() as settings:
        return settings


@contextmanager
def locked_settings():
    """Hold this runtime's revision lock through admission. Acquire the ledger lock second."""
    path = os.environ.get("SHEPHERD_SETTINGS_FILE")
    if path is None:
        yield None  # Compose and file-based installations retain their bootstrap configuration.
        return
    with ExitStack() as stack:
        try:
            directory = Path(os.environ["SHEPHERD_STATE_DIR"])
            if not directory.is_absolute():
                raise ValueError("Expected an absolute runtime state directory")
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, descriptor)
            info = os.fstat(descriptor)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError("Use the private, owned runtime state directory")
            # The reviewer and its handoff server can observe different projected revisions.
            # Lock the stable directory inode before reading either projection or checkpoint.
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            with Path(path).open("rb") as stream:
                settings = parse(document(stream.read(MAX_BYTES + 1)))
            accept_projection(directory, descriptor, settings)
        except (KeyError, OSError, ValueError, RecursionError) as err:
            raise SettingsUnavailable("Cannot authorize shepherd work with the projected settings") from err
        yield settings


def accept_projection(directory, descriptor, settings):
    checkpoint = directory / CHECKPOINT
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(CHECKPOINT, flags, dir_fd=descriptor), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError("Expected a private settings checkpoint")
            previous = document(stream.read(MAX_BYTES + 1))
    except FileNotFoundError:
        pass  # First projection on this runtime volume.
    else:
        if (not isinstance(previous, dict) or not revision(previous.get("revision"))
                or not isinstance(previous.get("identity"), str)
                or not re.fullmatch("[a-f0-9]{64}", previous["identity"])):
            raise ValueError("Invalid shepherd settings checkpoint")
        if (settings.revision < previous["revision"] or
                (settings.revision == previous["revision"] and settings.identity != previous["identity"])):
            raise ValueError("The projected revision regressed or was reused")
        if settings.revision == previous["revision"]:
            # Complete a replacement whose previous writer disappeared before the directory sync.
            os.fsync(descriptor)
            return

    # A process may disappear between any two operations. Readers see either a complete
    # prior checkpoint or its complete replacement, and only authorize after it is durable.
    with tempfile.NamedTemporaryFile("w", dir=directory, prefix=".settings-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump({"revision": settings.revision, "identity": settings.identity}, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, checkpoint)
            os.fsync(descriptor)
        finally:
            temporary.unlink(missing_ok=True)


def ensure_current(expected):
    if read_settings() != expected:
        raise SettingsUnavailable("Shepherd settings changed during the operation")


if __name__ == "__main__":
    from .shepherd_settings_setup import main
    main()
