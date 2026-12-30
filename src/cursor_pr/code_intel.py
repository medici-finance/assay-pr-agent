"""Read a change's callers and the definitions it relies on from the code-intel service.

Off unless REVIEW_CODE_INTEL_CONTEXT=1, REVIEW_CODE_INTEL_URL and REVIEW_CODE_INTEL_TOKEN are all set
(the last two as warming uses them). The service answers with positions only: every line shown to the
model is read from the reviewed head by this process, as the rest of the context is. Nothing here fails
a review: when the service refuses, is slow or has no index, the review uses its own name search and
the report says why.
"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import chain, zip_longest
import logging
import os
import re
import time

import httpx

from . import code_intel_warm as warm
from .context import DEFINITION, blob, file_lines, live, numbered, symbols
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
WORKERS = 4
SHOWN_RADIUS = 25  # What context.surrounding already shows around each hunk.
UTF16 = (".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
LANGUAGES = (*UTF16, ".go", ".java", ".rs")
NAME = re.compile(r"[^\W\d]\w*")
QUALIFIER = re.compile(r"[\w.:?]*$")
IMPORT = re.compile(r"\s*(?:import|from|use|pub use|package|export\s+(?:\*|\{[^}]*\})\s+from|(?:const|let|var)\s.*\brequire)\b")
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
        body = {"json": {"repo": self.name, "sha": self.sha, **question}} if method == "POST" else {}
        try:
            token = self.token.read_text().strip()
            response = self.http.request(method, self.url + route, headers={"Authorization": "Bearer " + token}, **body)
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
    """The answer's symbol, unless it is local to a function or names a whole module."""
    symbol = answer.get("symbol") if answer and answer.get("status") == "ok" else None
    return symbol if isinstance(symbol, str) and symbol and not symbol.startswith("local ") and symbol[-1] not in "/:" else None


def column(path, text, index):
    """The index counts UTF-16 units for Python and TypeScript, and UTF-8 bytes for the others."""
    before = text[:index]
    return 1 + (len(before.encode("utf-16-le", "surrogatepass")) // 2 if path.endswith(UTF16)
                else len(before.encode("utf-8", "surrogatepass")))


class Evidence:
    """What the index says about one change. Built once; rendered for the mid and the deep prompt."""

    def __init__(self, service, repo, head, files):
        self.service, self.repo, self.head = service, repo, head
        self.deadline = time.monotonic() + ASK_SECONDS
        self.changed = files
        self.files = [file for file in live(files) if file.path.endswith(LANGUAGES)]
        self.texts, self.patched, self.near = {}, {}, {}
        self.names = {}  # Changed symbol: its name, in the order found.
        self.relied = {}  # Symbol the change uses: where it is defined.
        self.sites = {}  # Changed symbol: its uses outside what the prompt already shows.
        self.totals = Counter()
        self.settled = set()  # Names whose uses the index lists in full, so a name search adds only noise.
        questions = self.questions()
        with ThreadPoolExecutor(WORKERS) as pool:
            for (kind, file, line, _, name), answer in zip(questions, pool.map(self.first, questions)):
                self.note(kind, file, line, name, answer)
            changed = sorted(self.names, key=lambda symbol: symbol.endswith("#"))[:MAX_SYMBOLS]
            uses = pool.map(lambda symbol: service.ask("references", self.deadline, symbol=symbol), changed)
            for symbol, answer in zip(changed, uses):
                self.sites[symbol] = self.outside(symbol, answer)
            wanted = [symbol for symbol in self.relied if symbol not in self.names]
            # Source before tests; then functions, types, and fields and constants.
            wanted.sort(key=lambda symbol: (-rank(self.relied[symbol][0]),
                                            0 if symbol.endswith(").") else 1 if symbol.endswith("#") else 2))
            wanted = wanted[:3 * MAX_DEFINITIONS]
            bodies = pool.map(lambda symbol: self.body(symbol, self.relied[symbol]), wanted)
            self.bodies = [body for body in bodies if body]

    def lines(self, path):
        if path not in self.texts:
            text = blob(self.repo, self.head, path)
            self.texts[path] = file_lines(text) if text is not None else []
        return self.texts[path]

    def questions(self):
        """(kind, file, line, column, name): the definition around each edit, and each name an added line uses."""
        around, used = [], []
        for file in self.files:
            lines, added, near, seen, names = self.lines(file.path), set(), set(), set(), []
            for hunk in hunks(file):
                editing = False
                for row in hunk:
                    if row.target_line_no is not None:
                        near.update(range(row.target_line_no - SHOWN_RADIUS, row.target_line_no + SHOWN_RADIUS + 1))
                    if row.is_context:
                        editing = False
                        continue
                    # A run of removed lines alone is placed at the head line that follows it.
                    at = row.target_line_no or next((later.target_line_no for later in hunk
                                                     if later.diff_line_no > row.diff_line_no and later.target_line_no), None)
                    if at and at <= len(lines) and not (editing and DEFINITION.match(row.value) is None):
                        around.append(("enclosing", file, at, None, None))
                    editing = True
                    if not row.is_added or row.target_line_no > len(lines):
                        continue
                    added.add(row.target_line_no)
                    text = lines[row.target_line_no - 1]
                    for match in NAME.finditer(text):
                        # The same name behind the same receiver is asked about once per file.
                        key = QUALIFIER.search(text[:match.start()])[0], match[0]
                        if key not in seen:
                            seen.add(key)
                            names.append(("definition", file, row.target_line_no,
                                          column(file.path, text, match.start()), match[0]))
            self.patched[file.path], self.near[file.path] = added, near
            used.append(names)
        around = list(dict.fromkeys(around))[:MAX_QUESTIONS // 4]
        # One name from each file in turn, so that a large file cannot take every question.
        turns = (row for turn in zip_longest(*used) for row in turn if row)
        return [*around, *(row for _, row in zip(range(MAX_QUESTIONS - len(around)), turns))]

    def first(self, question):
        kind, file, line, at, _ = question
        return self.service.ask(kind, self.deadline, path=file.path, line=line, **({"column": at} if at else {}))

    def note(self, kind, file, line, name, answer):
        symbol = symbol_of(answer)
        if symbol is None:
            return
        if kind == "enclosing":
            spot = place((answer.get("enclosing") or {}).get("range")) if isinstance(answer.get("enclosing"), dict) else None
            if spot and symbol not in self.names:
                self.names[symbol] = self.name(symbol, spot)
            return
        spots = places(answer)
        if any(spot[0] == file.path and spot[1] == line for spot in spots):
            self.names.setdefault(symbol, name)
        elif spots:
            self.relied.setdefault(symbol, spots[0])

    def name(self, symbol, spot):
        """The symbol's own name: the last identifier its descriptor spells."""
        found = NAME.findall(re.sub(r"\([^()]*\)\.?$", "", symbol))
        return found[-1] if found else symbol[-40:]

    def outside(self, symbol, answer):
        """Uses the prompt does not already show: first one for each file, source before tests."""
        rows, seen = [], set()
        used = places(answer)
        if used and not answer.get("incomplete"):
            self.settled.add(self.names[symbol])
        for path, line, _, _ in used:
            text = self.lines(path)
            if (path, line) in seen or line > len(text) or line in self.near.get(path, ()) or IMPORT.match(text[line - 1]):
                continue
            seen.add((path, line))
            rows.append((path, line))
        self.totals[symbol] = len(rows)
        turn = Counter()
        order = []
        for path, line in rows:
            order.append((-rank(path), turn[path], path, line))
            turn[path] += 1
        return [(path, line) for _, _, path, line in sorted(order)[:MAX_SITES]]

    def body(self, symbol, spot):
        """(path, first, last, whole) of a definition, with the comment above it."""
        path, line, at, _ = spot
        lines = self.lines(path)
        if line > len(lines):
            return None
        answer = self.service.ask("enclosing", self.deadline, path=path, line=line, column=at)
        extent = place((answer.get("enclosing") or {}).get("range")) if symbol_of(answer) == symbol else None
        if extent and extent[0] == path and extent[1] <= line:
            first, whole = extent[1], min(extent[3], len(lines))
        else:
            first, whole = line, line
        for _ in range(8):
            if first < 2 or not ABOVE.match(lines[first - 2]):
                break
            first -= 1
        return path, first, min(whole, max(line, first) + MAX_BODY - 1), whole

    def call_sites(self, radius):
        """(text, names left to the name search): the uses of each changed symbol outside the shown code.

        A name the index has no use of stays with the name search: it may be removed, called through an
        interface, or in a language the index does not read."""
        parts, taken = [], set()
        for symbol, rows in self.sites.items():
            for path, line in rows:
                lines = self.lines(path)
                first, last = max(1, line - radius), min(len(lines), line + radius)
                if (path, first) in taken:
                    continue
                taken.add((path, first))
                more = f" ({len(rows)} of {self.totals[symbol]} uses shown)" if self.totals[symbol] > len(rows) else ""
                parts.append(f"## Use of {self.names[symbol]} in {path} at line {line}{more}\n"
                             + numbered(lines[first - 1:last], first))
        return "\n\n".join(parts), [name for name in symbols(self.changed) if name not in self.settled]

    def definitions(self):
        """The unchanged definitions that the added lines use, which nothing else in the prompt shows."""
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
            f"## Defined in {path} at line {first}\n" + numbered(self.lines(path)[first - 1:last], first)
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
               "uses": sum(found.totals.values())}
    except Unavailable as err:
        found, row = None, {"state": "unavailable", "reason": str(err)}
        log.warning("Code-intel context skipped %s: %s", service.name, err)
    except Exception as err:  # noqa: BLE001 - added context never decides whether the review itself runs.
        found, row = None, {"state": "unavailable", "reason": f"failed ({type(err).__name__})"}
        log.warning("Code-intel context failed for %s: %s", service.name, type(err).__name__)
    finally:
        service.close()
    return found, {**row, "seconds": round(time.monotonic() - began, 1)}
