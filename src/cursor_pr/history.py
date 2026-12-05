"""Maintain Qualgen's per-project tracking roots and report its changed-path notices."""
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import time

from .config import MAX_INTERVAL_SECONDS, environment_integer
from .scanners import fence
from .setup import locked
from .source import valid_sha

log = logging.getLogger(__name__)
HEADER = Path("docs/quality/mine.json")
DEFAULT_INTERVAL = 86400
# `qualgen check --json` answers in a versioned format (Assay's schemas/qualgen-check-v1.json). The
# core named here is the one this reviewer reads. An answer under another version, or a Qualgen
# too old to take the option, leaves the screen unavailable: nothing is guessed from it.
SCHEMA = "qualgen-check-v1"
UNSUPPORTED = "unsupported-format"
# How a Qualgen without the options refuses them (cobra's message, as v1.0.95 prints it).
REFUSALS = ("qualgen: unknown flag: --json", "qualgen: unknown flag: --literal-paths")


def interval():
    return environment_integer("REVIEW_QUALGEN_INTERVAL_SECONDS", DEFAULT_INTERVAL, MAX_INTERVAL_SECONDS, lower=0)


def store_for(state, project):
    return state / "qualgen" / hashlib.sha256(project.key.encode()).hexdigest()


def git(repo, *args, check=True):
    return subprocess.run(["git", "-c", f"safe.directory={repo}", "-C", str(repo), *args],
                          capture_output=True, text=True, check=check, timeout=30)


def tip(repo):
    sha = git(repo, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
    if not valid_sha(sha):
        raise ValueError("Invalid checkout HEAD")
    return sha


def qualgen(mode, repo, tracking, *args, timeout):
    # git-sync uses a relative gitdir in a linked worktree. go-git needs its physical path.
    return subprocess.run(["qualgen", mode, "--repo", str(repo.resolve()), "--out", str(tracking), *args],
                          cwd=tracking, env={"PATH": os.environ["PATH"]}, check=True, text=True,
                          encoding="utf-8", capture_output=True, timeout=timeout).stdout


class Unsupported(ValueError):
    """Qualgen did not answer in the format this reviewer reads."""


def _unique(pairs):
    # json keeps the last of two equal keys. An answer that says two things about one member is
    # not one this reviewer can read, so it is refused rather than resolved either way.
    answer = dict(pairs)
    if len(answer) != len(pairs):
        raise ValueError("repeated member")
    return answer


def screened(output):
    """(checkout commit, {path: entry}) from one `check --json` answer, or Unsupported.

    The whole core is checked before any of it is used. Extensions and keys this reviewer does not
    know are left alone, as the format allows.
    """
    try:
        answer = json.loads(output, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        # Nesting too deep for the decoder is no more readable than text that is not JSON.
        raise Unsupported("not JSON") from None
    if not isinstance(answer, dict) or answer.get("schema_version") != SCHEMA:
        raise Unsupported("another schema version")
    head, files = answer.get("repo_head"), answer.get("files")
    if (not isinstance(head, str) or not valid_sha(head) or not isinstance(files, list)
            or not isinstance(answer.get("extensions"), dict)):
        raise Unsupported("invalid core")
    entries = {}
    for entry in files:
        if not (isinstance(entry, dict) and isinstance(entry.get("path"), str)
                and type(entry.get("could_not_screen")) is bool and isinstance(entry.get("advisories"), list)
                and all(isinstance(a, dict) and isinstance(a.get("kind"), str) and a["kind"]
                        and isinstance(a.get("detail"), str) for a in entry["advisories"])):
            raise Unsupported("invalid file entry")
        # Qualgen answers once per path. A second entry would make one of them win unseen.
        if entry["path"] in entries:
            raise Unsupported("repeated file entry")
        entries[entry["path"]] = entry
    return head, entries


def mined_tip(snapshot):
    sha = json.loads((snapshot / HEADER).read_bytes())["tip_sha"]
    if not valid_sha(sha):
        raise ValueError("Invalid Qualgen snapshot")
    return sha


def refresh(repo, store):
    # One miner per state volume. A failed or interrupted write only touches the inactive slot.
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    active = store / "current"
    previous = active.readlink() if active.is_symlink() else None
    head = tip(repo)
    try:
        prior_tip = mined_tip(active) if previous else None
    except (OSError, ValueError, KeyError):
        prior_tip = None
    if head == prior_tip:
        return
    slot = "b" if previous == Path("a") else "a"
    staging = store / slot
    if staging.exists():
        shutil.rmtree(staging)
    if prior_tip and git(repo, "merge-base", "--is-ancestor", prior_tip, head, check=False).returncode == 0:
        shutil.copytree(active, staging)
    else:
        staging.mkdir(mode=0o700)
    qualgen("mine", repo, staging, timeout=3600)
    if mined_tip(staging) != head or tip(repo) != head:
        raise ValueError("Checkout changed during Qualgen mining")
    pending = store / "next"
    pending.unlink(missing_ok=True)
    pending.symlink_to(slot)
    # Readers finish with the old slot before it becomes eligible for reclamation.
    with locked(store, fcntl.LOCK_EX):
        os.replace(pending, active)


def mine_periodically(projects, state, seconds):
    while True:
        for project in projects.values():
            try:
                refresh(project.checkout, store_for(state, project))
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as err:
                log.warning("Qualgen refresh failed for %s (%s)", project.key, type(err).__name__)
        time.sleep(seconds)


def screen(repo, store, paths, head):
    result = {"state": "unavailable", "advisories": [], "unscreened": []}
    if not paths:
        return dict(result, state="complete")
    try:
        with locked(store, fcntl.LOCK_SH):
            snapshot = store / "current"
            result["history_head"] = mined_tip(snapshot)
            # Only what cannot be a filename in a diff is held back. --literal-paths takes the rest
            # as written: glob characters, and paths the checkout no longer has.
            sent = sorted(path for path in paths
                          if path.isprintable() and not Path(path).is_absolute() and ".." not in Path(path).parts)
            # check also reads the checkout for live reference-rot notices. They are this review's
            # only if the checkout stayed at its head for the whole check.
            same_head = tip(repo) == head
            try:
                output = qualgen("check", repo, snapshot, "--json", "--literal-paths", "--", *sent, timeout=60) if sent else None
            except subprocess.CalledProcessError as err:
                # A Qualgen from before the option refuses it by name. Any other failure is a screen
                # that could not be made, as it was before. Nothing else of what it printed is read.
                if any(line.startswith(REFUSALS) for line in (err.stderr or "").splitlines()):
                    raise Unsupported("it does not take --json") from None
                raise
            same_head = same_head and tip(repo) == head
        commit, entries = screened(output) if sent else (head, {})
        seen = set()
        for path in sent:
            # An entry is this path's by exact equality. One Qualgen had to rewrite is not.
            entry = entries.get(path)
            if entry is None:
                continue
            if not entry["could_not_screen"]:
                seen.add(path)
            # A path without mined history can still carry what was read from the checkout.
            for advisory in entry["advisories"]:
                # reference-rot is read from the checkout, which is this review's only at its head.
                if advisory["kind"] != "reference-rot" or (same_head and commit == head):
                    result["advisories"].append({"path": path, "kind": advisory["kind"], "detail": advisory["detail"]})
        result["unscreened"] = sorted(set(paths) - seen)
        result["state"] = "partial" if result["unscreened"] else "complete"
    except Unsupported as err:
        # The reason is one of this module's own: what Qualgen printed may carry repository text.
        log.warning("Qualgen check did not answer in the %s format (%s); history screening is unavailable", SCHEMA, err)
        return dict(result, reason=UNSUPPORTED)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    return result


# The upstream detail is evidence, including any advice it happens to contain. The action
# comes from the kind alone, so a change in Qualgen's wording does not change our advice.
ACTIONS = {
    "stronger-tier": ("Examine this change more closely",
                      "{path} ranked above the median for this screen. Choose the review tier based on the change itself."),
    "add-coverage": ("Check regression coverage", "Check whether tests cover the affected behavior in {path}."),
    "coupling-partner": ("Check related files", "Check whether this change affects files that often changed with {path}."),
    "reference-rot": ("Check broken references", "Check the reported references in {path} and update any stale targets."),
}


ADVISORY_ROW_CHARS = 500
COMPACT_EXCERPT_CHARS = 64


def fenced_excerpt(value, room, *, keep_ends=False):
    """Fit a code span in the available space, including its Markdown delimiters."""
    text = " ".join(value.splitlines())
    limit = room - len("`  `")
    while limit > 0:
        excerpt = text[:limit]
        if keep_ends and len(text) > limit:
            # Rebalance on each pass so a wider code fence cannot consume the prefix.
            tail = (limit - 1) // 2
            excerpt = text[:limit - tail - 1] + "…" + text[len(text) - tail:]
        rendered = fence(excerpt)
        if len(rendered) <= room:
            return rendered
        # Shorter text can need fewer backticks. A third of the space also fits if every character is a backtick.
        marks = len(rendered.partition(" ")[0])
        limit = max(room - 2 * marks - 2, (room - len("`  `")) // 3)
    return ""


def advisory_row(advisory):
    kind, path, detail = advisory["kind"], advisory["path"], advisory["detail"]
    title, action = ACTIONS.get(kind, ("Review this history notice", "Check how this notice applies to {path}."))
    if kind not in ACTIONS:
        detail = f"{kind} — {detail}" if detail else kind
    quoted_path = fence(path, ADVISORY_ROW_CHARS)
    quoted_detail = fence(detail, ADVISORY_ROW_CHARS)
    row = f"- **{title}.** {action.format(path=quoted_path)}"
    evidence = f" Qualgen reported {quoted_detail}." if quoted_detail else ""
    if len(row) + len(evidence) <= ADVISORY_ROW_CHARS:
        return row + evidence

    lead = f"- {title}: "
    separator = " — "
    room = ADVISORY_ROW_CHARS - len(lead) - (len(separator) if quoted_detail else 0)
    coupled = kind == "coupling-partner" and bool(quoted_detail)
    evidence_reserve = len(quoted_detail)
    if not coupled and len(quoted_path) <= room:
        # Keep a short detail intact, or reserve enough space for an excerpt.
        evidence_reserve = min(COMPACT_EXCERPT_CHARS, evidence_reserve)
    # When coupling evidence fills the row, keep a quarter of the compact space for the source.
    source_share = room // 4 if coupled else COMPACT_EXCERPT_CHARS
    path_room = max(source_share, room - evidence_reserve)
    if len(quoted_path) > path_room:
        identifier = f" (path {hashlib.sha256(path.encode()).hexdigest()[:10]})"
        quoted_path = fenced_excerpt(path, path_room - len(identifier), keep_ends=True) + identifier

    evidence_room = room - len(quoted_path)
    if len(quoted_detail) > evidence_room:
        keep_ends = kind in ("coupling-partner", "reference-rot")
        if keep_ends:
            # A terminal run larger than the tail budget would crowd out the reported names.
            without_ticks = detail.rstrip("`")
            if len(detail) - len(without_ticks) > evidence_room // 2:
                detail = without_ticks + "…"
        quoted_detail = fenced_excerpt(detail, evidence_room, keep_ends=keep_ends)
    return lead + quoted_path + (separator + quoted_detail if quoted_detail else "")


def summary(result):
    head = result.get("history_head", "")[:12]
    heading = f"Qualgen history advisories (mined commit {head})" if head else "Qualgen history advisories"
    if result["state"] == "unavailable":
        note = "Qualgen history unavailable for this review."
        if result.get("reason") == UNSUPPORTED:
            note += " The installed Qualgen does not answer in the format this reviewer reads."
        return [heading, note] if head else [note]

    advisories = result["advisories"]
    if result["state"] == "partial":
        missing = len(result["unscreened"])
        noun = "file" if missing == 1 else "files"
        coverage = f"History screening was partial. Qualgen could not screen {missing} selected {noun}."
    elif advisories:
        coverage = "History screening completed for the selected files."
    else:
        coverage = "History screening completed with no advisories for the selected files."

    lines = [heading, coverage]
    # Leave room in the forge comment for scanner and model findings. Only the report
    # carries unbounded detail and the individual names of files without coverage.
    lines.extend(advisory_row(advisory) for advisory in advisories[:20])
    if len(advisories) > 20:
        lines.append(f"{len(advisories) - 20} additional Qualgen entries omitted from this comment.")
    return lines
