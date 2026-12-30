"""Read a change's callers and the definitions it relies on from the code-intel service.

Off unless REVIEW_CODE_INTEL_CONTEXT=1, REVIEW_CODE_INTEL_URL and REVIEW_CODE_INTEL_TOKEN are all set
(the last two as warming uses them). The service answers with positions only: every line shown to the
model is read from the reviewed head by this process, as the rest of the context is. Nothing here fails
a review: when the service refuses, is slow or has no index, the review uses its own name search and
the report says why.
"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import zip_longest
import logging
import os
import re
import time

import httpx

from . import code_intel_warm as warm
from .context import DEFINITION, MAX_BLOB, blob, file_lines, live, numbered
from .engine import rank
from .source import hunks

log = logging.getLogger(__name__)
SWITCH = "REVIEW_CODE_INTEL_CONTEXT"
# How long a review waits for the head's index, from its first request. Indexing takes one to six minutes for
# a repository of a few hundred to a few thousand files.
WAIT = "REVIEW_CODE_INTEL_WAIT_SECONDS"
WAIT_SECONDS, MAX_WAIT_SECONDS = 240, 600
ASK_SECONDS = 30  # For all the questions together, once the index is ready.
POLL_SECONDS = 2
MAX_QUESTIONS = 400
MAX_SYMBOLS = 12
MAX_SITES = 6
MAX_DEFINITIONS = 15
MAX_BODY = 40
MAX_PLACES = 4
MAX_FILES = 24
MAX_LINE = 2000
MAX_WIDTH = 500
MAX_FILE = 2_000_000  # Only a few lines of it are shown.
WORKERS = 4
SHOWN_RADIUS = 25  # What context.surrounding already shows around each hunk.
UTF16 = (".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".java")
LANGUAGES = (*UTF16, ".go", ".rs")
NAME = re.compile(r"[^\W\d]\w*")
QUALIFIED = "_.:?"  # What joins a name to its receiver, beside letters and digits.
IMPORT = re.compile(r"""\s*(?:import[\s{*"']|from\s+\S+\s+import\b|(?:pub(?:\([\w:\s]+\))?\s+)?use\s+[\w:{*]|package\s+[\w.]+;?\s*$|"""
                    r"""export\s+(?:\*|\{[^}]*\})\s+from\b|(?:const|let|var)\s[^=]*=\s*require\s*\()""")
HASH_COMMENT, SLASH_COMMENT = re.compile(r"\s*#"), re.compile(r"\s*(?://|/\*|\*(?:\s|/|$))")
TRAILING_COMMENT = re.compile(r"\s+(?:#|//)\s.*$")
TRIPLE = re.compile(r"\"\"\"|\'\'\'")
DOCSTRING = re.compile(r"\s*[rRuU]?(?:\"\"\"|\'\'\')")
# Words of the languages themselves: asking where they are defined only takes a place from a name.
KEYWORDS = frozenset("""and as assert async await bool break catch class const continue def defer del do elif else enum except
    export extends false False final finally float fn for from func function if impl implements import in
    int interface is lambda let long mod mut new nil None not null or pass private protected pub public
    raise return self Self static str struct super switch this throw throws trait true True try typeof
    undefined var void where while with yield""".split())
# A line that can stand between an import statement's first line and its last.
IMPORTED = re.compile(r"[\s\w$:,{}*./'\"#\\-]*")
ABOVE = re.compile(r"\s*(?:#|//|/\*|\*|@)")


class Unavailable(Exception):
    """Why the service could not answer, in a few fixed words for the report."""


def enabled():
    return os.getenv(SWITCH) == "1"


def wait_seconds():
    """The configured wait, up to ten minutes; the default when it is not a whole number."""
    value = os.getenv(WAIT, "").strip()
    if not value:
        return WAIT_SECONDS
    if not re.fullmatch(r"[0-9]{1,6}", value):
        log.warning("%s must be a whole number of seconds: %s is used", WAIT, WAIT_SECONDS)
        return WAIT_SECONDS
    return min(int(value), MAX_WAIT_SECONDS)


class Service:
    """One head's index. The token is read for each request, because the cluster renews the file."""

    def __init__(self, config, name, sha):
        self.url, self.token = config
        self.name, self.sha = name, sha
        self.started, self.patience = time.monotonic(), wait_seconds()
        self.reason = None
        # No proxy from the environment and no redirect: the token goes to the service alone.
        self.http = httpx.Client(timeout=warm.SECONDS, follow_redirects=False, trust_env=False)
        try:
            self.state = self.send("POST", "/v1/index").get("state")
        except Unavailable as err:
            self.state, self.reason = None, str(err)

    def close(self):
        self.http.close()

    def send(self, method, route, /, **question):
        body = {"repo": self.name, "sha": self.sha, **question} if method == "POST" else None
        try:
            token = self.token.read_text().strip()
            response = self.http.request(method, self.url + route, json=body,
                                         headers={"Authorization": "Bearer " + token})
            if response.status_code not in (200, 202):
                raise Unavailable(f"refused (HTTP {response.status_code})")
            answer = response.json()
        except (OSError, httpx.HTTPError, httpx.InvalidURL) as err:
            raise Unavailable("unreachable") from err
        except ValueError as err:
            raise Unavailable("unreadable answer") from err
        if not isinstance(answer, dict):
            raise Unavailable("unreadable answer")
        return answer

    def wait(self):
        """Return once the head is indexed; raise Unavailable when it is not in time."""
        if self.reason:
            raise Unavailable(self.reason)
        deadline = self.started + self.patience
        while self.state != "ready":
            if self.state not in ("queued", "running"):
                raise Unavailable("indexing failed" if self.state == "failed" else "unreadable answer")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Unavailable("index not ready in time")
            time.sleep(min(POLL_SECONDS, remaining))
            self.state = self.send("GET", f"/v1/index/{self.name}/{self.sha}").get("state")

    def ask(self, kind, deadline, **question):
        """One answer, asked again while the service is still loading the index; None past the deadline."""
        while time.monotonic() < deadline:
            answer = self.send("POST", "/v1/" + kind, **question)
            if answer.get("status") != "timeout":
                return answer
            time.sleep(0.2)
        return None


def start(project, sha):
    """Ask for the head's index early, so that it is built while the scanners run. None when switched off."""
    if not enabled() or project is None:
        return None
    config = warm.settings()
    return Service(config, warm.repo_name(project), sha) if config else None


def place(row):
    """A (path, line, column, end line) the service named, or None: its answer is checked before it is used."""
    if not isinstance(row, dict):
        return None
    path, numbers = row.get("path"), [row.get(key) for key in ("line", "column", "end_line")]
    if (not isinstance(path, str) or not path or path.startswith("/") or ".." in path.split("/")
            or any(ord(char) < 32 for char in path)
            or any(type(number) is not int or number < 1 for number in numbers) or numbers[2] < numbers[0]):
        return None
    return (path, *numbers)


def places(answer):
    rows = answer.get("results") if answer and answer.get("status") == "ok" else None
    return [spot for row in rows if (spot := place(row))] if isinstance(rows, list) else []


def symbol_of(answer):
    """The answer's symbol, unless it is local to a function, a parameter, or names a whole module."""
    symbol = answer.get("symbol") if answer and answer.get("status") == "ok" else None
    if not isinstance(symbol, str) or not symbol or symbol.startswith("local ") or symbol[-1] in "/:)]":
        return None
    return symbol


def extent_of(answer):
    """The whole range of the definition an "enclosing" answer names, or None."""
    found = answer.get("enclosing") if answer else None
    return place(found.get("range")) if isinstance(found, dict) else None


def name_of(symbol):
    """The symbol's own name: the last identifier its descriptor spells."""
    found = NAME.findall(re.sub(r"\([^()]*\)\.?$", "", symbol))
    return found[-1] if found else symbol[-40:]


def column(path, text, index):
    """The index counts UTF-16 units for Python, TypeScript and Java, and UTF-8 bytes for Go and Rust."""
    before = text[:index]
    return 1 + (len(before.encode("utf-16-le", "surrogatepass")) // 2 if path.endswith(UTF16)
                else len(before.encode("utf-8", "surrogatepass")))


def runs(rows):
    """(index, rows) of each run of changed rows in a hunk."""
    start = None
    for index, row in enumerate(rows):
        if not row.is_context and start is None:
            start = index
        if start is not None and row.is_context:
            yield start, rows[start:index]
            start = None
    if start is not None:
        yield start, rows[start:]


def bare(text):
    """A line without the comment at its end."""
    return TRAILING_COMMENT.sub("", text).rstrip() if len(text) <= MAX_LINE else text


def excerpt(lines, first, last):
    """Numbered lines of code, the very long ones cut: generated data would take the whole block."""
    return numbered([line if len(line) <= MAX_WIDTH else line[:MAX_WIDTH] + " [cut]" for line in lines[first - 1:last]], first)


def docstrings(lines):
    """The lines of a Python file that hold the text of a string over several lines, or of a docstring on one."""
    found, mark = set(), None
    for number, text in enumerate(lines, 1):
        if mark:
            found.add(number)
            mark = None if text.count(mark) % 2 else mark
        elif opened := TRIPLE.search(text):
            if DOCSTRING.match(text):
                found.add(number)
            mark = opened[0] if text.count(opened[0]) % 2 else None
    return found


def statement_end(lines, line):
    """The last line of a value that opens on this line, in a string over several lines or in what closes at the
    same indentation, else the line itself."""
    for mark in ('"""', "'''", "`"):
        if lines[line - 1].count(mark) % 2:
            ends = (number for number in range(line + 1, min(len(lines), line + 400) + 1) if mark in lines[number - 1])
            return next(ends, line)
    if not bare(lines[line - 1]).endswith(("(", "[", "{", "=", ",")):
        return line
    depth = len(lines[line - 1]) - len(lines[line - 1].lstrip())
    for number in range(line + 1, min(len(lines), line + 400) + 1):
        text = lines[number - 1].strip()
        if text and len(lines[number - 1]) - len(lines[number - 1].lstrip()) <= depth:
            return number if text[0] in ")]}" else number - 1
    return line


def same_block(above, removed):
    """Whether an indented line that went stood in the block of the line above it."""
    indent = [len(text) - len(text.lstrip()) for text in (above, removed)]
    return bool(above.strip() and removed.strip()) and 0 < indent[0] <= indent[1]


def in_import(lines, line):
    """Whether a line is an import, or one name of an import statement that spans lines."""
    text = lines[line - 1]
    if IMPORT.match(text):
        return True
    for above in reversed(lines[max(0, line - 60):line - 1]):
        if not IMPORTED.fullmatch(text) or above.lstrip().startswith((")", "}")):
            return False
        if IMPORT.match(above):
            return bare(above).endswith(("(", "{", ",", "\\"))
        text = above
    return False


class Evidence:
    """What the index says about one change. Built once; rendered for the mid and the deep prompt."""

    def __init__(self, service, repo, head, files):
        self.service, self.repo, self.head = service, repo, head
        began = time.monotonic()
        # The names come first and are many: they leave half the time to the uses and definitions they lead to.
        self.halfway, self.deadline, self.late = began + ASK_SECONDS / 2, began + ASK_SECONDS, False
        self.files = [file for file in live(files) if file.path.endswith(LANGUAGES)]
        self.texts, self.near = {}, {}
        self.added = {file.path: set() for file in self.files}  # The numbers of its added lines.
        self.old = set()  # The words on removed lines.
        self.new = set()  # Changed symbols that are new here: a use of one is most likely in the change itself.
        self.names = {}  # Changed symbol: its name, in the order found.
        self.relied = {}  # Symbol the change uses: where it is defined.
        self.sites = {}  # Changed symbol: its uses outside what the prompt already shows.
        self.more = set()  # Changed symbols with more uses than are shown.
        questions = self.questions()
        with ThreadPoolExecutor(WORKERS) as pool:
            answers = list(pool.map(self.first, questions))
            if questions and not any(answer and answer.get("status") != "not_indexed" for answer, _ in answers):
                raise Unavailable("no answer in time" if self.late else "the index does not hold the changed files")
            for (kind, file, name, _), (answer, line) in zip(questions, answers):
                self.note(kind, file, line, name, answer)
            changed = sorted(self.names, key=lambda symbol: (symbol in self.new, symbol.endswith("#")))[:MAX_SYMBOLS]
            uses = pool.map(lambda symbol: self.ask("references", symbol=symbol), changed)
            for symbol, answer in zip(changed, uses):
                self.sites[symbol] = self.outside(symbol, answer)
            wanted = [symbol for symbol in self.relied if symbol not in self.names]
            # Source before tests; then functions, types, and fields and constants.
            wanted.sort(key=lambda symbol: (-rank(self.relied[symbol][0]),
                                            0 if symbol.endswith(").") else 1 if symbol.endswith("#") else 2))
            wanted = wanted[:3 * MAX_DEFINITIONS]
            bodies = pool.map(lambda symbol: self.body(symbol, self.relied[symbol]), wanted)
            self.bodies = [body for body in bodies if body]

    def ask(self, kind, deadline=None, **question):
        answer = self.service.ask(kind, deadline or self.deadline, **question)
        if answer is None:
            self.late = True
        return answer

    def lines(self, path):
        if path not in self.texts:
            text = blob(self.repo, self.head, path, MAX_FILE)
            self.texts[path] = file_lines(text) if text is not None else []
        return self.texts[path]

    def questions(self):
        """(kind, file, name, positions): the definition around each edit, and each name an added line uses.

        The kind "removed" is an "enclosing" question about the line after lines that went."""
        around, used = [], []
        for file in self.files:
            lines, near, names, edited = self.lines(file.path), set(), {}, []
            prose = docstrings(lines) if file.path.endswith((".py", ".pyi")) else ()
            # The prompt shows nothing but the patch of a file that is too large for the other context.
            radius = SHOWN_RADIUS if blob(self.repo, self.head, file.path) is not None else 0
            for hunk in hunks(file):
                rows = list(hunk)
                for row in rows:
                    if row.is_added:
                        self.added[file.path].add(row.target_line_no)
                    elif row.is_removed and len(row.value) <= MAX_LINE:
                        self.old.update(NAME.findall(row.value))
                    if row.target_line_no is not None:
                        near.update(range(row.target_line_no - radius, row.target_line_no + radius + 1))
                for start, run in runs(rows):
                    added = [row for row in run if row.is_added and row.target_line_no <= len(lines)]
                    if added:
                        edits = [row.target_line_no for row in added if row is added[0] or DEFINITION.match(row.value)]
                    elif any(DEFINITION.match(row.value) for row in run):
                        edits = []  # A whole definition went: the line that follows belongs to its neighbour.
                    else:
                        edits = [row.target_line_no for row in rows[start + len(run):][:1] if row.target_line_no]
                        # In Python the last statement of a function has only the line above it left in there.
                        if start and file.path.endswith((".py", ".pyi")) and same_block(rows[start - 1].value, run[0].value):
                            edits.append(rows[start - 1].target_line_no)
                    kind = "enclosing" if added else "removed"
                    edited.extend((kind, file, None, ((line, None),)) for line in edits if line <= len(lines))
                    for row in added:
                        if row.target_line_no not in prose:
                            self.uses(file.path, row.target_line_no, lines[row.target_line_no - 1], names)
            self.near[file.path] = near
            around.append(edited)
            used.append([("definition", file, name, tuple(spots)) for (_, name), spots in names.items()])
        # One from each file in turn, so that a large file cannot take every question.
        around, used = ([row for turn in zip_longest(*rows) for row in turn if row] for rows in (around, used))
        around = around[:MAX_QUESTIONS // 4]
        return [*around, *used[:MAX_QUESTIONS - len(around)]]

    def uses(self, path, line, text, names):
        """Note where a line uses each name. One name behind one receiver is one question for the file, with a few
        places to ask it at: the first may be in a comment or a string, where the index has nothing."""
        comment = HASH_COMMENT if path.endswith((".py", ".pyi")) else SLASH_COMMENT
        if len(text) > MAX_LINE or comment.match(text):
            return  # Generated or minified, or prose.
        for match in NAME.finditer(text):
            # Behind a receiver a keyword is a name, such as Rust's `Config::new`.
            if match[0] in KEYWORDS and not text[:match.start()].endswith((".", "::")):
                continue
            start = match.start()
            while start and (text[start - 1].isalnum() or text[start - 1] in QUALIFIED):
                start -= 1
            spots = names.setdefault((text[start:match.start()], match[0]), [])
            if len(spots) < MAX_PLACES:
                spots.append((line, column(path, text, match.start())))

    def first(self, question):
        """The first of a question's places that has an answer: (answer, line)."""
        kind, file, _, spots = question
        if kind != "definition":
            return self.around(file.path, spots[0][0])
        answer, line = None, None
        for line, at in spots:
            answer = self.ask(kind, self.halfway, path=file.path, line=line, column=at)
            # The same name can be a local variable first. rust-analyzer gives a place it knows nothing about the
            # module that holds it.
            if answer is None or answer.get("status") not in ("ok", "not_found") or symbol_of(answer):
                break
        return answer, line

    def around(self, path, line):
        """(answer, line) for the definition around a line. A variable or a function inside a function is local to
        it, so the line above that one is asked about next."""
        answer, asked = None, line
        for _ in range(MAX_PLACES):
            answer = self.ask("enclosing", self.halfway, path=path, line=asked)
            extent = extent_of(answer)
            if symbol_of(answer):
                return (answer if extent and extent[3] >= line else {"status": "not_found"}), line
            if not extent or not str(answer.get("symbol")).startswith("local ") or not 1 < extent[1] <= asked:
                break
            asked = extent[1] - 1
        return answer, line

    def note(self, kind, file, line, name, answer):
        symbol = symbol_of(answer)
        if symbol is None:
            return
        if kind != "definition":
            extent = extent_of(answer)
            # A definition that starts right after the removed lines is their neighbour, and unchanged.
            if extent and symbol not in self.names and (kind == "enclosing" or extent[1] < line):
                self.changed(symbol, name_of(symbol), file.path, extent[1])
            return
        spots = places(answer)
        if own := next((spot for spot in spots if spot[1] in self.added.get(spot[0], ())), None):
            self.changed(symbol, name, own[0], own[1])
        elif spots:
            self.relied.setdefault(symbol, spots[0])

    def changed(self, symbol, name, path, line):
        """Note a symbol the change edits, defined at this line."""
        self.names.setdefault(symbol, name)
        if line in self.added[path] and name not in self.old:
            self.new.add(symbol)

    def outside(self, symbol, answer):
        """Uses the prompt does not already show: first one for each file, source before tests."""
        used = [spot for spot in dict.fromkeys((path, line) for path, line, _, _ in places(answer))
                if spot[1] not in self.near.get(spot[0], ())]
        # A common helper has many users: only a few files are read to find the uses to show.
        read = set(sorted({path for path, _ in used}, key=lambda path: (-rank(path), path))[:MAX_FILES])
        if answer and answer.get("truncated") or any(path not in read for path, _ in used):
            self.more.add(symbol)
        turn, order = Counter(), []
        for path, line in used:
            if path in read:
                order.append((-rank(path), turn[path], path, line))
                turn[path] += 1
        rows = []
        for _, _, path, line in sorted(order):
            if len(rows) == MAX_SITES:
                self.more.add(symbol)
                break
            lines = self.lines(path)
            if line <= len(lines) and not in_import(lines, line):
                rows.append((path, line))
        return rows

    def body(self, symbol, spot):
        """(path, first, last, whole) of a definition, with the comment above it."""
        path, line, at, _ = spot
        lines = self.lines(path)
        if line > len(lines):
            return None
        answer = self.ask("enclosing", path=path, line=line, column=at)
        if answer is None:
            return None  # Its length is unknown: better left out than cut without a word.
        extent = extent_of(answer) if symbol_of(answer) == symbol else None
        if extent and extent[0] == path and extent[1] <= line:
            first, whole = extent[1], min(extent[3], len(lines))
        else:
            first, whole = line, statement_end(lines, line)
        for _ in range(8):
            if first < 2 or not ABOVE.match(lines[first - 2]):
                break
            first -= 1
        return path, first, min(whole, max(line, first) + MAX_BODY - 1), whole

    def call_sites(self, radius, shown=()):
        """The uses of each changed symbol outside the code the prompt shows, `shown` being more (path, line) of it."""
        parts, seen = [], {*shown}
        for symbol, rows in self.sites.items():
            for path, line in rows:
                if (path, line) in seen:
                    continue
                lines = self.lines(path)
                first, last = max(1, line - radius), min(len(lines), line + radius)
                seen.update((path, number) for number in range(first, last + 1))
                more = " (it has more uses)" if symbol in self.more else ""
                parts.append(f"## Use of {self.names[symbol]} in {path} at line {line}{more}\n"
                             + excerpt(lines, first, last))
        return "\n\n".join(parts)

    def definitions(self):
        """The unchanged definitions that the added lines use, which nothing else in the prompt shows."""
        if self.late and not self.bodies:
            return None
        spans = []
        for path, first, last, whole in self.bodies:
            shown = self.near.get(path, ())
            if all(number in shown for number in range(first, last + 1)):
                continue
            # Neighbours, such as the constants of one block, are shown as one definition.
            near = next((span for span in spans if span[0] == path and first <= span[2] + 2 and last >= span[1] - 2
                         and max(last, span[2]) - min(first, span[1]) < MAX_BODY), None)
            if near:
                near[1:] = min(first, near[1]), max(last, near[2]), max(whole, near[3])
            elif len(spans) < MAX_DEFINITIONS:
                spans.append([path, first, last, whole])
        return "\n\n".join(
            f"## Defined in {path} at line {first}\n" + excerpt(self.lines(path), first, last)
            + (f"\n[{whole - last} more lines]" if whole > last else "") for path, first, last, whole in spans)


def gather(service, repo, head, files):
    """(evidence or None, report row). Waits for the index, then asks."""
    began = time.monotonic()
    try:
        if not any(file.path.endswith(LANGUAGES) for file in live(files)):
            raise Unavailable("no file in a language it reads")
        service.wait()
        found = Evidence(service, repo, head, files)
        row = {"state": "used", "changed": len(found.names), "definitions": len(found.bodies),
               "uses": sum(map(len, found.sites.values()))}
        if found.late:
            row.update({"state": "partial", "reason": "not every answer came in time"})
    except Unavailable as err:
        found, row = None, {"state": "unavailable", "reason": str(err)}
        log.warning("Code-intel context skipped %s: %s", service.name, err)
    except Exception as err:  # noqa: BLE001 - added context never decides whether the review itself runs.
        found, row = None, {"state": "unavailable", "reason": f"failed ({type(err).__name__})"}
        log.warning("Code-intel context failed for %s: %s", service.name, type(err).__name__)
    finally:
        service.close()
    return found, {**row, "seconds": round(time.monotonic() - began, 1)}
