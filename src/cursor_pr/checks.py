"""Read immutable blobs and normalize local tooling into compact review evidence."""
from codecs import BOM_UTF8
from collections import Counter
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import time
import warnings

from unidiff.errors import UnidiffParseError

from .source import ReviewError, base_line, blob_entry, blob_prefix, coverage_git, hunks, child_env, git, valid_sha

BASE_SCAN_SECONDS = 30
# The largest blob a model advisory's evidence is read from, on each side: the scanner lane's blob limit.
MODEL_SOURCE_BYTES = 1_000_000
RELATED_LOCATION = re.compile(r"(at line:)([0-9]+)(?=,col:[0-9]+)")


def go_report(path, head):
    data = Path(path).read_bytes()  # A missing file is a usage error and still stops the review.
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        value = None  # Not JSON: unreadable, as on the CI path.
    return import_go_report(value, head)


GO_REPORT_INVALID = "Could not read a valid Go analysis report"


def import_go_report(value, head, *, repository=None):
    # A report of the wrong shape says nothing about the head: it is unchecked, with a fixed reason.
    unreadable = {"tool": "go-analysis", "state": "could-not-check", "findings": [], "reason": GO_REPORT_INVALID}
    if not isinstance(value, dict):
        return unreadable
    if repository is not None and value.get("repository") != repository:
        raise ReviewError("Go analysis report repository does not match")
    if value.get("schema") != "go-analysis/v1" or value.get("source_sha") != head:
        raise ReviewError("Go analysis report schema or source SHA does not match")
    incomplete = {"tool": "go-analysis", "state": "could-not-check", "findings": []}
    # A failed or partial run is incomplete, whatever it left in its findings.
    if value.get("state") != "complete" or value.get("errors") != []:
        return incomplete
    coverage, rows = value.get("coverage"), value.get("findings")
    if (type(value.get("expected_scans")) is not int
            or not isinstance(coverage, list) or not all(isinstance(scan, dict) for scan in coverage)):
        return unreadable
    if len(coverage) != value["expected_scans"] or any(scan.get("state") != "complete" for scan in coverage):
        return incomplete
    if (not isinstance(rows, list)
            or not all(isinstance(row, dict) and isinstance(row.get("disposition"), str) for row in rows)):
        return unreadable
    findings = [{key: row.get(key) for key in ("path", "line", "rule", "analyzer", "disposition")}
                for row in rows if row["disposition"] in ("new", "worsened")]
    if any(type(f["line"]) is not int or f["line"] < 1
           or any(not isinstance(f[k], str) or not f[k] for k in ("path", "rule", "analyzer"))
           for f in findings):
        return unreadable
    dispositions = ("existing", "new", "worsened", "resolved")
    counts = dict.fromkeys(dispositions, 0)
    for item in rows:
        disposition = item.get("disposition")
        if disposition not in counts:
            return incomplete
        counts[disposition] += 1
    failed = bool(counts["new"] or counts["worsened"])
    if (value.get("totals") != counts or value.get("exit_code") != int(failed)
            or value.get("gate") != ("fail" if failed else "pass")):
        return incomplete
    return {"tool": "go-analysis", "state": "complete", "findings": findings}


def scanner(path):
    if path.endswith((".sh", ".bash")):
        return "shellcheck", ["--norc", "--format=json1", "-"]
    if re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", path):
        return "actionlint", ["-shellcheck=", "-pyflakes=", "-format", "{{json .}}", "-"]


def blob(root, head, path, limit=1_000_000, *, deadline=None):
    """The immutable content of one path at the reviewed head, or None when Git cannot supply it."""
    def read(*args):
        if deadline is None:
            return git(root, "cat-file", *args)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ReviewError("blob read time budget exhausted")
        return git(root, "cat-file", *args, timeout=remaining)

    try:
        spec = head + ":" + path
        if int(read("-s", spec)) > limit:
            return None
        return read("blob", spec)
    except (ReviewError, OSError, ValueError, subprocess.TimeoutExpired):
        return None


def scan_blob(tool, args, content, timeout=20):
    # Use the same scanner and arguments on each side, in a clean directory.
    with tempfile.TemporaryDirectory() as empty:
        proc = subprocess.run([tool, *args], input=content, cwd=empty, env=child_env(),
                              capture_output=True, timeout=timeout)
    if proc.returncode not in (0, 1):
        raise ReviewError("scanner failed")
    rows = json.loads(proc.stdout)
    if tool == "shellcheck":
        rows = rows["comments"]
    elif rows is None:
        rows = []
    if not isinstance(rows, list) or (proc.returncode == 1 and not rows):
        raise ReviewError("scanner exited with an unclassified error")
    return rows


def diagnostic(row, line, message=None):
    end = row.get("endLine", row["line"])
    return (line, end - row["line"], row.get("column"), row.get("endColumn"), row.get("level"),
            row.get("code"), row.get("kind"), row["message"] if message is None else message)


def baseline_matches(file, rows, head, base, tool, args, deadline, *, locations=None, omissions=None):
    """Find equivalent tool diagnostics at unchanged locations on the base."""
    def expired():
        if omissions is not None:
            omissions["baseline scan time limit"] += 1
        return set()

    if time.monotonic() >= deadline:
        return expired()
    try:
        patch = hunks(file)
        old_lines, head_lines = base.split(b"\n"), head.split(b"\n")

        def related_location(match):
            line = int(match[2])
            old = base_line(patch, line)
            if (old is None or not 0 < line <= len(head_lines) or not 0 < old <= len(old_lines)
                    or old_lines[old - 1] != head_lines[line - 1]):
                return "at changed location"
            return match[1] + str(old)

        candidates = []
        for row in rows:
            if time.monotonic() >= deadline:
                return expired()
            line, end = row["line"], row.get("endLine", row["line"])
            old = base_line(patch, line)
            old_end = old if end == line else base_line(patch, end)
            if (old is not None and 0 < line <= end <= len(head_lines)
                    and old_end == old + end - line
                    and 0 < old <= old_end <= len(old_lines)
                    and old_lines[old - 1:old_end] == head_lines[line - 1:end]):
                message = RELATED_LOCATION.sub(related_location, row["message"]) if tool == "actionlint" else None
                candidates.append(diagnostic(row, old, message))
            else:
                candidates.append(None)
        remaining = deadline - time.monotonic()
        if not any(candidates):
            return set()
        if remaining <= 0:
            return expired()
        previous = Counter()
        for row in scan_blob(tool, args, base, min(20, remaining)):
            if time.monotonic() >= deadline:
                return expired()
            previous[diagnostic(row, row["line"])] += 1
    except subprocess.TimeoutExpired:
        if omissions is not None:
            omissions["baseline scanner timeout"] += 1
        return set()
    except (ReviewError, UnidiffParseError, ValueError, TypeError, KeyError, OSError):
        if omissions is not None:
            omissions["baseline comparison unavailable"] += 1
        return set()
    matched = set()
    for index, key in enumerate(candidates):
        if time.monotonic() >= deadline:
            expired()
            break
        if previous[key]:
            previous[key] -= 1
            matched.add(index)
            if locations is not None:
                locations[index] = key[0]
    return matched


def exact_excerpt(lines, first, end):
    """The cited source lines as text for an advisory, or None and the reason it cannot be shown."""
    if end - first + 1 > 8:
        return None, "evidence limit"
    excerpt = b"\n".join(lines[first - 1:end])
    if len(excerpt) > 640 or b"\x00" in excerpt:
        return None, "evidence limit"
    try:
        return excerpt.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "non-UTF-8 evidence"


def baseline_proofs(report, findings, rows, locations, source, base, head):
    lines = source.split(b"\n")
    for index, old in locations.items():
        finding = findings[index]
        first = finding["line"]
        end = rows[index].get("endLine", first)
        count = end - first + 1
        if len(report["items"]) >= report["cap"]:
            report["omitted"]["advisory limit"] += 1
            continue
        text, reason = exact_excerpt(lines, first, end)
        if reason:
            report["omitted"][reason] += 1
            continue
        report["items"].append(dict(path=finding["path"], rule=finding["rule"], message=finding["message"],
                                    base=dict(commit=base, line=old, end_line=old + count - 1),
                                    head=dict(commit=head, line=first, end_line=end), exact_source=text))


def cited_lines(content, first, end):
    """Lines first to end of a blob, or None when the blob is missing or shorter than that."""
    if content is None:
        return None
    lines = content.split(b"\n", end)[first - 1:end]
    return lines if len(lines) == end - first + 1 else None


def model_proofs(report, answer, files, findings, root, head, *, base_root=None, base=""):
    """Keep the model's pre-existing candidates whose cited lines are byte-identical on the base and head.

    A candidate has already been checked against the shown hunks: it cites unchanged lines and quotes
    them exactly. Here the immutable blobs decide. The cited head lines must map to as many contiguous
    base lines, and both sides must hold the same bytes. Anything else is left out with its reason.
    """
    omitted = report["omitted"]
    for reason, count in (answer or {}).get("omitted", {}).items():
        omitted[reason] += count
    by_path = {file.path: file for file in files}
    taken = [(item["path"], item["line"], item["end_line"]) for item in findings]
    for item in (answer or {}).get("candidates", []):
        path, first, end = item["path"], item["line"], item["end_line"]
        if any(other == path and start <= end and first <= stop for other, start, stop in taken):
            omitted["overlaps a patch finding"] += 1
            continue
        if len(report["items"]) >= report["cap"]:
            omitted["advisory limit"] += 1
            continue
        file = by_path.get(path)
        if not base:
            omitted["unavailable base revision"] += 1
            continue
        try:
            patch = hunks(file)
            old, old_end = base_line(patch, first), base_line(patch, end)
        except (AttributeError, LookupError, ReviewError, UnidiffParseError, ValueError, TypeError):
            omitted["unavailable patch"] += 1
            continue
        if old is None or old_end is None or old_end - old != end - first:
            omitted["no contiguous base lines"] += 1
            continue
        # Each side is read within the size limit, and only its cited lines are kept: at most one
        # bounded blob is held at a time, whatever the number of files or candidates.
        current = cited_lines(blob(root, head, path, MODEL_SOURCE_BYTES), first, end)
        if current is None:
            omitted["head source unavailable or over the size limit"] += 1
            continue
        previous = blob(base_root if base_root is not None else root, base, file.previous or path, MODEL_SOURCE_BYTES)
        if previous is None and base_root is not None and base_root != root:
            previous = blob(root, base, file.previous or path, MODEL_SOURCE_BYTES)
        previous = cited_lines(previous, old, old_end)
        if previous is None:
            omitted["base source unavailable or over the size limit"] += 1
            continue
        if current != previous:
            omitted["base and head differ"] += 1
            continue
        text, reason = exact_excerpt(current, 1, end - first + 1)
        if reason:
            omitted[reason] += 1
            continue
        advisory = dict(path=path, title=item["title"], message=item["message"],
                        base=dict(commit=base, line=old, end_line=old_end),
                        head=dict(commit=head, line=first, end_line=end), exact_source=text)
        if "severity" in item:
            advisory["severity"] = item["severity"]
        report["items"].append(advisory)


def scan_files(root, head, files, *, base_root=None, base="", advisories=None):
    checks = []
    baseline_remaining = BASE_SCAN_SECONDS
    for file in files:
        path = file.path
        if file.status in ("removed", "deleted", "D") or file.absent:
            if advisories is not None and file.patch_unavailable and file.status in ("modified", "M") and scanner(path):
                advisories["omitted"]["unavailable patch"] += 1
            continue
        command = scanner(path)
        if not command:
            continue
        tool, args = command
        result = {"tool": tool, "path": path, "state": "could-not-check", "findings": []}
        checks.append(result)
        if not shutil.which(tool):
            result["reason"] = "tool unavailable"
            if advisories is not None and file.status in ("modified", "M"):
                advisories["omitted"]["unavailable head comparison"] += 1
            continue
        try:
            content = blob(root, head, path)
            if content is None:
                raise ReviewError("immutable source unavailable")
            rows = scan_blob(tool, args, content)
            matched, locations = set(), {} if advisories is not None else None
            comparable = rows and file.status in ("modified", "M")
            if comparable and file.patch and base and baseline_remaining > 0:
                started = time.monotonic()
                deadline = started + baseline_remaining
                old = blob(base_root if base_root is not None else root, base, file.path, deadline=deadline)
                if old is None and base_root is not None and base_root != root:
                    old = blob(root, base, file.path, deadline=deadline)
                if old is not None:
                    matched = baseline_matches(file, rows, content, old, tool, args, deadline, locations=locations,
                                               omissions=advisories["omitted"] if advisories is not None else None)
                if advisories is not None and old is None:
                    reason = "baseline scan time limit" if time.monotonic() >= deadline else "unavailable base source"
                    advisories["omitted"][reason] += 1
                baseline_remaining -= time.monotonic() - started
            elif comparable and advisories is not None:
                reason = ("unavailable patch" if not file.patch else
                          "unavailable base revision" if not base else "baseline scan time limit")
                advisories["omitted"][reason] += 1
            if tool == "shellcheck":
                findings = [{"path": path, "rule": f"SC{r['code']}", "line": r["line"],
                             "message": r["message"]} for r in rows]
            else:
                findings = [{"path": path, "rule": r["kind"], "line": r["line"],
                             "message": r["message"]} for r in rows]
            if matched:
                result["existing_findings"] = len(matched)
                for index in matched:
                    findings[index]["baseline_match"] = True
            if locations:
                baseline_proofs(advisories, findings, rows, locations, content, base, head)
            result.update(state="complete", findings=findings)
        except (ReviewError, ValueError, TypeError, KeyError, OSError, subprocess.TimeoutExpired):
            result["reason"] = "immutable source unavailable or scanner failed"
            if advisories is not None and file.status in ("modified", "M"):
                advisories["omitted"]["unavailable head comparison"] += 1
    return checks


PYTHON_SYNTAX = "python-syntax"
PYTHON_GRAMMAR = f"{sys.version_info.major}.{sys.version_info.minor}"
PYTHON_PIN = re.compile(re.escape(PYTHON_GRAMMAR.encode("ascii")) + rb"(?:\.[0-9]+)?(?:\r?\n)?")
SYNTAX_BLOB_LIMIT = 48 * 1024


def python_source(root, revision, path, deadline, limit=SYNTAX_BLOB_LIMIT):
    entry = blob_entry(root, revision, path, deadline).split()
    if len(entry) != 3 or entry[0] not in (b"100644", b"100755") or entry[1] != b"blob":
        return None
    content = blob_prefix(root, entry[2].decode("ascii"), limit + 1, deadline)
    return content if content is not None and len(content) <= limit else None


def python_pins(root, revision, source_path, deadline):
    # Every pin from the repository root down to the file's directory, in one tree read.
    pins = [str(directory / ".python-version") for directory in PurePosixPath(source_path).parents]
    return coverage_git(root, "ls-tree", "-z", "--full-tree", revision, "--", *pins, deadline=deadline)


def python_grammar_pinned(root, head, base_root, base, path, deadline):
    """The nearest pin does not say which interpreter runs a file: CI started at the root can
    import a module under a nested pin. Only an unambiguous chain counts: a root pin, and it and
    every nested pin on the path select the reviewer's grammar, unchanged in both revisions."""
    try:
        try:
            before = python_pins(base_root, base, path, deadline)
        except (ReviewError, OSError, subprocess.SubprocessError):
            if root == base_root:
                return False
            before = python_pins(root, base, path, deadline)
        pins = python_pins(root, head, path, deadline)
        # Comparing the paths, modes and blob IDs also detects newly introduced and
        # removed nested overrides even when their text equals the outer pin.
        if not pins or pins != before or not pins.endswith(b"\0"):
            return False
        rows = [row.partition(b"\t") for row in pins[:-1].split(b"\0")]
        if b".python-version" not in (name for _, _, name in rows):
            return False
        for meta, _, _ in rows:
            entry = meta.split()
            if len(entry) != 3 or entry[:2] != [b"100644", b"blob"]:
                return False
            content = blob_prefix(root, entry[2].decode("ascii"), 65, deadline)
            if content is None or len(content) > 64 or PYTHON_PIN.fullmatch(content) is None:
                return False
        return True
    except (ReviewError, ValueError, OSError, subprocess.SubprocessError):
        return False


def parse_python(content, path):
    # Compile without executing: ast.parse alone accepts code the interpreter rejects,
    # such as a top-level return. The interpreter's warning filters must not decide
    # validity either: under -W error a SyntaxWarning would read as a parse error.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            compile(content, path, "exec", dont_inherit=True)
        except SyntaxError as error:
            # The integer digit limit is process state (PYTHONINTMAXSTRDIGITS), not grammar.
            if "integer string conversion" in str(error.msg):
                raise ValueError("decimal literal over this process's digit limit") from error
            raise


def has_shebang(content):
    return content.partition(b"\n")[0].removeprefix(BOM_UTF8).lstrip().startswith(b"#!")


def python_syntax_checks(root, head, files, *, base_root, base):
    """Optional corroboration for a new parse error in a modified regular Python file."""
    if not valid_sha(base):
        return []
    results = []
    deadline = time.monotonic() + 10
    for file in files:
        if time.monotonic() >= deadline:
            break
        if not file.path.endswith(".py") or file.status not in ("modified", "M") or file.patch_unavailable:
            continue
        try:
            content = python_source(root, head, file.path, deadline)
            if content is None:
                continue
            try:
                parse_python(content, file.path)
            except SyntaxError as error:
                if type(error.lineno) is not int or error.lineno < 1:
                    continue
                old = python_source(base_root, base, file.path, deadline)
                if old is None and root != base_root:
                    old = python_source(root, base, file.path, deadline)
                if old is None:
                    continue
                parse_python(old, file.path)
                grammar = None
                # A script can select its own interpreter independently of the repository pin.
                if (not has_shebang(content) and not has_shebang(old)
                        and python_grammar_pinned(root, head, base_root, base, file.path, deadline)):
                    grammar = PYTHON_GRAMMAR
                finding = dict(path=file.path, line=error.lineno, rule=PYTHON_SYNTAX, message=error.msg)
                results.append(dict(tool=PYTHON_SYNTAX, state="complete", source="local", preimage=base,
                                    grammar=grammar, findings=[finding]))
        except (ReviewError, ValueError, SyntaxError, RecursionError, MemoryError, OSError, subprocess.TimeoutExpired):
            # Without a readable, previously valid preimage, this check cannot corroborate a repair.
            # Source too complex for the parser's stack raises MemoryError and proves nothing either.
            continue
    return results
