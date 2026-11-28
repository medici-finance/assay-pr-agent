"""Versioned operating limits shared by the reviewer and shepherd."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
from threading import Lock

MAX_BYTES = 16384
FIELDS = {"schema", "revision", "enabled", "requester_ids", "max_input_tokens", "max_total_tokens", "max_attempts"}
_seen = {}
_lock = Lock()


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
    if (type(value.get("schema")) is not int or value["schema"] != 1 or not positive(value.get("revision"))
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
    path = os.environ.get("SHEPHERD_SETTINGS_FILE")
    if path is None:
        return None  # Compose and file-based installations retain their bootstrap configuration.
    with _lock:
        try:
            with Path(path).open("rb") as stream:
                settings = parse(document(stream.read(MAX_BYTES + 1)))
            seen = _seen.get(path)
            if seen and (settings.revision < seen.revision or
                         (settings.revision == seen.revision and settings.identity != seen.identity)):
                raise ValueError("The projected revision regressed or was reused")
        except (OSError, ValueError, RecursionError) as err:
            raise SettingsUnavailable("Cannot authorize shepherd work with the projected settings") from err
        _seen[path] = settings
        return settings


def ensure_current(expected):
    if read_settings() != expected:
        raise SettingsUnavailable("Shepherd settings changed during the operation")


if __name__ == "__main__":
    from .shepherd_settings_setup import main
    main()
