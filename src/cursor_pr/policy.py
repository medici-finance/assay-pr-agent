"""Findings for changes to the files that govern how a change is checked.

Whatever judges a change must come from outside it, so an edit to review, CI, ownership or scanner
policy is a finding of its own. These findings are made from the patch alone: no model sees them,
keeps them or drops them, and repository guidance cannot remove them.
"""
import os
import re

from unidiff.errors import UnidiffParseError

from . import severity
from .source import ReviewError, hunks

SETTING = "REVIEW_POLICY_PATHS"
RULE = "review-policy-change"
# A pattern without a slash matches a file name at any depth; one with a slash matches from the
# repository root. `*` and `?` stay within one path segment, `**` spans any number of them.
DEFAULTS = (
    ".assay-review.md", "AGENTS.md", "CLAUDE.md", ".claude/**",
    ".github/workflows/**", "CODEOWNERS", ".gitlab-ci.yml", ".gitlab/ci/**", ".pre-commit-config.yaml",
    ".shellcheckrc", ".eslintrc*", ".semgrepignore", "osv-scanner.toml",
    ".hadolint.yaml", ".hadolint.yml", "zizmor.yml", "zizmor.yaml", "actionlint.yaml", "actionlint.yml",
    "pytest.ini", "eslint.config.*", ".semgrep.yml", ".semgrep.yaml", ".semgrep/**", ".github/actions/**",
    "**/.cursor/rules/**", ".cursorrules", "GEMINI.md", ".gemini/**", ".github/copilot-instructions.md",
    ".github/instructions/**", ".eslintignore",
)


def key_value(key, value):
    """A YAML or JSON `key: value` pair, either side optionally quoted, as a pattern."""
    quote = "['\"]?"
    return rf"(?<![\w-]){quote}{key}{quote}\s*:\s*{quote}{value}{quote}(?![\w-])"


# Added text that loosens a check. A keyword must start a word, where `_` also ends one, so `CI_SKIP`
# and `LINT_DISABLE` count and "shallow" does not; `-Dskip` covers Maven's `-DskipTests`. Key and value
# pairs go through key_value, so `if: false`, `"if": false` and `'if': "${{ false }}"` all count.
# It errs toward high: any removed line counts as weakening on its own.
WEAKENING = re.compile("|".join((
    r"(?<![a-z0-9])(ignore|skip|disable|allow|exclud)", r"-Dskip", r"continue-on-error", r"pull_request_target",
    r"write-all", key_value("if", r"(\$\{\{\s*)?false(\s*\}\})?"), key_value("secrets", "inherit"),
    r"\|\|\s*true\b", r"--no-verify", r"skippermissions", r"bypasspermissions", r"\bset\s+\+e\b", r"--exit-zero",
)), re.IGNORECASE)


def every_line_loosens(path):
    """In an ownership or ignore file, any added line can take a path out of review or a scan."""
    name = path.rpartition("/")[2]
    return name == "CODEOWNERS" or name.endswith("ignore")


RUBRIC = ("Changes to files that control review, CI, ownership or scanner policy are in scope; "
          "flag any that weaken checks.")
REMOVED = ("removed", "deleted", "D")


def patterns():
    """The configured patterns, compiled. Unset means the defaults; set and blank turns the check off."""
    value = os.environ.get(SETTING)
    entries = DEFAULTS if value is None else [part.strip() for part in value.split(",") if part.strip()]
    compiled = []
    for entry in entries:
        parts = entry.split("/")
        if not entry.isprintable() or any(part in ("", ".", "..") for part in parts):
            raise ReviewError(f"{SETTING} entries must be repository-relative glob patterns")
        compiled.append(compile_glob(entry))
    return compiled


def compile_glob(pattern):
    text = []
    for index, part in enumerate(pattern.split("/")):
        if part == "**":
            text.append("(?:[^/]+/)*")
            continue
        segment = "".join("[^/]*" if char == "*" else "[^/]" if char == "?" else re.escape(char) for char in part)
        text.append(segment + "/")
    body = "".join(text)
    body = body[:-1] if body.endswith("/") else body.removesuffix("(?:[^/]+/)*") + "(?:[^/]+/)*[^/]+"
    prefix = "" if "/" in pattern else "(?:[^/]+/)*"
    return re.compile(prefix + body)


def matches(path, compiled):
    return any(pattern.fullmatch(path) for pattern in compiled)


def scan(file):
    """(first weakening added line, first added line, first removed base line, head line beside it)."""
    weakening = first_added = removed = beside = None
    loosens = every_line_loosens(file.path)
    for hunk in hunks(file):
        previous = None
        pending = False
        for row in hunk:
            if row.is_removed:
                if removed is None:
                    removed, pending = row.source_line_no, True
                    beside = previous
            elif row.target_line_no is not None:
                if pending:
                    # Prefer the head line that now stands where the removed one was.
                    beside, pending = row.target_line_no, False
                previous = row.target_line_no
                if row.is_added:
                    first_added = first_added or row.target_line_no
                    if weakening is None and (loosens or WEAKENING.search(row.value)):
                        weakening = row.target_line_no
    return weakening, first_added, removed, beside


def finding(file, path, renamed_from="", brought_from=""):
    detail, line, base = "", None, None
    level = "medium"
    lines, unreadable = None, False
    if file.patch and not file.patch_unavailable:
        try:
            lines = scan(file)
        except (ReviewError, UnidiffParseError):
            unreadable = True
    if lines is None:
        level = "high"
        if file.status in REMOVED:
            detail = "This change deletes it."
        elif unreadable:
            detail = "Its patch could not be read, so it could not be checked for weakened lines."
        elif renamed_from:
            detail = "It was moved from a policy path."
        elif file.patch_unavailable:
            detail = "Its patch is not available, so it could not be checked for weakened lines."
        else:
            detail = "This change adds, moves or changes the mode of it without a text change."
        if brought_from:
            detail += f" Its content came from {brought_from}, outside the policy paths, and was not checked."
    else:
        weakening, first_added, removed, beside = lines
        if removed is not None and file.status in REMOVED:
            level, line, base = "high", None, removed
            detail = "This change deletes it."
        elif removed is not None:
            # Cite the line that loosens a check when there is one: it is the line a maintainer must see.
            level, line, base = "high", weakening or beside, removed
            detail = f"This change removes lines from it, starting at base line {removed}."
            if weakening is not None:
                detail += f" Head line {weakening} adds text that can loosen a check."
        elif weakening is not None:
            level, line = "high", weakening
            detail = f"Head line {weakening} adds text that can loosen a check."
        else:
            line = first_added
            detail = "This change adds or edits lines in it."
        if renamed_from:
            level = "high"
            detail += " It was also moved from a policy path."
        if brought_from:
            level = "high"
            detail += (f" Its content came from {brought_from}, outside the policy paths, and only the lines "
                       "the patch shows were checked.")
    name = renamed_from or path
    message = (f"{name} governs how changes are checked: review, CI, ownership or scanner policy. "
               f"{detail} A change to it must be reviewed by a maintainer before it takes effect.")
    row = {"path": path, "line": line, "end_line": line, "title": "Review policy file changed",
           "message": message, "severity": level, "rule": RULE}
    if base is not None:
        row["base_line"] = base
    return row


def findings(files):
    """One finding per changed file at or moved from a policy path, most severe first."""
    compiled = patterns()
    if not compiled:
        return []
    rows = []
    for file in files:
        # A copy leaves its source in place; a rename moves it, even to another policy path, which can
        # stop a workflow from running.
        moved = file.previous if (file.previous and file.previous != file.path and file.status != "copied"
                                  and matches(file.previous, compiled)) else ""
        # A file renamed or copied in from elsewhere brings content the patch does not show.
        # A copy within the policy paths is judged on its own diff.
        brought = file.previous if (file.previous and file.previous != file.path and not moved
                                    and not matches(file.previous, compiled)
                                    and matches(file.path, compiled)) else ""
        if moved or matches(file.path, compiled):
            rows.append(finding(file, file.path, renamed_from=moved, brought_from=brought))
    return sorted(rows, key=severity.rank)
