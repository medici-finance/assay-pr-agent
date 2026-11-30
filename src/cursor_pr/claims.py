"""Check a change's own claims against its diff: tests claimed, scope and placeholder code.

Every check here is made from the change's file list, its patches, its title and its description,
with no model call. The results are advisories: they never enter a prompt, the findings cap, the
check conclusion, the exit code or shepherd readiness. Each rule errs toward saying nothing: a
missed case costs less than an advisory that cries wolf on every change.

The two claim checks (tests claimed and scope) read the forge description, and run only when it
is complete. A truncated description may qualify a claim in the part that was cut, commit messages
describe history rather than the final patch, and no description makes no claim. The placeholder
check reads only added lines, so it runs on every review.
"""
import re
from os.path import commonprefix

from unidiff.errors import UnidiffParseError

from .scanners import fence, withheld
from .source import TRUNCATED, ReviewError, hunks

SETTING = "REVIEW_CLAIM_CHECKS"
TOUCH_CHARS = 20000
# Past these, the scope check does not run: comparing every word of every file would cost too much.
SCOPE_FILES = 100
SCOPE_WORDS = 300
# Bounds on what one review reports, so a large change cannot flood the JSON or the comment.
STUB_ROWS = 20
SCOPE_PATHS = 10
CLAIM_CHARS = 100
COMMENT_STUBS = 8
COMMENT_SCOPE_PATHS = 5

SKIPPED = {
    "truncated": ("the description is truncated, so a claim could be qualified in the part that was cut; "
                  "the tests-claimed and scope checks did not run"),
    "missing": "the change has no description, so it makes no claim to check",
    "history": "a local or CI review reads commit messages, which describe history rather than the final patch",
}

# A path that may be a test: any mention of test or spec, broadly, so `contest.py` counts too. Counting
# too much as a test only ever hides a tests-claimed or placeholder advisory, never raises one.
TEST_PATH = re.compile(r"test|spec|fixture|mock|fake|stub|example|sample|demo|\.cy\.|(?:^|/)(?:e2e|t|features?|cypress)/|"
                       r"\.feature$|\.t$|(?:^|/)it/|IT\.(?:java|kt)$|\.robot$", re.IGNORECASE)
# Added lines that hold tests in a source file, as Rust's `#[cfg(test)]` module or a Go `func TestX` does.
INLINE_TEST = re.compile(r"^\+.*\btest", re.IGNORECASE | re.MULTILINE)
# Files that hold placeholders on purpose: project templates and scaffolds.
TEMPLATES = re.compile(r"(?:^|/)(?:templates?|scaffolds?|skeletons?|boilerplate|starters?|blueprints?)/|cookiecutter|\{\{",
                       re.IGNORECASE)
DOC_PATH = re.compile(r"(^|/)(docs?|documentation)/|\.(md|mdx|rst|txt|adoc|org)$|(^|/)(readme|changelog|changes|"
                      r"license|licence|notice|authors|contributing)[^/]*$", re.IGNORECASE)
VENDORED = re.compile(r"(^|/)(vendor|vendored|third_party|third-party|node_modules|generated|gen)/|\.pb\.go$|"
                      r"_pb2\.py$|\.pyi$|\.min\.js$", re.IGNORECASE)
MANIFEST = re.compile(r"(^|/)(package(-lock)?\.json|pnpm-lock\.yaml|yarn\.lock|pyproject\.toml|setup\.(py|cfg)|"
                      r"requirements[^/]*\.txt|uv\.lock|poetry\.lock|pipfile(\.lock)?|go\.(mod|sum)|"
                      r"cargo\.(toml|lock)|gemfile(\.lock)?|pom\.xml|build\.gradle(\.kts)?|[^/]*\.lock)$",
                      re.IGNORECASE)
# A first directory that only holds other areas, such as `src/app` and `src/lib`: the area is one level deeper.
CONTAINERS = {"src", "lib", "libs", "pkg", "pkgs", "packages", "apps", "app", "cmd", "internal", "services",
              "modules", "crates", "components", "plugins", "source", "sources"}
# Path words too common to tell one area from another.
GENERIC = {"src", "lib", "libs", "pkg", "app", "apps", "cmd", "internal", "main", "index", "init", "core",
           "common", "util", "utils", "helper", "helpers", "base", "the", "and", "for", "with", "from",
           "py", "js", "ts", "tsx", "jsx", "go", "rs", "rb", "java", "kt", "cs", "md", "json", "yaml", "yml",
           "toml", "txt", "cfg", "ini", "xml", "html", "css", "scss", "sql", "sh", "mod", "sum"}


def is_test(path):
    return bool(TEST_PATH.search(path))


def accompanies(path):
    """Files that routinely travel with any change, so the scope check never counts them."""
    return (is_test(path) or bool(DOC_PATH.search(path)) or bool(MANIFEST.search(path)) or bool(VENDORED.search(path))
            or "/" not in path or any(part.startswith(".") for part in path.split("/")))


# ---- Tests claimed ----

# A claim is one of three narrow phrasings, with tests as the direct object or subject: "adds regression
# tests", "wrote a new unit test", "tests were added", "with tests". A verb a few words away from "test", as in
# "adds a parser for JUnit test reports", is not one: accepting less is what keeps the advisory quiet.
# The base forms (add, write, update) count only in the title, where they are the usual imperative. In the
# description they are as often a list of work still to do ("- add tests for the error paths").
VERBS = r"(?:adds|added|adding|writes|wrote|written|writing|updates|updated|updating)"
TITLE_VERBS = r"(?:add|write|update|adds|added|adding|writes|wrote|written|writing|updates|updated|updating)"
KINDS = r"(?:(?:a|an|new|more|some|the|unit|integration|regression|e2e|end-to-end|failing|parser|focused)\s+){0,3}"
END = r"(?=\s*(?:$|,|\.|for\b|to\s+cover\b|that\b|which\b|covering\b))"
TITLE_CLAIM = re.compile(rf"\b{TITLE_VERBS}\s+{KINDS}tests?\b{END}", re.IGNORECASE)
CLAIMS = (
    re.compile(rf"\b{VERBS}\s+{KINDS}tests?\b{END}", re.IGNORECASE),
    re.compile(r"^\s*(?:new\s+|unit\s+|regression\s+)?tests?\s+(?:are\s+|were\s+|have\s+been\s+|has\s+been\s+)"
               r"(?:added|updated|written)(?:\s+(?:for|to\s+cover)\b.*)?$", re.IGNORECASE),
    re.compile(r"\b(?:with|plus)\s+(?:new\s+|unit\s+|regression\s+|integration\s+)?tests\s*$", re.IGNORECASE),
)
# Words that turn a mention of tests into anything but a claim that this change adds them.
# A product feature named a test, such as an A/B test, a speed test or test IDs.
FEATURE_TESTS = re.compile(r"\b(?:a/?b|split|speed|load|smoke|stress|canary|usability|blood|driving)[\s-]+tests?\b|"
                           r"\btests?[\s-]+(?:ids?|page|pages|endpoint|endpoints|button|buttons|mode|user|users)\b",
                           re.IGNORECASE)
HEDGES = re.compile(r"\b(?:ci|pipeline|no|not|none|without|never|n't|cannot|can't|untested|skip|skipped|todo|tbd|follow-?up|"
                    r"later|missing|existing|future|will|would|should|could|need|needs|needed|please|may|might|"
                    r"if|unless|whether|planned|previous|previously|earlier|upstream|another|separate|remaining)\b|n't\b|#\d+",
                    re.IGNORECASE)


def sentences(text):
    """The description's prose, without templates, code, quotes and unticked boxes, split into sentences."""
    text = re.sub(r"<!--.*?(?:-->|$)", " ", text, flags=re.DOTALL)
    # A fence opens and closes only at the start of a line; a fence mentioned inside prose is left alone.
    text = re.sub(r"^[ \t]*(```|~~~).*?(?:^[ \t]*\1|\Z)", " ", text, flags=re.DOTALL | re.MULTILINE)
    text = re.sub(r"`[^`\n]*`", " ", text)
    kept = [line for line in text.splitlines()
            if not re.match(r"\s*(?:[-*+]|\d+[.)])\s*\[\s\]", line) and not re.match(r"\s*>", line)]
    # A hard-wrapped paragraph is one run of prose: join a line to the one before unless it starts a list item,
    # a heading or a new paragraph, so "I haven't\nadded tests" keeps its negation.
    joined = []
    for line in kept:
        if joined and joined[-1].strip() and line.strip() and not re.match(r"\s*(?:[-*+]\s|\d+[.)]\s|#)", line):
            joined[-1] += " " + line.strip()
        else:
            joined.append(line)
    kept = joined
    # A template label about tests, answered or not ("Tests added: no", "### Tests"), makes the whole
    # description unreadable as a claim: its answer can sit in another sentence.
    if any(re.search(r"\btests?\b[^\n]*[:?]|^\s*#+.*\btests?\b", line, re.IGNORECASE) for line in kept):
        return None
    return [part.strip() for part in re.split(r"[.!?;:\n]+(?:\s|$)|\n", "\n".join(kept)) if part.strip()]


def tests_claim(title, description):
    """The sentence claiming tests were added or updated, or None. Any hedged mention of tests cancels it."""
    claim = None
    parts = [sentences(title), sentences(description)]
    if None in parts:
        return None
    for in_title, sentence in [(True, part) for part in parts[0]] + [(False, part) for part in parts[1]]:
        if not re.search(r"\btests?\b", sentence, re.IGNORECASE):
            continue
        if HEDGES.search(sentence) or FEATURE_TESTS.search(sentence):
            return None
        patterns = (*CLAIMS, TITLE_CLAIM) if in_title else CLAIMS
        if claim is None and any(pattern.search(sentence) for pattern in patterns):
            claim = sentence
    return claim


# ---- Scope ----

def words(text):
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)  # invalidateQueries -> invalidate queries
    return {word for word in re.split(r"[^a-z0-9]+", text.lower()) if len(word) >= 3 and word not in GENERIC}


def named(path, mentioned):
    """Whether a word of the path is one the title or description uses, starts or ends one of four letters or
    more, or shares its first five letters with one: `cache` and `cached`, `evicts` and `eviction`."""
    return any(same_stem(part, word) for part in words(path) for word in mentioned)


def singular(word):
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def same_stem(part, word):
    part, word = singular(part), singular(word)
    return (part == word or (min(len(part), len(word)) >= 4 and (part.startswith(word) or word.startswith(part)))
            or len(commonprefix((part, word))) >= 5)


def area(path):
    parts = path.split("/")[:-1]
    if parts and parts[0].lower() in CONTAINERS and len(parts) > 1:
        return "/".join(parts[:2])
    return parts[0] if parts else ""


def touches(file, mentioned):
    """Whether the file's changed lines use a word of five letters or more from the title or description,
    as a call site of a renamed function does."""
    if not file.patch or file.patch_unavailable:
        return True  # Lines nobody read cannot show the file is out of scope.
    wanted = {singular(word) for word in mentioned if len(word) >= 5}
    changed = "\n".join(line[1:] for line in (file.patch or "").splitlines() if line[:1] in "+-" and line[:3] not in ("+++", "---"))
    if len(changed) > TOUCH_CHARS:
        return True  # Only part of it would be read, and the unread part could use the word.
    found = {singular(part) for part in words(changed)}
    if found & wanted:
        return True
    return any(same_stem(part, word) for part in found for word in wanted)


def scope(files, title, description):
    """(advisory or None, reason the check did not apply or None)."""
    mentioned = words(title) | words(description)
    candidates = sorted({f.path for f in files if not accompanies(f.path)})
    if len(candidates) > SCOPE_FILES or len(mentioned) > SCOPE_WORDS:
        return None, (f"the change has more than {SCOPE_FILES} source files or the description more than "
                      f"{SCOPE_WORDS} distinct words, past the check's bound")
    named_paths = [path for path in candidates if named(path, mentioned)]
    if not named_paths:
        return None, "the title and description name none of the changed source files"
    # Any named file below the root marks its area, a file the broad test match set aside included.
    areas = {area(f.path) for f in files if "/" in f.path and named(f.path, mentioned)}
    patches = {f.path: f for f in files}
    outside = [path for path in candidates if path not in named_paths and area(path) not in areas
               and not touches(patches[path], mentioned)]
    if not outside:
        return None, None
    return {"check": "scope", "paths": outside[:SCOPE_PATHS], "outside": len(outside),
            "named_areas": sorted(areas)[:SCOPE_PATHS],
            "detail": "Changed files lie outside every area the title and description name."}, None


# ---- Placeholder code ----

# Each pattern is tried only on the code part of an added line, in files of the language it belongs to.
LINE_STUBS = (
    # Only todo!(): Rust documents it as work still to do, while unimplemented!() is also how a type refuses a
    # trait method on purpose, and how a test mock fills methods it never calls.
    (re.compile(r"\btodo!\s*\("), (".rs",), "a Rust todo macro"),
    (re.compile(r"(?<![\w.])TODO\(\s*(?:\"|\))"), (".kt", ".kts"), "a Kotlin TODO() call"),
)
RUST_LIFETIME = re.compile(r"'(?:[A-Za-z_]\w*|_)\b(?!')")
QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|`[^`]*`')
# An error whose message starts by saying the code is a placeholder.
# Only a message that is the placeholder word alone or followed by a colon, a dash or a stop: `TODO`,
# `TODO: read the file`. "todo not found", "todo.json missing" or "placeholder: must be text" are domain errors.
# The markers are matched in capitals only, as they are written: "todo: title is required" is a domain error.
RAISED = re.compile(r"\b(?:raise|throw|panic)\b[^\"'`;{}:]{0,60}[\"'`]\s*(?:(?:TODO|TBD|FIXME)\s*(?:[:.!-](?:\s|[\"'`])|[\"'`])|"
                    r"(?i:placeholder)\s*(?:[.!](?:\s|[\"'`])|[\"'`]))")
# In Go, a panic that says the code is not implemented. A thrown error saying so is left alone elsewhere: in
# JavaScript it is how a base class declares an abstract method, C#'s NotImplementedException is the usual body
# of a member a type leaves unsupported on purpose, and a 501 response says "Not Implemented" by design.
# Python's NotImplementedError counts only as a new function's whole body.
NOT_IMPLEMENTED = re.compile(r"\bpanic\(\s*[\"'`]\s*not[\s_-]?implemented\b", re.IGNORECASE)
# The note must start with the unfinished work: "TODO: implement retries", not "TODO: drop once upstream implements".
# In capitals, as markers are written, so a "Todo" item in a to-do app is not one; "implementation" is not the work.
TODO = re.compile(r"\b(?:TODO|FIXME)\b(?:\([^)]*\))?\s*[:-]?\s*(?i:implement(?:s|ed|ing)?|stub(?:s|bed)?|placeholder|"
                  r"fill\s+in|finish)\b")
DEF = re.compile(r"^(\s*)(?:async\s+)?def\s+(\w+)")
ABSTRACT_DECORATOR = re.compile(r"^\s*@.*\b(?:abstract\w*|overload|singledispatch\w*)\b")
OVERRIDE_HINT = re.compile(r"subclass|override|abstract|implemented\s+by|must\s+(?:be\s+)?implement", re.IGNORECASE)
RETURNS_VALUE = re.compile(r"->\s*(?!None\b|NoReturn\b|Never\b)[\w\[]")


def python_body(rows, index):
    """The kind of placeholder that forms the whole body of the function an added `def` starts at rows[index]."""
    first = rows[index].value.rstrip("\n")
    match = DEF.match(first)
    indent, name = len(match.group(1)), match.group(2)
    if "noop" in name.lower() or re.search(r"(?:^|_)nop(?:_|$)", name.lower()):
        return None
    # The decorators right above, added or not.
    above = index - 1
    while above >= 0 and (rows[above].is_removed or rows[above].value.strip().startswith("@")):
        if not rows[above].is_removed and ABSTRACT_DECORATOR.match(rows[above].value):
            return None
        above -= 1
    # A method is left alone: a class can declare an informal interface or refuse an operation on purpose
    # with exactly this body, and the class around it says which.
    if indent:
        return None
    # The signature, which can span lines, ends at the first added line ending in a colon.
    signature, position = first, index
    while not re.search(r":\s*(?:#.*)?$", rows[position].value.rstrip("\n")) and \
            not re.search(r"\)\s*(?:->[^:]*)?:\s*\S", rows[position].value):
        position += 1
        if position >= len(rows) or not rows[position].is_added or position - index > 12:
            return None
        signature += rows[position].value.rstrip("\n")
    # A one-line body after the colon on the signature line.
    inline = re.search(r"\)\s*(?:->[^:]*)?:\s*(\S.*)$", split_comment(rows[position].value.rstrip("\n"))[0])
    body, todo, notes, start = [], False, [], None
    if inline:
        body = [inline.group(1).strip()]
    else:
        in_docstring = None
        for start, row in enumerate(rows[position + 1:], position + 1):
            if not row.is_added:
                return None
            text = row.value.strip()
            if in_docstring:
                notes.append(text)
                if in_docstring in text:
                    in_docstring = None
                continue
            if not text:
                continue
            if text.startswith("#"):
                notes.append(text)
                todo = todo or bool(TODO.search(text))
                continue
            opening = re.match(r"[rRuUbBfF]{0,2}(\"\"\"|''')", text)
            if opening:
                notes.append(text)
                if text.count(opening.group(1)) < 2:
                    in_docstring = opening.group(1)
                continue
            body = [text]
            break
    if not body:
        return None
    statement = body[0]
    if re.fullmatch(r"pass\s*(?:#.*)?", statement):
        # A function promising a value, or marked unfinished, that does nothing.
        if (RETURNS_VALUE.search(QUOTED.sub('""', split_comment(signature)[0])) or todo or TODO.search(statement)) \
                and not continues(rows, start):
            return "a new function whose whole body is pass"
        return None
    # With a message of its own, NotImplementedError usually explains an operation left unsupported on purpose.
    if re.fullmatch(r"raise\s+NotImplementedError(?:\(\s*\))?\s*(?:#.*)?", statement) \
            and not OVERRIDE_HINT.search(" ".join([*notes, statement])):
        return "a new function whose whole body raises NotImplementedError"
    return None


def continues(rows, start):
    """Whether the body that opens at rows[start] holds another statement, or may: a row the patch does not add
    before the body ends leaves it unknown. A one-line body (start None) holds nothing more."""
    if start is None:
        return False
    indent = indentation(rows[start].value)
    for row in rows[start + 1:]:
        text = row.value.strip()
        if not text:
            continue
        if indentation(row.value) < indent:
            return False
        if not row.is_added or not text.startswith("#"):
            return True
    return False


def indentation(text):
    return len(text) - len(text.lstrip(" \t"))


C_LIKE = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".vue", ".svelte", ".rs", ".c", ".h", ".cc",
          ".cpp", ".hpp", ".m", ".mm", ".cs", ".java", ".kt", ".kts", ".go", ".swift", ".scala", ".groovy", ".dart",
          ".php", ".zig", ".sol")


def raised(code):
    """Whether a RAISED match starts outside every quoted string, so `"raise ValueError('TODO')"` is data."""
    quoted = [match.span() for match in QUOTED.finditer(code)]
    return any(not any(begin <= match.start() < end for begin, end in quoted) for match in RAISED.finditer(code))


def split_comment(text, hash_comments=True, slash_comments=True):
    """(code, comment) of one line: the comment starts at the first `#` (where the language uses it), `//` or
    `/*` outside a quoted string."""
    stripped = text.lstrip()
    if stripped.startswith(("*", "<!--")):
        return "", stripped
    quote, index = None, 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = None
        elif char in "\"'`":
            quote = char
        elif (char == "#" and hash_comments and (index == 0 or text[index - 1] in " \t")) \
                or (slash_comments and text.startswith(("//", "/*"), index)):
            return text[:index], text[index:]
        index += 1
    return text, ""


def file_stubs(file):
    rows_found = []
    python = file.path.endswith(".py")
    # A Rust file whose patch touches a test module may fill a mock's unused methods with placeholders.
    if file.path.endswith(".rs") and "cfg(test)" in (file.patch or ""):
        return []
    for hunk in hunks(file):
        rows = list(hunk)
        for index, row in enumerate(rows):
            if not row.is_added or row.target_line_no is None:
                continue
            text = row.value.rstrip("\n")
            c_like = file.path.endswith(C_LIKE)
            if file.path.endswith(".rs"):
                text = RUST_LIFETIME.sub("", text)  # `'a` is not a quote: drop lifetimes before reading strings.
            code, comment = split_comment(text, hash_comments=not c_like, slash_comments=c_like)
            kind = None
            if python and DEF.match(code):
                kind = python_body(rows, index)
            if kind is None and code.strip():
                for pattern, suffixes, label in LINE_STUBS:
                    if file.path.endswith(suffixes) and pattern.search(QUOTED.sub('""', code)):
                        kind = label
                        break
            if kind is None and raised(code):
                kind = "an error raised as a placeholder"
            if kind is None and file.path.endswith(".go") and "501" not in code and NOT_IMPLEMENTED.search(code):
                kind = "an error saying the code is not implemented"
            if kind is None and comment and TODO.search(comment):
                kind = "a comment marking unfinished work"
            if kind:
                rows_found.append({"check": "stub", "path": file.path, "line": row.target_line_no, "kind": kind})
    return rows_found


def stubs(files):
    """(advisories, paths whose patch could not be read, advisories left out by the bound)."""
    found, unread = [], []
    for file in files:
        if (is_test(file.path) or DOC_PATH.search(file.path) or VENDORED.search(file.path) or TEMPLATES.search(file.path)
                or MANIFEST.search(file.path)):
            continue
        if file.status in ("removed", "deleted", "D"):
            continue
        if not file.patch or file.patch_unavailable:
            if file.patch_unavailable:
                unread.append(file.path)
            continue
        try:
            found.extend(file_stubs(file))
        except (ReviewError, UnidiffParseError):
            unread.append(file.path)
    return found[:STUB_ROWS], sorted(unread), max(0, len(found) - STUB_ROWS)


# ---- The report ----

def check(files, title, description, kind):
    """The `change_claims` report. `kind` is how the description reached the review: `author` when a forge
    description is complete, `truncated`, `missing` (a forge change without one) or `history`."""
    if kind == "author" and any(text.endswith(TRUNCATED) for text in (title, description)):
        kind = "truncated"
    if kind == "author" and not description:
        kind = "missing"
    advisories = []
    result = {"state": "checked", "claims": "checked" if kind == "author" else "skipped"}
    if kind != "author":
        result["reason"] = SKIPPED.get(kind, SKIPPED["missing"])
        result["description"] = kind
    else:
        claim = tests_claim(title, description)
        # A deleted test file is not evidence that tests were added or updated.
        present = [f for f in files if f.status not in ("removed", "deleted", "D")]
        if claim is not None and not any(is_test(f.path) or INLINE_TEST.search(f.patch or "") or f.patch_unavailable
                                         for f in present):
            advisories.append({"check": "tests-claimed", "claim": claim[:CLAIM_CHARS],
                               "detail": "The description says tests were added or updated, "
                                         "and no changed path looks like a test."})
        advisory, reason = scope(files, title, description)
        result["scope"] = "checked" if reason is None else "skipped"
        if reason:
            result["scope_reason"] = reason
        if advisory:
            advisories.append(advisory)
    found, unread, omitted = stubs(files)
    advisories.extend(found)
    result["advisories"] = advisories
    if unread:
        result["stubs_unchecked"] = unread
    if omitted:
        result["stubs_omitted"] = omitted
    return result


def disabled(reason):
    """The report when the operator turned the checks off: no check ran, and the comment shows nothing."""
    return {"state": "disabled", "reason": reason, "advisories": []}


def shown(path, limit=200):
    text = " ".join(path.splitlines())
    return "a withheld identifier" if withheld(text) else fence(text, limit)


def summary(result):
    """Rows for the posted comment. A clean result says nothing; a truncated description always says why."""
    if not result or result.get("state") == "disabled":
        return []
    advisories = result.get("advisories", [])
    truncated = result.get("description") == "truncated"
    failed = result.get("claims") == "failed"
    if not advisories and not truncated and not failed and not result.get("stubs_unchecked"):
        return []
    rows = ["Change claim advisories, from the diff alone: no model tokens, and they do not affect the result."]
    if result.get("claims") == "skipped" and (advisories or truncated):
        rows.append(f"Claim checks skipped: {result['reason']}.")
    if failed:
        rows.append(f"Claim checks did not finish: {fence(result['reason'], 120)}.")
    stub_rows = []
    for item in advisories:
        if item["check"] == "tests-claimed":
            rows.append("- Tests claimed: the description says tests were added or updated, "
                        "and no changed path looks like a test.")
        elif item["check"] == "scope":
            listed = ", ".join(shown(path, 120) for path in item["paths"][:COMMENT_SCOPE_PATHS])
            more = item["outside"] - min(len(item["paths"]), COMMENT_SCOPE_PATHS)
            rows.append(f"- Scope: {item['outside']} changed file{'s' if item['outside'] != 1 else ''} outside the "
                        f"areas the title and description name: {listed}" + (f" and {more} more" if more > 0 else "")
                        + ".")
        else:
            stub_rows.append(f"- Placeholder code at {shown(item['path'], 120)}:{item['line']} — {item['kind']}.")
    rows.extend(stub_rows[:COMMENT_STUBS])
    shown_rows = min(len(stub_rows), COMMENT_STUBS)
    in_json, beyond = len(stub_rows) - shown_rows, result.get("stubs_omitted", 0)
    if in_json or beyond:
        rows.append(f"- {in_json + beyond} more placeholder rows not shown"
                    + (f"; the JSON report lists {in_json} of them." if beyond else "; they are in the JSON report."))
    if unread := result.get("stubs_unchecked"):
        rows.append(f"Placeholder check incomplete: {len(unread)} changed file patch"
                    f"{'es' if len(unread) != 1 else ''} could not be read.")
    return rows
