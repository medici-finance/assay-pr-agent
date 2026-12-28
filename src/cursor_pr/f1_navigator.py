"""Read-only stdio MCP server for one frozen pull request. Python stdlib only."""
import argparse
import array
import bisect
import functools
import itertools
import codecs
from collections import defaultdict
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time


ROW_BYTES = 768
# Git's own binary test: a NUL byte in the first 8000 bytes. diff, search and read all use it.
BINARY_WINDOW = 8000
# A patch shape is computed once per path, outside any tool call, so it may take longer than one page.
SHAPE_SECONDS = 600
# Changed rows one path's shape may hold. A diff with more has no shape: its coverage is not credited
# and its lines cannot be cited. The cap is per path, so no diff uses up what another needs.
MAX_SHAPE_ROWS = 1_000_000
# Receipts kept waiting for their confirmation. The server confirms each page right after sending it.
PENDING_RECEIPTS = 16
# Lines one page of a file or a diff holds: by default, at most when the server answers in JSON rows, and at most.
PAGE_LINES = 50
JSON_PAGE_LINES = 100
MAX_PAGE_LINES = 400
# Bytes the rows of one --compact answer hold. Claude Code limits a tool result, by default to about 25,000 tokens, and
# the model would not see the rest. A page that would be larger ends early and says where it continues.
COMPACT_PAGE_BYTES = 32_000
# Receipts counted for one pass. The server writes no more, and the parent reads no more, nor more than
# a few lines for each or longer lines than a receipt needs, so the replay's input stays bounded.
MAX_RECEIPTS = 10_000
RECEIPT_LINE_BYTES = 65536
GIT = shutil.which("git", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
RECEIPTS = itertools.count()
HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


# A character of a name as spelled writes it: any that is not a surrogate, up to the last there is.
SPELLED = re.compile(rb"\\(?:u((?!d[89a-f])[0-9a-f]{4})|U(00(?:0[1-9a-f]|10)[0-9a-f]{4}))")


class InputError(ValueError):
    pass


class Lines:
    """A sorted set of line numbers, four bytes each, for the shapes kept for a whole review."""
    __slots__ = ("values",)

    def __init__(self, values):
        # An array is taken as built, already sorted and unique; anything else is sorted here.
        self.values = values if isinstance(values, array.array) else array.array("I", sorted(set(values)))

    def __contains__(self, line):
        index = bisect.bisect_left(self.values, line) if type(line) is int and line >= 0 else len(self.values)
        return index < len(self.values) and self.values[index] == line

    def __len__(self):
        return len(self.values)

    def __iter__(self):
        return iter(self.values)

    def __eq__(self, other):
        return set(self.values) == set(other)

    def between(self, start, end):
        """Whether any line lies in start..end."""
        index = bisect.bisect_left(self.values, max(start, 0))
        return index < len(self.values) and self.values[index] <= end


def integer(description, minimum, maximum):
    return dict(type="integer", description=description, minimum=minimum, maximum=maximum)


PAGE = {"offset": integer("Number of results to skip. Defaults to zero.", 0, 2147483647),
        "limit": integer("Maximum results in this page. Defaults to 40.", 1, 100)}
LINES = {"start_line": integer("First line in this file or patch, starting at 1.", 1, 2147483647),
         "limit": integer(f"Maximum lines in this page. Defaults to {PAGE_LINES}.", 1, MAX_PAGE_LINES),
         "column": integer("First byte of each line to display, starting at 1. Use next_column to read long lines.", 1, 2147483647)}
PATH = {"type": "string", "description": "Exact repository-relative path, as the tools show it. No pathspecs or "
        "globs. A path with a backslash or with bytes that are not UTF-8 is shown escaped: \\\\ for a "
        "backslash and \\xNN for such a byte."}
TREE = {"type": "string", "enum": ["head", "base", "diff_base"],
        "description": "Frozen revision. Defaults to head. diff_base is the merge base."}


def tool(name, description, properties, required=()):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": list(required), "additionalProperties": False},
            "annotations": {"readOnlyHint": True, "destructiveHint": False,
                            "idempotentHint": True, "openWorldHint": False}}


TOOLS = {item["name"]: item for item in (
    tool("list_changed", "Page through every change from the merge base to head. A rename is a deletion and addition.", PAGE),
    tool("diff", "Read a changed path's unified diff. head_line and base_line are actual source line numbers. start_line indexes the PATCH, including its headers.", {"path": PATH, **LINES}, ["path"]),
    tool("read", "Read numbered source lines from a regular tracked file at a frozen Git revision.", {"path": PATH, "tree": TREE, **LINES}, ["path"]),
    tool("search", "Literal, case-sensitive search of tracked text at a frozen revision. Results have true source line numbers. Optional path restricts the search to an exact file or directory.", {"query":{"type":"string"}, "tree":TREE, "path":PATH, **PAGE}, ["query"]),
)}


def validate(name, arguments):
    if name not in TOOLS or not isinstance(arguments, dict):
        raise InputError("Unknown tool or invalid argument object")
    shape = TOOLS[name]["inputSchema"]
    if set(arguments) - shape["properties"].keys() or not set(shape["required"]) <= arguments.keys():
        raise InputError("Required argument missing or unexpected argument")
    for key, value in arguments.items():
        rule = shape["properties"][key]
        if rule["type"] == "integer":
            if type(value) is not int or not rule["minimum"] <= value <= rule["maximum"]:
                raise InputError(f"Invalid {key}")
        elif not isinstance(value, str) or not value or "\0" in value:
            raise InputError(f"Invalid {key}")
        elif "enum" in rule and value not in rule["enum"]:
            raise InputError(f"Invalid {key}")
    if "path" in arguments:
        parts = arguments["path"].split("/")
        if any(p in ("", ".", "..") or p.lower() == ".git" for p in parts):
            raise InputError("Use an exact repository-relative path")
    if "query" in arguments and ("\n" in arguments["query"] or "\r" in arguments["query"] or len(arguments["query"]) > 512):
        raise InputError("Use one literal search term of 1 to 512 characters")


class Fields:
    """Stream arbitrarily long delimited records while retaining only a bounded slice."""
    def __init__(self, stream, initial=b""):
        self.stream = stream
        self.buffer = initial
        self.eof = False

    def field(self, delimiter, skip=0, take=ROW_BYTES):
        size = 0
        visible = bytearray()
        prefix = bytearray()
        while True:
            if not self.buffer:
                self.buffer = self.stream.read1(65536)
                if not self.buffer:
                    self.eof = True
                    return (bytes(visible), size, bytes(prefix)) if size else None
            position = self.buffer.find(delimiter)
            segment = self.buffer if position < 0 else self.buffer[:position]
            if len(prefix) < 160:
                prefix.extend(segment[:160-len(prefix)])
            if size < skip + take and size + len(segment) > skip:
                visible.extend(segment[max(0, skip-size):skip+take-size])
            size += len(segment)
            if position >= 0:
                self.buffer = self.buffer[position+1:]
                return bytes(visible), size, bytes(prefix)
            self.buffer = b""


def revision(s):
    if not re.fullmatch(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", s):
        raise InputError("The base and head must be full commit object IDs")
    return s.lower()


class Navigator:
    def __init__(self, repo, base, head, scratch, target_repo=None, patch_base=None):
        if not GIT:
            raise InputError("Git is unavailable")
        self.cwd = scratch
        self.cursor = None
        self.cursor_key = None
        self.next_row = None
        self.cursor_started = 0
        self.page_bytes = float("inf")  # What one answer may hold; serve sets it for numbered lines.
        self.env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": scratch,
                    "XDG_CONFIG_HOME": scratch, "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1",
                    "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1",
                    "GIT_ALLOW_PROTOCOL": "", "GIT_OPTIONAL_LOCKS": "0",
                    "GIT_NO_REPLACE_OBJECTS": "1"}
        self.command = [GIT, "--no-pager", "-c", "safe.directory=*", "-c", "core.fsmonitor=false",
                        "-c", "core.hooksPath="+os.devnull, "-c", "protocol.allow=never",
                        "-c", "color.ui=false", "-c", "diff.suppressBlankEmpty=false", "-c", "submodule.recurse=false"]
        if target_repo and Path(target_repo).resolve() != Path(repo).resolve():
            objects = self.small("-C", str(target_repo), "rev-parse", "--path-format=absolute", "--git-path", "objects")
            # Git accepts a C-quoted entry, including colons, quotes and non-UTF-8 path bytes.
            self.env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = '"' + ''.join(
                f"\\{byte:03o}" for byte in objects.removesuffix(b"\n")) + '"'
        discovered = self.small("-C", str(Path(repo).resolve()), "rev-parse", "--absolute-git-dir")
        self.command.extend(["--git-dir="+os.fsdecode(discovered.removesuffix(b"\n"))])
        self.trees = {"base": revision(base), "head": revision(head)}
        for oid in self.trees.values():
            if self.small("cat-file", "-t", oid).strip() != b"commit":
                raise InputError("Base and head must both identify commits")
        self.trees["diff_base"] = (revision(patch_base) if patch_base else
                                   self.small("merge-base", self.trees["base"], self.trees["head"]).decode().strip())
        # Attributes from the reviewed head could mark every path "-diff" or binary and hide the
        # changed lines. Read none from the trees; Git still detects binary content itself.
        self.env["GIT_ATTR_SOURCE"] = self.small("hash-object", "-t", "tree", os.devnull).decode().strip()
        raw = self.small("diff-tree", "-r", "--no-commit-id", "--no-renames", "--no-ext-diff",
                         "--no-textconv", "--name-status", "-z", self.trees["diff_base"], self.trees["head"], "--")
        parts = raw.split(b"\0")
        self.changes = {os.fsdecode(p): status.decode("ascii") for status,p in zip(parts[::2],parts[1::2])}
        self.paths = tuple(self.changes)
        self.shapes = {}
        self.shape_failures = set()
        # Paths over MAX_SHAPE_ROWS, and the added head lines passes were actually served. A served line
        # of a path over the cap can still be cited; that diff itself is never credited as opened.
        self.too_large = set()
        self.served_heads = {}
        # A mode or type change of a path over the cap, parsed before the cap was reached.
        self.mode_changes = set()
        self.binary = {}

    @staticmethod
    def shown(path, register=None):
        """The name a client sees, the same in every process and for every tool.

        JSON for the client must be valid UTF-8, and two paths must never print the same. A path
        that is valid UTF-8 and holds no backslash is shown as it is. Any other path is escaped:
        a backslash as two backslashes and each byte that is not UTF-8 as \\xNN. Every escaped name
        holds a backslash and no plain name does, so the encoding is reversible without any state."""
        try:
            path.encode("utf-8")
            if "\\" not in path:
                return path
        except UnicodeEncodeError:
            pass
        return "".join("\\\\" if char == "\\" else char
                       for char in os.fsencode(path).decode("utf-8", "surrogateescape")).encode(
            "utf-8", "surrogateescape").decode("utf-8", "backslashreplace")

    @staticmethod
    def real(path):
        """The path a shown name stands for. A name that does not follow the encoding names no path."""
        if not isinstance(path, str) or "\\" not in path:
            return path
        raw, index, data = bytearray(), 0, path.encode("utf-8")
        while index < len(data):
            if data[index:index+2] == b"\\\\":
                raw += b"\\"
                index += 2
            elif (data[index:index+2] == b"\\x" and re.fullmatch(rb"[89a-f][0-9a-f]", data[index+2:index+4])):
                raw.append(int(data[index+2:index+4], 16))
                index += 4
            elif (found := SPELLED.match(data, index)) and spelled(char := chr(int(found[1] or found[2], 16))) == found[0].decode():
                raw += char.encode()
                index = found.end()
            elif data[index:index+1] == b"\\":
                raise InputError("Not a path as the tools show it: write a backslash as \\\\")
            else:
                raw.append(data[index])
                index += 1
        return os.fsdecode(bytes(raw))

    def small(self, *args, timeout=45):
        try:
            p = subprocess.run(self.command+list(args), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               env=self.env, cwd=self.cwd, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise InputError("Git did not answer in time for this frozen object.") from None
        if p.returncode:
            raise InputError(f"Git could not read the requested frozen object ({p.returncode})")
        return p.stdout

    @contextmanager
    def stream(self, args, *, binary_check=False, accepted=(0,)):
        # grep can exit with the ordinary no-match code even when a blob was
        # unavailable. Its diagnostic must not become evidence of absence.
        with tempfile.TemporaryFile(dir=self.cwd) as diagnostics:
            proc = subprocess.Popen(self.command+args, stdout=subprocess.PIPE, stderr=diagnostics,
                                    env=self.env, cwd=self.cwd)
            timer = threading.Timer(75, proc.kill)
            timer.daemon = True
            timer.start()
            try:
                initial = proc.stdout.read(BINARY_WINDOW) if binary_check else b""
                if b"\0" in initial:
                    raise InputError("Binary file; source lines are unavailable")
                r = Fields(proc.stdout, initial)
                yield r
                if (r.eof and proc.wait() not in accepted) or os.fstat(diagnostics.fileno()).st_size:
                    raise InputError("Git could not finish reading this frozen tree. An object may be missing.")
            finally:
                timer.cancel()
                if proc.poll() is None:
                    proc.kill()
                proc.stdout.close()
                proc.wait()

    def resolve_file(self, tree, path):
        record = self.small("--literal-pathspecs", "ls-tree", "-z", "--full-tree", tree, "--", path).rstrip(b"\0")
        metadata, _, found = record.partition(b"\t")
        if not record or found != os.fsencode(path):
            raise InputError("Path does not name a tracked file in this tree")
        mode, kind, oid = metadata.split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise InputError("Only regular tracked files can be read; symlinks and gitlinks are not followed")
        return oid.decode("ascii")

    @staticmethod
    def left(deadline):
        """Seconds a Git call may take: 45, or less when a deadline is nearer."""
        if deadline is None:
            return 45
        remaining = min(45, deadline - time.monotonic())
        if remaining <= 0:
            raise InputError("The time for this frozen diff ran out.")
        return remaining

    def blob_binary(self, tree, path, deadline=None):
        """Whether path at tree is a blob with a NUL byte in its first BINARY_WINDOW bytes, as Git judges
        binary content. Decided here from the object alone, so no attribute can change the answer."""
        if (tree, path) not in self.binary:
            found = False
            record = self.small("--literal-pathspecs", "ls-tree", "-z", "-l", "--full-tree", tree, "--", path,
                                timeout=self.left(deadline)).rstrip(b"\0")
            metadata, _, name = record.partition(b"\t")
            if record and name == os.fsencode(path) and metadata.split()[1] == b"blob":
                size = int(metadata.split()[3])
                seconds = self.left(deadline)  # Before the process starts, so nothing is left unkilled.
                with subprocess.Popen(self.command + ["cat-file", "blob", metadata.split()[2].decode("ascii")],
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=self.env,
                                      cwd=self.cwd) as proc:
                    timer = threading.Timer(seconds, proc.kill)
                    timer.daemon = True
                    timer.start()
                    try:
                        window = proc.stdout.read(BINARY_WINDOW)
                    finally:
                        timer.cancel()
                        proc.kill()
                    # A read cut short by the deadline answers nothing and is not cached. The blob's size
                    # says whether the read is whole, whenever the deadline passed.
                    if b"\0" not in window and len(window) < min(size, BINARY_WINDOW):
                        raise InputError("Git could not read this frozen object in full in the time left.")
                    found = b"\0" in window
            self.binary[(tree, path)] = found
        return self.binary[(tree, path)]

    def has_binary_side(self, path, deadline=None):
        """Whether either side of path's diff holds binary content."""
        return any(self.blob_binary(self.trees[side], path, deadline) for side in ("diff_base", "head"))

    def served_lines(self, path):
        """The added head lines this pass was served of path, sorted once on first use."""
        lines = self.served_heads.get(path)
        if lines is not None and not isinstance(lines, Lines):
            lines = self.served_heads[path] = Lines(lines.tolist())
        return lines

    def close(self):
        if self.cursor is not None:
            self.cursor.close()
        self.cursor = self.next_row = None

    def diff_command(self, path, deadline=None):
        if path not in self.changes:
            raise InputError("Path is outside the pull request diff")
        # A Git literal path also selects descendants. Exclude them so a file-to-directory
        # replacement produces one patch per inventory entry, including metacharacter paths.
        escaped = re.sub(r"([\\?*\[\]])", r"\\\1", path)
        # --text keeps a "-diff" or "binary" attribute, from any source on any Git version, from
        # replacing changed text with a summary. Only content that is actually binary gets one.
        text = [] if self.has_binary_side(path, deadline) else ["--text"]
        return ["diff", *text, "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
                "--no-relative", "--ignore-submodules=none", "--unified=3",
                self.trees["diff_base"], self.trees["head"], "--", f":(top,literal){path}",
                f":(top,exclude,glob){escaped}/**"]

    def line_rows(self, name, path, tree, column):
        if name == "read":
            cmd = ["cat-file", "blob", self.resolve_file(tree, path)]
        else:
            cmd = self.diff_command(path)
        n = 0
        head = base = 0
        head_left = base_left = 0
        with self.stream(cmd, binary_check=name=="read") as reader:
            while (item := reader.field(b"\n", column-1)) is not None:
                piece, length, prefix = item
                n += 1
                row = {"line":n}
                if name == "diff":
                    h = HUNK.match(prefix)
                    if h:
                        base, base_left = int(h[1]), int(h[2] or b"1")
                        head, head_left = int(h[3]), int(h[4] or b"1")
                    elif base_left or head_left:
                        marker = prefix[:1]
                        if head_left and marker in (b"+",b" "):
                            row["head_line"] = head
                            head += 1
                            head_left -= 1
                        if base_left and marker in (b"-",b" "):
                            row["base_line"] = base
                            base += 1
                            base_left -= 1
                more = length > column - 1 + len(piece)
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                row["text"] = decoder.decode(piece, final=not more)
                if more:
                    row["next_column"] = column + len(piece) - len(decoder.getstate()[0])
                yield row

    def patch_shape(self, path, seconds=SHAPE_SECONDS):
        """Return the patch rows that add or remove a line, the head lines the edit touches, and
        whether the patch changes the file mode or type.

        An added line is its own head line. A removed line touches the head line before the gap and,
        when the head has one, the line after it. The patch is read once as raw lines, without the
        per-row work of a page and under its own longer limit, so a very large diff still completes."""
        if path in self.shapes:
            return self.shapes[path]
        if path in self.shape_failures:
            raise InputError("Git could not finish reading this frozen diff.")
        # Rows arrive in order, so they are appended; head lines are sorted once at the end.
        rows, heads, mode, n = array.array("I"), array.array("I"), False, 0
        disordered = False

        def touched(line):
            # Head lines arrive in non-decreasing order, so a repeat is skipped as it arrives and no set
            # of lines is ever built. A line out of order is kept and sorted at the end.
            nonlocal disordered
            if not heads or line > heads[-1]:
                heads.append(line)
            elif line < heads[-1]:
                disordered = True
                heads.append(line)
        head = base = head_left = base_left = 0
        in_hunks, pending, too_many = False, None, False
        # One deadline from the start covers the tree lookups and binary checks as well as the diff.
        deadline = time.monotonic() + seconds
        command = self.diff_command(path, deadline)
        with tempfile.TemporaryFile(dir=self.cwd) as diagnostics:
            proc = subprocess.Popen(self.command + command, stdout=subprocess.PIPE,
                                    stderr=diagnostics, env=self.env, cwd=self.cwd)
            timer = threading.Timer(max(deadline - time.monotonic(), 0.001), proc.kill)
            timer.daemon = True
            timer.start()
            try:
                while raw := proc.stdout.readline(65536):
                    # Only a line's start decides anything; the rest of a very long line is skipped,
                    # never held, so a one-line minified file costs no more memory than a short one.
                    rest = raw
                    while not rest.endswith(b"\n") and (rest := proc.stdout.readline(65536)):
                        pass
                    n += 1
                    marker = raw[:1]
                    if marker == b"@" and (h := HUNK.match(raw)):
                        base, base_left = int(h[1]), int(h[2] or b"1")
                        head, head_left = int(h[3]), int(h[4] or b"1")
                        in_hunks, pending = True, None
                    elif base_left or head_left:
                        if head_left and marker in (b"+", b" "):
                            if pending is not None:
                                touched(pending)  # The line after a removal exists.
                                pending = None
                            if marker == b"+":
                                rows.append(n)
                                if len(rows) > MAX_SHAPE_ROWS:
                                    too_many = True
                                    break
                                touched(head)
                            head += 1
                            head_left -= 1
                            if base_left and marker == b" ":
                                base += 1
                                base_left -= 1
                        elif base_left and marker == b"-":
                            rows.append(n)
                            if len(rows) > MAX_SHAPE_ROWS:
                                too_many = True
                                break
                            if head > 1:
                                touched(head - 1)
                            pending = head
                            base += 1
                            base_left -= 1
                    elif raw.startswith(b"diff --git "):
                        in_hunks, pending = False, None
                    elif not in_hunks and raw.startswith((b"old mode ", b"deleted file mode ")):
                        # A mode change, or one side of a file-type change (regular file, symlink, gitlink).
                        mode = mode or raw.startswith(b"old mode ") or self.changes[path] == "T"
                if too_many:
                    proc.kill()
                status = proc.wait()
            finally:
                timer.cancel()
                if proc.poll() is None:
                    proc.kill()
                proc.stdout.close()
                proc.wait()
            if too_many:
                rows = heads = None  # Released before the error, never cached.
                self.shape_failures.add(path)
                self.too_large.add(path)
                if mode:
                    # The patch headers come before its rows, so the mode is known whatever the cap.
                    self.mode_changes.add(path)
                raise InputError("This frozen diff changes too many lines to be checked.")
            if status or os.fstat(diagnostics.fileno()).st_size:
                # A Git error, or a diff that outran the full shape limit, is not tried again: each later
                # attempt would cost as long again. Running out of a shorter budget, such as what is left
                # of a replay deadline, is not a failure of the diff, and a later call may finish it.
                if status >= 0 or seconds >= SHAPE_SECONDS:
                    self.shape_failures.add(path)
                raise InputError("Git could not finish reading this frozen diff.")
        # A patch without added or removed rows (binary, mode or type only) carries its change in
        # the header rows, so a pass must receive all of them.
        self.shapes[path] = (Lines(rows) if rows else range(1, n + 1), Lines(array.array("I", sorted(set(heads))) if disordered else heads), mode)
        return self.shapes[path]

    def lines(self, name, args):
        path, tree = args["path"], self.trees[args.get("tree", "head")]
        first, limit, column = args.get("start_line", 1), args.get("limit", PAGE_LINES), args.get("column", 1)
        key = (name, path, tree, column)
        # Keep at most one stream. Normal successive pages resume at the buffered row.
        # Reopen before the Git reader's wall timeout, or for a backward seek/different file.
        if (not self.cursor or key != self.cursor_key or not self.next_row or self.next_row["line"] > first
                or time.monotonic() - self.cursor_started > 60):
            self.close()
            self.cursor_key = key
            self.cursor_started = time.monotonic()
            self.cursor = self.line_rows(name, path, tree, column)
        rows, size = [], 0
        try:
            if self.next_row is None:
                self.next_row = next(self.cursor, None)
            while self.next_row and self.next_row["line"] < first + limit:
                if self.next_row["line"] >= first:
                    size += len(numbered(name, self.next_row).encode()) + 1 if self.page_bytes < float("inf") else 0
                    if rows and size > self.page_bytes:
                        break
                    rows.append(self.next_row)
                self.next_row = next(self.cursor, None)
        except BaseException:
            # A failed stream must not be resumed: a retry would read its end as the end of the file.
            self.close()
            raise
        more = self.next_row["line"] if self.next_row else None
        if more is None:
            self.close()
        return {"path": self.shown(path), "revisions": self.trees, "tree": args.get("tree", "head") if name == "read" else "diff_base...head",
                "rows": rows, "next_start_line": more}

    def search(self, args):
        tree = self.trees[args.get("tree","head")]
        offset, limit = args.get("offset",0), args.get("limit",40)
        # --text: no "binary" or "-diff" attribute, from any source on any Git version, can hide a
        # text match. Binary content is skipped by the same content test the diff uses.
        cmd = ["--literal-pathspecs", "grep","--threads=1","--no-color","--no-recurse-submodules","--no-textconv",
               "--text","--full-name","-n","--column","-z","-F","-e",args["query"],tree,"--"]
        if "path" in args:
            cmd.append(args["path"])
        matches, size = [], 0
        seen = 0
        more = None
        with self.stream(cmd, accepted=(0,1)) as reader:
            while (p := reader.field(b"\0", take=65536)) is not None:
                line = reader.field(b"\0", take=24)
                col = reader.field(b"\0", take=24)
                if not line or not col or not line[0].isdigit() or not col[0].isdigit():
                    raise InputError("Incomplete Git search output")
                context_from = max(1, int(col[0])-100)
                hit = reader.field(b"\n", context_from-1)
                if hit is None or not p[0].startswith(tree.encode()+b":") or len(p[0]) != p[1]:
                    raise InputError("Incomplete Git search record")
                if self.blob_binary(tree, os.fsdecode(p[0][len(tree)+1:])):
                    continue
                if seen >= offset+limit:
                    more = seen
                    break
                if seen >= offset:
                    snippet = hit[0]
                    while context_from > 1 and snippet and snippet[0] & 0xc0 == 0x80:
                        snippet = snippet[1:]
                        context_from += 1
                    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                    text = decoder.decode(snippet, final=context_from - 1 + len(snippet) >= hit[1])
                    match = {"path":self.shown(os.fsdecode(p[0][len(tree)+1:])), "line":int(line[0]),
                             "column":int(col[0]), "text_from_column":context_from, "text":text}
                    size += len(entry(match).encode()) + 1
                    if matches and size > self.page_bytes:
                        more = seen
                        break
                    matches.append(match)
                seen += 1
        return {"revision":tree, "matches":matches, "next_offset":more}

    def call(self, name, args):
        validate(name, args)
        if "path" in args:
            args = dict(args, path=self.real(args["path"]))
        if name == "list_changed":
            start, limit = args.get("offset",0), args.get("limit",40)
            changes, size = [], 0
            for path in self.paths[start:start+limit]:
                change = {"path":self.shown(path),"status":self.changes[path]}
                size += len(entry(change).encode()) + 1
                if changes and size > self.page_bytes:
                    break
                changes.append(change)
            return {"revisions":self.trees, "total":len(self.changes), "changes":changes,
                    "next_offset":start+len(changes) if start+len(changes) < len(self.changes) else None}
        if name == "search":
            return self.search(args)
        return self.lines(name,args)


def spelled(name):
    """A shown name with only characters that can be seen, and no "<": it stays on its line and closes no block of a
    prompt. A shown name has no other \\u or \\U, so real reads it back and no two names are spelled alike."""
    return "".join(char if char.isprintable() and char != "<" else f"\\u{ord(char):04x}" if ord(char) < 0x10000
                   else f"\\U{ord(char):08x}" for char in name)


def visible(text):
    """Source text on one line. A bare carriage return or another line separator would start a line without a number.
    An escape of the source language would read as if the file itself spelled the character out."""
    return "".join(char if char == "\t" or char.isprintable() else f"<U+{ord(char):04X}>" for char in text)


def entry(row):
    """One match of a search or one changed file, for a compact page."""
    row = dict(row, path=spelled(row["path"]), **({"text": visible(row["text"])} if "text" in row else {}))
    return json.dumps(row, separators=(",", ":"), ensure_ascii=False)


def numbered(name, row):
    """One row of a file or a diff as the line of a compact page."""
    number = str(row["line"])
    if name == "diff":
        number += f"|{row.get('base_line', '')}|{row.get('head_line', '')}"
    more = f" [next_column {row['next_column']}]" if "next_column" in row else ""
    # The carriage return of a Windows line ending is no news, and the prompts leave it alone too.
    ending = "\r" if not more and row["text"].endswith("\r") else ""
    return f"{number}: {visible(row['text'].removesuffix(ending))}{ending}{more}"


def compact(name, value):
    """A page as numbered lines rather than one JSON object a line: the same facts in about half the tokens.
    Every source line starts with its own number, so text in it cannot pass for another line or a field."""
    if name in ("read", "diff"):
        rows = [numbered(name, row) for row in value["rows"]]
        head = f"{json.dumps(spelled(value['path']), ensure_ascii=False)} at {value['tree']}"
        if name == "diff":
            head += " (patch line|base line|head line: text)"
        end = value["next_start_line"]
        return "\n".join([head, *rows, "end of file" if end is None else f"continues at start_line {end}"])
    rows = "matches" if name == "search" else "changes"
    rest = json.dumps({key: item for key, item in value.items() if key != rows}, separators=(",", ":"))
    return f'{rest[:-1]},"{rows}":[' + ",".join(map(entry, value[rows])) + "]}"


def compact_answer(name, answer: dict):
    for part in answer["content"]:
        part["text"] = compact(name, json.loads(part["text"]))


def reply(navigator, msg):
    if not isinstance(msg,dict) or msg.get("jsonrpc") != "2.0":
        return {"jsonrpc":"2.0","id":None,"error":{"code":-32600,"message":"Invalid request"}}
    if "id" not in msg:
        return None
    ident, method, params = msg["id"], msg.get("method"), msg.get("params",{})
    if not isinstance(params,dict):
        return {"jsonrpc":"2.0","id":ident,"error":{"code":-32602,"message":"Expected an object"}}
    if method == "initialize":
        version=params.get("protocolVersion")
        result={"protocolVersion":version if version in PROTOCOLS else PROTOCOLS[0],
                "capabilities":{"tools":{"listChanged":False}},
                "serverInfo":{"name":"frozen-pr-navigator","version":"1.0.0"}}
    elif method == "ping":
        result={}
    elif method == "tools/list":
        result={"tools":list(TOOLS.values())}
    elif method == "tools/call":
        try:
            value=navigator.call(params.get("name"), params.get("arguments",{}))
            result={"content":[{"type":"text","text":json.dumps(value, separators=(",",":"))}],"isError":False}
        except (ValueError, TypeError, OSError, subprocess.SubprocessError) as error:
            result={"content":[{"type":"text","text":str(error)}],"isError":True}
    else:
        return {"jsonrpc":"2.0","id":ident,"error":{"code":-32601,"message":"Method not found"}}
    return {"jsonrpc":"2.0","id":ident,"result":result}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--repo",required=True)
    parser.add_argument("--base",required=True)
    parser.add_argument("--head",required=True)
    parser.add_argument("--diff-log")
    parser.add_argument("--target-repo")
    parser.add_argument("--patch-base")
    parser.add_argument("--compact", action="store_true", help="answer with numbered lines instead of JSON rows")
    args=parser.parse_args()
    if not args.compact:
        LINES["limit"]["maximum"] = JSON_PAGE_LINES
    with tempfile.TemporaryDirectory(prefix="pr-navigator-") as scratch, closing(
            Navigator(args.repo, args.base, args.head, scratch, args.target_repo, args.patch_base)) as nav:
        serve(nav, sys.stdin.buffer, sys.stdout, args.diff_log, args.compact)


class DiffProgress:
    def __init__(self):
        self.rows = {}
        self.completed = 0


def credit(progress, changed, rows, column):
    """Record the bytes of changed rows one diff page delivered; return whether every row is whole.

    rows holds (line, end, nonempty) receipts: end is the last byte delivered, or None when the slice
    reached the end of its row. Each row keeps the union of the byte ranges delivered for it, in any
    order, and is whole once the union covers it from its first byte to its end. An empty patch needs
    any non-empty row."""
    if not changed:
        return any(nonempty for _, _, nonempty in rows)
    for line, end, _ in rows:
        if line not in changed:
            continue
        ranges = progress.rows.get(line, ())
        if ranges is True:
            continue
        end = float("inf") if end is None else end
        if end >= column:
            ranges = sorted([*ranges, (column, end)])
        merged = []
        for start, stop in ranges:
            if merged and start <= merged[-1][1] + 1:
                merged[-1] = (merged[-1][0], max(merged[-1][1], stop))
            else:
                merged.append((start, stop))
        if merged and merged[0] == (1, float("inf")):
            progress.rows[line] = True
            progress.completed += 1
        else:
            progress.rows[line] = merged
    return progress.completed == len(changed)


def served(nav, path, receipt):
    """Keep the added head lines a page delivered, at most MAX_PAGE_LINES a page, so the receipt cap bounds them
    (four bytes each). Only a diff too large to shape is ever cited from them."""
    added = receipt.get("added")
    if isinstance(added, list):
        nav.served_heads.setdefault(path, array.array("I")).extend(
            line for line in added[:MAX_PAGE_LINES] if type(line) is int and 0 < line < 2 ** 32)


def coverage(nav, receipts, seconds=SHAPE_SECONDS):
    """Replay a pass's diff receipts: the paths whose every changed row arrived whole, and the paths
    of which any non-empty row arrived. Patch shapes not already known are computed only within
    seconds; a path left without one counts as not opened. Once the deadline has passed nothing more is
    credited, but the log is still read within the reader's caps, to keep the lines each page served
    and to record which paths the pass read at all.

    Served lines are kept for this pass alone: a finding may cite only what its own pass received."""
    complete, touched = set(), set()
    progress = defaultdict(DiffProgress)
    nav.served_heads = {}
    deadline = time.monotonic() + seconds
    for receipt in receipts:
        try:
            path = nav.real(receipt["path"])
        except (ValueError, OSError, subprocess.SubprocessError):
            continue
        column, rows = receipt["column"], [tuple(row) for row in receipt["rows"]]
        if any(nonempty for _, _, nonempty in rows):
            touched.add(path)
        # Kept for every page, whatever the budget: whether a diff is too large to shape may only be
        # learned later, when a finding cites it.
        served(nav, path, receipt)
        remaining = deadline - time.monotonic()
        if path in nav.too_large or remaining <= 0:
            continue  # Past the deadline nothing more is credited, not even from known shapes.
        if path in complete:
            continue
        try:
            # A shape started near the deadline gets only the time left, so the replay stays bounded.
            # The first shape of a replay gets the full limit, so a diff that outruns it is cached.
            budget = SHAPE_SECONDS if remaining >= SHAPE_SECONDS - 1 else max(remaining, 0.001)
            changed = nav.patch_shape(path, seconds=budget)[0]
        except (ValueError, OSError, subprocess.SubprocessError):
            continue
        if credit(progress[path], changed, rows, column):
            complete.add(path)
    return complete, touched


def receipts(lines):
    """The receipts of pages whose response was confirmed sent, one at a time as the log is read. A
    receipt still pending when the server stopped counts as unread: coverage can be understated, never
    overstated. lines is the log's text or an open log, which is then read line by line."""
    pending, counted = {}, 0
    if isinstance(lines, str):
        lines = lines.splitlines()
    elif hasattr(lines, "readline"):
        lines = iter(functools.partial(lines.readline, RECEIPT_LINE_BYTES), "")
    # Each page writes four lines: a blank line and its receipt, a blank line and its confirmation.
    for line in itertools.islice(lines, 4 * MAX_RECEIPTS + 4):
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # A line cut short when the server was stopped mid-write records nothing.
        if not isinstance(entry, dict):
            continue
        if "confirm" in entry:
            if entry["confirm"] in pending:
                yield pending.pop(entry["confirm"])
                counted += 1
                if counted >= MAX_RECEIPTS:
                    return
        elif "id" in entry:
            pending[entry["id"]] = entry
            if len(pending) > PENDING_RECEIPTS:
                del pending[next(iter(pending))]


def serve(nav, requests, output, diff_log, compact_pages=False):
    # Two phases for each diff page: a pending receipt is written before the response is sent and
    # confirmed only after the response has been flushed. A server stopped in between leaves the page
    # pending, which counts as unread. Coverage is computed from the confirmed receipts afterwards,
    # outside any tool call. Each record starts on a fresh line, so one cut short by a stopped server
    # cannot swallow the next. At most MAX_RECEIPTS are written, so the log stays bounded.
    written = 0
    if compact_pages:
        nav.page_bytes = COMPACT_PAGE_BYTES
    for line in requests:
        try:
            message = json.loads(line)
            result = reply(nav, message)
        except (ValueError, UnicodeError):
            message = {}
            result = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON"}}
        if result is None:
            continue
        receipt = None
        if diff_log and isinstance(message, dict) and message.get("method") == "tools/call":
            params = message.get("params")
            payload = result.get("result") or {}
            if (isinstance(params, dict) and params.get("name") == "diff" and payload.get("isError") is False
                    and written < MAX_RECEIPTS):
                page = json.loads(payload["content"][0]["text"])
                if page["rows"]:
                    written += 1
                    receipt = {"id": f"{os.getpid()}:{next(RECEIPTS)}", "path": page["path"],
                               "column": params["arguments"].get("column", 1),
                               "rows": [[row["line"], row["next_column"] - 1 if "next_column" in row else None,
                                         bool(row["text"])] for row in page["rows"]],
                               # The head lines of the added rows this page delivered from their start.
                               "added": [row["head_line"] for row in page["rows"] if "head_line" in row
                                         and params["arguments"].get("column", 1) == 1
                                         and row["text"].startswith("+")]}
                    with open(diff_log, "a", encoding="utf-8") as log:
                        log.write("\n" + json.dumps(receipt) + "\n")
        answer = result.get("result")
        if compact_pages and isinstance(answer, dict) and answer.get("isError") is False:
            compact_answer(message["params"]["name"], answer)
        print(json.dumps(result, separators=(",", ":")), file=output, flush=True)
        if receipt is not None:
            with open(diff_log, "a", encoding="utf-8") as log:
                log.write("\n" + json.dumps({"confirm": receipt["id"]}) + "\n")


if __name__=="__main__":
    main()
