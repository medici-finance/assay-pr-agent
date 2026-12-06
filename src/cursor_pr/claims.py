"""Check a change's own claims against its diff: tests claimed, scope and placeholder code.

Every check here is made from the change's file list, its patches, its title and its description,
with no model call. The results are advisories: they never enter a prompt, the findings cap, the
check conclusion, the exit code or shepherd readiness. Each rule errs toward saying nothing: a
missed case costs less than an advisory that cries wolf on every change.

The two claim checks (tests claimed and scope) read the forge description, and run only when it
is complete. A truncated description may qualify a claim in the part that was cut, commit messages
describe history rather than the final patch, and no description makes no claim. The placeholder
check reads only added lines, so it runs on every review.

Nothing here lexes code or Markdown by hand where a parser exists. The description goes through a
CommonMark parser and only paragraph, list and heading text is read; added Python goes through `ast`
and `tokenize`, and a run of added lines that does not parse gives no advisory.
"""
import ast
import io
import re
import textwrap
import tokenize
import warnings
from os.path import commonprefix

from markdown_it import MarkdownIt
from unidiff.errors import UnidiffParseError

from .scanners import fence, withheld
from .source import TRUNCATED, ReviewError, hunks

SETTING = "REVIEW_CLAIM_CHECKS"
TOUCH_CHARS = 20000
# Past these, the scope check does not run: comparing every word of every file would cost too much.
SCOPE_FILES = 100
SCOPE_WORDS = 300
SCOPE_ALL_FILES = 2000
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
# The verb must be the sentence's main verb: at its start, after at most a subject such as "this change", "I"
# or "we" and an auxiliary. "Fixes a race exposed by the newly added tests" is not a claim.
SUBJECT = r"^\s*(?:(?:this\s+(?:pr|change|commit|patch|mr)|it|i|we|also|and)\s+){0,2}(?:has\s+|have\s+)?"
TITLE_CLAIM = re.compile(rf"{SUBJECT}{TITLE_VERBS}\s+{KINDS}tests?\b{END}", re.IGNORECASE)
CLAIMS = (
    re.compile(rf"{SUBJECT}{VERBS}\s+{KINDS}tests?\b{END}", re.IGNORECASE),
    re.compile(r"^\s*(?:new\s+|unit\s+|regression\s+)?tests?\s+(?:are\s+|were\s+|have\s+been\s+|has\s+been\s+)"
               r"(?:added|updated|written)(?:\s+(?:for|to\s+cover)\b.*)?$", re.IGNORECASE),
)
# Words that turn a mention of tests into anything but a claim that this change adds them.
# A product feature named a test, such as an A/B test, a speed test or test IDs.
FEATURE_TESTS = re.compile(r"\b(?:a/?b|split|speed|load|smoke|stress|canary|usability|blood|driving)[\s-]+tests?\b|"
                           r"\btests?[\s-]+(?:ids?|page|pages|endpoint|endpoints|button|buttons|mode|user|users)\b",
                           re.IGNORECASE)
HEDGES = re.compile(r"\b(?:ci|pipeline|no|not|none|without|never|n't|cannot|can't|untested|skip|skipped|todo|tbd|follow-?up|"
                    r"later|missing|existing|future|will|would|should|could|need|needs|needed|please|may|might|"
                    r"if|unless|whether|planned|revert|reverts|reverted|reverting|previous|previously|earlier|upstream|another|separate|remaining)\b|n't\b|#\d+",
                    re.IGNORECASE)


# GitHub's struck-out text, `~~...~~` or `<del>`/`<s>`, is text the author withdrew, as a struck checklist line is.
MARKDOWN = MarkdownIt("commonmark").enable("strikethrough")
STRUCK_OPEN = re.compile(r"<(?:del|s|strike)\b[^>]*>", re.IGNORECASE)
STRUCK_CLOSE = re.compile(r"</(?:del|s|strike)\s*>", re.IGNORECASE)


def prose(text):
    """(kind, text) of each paragraph, list item and heading outside block quotes, with code, HTML and images
    left out and soft line breaks read as spaces, so a hard-wrapped sentence stays whole."""
    blocks, quoted, heading = [], 0, False
    for token in MARKDOWN.parse(text):
        if token.type == "blockquote_open":
            quoted += 1
        elif token.type == "blockquote_close":
            quoted -= 1
        elif token.type in ("heading_open", "heading_close"):
            heading = token.type == "heading_open"
        elif token.type == "inline" and not quoted:
            parts, struck = [], 0
            for child in token.children or ():
                if child.type == "s_open" or (child.type == "html_inline" and STRUCK_OPEN.fullmatch(child.content)):
                    struck += 1
                elif child.type == "s_close" or (child.type == "html_inline" and STRUCK_CLOSE.fullmatch(child.content)):
                    struck = max(0, struck - 1)
                elif struck:
                    continue
                elif child.type == "text":
                    parts.append(child.content)
                elif child.type in ("softbreak", "code_inline", "html_inline", "image"):
                    parts.append(" ")
                elif child.type == "hardbreak":
                    parts.append("\n")
            blocks.append(("heading" if heading else "text", "".join(parts)))
    return blocks


def sentences(text):
    """The description's prose split into sentences, without unticked boxes, or None when it holds a template
    label about tests ("Tests added: no", "### Tests"), whose answer can sit in another sentence."""
    # An unticked box drops its own text, up to the next box or the end of the block, and so does text struck
    # with GitHub's single tilde, which CommonMark's strikethrough does not know.
    kept = [(kind, re.sub(r"(?<![~\w])~(?![~\s/])[^~\n]+(?<![~\s])~(?![~\w/])", " ", re.sub(r"\[\s\][^\[]*", " ", block)))
            for kind, block in prose(text)]
    kept = [(kind, block) for kind, block in kept if block.strip()]
    for kind, block in kept:
        mention = re.search(r"\btests?\b", block, re.IGNORECASE)
        # A label is a mention of tests followed somewhere by a colon or a question mark; found in linear time.
        if mention and (kind == "heading" or mention.start() < max(block.rfind(":"), block.rfind("?"))):
            return None
    return [part.strip() for _, block in kept for part in re.split(r"[.!?;:]+(?:\s|$)|\n", block) if part.strip()]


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
    return stems_meet(words(path), stem_index(mentioned))


def stem_index(mentioned):
    """The mentioned words in singular, and grouped by their first four letters. Two words of the same stem
    are equal or share their first four letters, so only that group needs comparing."""
    exact = {singular(word) for word in mentioned}
    groups = {}
    for word in exact:
        if len(word) >= 4:
            groups.setdefault(word[:4], []).append(word)
    return exact, groups


def stems_meet(parts, index):
    exact, groups = index
    for part in parts:
        part = singular(part)
        if part in exact or any(same_stem(part, word) for word in groups.get(part[:4], ())):
            return True
    return False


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
    # Every mentioned word, short ones included: a renamed `load` has call sites that say only `load`.
    wanted = stem_index(mentioned)
    changed = "\n".join(line[1:] for line in (file.patch or "").splitlines() if line[:1] in "+-" and line[:3] not in ("+++", "---"))
    if len(changed) > TOUCH_CHARS:
        return True  # Only part of it would be read, and the unread part could use the word.
    return stems_meet(words(changed), wanted)


def scope(files, title, description):
    """(advisory or None, reason the check did not apply or None)."""
    mentioned = words(title) | words(description)
    candidates = sorted({f.path for f in files if not accompanies(f.path)})
    if len(candidates) > SCOPE_FILES or len(files) > SCOPE_ALL_FILES or len(mentioned) > SCOPE_WORDS:
        return None, (f"the change has more than {SCOPE_FILES} source files or {SCOPE_ALL_FILES} files in all, or the "
                      f"description more than {SCOPE_WORDS} distinct words, past the check's bound")
    named_paths = [path for path in candidates if named(path, mentioned)]
    # Only a named source file lets the check apply. A test file named alone gives it no source area to measure
    # against: a fix to a flaky test_scheduler would list the helper it changed as out of scope.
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
ABSTRACT_DECORATOR = re.compile(r"^\s*@.*\b(?:abstract\w*|overload|singledispatch\w*)\b")
OVERRIDE_HINT = re.compile(r"subclass|override|abstract|implemented\s+by|must\s+(?:be\s+)?implement", re.IGNORECASE)
# A raised error whose message is the placeholder marker, as RAISED reads it in other languages.
PLACEHOLDER_MESSAGE = re.compile(r"\s*(?:(?:TODO|TBD|FIXME)\s*(?:[:.!-](?:\s|$)|$)|(?i:placeholder)\s*(?:[.!](?:\s|$)|$))")
NO_VALUE = {"None", "NoReturn", "Never", "typing.NoReturn", "typing.Never"}


def indentation(text):
    return len(text) - len(text.lstrip(" \t"))


def parsed(source):
    """(tree, comments by line, module_level) of a run of added Python, or None when it does not parse.

    A run indented as a whole, such as lines added inside a function, parses after dedenting; its definitions
    are not module-level then, so only its raised errors and comments are read."""
    for text, module_level in ((source, True), (textwrap.dedent(source), False)):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # An invalid escape in the change is not the reviewer's warning.
                tree = ast.parse(text)
            comments = {token.start[0]: token.string
                        for token in tokenize.generate_tokens(io.StringIO(text).readline)
                        if token.type == tokenize.COMMENT}
        except (SyntaxError, ValueError, tokenize.TokenError, RecursionError, MemoryError):
            continue
        return tree, comments, module_level
    return None


def body_ends(rows, end, whole_file):
    """Whether the definition that closes a run of added rows also ends there: the next row the head keeps
    is at the left margin, or the run reaches the end of a file the hunk shows whole."""
    for row in rows[end:]:
        if row.is_removed or not row.value.strip():
            continue
        return indentation(row.value) == 0
    return whole_file


def placeholder_body(node, comments, outer_abstract):
    """The kind of placeholder that forms the whole body of a module-level function, or None."""
    decorators = ["@" + ast.unparse(item) for item in node.decorator_list]
    if outer_abstract or any(ABSTRACT_DECORATOR.match(item) for item in decorators):
        return None
    if "noop" in node.name.lower() or re.search(r"(?:^|_)nop(?:_|$)", node.name.lower()):
        return None
    docstring = ast.get_docstring(node)
    body = node.body[1:] if docstring is not None else node.body
    if len(body) != 1:
        return None
    statement = body[0]
    # Comments are indexed by line, so each function reads only the lines of its own body.
    notes = [docstring or "", *filter(None, (comments.get(line) for line in range(node.lineno, node.end_lineno + 1)))]
    if isinstance(statement, ast.Pass):
        annotation = ast.unparse(node.returns) if node.returns is not None else ""
        # An annotation that admits None, or a forward reference read as text, makes no promise to check.
        promises = (bool(annotation) and annotation not in NO_VALUE and not isinstance(node.returns, ast.Constant)
                    and not re.search(r"\b(?:None|Optional|Any|object)\b", annotation))
        if promises or any(TODO.search(note) for note in notes):
            return "a new function whose whole body is pass"
        return None
    if isinstance(statement, ast.Raise) and statement.exc is not None and not OVERRIDE_HINT.search(" ".join(notes)):
        exc = statement.exc
        bare = isinstance(exc, ast.Name) or (isinstance(exc, ast.Call) and not exc.args and not exc.keywords)
        name = exc.func if isinstance(exc, ast.Call) else exc
        # With a message of its own, NotImplementedError usually explains an operation left unsupported on purpose.
        if bare and isinstance(name, ast.Name) and name.id == "NotImplementedError":
            return "a new function whose whole body raises NotImplementedError"
    return None


def python_run(rows, start, end, whole_file):
    """Placeholder rows in one run of added Python rows, rows[start:end]."""
    run = rows[start:end]
    found = parsed("".join(row.value if row.value.endswith("\n") else row.value + "\n" for row in run))
    if found is None:
        return []
    tree, comments, module_level = found
    line_of = {number: row.target_line_no for number, row in enumerate(run, 1)}
    above = start - 1
    while above >= 0 and rows[above].is_removed:
        above -= 1
    outer_abstract = False
    while above >= 0 and rows[above].value.strip().startswith("@"):
        outer_abstract = outer_abstract or bool(ABSTRACT_DECORATOR.match(rows[above].value))
        above -= 1
    results = {}
    if module_level:
        for position, node in enumerate(tree.body):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if position == len(tree.body) - 1 and not body_ends(rows, end, whole_file):
                continue  # The body may go on past the rows the patch adds.
            # Decorators kept above the run belong to its first definition.
            try:
                kind = placeholder_body(node, comments, outer_abstract and position == 0)
            except RecursionError:  # An expression too deep to print back is not worth a guess.
                kind = None
            if kind:
                results[node.lineno] = kind
    for node in ast.walk(tree):
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and node.exc.args:
            message = node.exc.args[0]
            if isinstance(message, ast.Constant) and isinstance(message.value, str) \
                    and PLACEHOLDER_MESSAGE.match(message.value):
                results.setdefault(node.lineno, "an error raised as a placeholder")
    for line, text in comments.items():
        if TODO.search(text):
            results.setdefault(line, "a comment marking unfinished work")
    return [(line_of[line], kind) for line, kind in sorted(results.items()) if line in line_of]


TRIPLES = ('"""', "'''")
STRING_PREFIX = re.compile(r"(?i)(?:^|(?<=\W))(?:rb|br|fr|rf|tr|rt|[rbfut])$")
# Only what plainly starts an expression: an assignment, a call or a bracket, or a comma. A keyword such as
# or, return or yield can also end a docstring's prose, and "50%" or "Example:" can end one too, so any of
# those leaves the role unknown.
OPENER_BEFORE = re.compile(r"[=(\[{,]$")
KEYWORD_BEFORE = re.compile(r"(?:^|\W)(?:return|yield|and|or|not|in|is|if|else|lambda|await|assert|from)$")
HEADER = re.compile(r"^\s*(?:async\s+)?(?:def|class)\b.*:\s*(?:#.*)?$")


def quote_role(text, at, previous):
    """What the triple quote at text[at] does: "open", "close", or None when the row alone cannot say.

    It opens after an assignment, a call, a bracket or a comma (a string prefix such as r, rb or t aside), or
    as a docstring right under a def or class header. It closes after prose ending in a word that is not a
    keyword, or a full stop, or at the start of a line when a bracket, comma or dot follows. A comment or
    another quote before it on the row, a keyword, or anything else makes it None."""
    raw = text[:at]
    before = STRING_PREFIX.sub("", raw).rstrip()
    prefixed = before != raw.rstrip()
    rest = text[at + 3:].lstrip()
    if "#" in before or any(quote in before for quote in "\"'"):
        return None  # The quote may sit in a comment or another string, which only a scan from the start can tell.
    if before:
        if prefixed:
            # A lone r, b or t may end a docstring's prose ("r, g, b"): a prefix counts only after = or (.
            return "open" if before[-1] in "=(" else None
        if OPENER_BEFORE.search(before):
            return "open"
        if KEYWORD_BEFORE.search(before):
            return None
        return "close" if re.search(r"[A-Za-z0-9.!?)\]]$", before) and not re.search(r"=\s*\w+$", before) else None
    if HEADER.match(previous) and not (rest[:1] and rest[0] in ")]},"):
        return "open"  # A docstring under its header, even one that starts ".. deprecated::" or "...".
    if rest[:1] and rest[0] in ")]},.":
        return "close"
    return None


def starts_inside(kept, mark):
    """True when the hunk begins inside a `mark` string, False when it begins outside, None when its first such
    quote cannot say which."""
    previous = ""
    for value in kept:
        text = value.strip()
        at = text.find(mark)
        if at >= 0:
            role = quote_role(text, at, previous)
            return None if role is None else role == "close"
        if text:
            previous = value
    return False


def scan_line(line, state):
    """The string state after one physical line of Python, scanned from `state` (None for code, or the triple
    quote of an open string). Comments, escapes and one-line strings are honoured. Returns "error" when a
    one-line string runs past the end of a line that does not continue, which no real Python does."""
    index, length = 0, len(line)
    while index < length:
        if state:
            end = line.find(state, index)
            while end > 0 and (len(line[:end]) - len(line[:end].rstrip("\\"))) % 2:
                end = line.find(state, end + 1)
            if end < 0:
                return state
            state, index = None, end + 3
            continue
        char = line[index]
        if char == "#":
            return None
        if char in "\"'":
            triple = line[index:index + 3]
            if triple in TRIPLES:
                state, index = triple, index + 3
                continue
            index += 1
            while index < length and line[index] != char:
                index += 2 if line[index] == "\\" else 1
            if index >= length:
                return "error"  # Open at the end of the line, even continued with a backslash: not followed.
        index += 1
    return state


def string_rows(text):
    """The lines of a Python file, by number, that begin inside a string's literal text, from Python's own
    tokenizer; None when the file does not tokenize under the running Python. An f-string's replacement fields
    and a template string's interpolations are code, so a row that begins in one does not count; under a Python
    that tokenizes neither (before 3.12), the whole f-string is one string."""
    inside, lines, openers = set(), text.splitlines(), []
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            kind = tokenize.tok_name[token.type]
            if token.type == tokenize.STRING or kind.endswith("_MIDDLE"):
                # The row a string opens on begins in code, and so does a row the text ends exactly at the start
                # of: a replacement field or a closing quote may open it. The rows past that do not begin in code.
                inside.update(row for row in range(token.start[0] + 1, token.end[0] + 1) if (row, 0) < token.end)
            elif kind.endswith("_START"):
                openers.append(token.start[0])
            elif kind.endswith("_END"):
                first = openers.pop() if openers else token.start[0]
                if token.start[0] > first and not lines[token.start[0] - 1][:token.start[1]].strip():
                    inside.add(token.start[0])  # A closing quote alone on its row, of a string opened above it.
    except (tokenize.TokenError, SyntaxError, IndentationError, RecursionError, ValueError, IndexError):
        return None
    return inside


def head_positions(rows, hunk, last_line):
    """For each row of a hunk, by index, the line of the head it begins at, or None when nothing tells. A row the
    patch adds has no line of its own: it is inserted before the next row the head keeps, so it begins where that
    row does; with none after it, one line past the file's last when the hunk reaches the end of the file, and
    after the last kept row before it otherwise. A hunk with no rows of the head (three lines of context at
    most, and none when asked for none) places its rows after the line it names. A removed row has None."""
    positions = [None] * len(rows)
    end = last_line + 1
    if hunk.source_start + hunk.source_length == end:
        following = end  # The hunk's last row of the head is the file's last.
    elif hunk.source_length == 0 and hunk.source_start > 0:
        following = min(hunk.source_start + 1, end)  # Rows added after the line the hunk names, and no other.
    else:
        following = None
    for index in range(len(rows) - 1, -1, -1):
        if rows[index].is_removed:
            continue
        if rows[index].is_context:
            following = rows[index].source_line_no
        positions[index] = following
    previous = None
    for index, row in enumerate(rows):
        if row.is_context:
            previous = row.source_line_no
        elif row.is_added and positions[index] is None and previous is not None:
            positions[index] = previous + 1
    return positions


def placed_runs(rows, inside, positions):
    """Runs of consecutive added rows, by the file at the head: [start, end) pairs into `rows`. One begins at the
    first added row that starts outside every string. One that began inside a string ends where a row in code
    follows, and another begins there; one that began in code goes on through its string rows and the code after
    them, as the parser reads a docstring with the function under it. Rows inside a string stay in the run before
    them."""
    runs, current, began_inside = [], None, False
    for index, row in enumerate(rows):
        if not row.is_added:
            if current:
                runs.append(current)
            current, began_inside = None, False
            continue
        if positions[index] in inside:
            if current is None:
                began_inside = True  # Nothing before these rows to read them with: they are text, unread.
            else:
                current[1] = index + 1
            continue
        if current is None or began_inside:
            if current:
                runs.append(current)
            current, began_inside = [index, index + 1], False
        else:
            current[1] = index + 1
    if current:
        runs.append(current)
    return runs


def python_stubs(file, head_text=None):
    """Placeholder rows in a Python file's patch. `head_text` is a reader of a path's content at the head, which
    places each hunk's rows exactly; without it a hunk of an existing file is placed from the hunk alone."""
    found = []
    inside = last_line = None
    read = False
    for hunk in hunks(file):
        rows = list(hunk)
        whole_file = file.status == "added" or (hunk.source_start == 0 and hunk.source_length == 0)
        if whole_file:
            # The whole content is visible, so each run's string context is the parser's to judge.
            index = 0
            while index < len(rows):
                start = index
                while index < len(rows) and rows[index].is_added:
                    index += 1
                if index > start:
                    found.extend(python_run(rows, start, index, True))
                else:
                    index += 1
            continue
        if not read and head_text is not None:
            # Asked for at the first hunk of existing content: a file the patch adds whole needs no head.
            read = True
            text = head_text(file.path)
            if text is not None:
                inside, last_line = string_rows(text), text.count("\n") + (not text.endswith("\n"))
        # A row the head does not have is a patch the head text does not match: the hunk is placed alone.
        if inside is not None and all(row.source_line_no <= last_line for row in rows if row.is_context):
            positions = head_positions(rows, hunk, last_line)
            if None not in positions:
                # A run whose last row begins one line past the head's last reaches the end of the file.
                found.extend(row for run in placed_runs(rows, inside, positions)
                             for row in python_run(rows, *run, positions[run[1] - 1] > last_line))
                continue
            continue
        kept = [row.value for row in rows if not row.is_removed]
        # The first triple quote of each kind tells whether the hunk starts inside such a string: a closing one
        # means it does, an opening one that it does not; one that could be either leaves the hunk unread.
        roles = {mark: starts_inside(kept, mark) for mark in TRIPLES}
        if None in roles.values() or all(roles.values()):
            continue
        if any(roles.values()) and all(any(mark in value for value in kept) for mark in TRIPLES):
            continue  # A closing quote of one kind may sit inside a string of the other kind the hunk opened.
        state = next((mark for mark, inside in roles.items() if inside), None)
        index = 0
        while index < len(rows) and state != "error":
            row = rows[index]
            if not row.is_added:
                if not row.is_removed:
                    state = scan_line(row.value, state)
                index += 1
                continue
            start = index
            while index < len(rows) and rows[index].is_added:
                index += 1
            # A run is read only when it starts outside every string; after a line no real Python could hold,
            # nothing more in the hunk is read.
            if state is None:
                found.extend(python_run(rows, start, index, False))
            for row in rows[start:index]:
                if state != "error":
                    state = scan_line(row.value, state)
    return [{"check": "stub", "path": file.path, "line": line, "kind": kind} for line, kind in found]


C_LIKE = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".vue", ".svelte", ".rs", ".c", ".h", ".cc",
          ".cpp", ".hpp", ".m", ".mm", ".cs", ".java", ".kt", ".kts", ".go", ".swift", ".scala", ".groovy", ".dart",
          ".php", ".zig", ".sol")


def unquoted(pattern, code):
    """Whether a match of pattern starts outside every quoted string, so `"raise ValueError('TODO')"` and a Go
    raw string holding `panic("not implemented")` are data."""
    quoted = [match.span() for match in QUOTED.finditer(code)]
    return any(not any(begin <= match.start() < end for begin, end in quoted) for match in pattern.finditer(code))


def split_comment(text, hash_comments=True, slash_comments=True):  # Lines of languages other than Python.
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


def file_stubs(file, head_text=None):
    if file.path.endswith(".py"):
        return python_stubs(file, head_text)
    rows_found = []
    # A Rust file whose patch touches a test module may fill a mock's unused methods with placeholders.
    if file.path.endswith(".rs") and "cfg(test)" in (file.patch or ""):
        return []
    for hunk in hunks(file):
        rows = list(hunk)
        # Rows the hunk shows inside an open block comment or backtick string (a template literal, a Go raw
        # string) are text: counted roughly from the rows above, and any doubt skips the row.
        in_comment, backticks = False, 0
        for index, row in enumerate(rows):
            if row.is_removed:
                continue
            value = row.value
            inside = in_comment or backticks % 2
            if in_comment:
                in_comment = value.rfind("*/") < 0
            elif value.rfind("/*") > value.rfind("*/"):
                in_comment = True
            backticks += value.count("`")
            if inside or not row.is_added or row.target_line_no is None:
                continue
            text = row.value.rstrip("\n")
            c_like = file.path.endswith(C_LIKE)
            if file.path.endswith(".rs"):
                text = RUST_LIFETIME.sub("", text)  # `'a` is not a quote: drop lifetimes before reading strings.
            code, comment = split_comment(text, hash_comments=not c_like, slash_comments=c_like)
            kind = None
            if code.strip():
                for pattern, suffixes, label in LINE_STUBS:
                    if file.path.endswith(suffixes) and pattern.search(QUOTED.sub('""', code)):
                        kind = label
                        break
            if kind is None and unquoted(RAISED, code):
                kind = "an error raised as a placeholder"
            if kind is None and file.path.endswith(".go") and "501" not in code and unquoted(NOT_IMPLEMENTED, code):
                kind = "an error saying the code is not implemented"
            if kind is None and comment and TODO.search(comment):
                kind = "a comment marking unfinished work"
            if kind:
                rows_found.append({"check": "stub", "path": file.path, "line": row.target_line_no, "kind": kind})
    return rows_found


def removed_lines(files):
    """The stripped text of every line the change removes, in any file: a line it adds back unchanged, as a
    reindented block or a moved function does, is not new code."""
    lines = set()
    for file in files:
        for line in (file.patch or "").splitlines():
            if line.startswith("-") and not line.startswith("---") and line[1:].strip():
                lines.add(line[1:].strip())
    return lines


def added_text(file):
    """The stripped text of each added head line of a file, by line number."""
    text = {}
    for hunk in hunks(file):
        for row in hunk:
            if row.is_added and row.target_line_no is not None:
                text[row.target_line_no] = row.value.strip()
    return text


def stubs(files, head_text=None):
    """(advisories, paths whose patch could not be read, advisories left out by the bound). `head_text`, when
    given, reads a path's content at the head, or None when it cannot be read."""
    found, unread = [], []
    moved = removed_lines(files)
    # Code can move out of a file whose patch was not supplied; then no added line can be told from a moved one.
    # A removed file's patch counts too: its lines are where moved code comes from.
    blind = sorted(f.path for f in files if f.absent and not f.known_no_text and not MANIFEST.search(f.path))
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
            rows = file_stubs(file, head_text)
            if rows and moved:
                text = added_text(file)
                rows = [row for row in rows if text.get(row["line"]) not in moved]
            found.extend(rows)
        except (ReviewError, UnidiffParseError, RecursionError):
            unread.append(file.path)
    if blind:
        return [], sorted(set(unread) | set(blind)), 0
    return found[:STUB_ROWS], sorted(unread), max(0, len(found) - STUB_ROWS)


# ---- The report ----

def check(files, title, description, kind, *, head_text=None):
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
        # A removed file's patch can only show removals: only a surviving file without one leaves doubt.
        unread = any(f.patch_unavailable for f in present)
        if claim is not None and not unread and not any(is_test(f.path) or INLINE_TEST.search(f.patch or "")
                                                        for f in present):
            advisories.append({"check": "tests-claimed", "claim": claim[:CLAIM_CHARS],
                               "detail": "The title or description says tests were added or updated, "
                                         "and no changed path looks like a test."})
        advisory, reason = scope(files, title, description)
        result["scope"] = "checked" if reason is None else "skipped"
        if reason:
            result["scope_reason"] = reason
        if advisory:
            advisories.append(advisory)
    found, unread, omitted = stubs(files, head_text)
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
            rows.append("- Tests claimed: the title or description says tests were added or updated, "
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
