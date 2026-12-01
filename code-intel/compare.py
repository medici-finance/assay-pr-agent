"""Compare code-intel's SCIP answers with the reviewer's current evidence on merged pull requests.

Spike tooling for issue #235; nothing in the reviewer imports it. For each merge commit given
(base = first parent, head = second parent) it asks the same questions of both:

  signal      the reviewer's own edit-evidence questions (edit_evidence.signals): the target of
              a changed import, and the callers of a function whose guard was removed. The
              current answer is edit_evidence.select on a repository index of the head.
  definition  where a name called on an added line is defined. Current: repository index
              definition lookup of the name. SCIP: definition at the call's position.
  callers     who calls the function around a changed line. Current: repository index caller
              lookup of its name. SCIP: references of the enclosing symbol.

Writes one JSON line per question for hand-sampling, and prints timings. Run from the
repository root with the reviewer's environment:

  uv run --frozen --python 3.12 python code-intel/compare.py --repo NAME --checkout DIR \\
      --code-intel BIN --data DIR --cache-dir DIR --out FILE MERGE...

The code-intel binary runs locally (`code-intel index` / `code-intel query`) with the indexers its
CODE_INTEL_* environment names; no HTTP and no cluster.
"""
import argparse
import ast
import json
import keyword
from pathlib import Path
import re
import subprocess
import sys
import time
import unicodedata
from unittest import mock

from cursor_pr import edit_evidence, engine, repo_index, source

SOURCE = {".py": "python", ".ts": "typescript", ".tsx": "typescript", ".js": "typescript", ".mjs": "typescript",
          ".go": "go", ".java": "java", ".rs": "rust"}
CALL = re.compile(r"(?<![\w.$])(?:[A-Za-z_][\w]*\.)*([A-Za-z_]\w{2,80})\s*\(")
SKIP = set(keyword.kwlist) | {"print", "len", "str", "int", "dict", "list", "set", "tuple", "range", "isinstance",
                              "func", "make", "append", "return", "function", "require", "super", "this", "new",
                              "sorted", "min", "max", "any", "all", "open", "bool", "float", "type", "format",
                              "Sprintf", "Errorf", "Printf", "Println", "println", "panic", "string", "byte", "error",
                              "Some", "Ok", "Err", "None", "pub", "let", "match", "switch", "catch", "synchronized",
                              "assert", "assert_eq", "assert_ne"}
MAX_DEFINITIONS = 8
MAX_CALLERS = 3


def git(checkout, *args):
    # errors="replace": a source file in another encoding must not stop the run.
    # surrogateescape keeps each invalid byte one character, so columns still line up.
    return subprocess.run(["git", "-C", str(checkout), *args], check=True, capture_output=True).stdout.decode(
        "utf-8", errors="surrogateescape")


def symbol_name(symbol):
    """The last descriptor's name of a SCIP symbol: `pkg.mod`/helper(). -> helper."""
    match = re.search(r"`?([A-Za-z_$][\w$]*)`?(?:\([^)]*\))?[.#]?$", symbol or "")
    return match[1] if match else None


class CodeIntel:
    def __init__(self, binary, data, repo, scratch, languages):
        self.binary, self.data, self.repo, self.scratch, self.languages = binary, data, repo, scratch, languages

    def index(self, checkout, sha):
        start = time.monotonic()
        args = [self.binary, "index", "--data", str(self.data), "--repo", self.repo, "--checkout", str(checkout),
                "--sha", sha, "--scratch", str(self.scratch)]
        if self.languages:
            args += ["--languages", self.languages]
        out = subprocess.run(args, check=True, capture_output=True, text=True).stdout
        status = json.loads(out)
        status["wall_seconds"] = time.monotonic() - start
        return status

    def query(self, sha, queries):
        lines = "".join(json.dumps(q) + "\n" for q in queries)
        args = [self.binary, "query", "--data", str(self.data), "--repo", self.repo, "--sha", sha]
        if self.languages:
            args += ["--languages", self.languages]  # a filtered index is stored apart
        out = subprocess.run(args, input=lines, check=True, capture_output=True, text=True).stdout
        # One record per "\n" (splitlines would also split at U+0085 or U+2028 inside a path),
        # and a record that does not parse is marked, not allowed to stop the batch.
        records = [line for line in out.split("\n") if line.strip()]
        load = json.loads(records[0])
        answers = []
        for line in records[1:]:
            try:
                answers.append(json.loads(line))
            except json.JSONDecodeError:
                answers.append({"ms": 0, "result": {"status": "unparsable"}})
        return load, answers


# Each indexer counts columns in its own position encoding: UTF-8 bytes (scip-go,
# rust-analyzer) or UTF-16 code units (scip-python, scip-typescript, scip-java).
UTF8 = (".go", ".rs")


def _encoded(path, text):
    # surrogateescape: an invalid byte the indexer saw as one byte stays one byte (UTF-8) here.
    return (text.encode("utf-8", errors="surrogateescape") if path.endswith(UTF8)
            else text.encode("utf-16-le", errors="surrogatepass"))


def encoded_column(path, text, index):
    """One-based column of text[index] in the position encoding of path's indexer."""
    size = len(_encoded(path, text[:index]))
    return (size if path.endswith(UTF8) else size // 2) + 1


def column(path, text, name):
    match = re.search(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])", text)
    return encoded_column(path, text, match.start()) if match else None


def locations(result):
    return sorted({(r["path"], r["line"]) for r in result.get("results") or []})


_lines = {}


def head_lines(checkout, head, path):
    key = (head, path)
    if key not in _lines:
        try:
            _lines[key] = git(checkout, "show", f"{head}:{path}").split("\n")
        except subprocess.CalledProcessError:
            _lines[key] = []
    return _lines[key]


def char_index(path, text, column):
    """Index in text of a one-based column in path's indexer encoding; None if no character
    starts there. Converted in one pass of the codec, not character by character."""
    unit = 1 if path.endswith(UTF8) else 2
    data = _encoded(path, text)
    offset = (column - 1) * unit
    if column < 1 or offset > len(data):
        return None
    try:
        prefix = data[:offset].decode("utf-8", errors="surrogateescape") if unit == 1 else \
            data[:offset].decode("utf-16-le", errors="surrogatepass")
    except UnicodeDecodeError:
        return None  # the column falls inside a character
    return len(prefix) if prefix == text[:len(prefix)] else None


def is_call(checkout, head, result):
    """Whether the reference is a call, inside a function: an identifier then `(` at the
    occurrence's own column, not merely somewhere on its line. The identifier is not compared
    with the symbol's name: SCIP reports a call through an alias (`import helper as h`) as a
    reference to the original."""
    if not result.get("enclosing"):
        return False
    lines = head_lines(checkout, head, result["path"])
    if not 1 <= result["line"] <= len(lines):
        return False
    text = lines[result["line"] - 1]
    at = char_index(result["path"], text, result.get("column", 0))
    if at is None or not re.match(r"[^\W\d]|\$", text[at:at + 1]):
        return False
    # Continued by word characters, $, combining marks (\w leaves out Unicode category M*, which
    # JavaScript and Java allow) and the zero-width joiners: not each language's full rules.
    end = at + 1
    while end < len(text) and (text[end] in "$\u200c\u200d" or re.match(r"\w", text[end])
                               or unicodedata.category(text[end]).startswith("M")):
        end += 1
    return re.match(r"\s*\(", text[end:]) is not None


# A function declaration at the start of a line: the line rule edit_evidence used for callables
# before it read them with a parser, and for Java a method header (modifiers and a return type
# before the name, a body brace after).
MODIFIERS = r"^\s*(?:(?:export|default|async|static|public|private|protected|pub(?:\([^)]{0,40}\))?|unsafe)\s+)*"
DECLARATION = re.compile(MODIFIERS + r"(?:def|function\*?|func|fn)\s+(?:\([^)]{0,100}\)\s*)?"
                         r"([A-Za-z_]\w{1,80})\s*\(")
JAVA_METHOD = re.compile(r"^\s*(?:(?:public|protected|private|static|final|abstract|synchronized|native|default)\s+)*"
                         r"(?:<[^>]{1,80}>\s+)?[\w<>\[\],.?]+\s+([A-Za-z_]\w{1,80})\s*\([^;]*$")
NOT_A_TYPE = {"return", "new", "throw", "else", "case", "yield", "await", "class", "interface", "enum", "record"}


def declared(path, line):
    if match := DECLARATION.match(line):
        return match[1]
    if path.endswith(".java") and (match := JAVA_METHOD.match(line)) and line.split()[0] not in NOT_A_TYPE:
        return match[1]
    return None


def module_function_line(path, lines, name):
    """Line of the def of the module-level Python function name, with the file parsed by
    edit_evidence's own parser (a byte-order mark, a lone CR, a file that does not parse): the
    only kind of function it names in a guard signal, and only when it has one such def apart
    from typing.overload stubs. None when the file does not parse or has no such def."""
    parsed = edit_evidence.parse(path, "\n".join(lines))
    if parsed is None:
        return None
    found = [node.lineno for node in parsed.tree.body
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
             and not any(edit_evidence.dotted_tail(d) == "overload" for d in node.decorator_list)]
    return found[-1] if found else None


def function_around(lines, number, path=""):
    """Name of the nearest function declared at or above line number, indented no deeper than
    it: what the reviewer's own name-based lookup would ask about, independent of SCIP."""
    if not 1 <= number <= len(lines):
        return None
    depth = len(lines[number - 1]) - len(lines[number - 1].lstrip())
    for i in range(number, max(0, number - 400), -1):
        line = lines[i - 1]
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        name = declared(path, line)
        if name and (i == number or indent < depth) and name not in SKIP:
            return name
        if indent < depth:
            depth = indent
    return None


def reference_rows(result):
    """(path, line, enclosing symbol or None) per reference, sorted; a module-level reference has
    no enclosing symbol, and None must not be compared with a string."""
    rows = {(r["path"], r["line"], (r.get("enclosing") or {}).get("symbol")) for r in result.get("results") or []}
    return sorted(rows, key=lambda row: (row[0], row[1], row[2] or ""))


def evidence_location(item):
    # "Import target path:12: text"
    match = re.match(r"^(Import target|Possible caller|Route config|Nearby guard) (.+?):(\d+): ", item)
    return (match[1], match[2], int(match[3])) if match else (None, None, None)


def ask_scip(ci, status, sha, queries, timing):
    """SCIP's answers to queries. A head SCIP could not index answers each one not_indexed, so its
    questions stay in the comparison with the current answer, which may be the only one."""
    if status["state"] != "ready":
        return [{"ms": 0, "result": {"status": "not_indexed"}} for _ in queries]
    load, answers = ci.query(sha, queries)
    timing["scip_load_ms"] = load["load_ms"]
    return answers


def compare_merge(args, ci, merge):
    _lines.clear()  # file lines are cached per merge only
    checkout = Path(args.checkout)
    parents = git(checkout, "rev-list", "--parents", "-n1", merge).split()
    if len(parents) != 3:
        return [], {"merge": merge, "skipped": "not a two-parent merge"}
    base, head = parents[1], parents[2]
    change = source.local_change(checkout, base, head)
    files = [f for f in change.files if Path(f.path).suffix in SOURCE]
    anchors = {f.path: engine.section(f)[1] for f in change.files}
    timing = {"merge": merge, "head": head, "files": len(files)}

    start = time.monotonic()
    try:
        repo_index.build(checkout, head, args.cache_dir)
    except source.ReviewError as error:  # over the index's limits: the current answer is "none"
        timing["repo_index_error"] = str(error)
    timing["repo_index_build_s"] = time.monotonic() - start
    start = time.monotonic()
    found = edit_evidence.signals(change.files, anchors, edit_evidence.Blobs(checkout, change.patch_base, head))
    # The reviewer's answer to each signal on its own: select() with signals() returning just it.
    current = {}
    for signal in found:
        with mock.patch.object(edit_evidence, "signals", lambda *_, signal=signal, **__: [signal]):
            current[signal] = edit_evidence.select(checkout, change.patch_base, head, args.cache_dir,
                                                   change.files, anchors)
    timing["evidence_select_s"] = time.monotonic() - start
    timing["signals"] = len(found)

    status = ci.index(checkout, head)
    timing["scip"] = {"state": status["state"], "wall_s": status["wall_seconds"],
                      "indexers": [{k: r.get(k) for k in ("language", "state", "seconds", "bytes", "documents", "peak_rss")}
                                   for r in status.get("indexers", [])]}
    questions, queries = [], []

    def ask(question, *qs):
        questions.append((question, len(qs)))
        queries.extend(qs)

    # 1. The reviewer's own signals.
    for signal in found:
        kind, path, term, hint = signal
        lines = anchors.get(path) or engine.DiffAnchors([])
        if kind == "import":
            name = hint or term.rsplit(".", 1)[-1].rsplit("/", 1)[-1]
            for number in sorted(lines.added):
                text = lines[number]
                col = column(path, text, name) if term.split("/")[-1] in text or term in text else None
                if col:
                    ask({"type": "signal", "kind": "import", "path": path, "line": number, "term": term, "hint": hint,
                         "text": text.strip()[:160], "evidence": current[signal]},
                        {"kind": "definition", "path": path, "line": number, "column": col})
                    break
            else:
                # No added line names it (a multi-line or aliased import): SCIP is not asked, but
                # the current answer still counts.
                questions.append(({"type": "signal", "kind": "import", "path": path, "term": term, "hint": hint,
                                   "scip": {"status": "not_asked", "locations": []},
                                   "current": [evidence_location(i)[1:] for i in current[signal]]}, 0))
        elif kind == "guard":
            # The signal names the function that lost a guard: SCIP is asked at its declaration
            # in the head. The current answer is recorded now, whatever SCIP answers: a guard SCIP
            # cannot place still counts when the current evidence shows a caller.
            question = {"type": "signal", "kind": "guard", "path": path, "term": term,
                        "current": [evidence_location(i)[1:] for i in current[signal]]}
            line = module_function_line(path, head_lines(checkout, head, path), term)
            if line:
                ask({**question, "line": line}, {"kind": "enclosing", "path": path, "line": line})
            else:
                questions.append(({**question, "scip_enclosing": {"status": "not_asked"}}, 0))
        else:
            questions.append(({"type": "signal", "kind": kind, "path": path, "term": term,
                               "evidence": current[signal]}, 0))

    # 2. Definitions of names called on added lines.
    for f in files:
        lines = anchors.get(f.path)
        if not getattr(lines, "added", None):
            continue
        asked = 0
        for number in sorted(lines.added):
            text = lines[number]
            for match in CALL.finditer(text):
                name = match[1]
                if name in SKIP or asked >= MAX_DEFINITIONS or text.lstrip().startswith(("#", "//", "*")):
                    continue
                if re.match(r"\s*(?:def|func|function|fn|class)\b", text[:match.start(1)]):
                    continue  # the declaration itself
                asked += 1
                ask({"type": "definition", "path": f.path, "line": number, "term": name, "text": text.strip()[:160]},
                    {"kind": "definition", "path": f.path, "line": number,
                     "column": encoded_column(f.path, text, match.start(1))})

    # 3. The function around a changed line: the first of a file's added lines (up to 20) that
    # is inside one.
    for f in files[:MAX_CALLERS * 3]:
        lines = anchors.get(f.path)
        if not getattr(lines, "added", None):
            continue
        added = sorted(lines.added)[:20]
        if added:
            # The current answer does not depend on SCIP: the function name is read from the
            # head file, and its caller lookup is recorded whatever SCIP answers.
            text = head_lines(checkout, head, f.path)
            found = next(((number, n) for number in added if (n := function_around(text, number, f.path))), None)
            # Both sides are asked about the same line: the first added line inside a function
            # by the name rule, else every added line for SCIP alone.
            if found:
                added = [found[0]]
            name = found[1] if found else None
            question = {"type": "callers", "path": f.path, "lines": added, "current_function": name}
            if name:
                start = time.monotonic()
                hits = repo_index.lookup(args.cache_dir, head, [name], kinds=("caller",))
                question["current"] = {"locations": sorted({(p, n) for p, n, _ in hits}),
                                       "ms": (time.monotonic() - start) * 1000}
            ask(question, *({"kind": "enclosing", "path": f.path, "line": number} for number in added))

    answers = ask_scip(ci, status, head, queries, timing)
    rows, at = [], 0
    followups = []
    for question, count in questions:
        answer = answers[at:at + count]
        at += count
        question["merge"], question["head"] = merge, head
        if "scip" in question or "scip_enclosing" in question:
            pass  # not asked (an import no added line names, a guard SCIP cannot place): complete
        elif question["type"] == "signal" and question["kind"] == "import":
            res = answer[0]["result"]
            question["scip"] = {"status": res["status"], "symbol": res.get("symbol"), "external": res.get("external"),
                                "locations": locations(res), "ms": answer[0]["ms"]}
            question["current"] = [evidence_location(i)[1:] for i in question.pop("evidence")]
        elif question.get("kind") == "guard" or question["type"] == "callers":
            chosen = next((a for a in answer if a["result"]["status"] == "ok"), answer[0])
            res = chosen["result"]
            if question["type"] == "callers":
                question["line"] = question.pop("lines")[answer.index(chosen)]
            question["scip_enclosing"] = {"status": res["status"], "symbol": res.get("symbol"), "ms": chosen["ms"]}
            if res["status"] == "ok" and not (res["symbol"] or "").startswith("local "):
                followups.append((question, res["symbol"]))
            elif res["status"] == "ok":
                # A document-local symbol (a nested function) cannot be asked for by name.
                question["scip_enclosing"]["status"] = "local_symbol"
        elif question["type"] == "definition":
            res = answer[0]["result"]
            question["scip"] = {"status": res["status"], "symbol": res.get("symbol"), "external": res.get("external"),
                                "locations": locations(res), "ms": answer[0]["ms"]}
            start = time.monotonic()
            hits = repo_index.lookup(args.cache_dir, head, [question["term"]], kinds=("definition",))
            question["current"] = {"locations": sorted({(p, n) for p, n, _ in hits}),
                                   "ms": (time.monotonic() - start) * 1000}
        else:
            question["scip"] = {"status": "not_applicable"}
            question["current"] = question.pop("evidence")
        rows.append(question)
    if followups:
        _, answers = ci.query(head, [{"kind": "references", "symbol": symbol, "limit": 100} for _, symbol in followups])
        for (question, symbol), answer in zip(followups, answers):
            res = answer["result"]
            name = symbol_name(symbol)
            # References include imports and uses that are not calls (a function passed as a
            # value); only those that read as a call count as callers.
            calls = reference_rows({"results": [r for r in res.get("results") or []
                                                 if is_call(checkout, head, r)]})
            question["scip"] = {"status": res["status"], "symbol": symbol, "references": reference_rows(res),
                                "calls": calls, "truncated": res.get("truncated", False), "ms": answer["ms"]}
            # The reviewer's own term stays in "term"; SCIP's name for the function is apart.
            question["scip_function"] = name
    return rows, timing


def compare_calls(args, ci, sha, count):
    """Definition questions for call sites sampled (seeded) across one commit's source files."""
    import random
    checkout = Path(args.checkout)
    sha = git(checkout, "rev-parse", sha + "^{commit}").strip()
    timing = {"sample": sha}
    start = time.monotonic()
    try:
        repo_index.build(checkout, sha, args.cache_dir)
    except source.ReviewError as error:  # over the index's limits: the current answer is "none"
        timing["repo_index_error"] = str(error)
    timing["repo_index_build_s"] = time.monotonic() - start
    status = ci.index(checkout, sha)
    timing["scip"] = {"state": status["state"], "wall_s": status["wall_seconds"],
                      "indexers": [{k: r.get(k) for k in ("language", "state", "seconds", "bytes", "documents", "peak_rss")}
                                   for r in status.get("indexers", [])]}
    # The directories the worker skips (code-intel/indexers.go): anywhere, or only at the top.
    anywhere = {".git", "node_modules", "__pycache__", ".venv", "venv", ".tox", "testdata"}
    at_top = {"dist", "build", "target", "vendor", "third_party"}
    paths = [p for p in git(checkout, "ls-tree", "-r", "-z", "--name-only", sha).split("\0")
             if Path(p).suffix in SOURCE and not any(part in anywhere for part in p.split("/")[:-1])
             and p.split("/")[0] not in at_top]
    # One call site from each of `count` files, so one large file cannot dominate the sample.
    rng = random.Random(235)
    chosen = []
    for path in rng.sample(paths, len(paths)):
        if len(chosen) >= count:
            break
        candidates = []
        # split("\n"): indexers count lines by newline only, not by form feed or U+2028.
        text = git(checkout, "show", f"{sha}:{path}").split("\n")
        for number, line in enumerate(text, 1):
            # A minified or generated line holds thousands of calls and costs a copy per call.
            if len(line) > 4000 or line.lstrip().startswith(("#", "//", "*", "/*")):
                continue
            for match in CALL.finditer(line):
                if match[1] not in SKIP and not re.match(r"\s*(?:def|func|function|fn|class|pub fn)\b", line[:match.start(1)]):
                    candidates.append((path, number, match[1], encoded_column(path, line, match.start(1)),
                                       line.strip()[:160]))
        if candidates:
            chosen.append(rng.choice(candidates))
    rows, queries = [], []
    for path, number, name, col, text in chosen:
        rows.append({"type": "definition", "path": path, "line": number, "term": name, "text": text, "head": sha})
        queries.append({"kind": "definition", "path": path, "line": number, "column": col})
    answers = ask_scip(ci, status, sha, queries, timing)
    for row, answer in zip(rows, answers):
        res = answer["result"]
        row["scip"] = {"status": res["status"], "symbol": res.get("symbol"), "external": res.get("external"),
                       "locations": locations(res), "ms": answer["ms"]}
        start = time.monotonic()
        hits = repo_index.lookup(args.cache_dir, sha, [row["term"]], kinds=("definition",))
        row["current"] = {"locations": sorted({(p, n) for p, n, _ in hits}), "ms": (time.monotonic() - start) * 1000}
    return rows, timing


def main():
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--repo", required=True, help="repository name for the index")
    cli.add_argument("--checkout", required=True, type=Path)
    cli.add_argument("--code-intel", required=True, help="the code-intel binary")
    cli.add_argument("--data", required=True, type=Path)
    cli.add_argument("--scratch", required=True, type=Path)
    cli.add_argument("--cache-dir", required=True, type=Path, help="repository index cache")
    cli.add_argument("--languages", default="", help="index only these languages")
    cli.add_argument("--out", required=True, type=Path)
    cli.add_argument("--sample-calls", type=int, default=0,
                     help="instead of merges: ask this many definition questions at call sites of each commit given")
    cli.add_argument("merges", nargs="+", help="merge commits (or, with --sample-calls, commits)")
    args = cli.parse_args()
    ci = CodeIntel(args.code_intel, args.data, args.repo, args.scratch, args.languages)
    with args.out.open("a") as out:
        for merge in args.merges:
            try:
                if args.sample_calls:
                    rows, timing = compare_calls(args, ci, merge, args.sample_calls)
                else:
                    rows, timing = compare_merge(args, ci, merge)
            except (subprocess.CalledProcessError, source.ReviewError, OSError) as error:
                rows, timing = [], {"merge": merge, "error": str(error)[:300]}
            for row in rows:
                out.write(json.dumps(row) + "\n")
            out.write(json.dumps({"type": "timing", **timing}) + "\n")
            out.flush()
            print(json.dumps(timing), file=sys.stderr)


if __name__ == "__main__":
    main()
