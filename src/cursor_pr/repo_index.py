"""Build and query local, commit-specific source indexes without executing repository code."""
import argparse
import json
from collections import Counter, defaultdict
from contextlib import closing
from functools import lru_cache
import importlib
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

from .python_calls import call_counts
from .source import ReviewError, child_env, command_prefix, valid_sha

# Bump the cache namespace when changing grammars, extraction rules or limits.
DATABASE = Path("repository-index/v1.sqlite3")
GRAMMARS = {".py": "python", ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
            ".cjs": "javascript", ".ts": "typescript", ".mts": "typescript", ".cts": "typescript", ".tsx": "tsx", ".go": "go", ".java": "java"}
TEXT = {".conf", ".cfg", ".ini", ".json", ".yaml", ".yml", ".toml", ".properties", ".xml", ".tf",
        ".sh", ".md", ".txt", ".rs", ".rb", ".cs", ".kt", ".c", ".cpp", ".h", ".php"}
IGNORE_DIRS = {".git", "node_modules", "vendor", "dist", "build", "__pycache__", ".venv", "target"}
# Bytes >= 0x80 belong to a non-ASCII character, so they are not word boundaries.
WORD = re.compile(rb"(?<![A-Za-z_0-9\x80-\xff])[A-Za-z_][A-Za-z_0-9]{2,95}(?![A-Za-z_0-9\x80-\xff])")
# The spellings lookup() accepts. A syntax identifier is indexed only when its whole token is one.
TERM = re.compile(rb"[A-Za-z_][A-Za-z_0-9]{2,95}")
DECLARATIONS = {"function_definition", "class_definition", "function_declaration", "method_declaration",
                "class_declaration", "interface_declaration", "method_definition", "type_spec",
                "type_alias_declaration", "variable_declarator", "constructor_declaration", "enum_declaration",
                "abstract_class_declaration", "function_signature", "method_signature",
                "abstract_method_signature", "internal_module", "module", "generator_function_declaration",
                "record_declaration", "annotation_type_declaration", "const_spec", "var_spec", "type_alias",
                "method_elem", "field_definition", "public_field_definition", "property_signature", "enum_constant"}
# Variables declared inside a function body are locals, not definitions other code can use.
VARIABLES = {"variable_declarator", "const_spec", "var_spec"}
FUNCTION_BODIES = {"function_definition", "lambda", "function_declaration", "function_expression", "function",
                   "arrow_function", "method_definition", "generator_function_declaration", "generator_function",
                   "method_declaration", "constructor_declaration", "lambda_expression", "func_literal",
                   "static_initializer", "class_static_block"}
# Block scopes (Java and Go blocks, JS loops and braces). A JS `var` in one is not local to it.
BLOCKS = {"block", "for_statement", "for_in_statement"}
# Python assignments at module or class level declare their plain names.
BINDING_TARGETS = {"identifier", "pattern_list", "tuple_pattern"}
# `shorthand_property_identifier_pattern` is the name bound by `const {payout} = ...`.
IDENTIFIERS = ("identifier", "identifier_pattern")
IMPORTS = {"import_statement", "import_from_statement", "import_declaration", "import_spec",
           "export_statement"}
MAX_FILE = 128 * 1024
MAX_TREE = 16 * 1024 * 1024
MAX_RECORDS = 8192
MAX_BYTES = 256 * 1024 * 1024
MAX_POSTINGS = 1_000_000
LOOKUP_SECONDS = 0.25


@lru_cache(maxsize=len(GRAMMARS))
def parser(language):
    from tree_sitter import Language, Parser
    module = importlib.import_module("tree_sitter_" + ("typescript" if language == "tsx" else language))
    factory = "language_" + language if language in {"typescript", "tsx"} else "language"
    return Parser(Language(getattr(module, factory)()))


def postings(language, data):
    """Return candidate locations, with Git's one-based line numbers. Never store source snippets."""
    result = set()
    if b"\x00" in data:
        return result
    if language == "text":
        data = data.removeprefix(b"\xef\xbb\xbf")  # the BOM's bytes would hide the first word
        for number, line in enumerate(data.split(b"\n"), 1):
            for word in WORD.finditer(line):
                result.add((word[0].decode(), number, "text"))
                if len(result) == MAX_RECORDS:
                    return result
        return result
    rows, uses = syntax(language, data)
    if language == "python":
        # A caller row replaces the plain reference at the same place, unless the line also
        # uses the name otherwise (`handlers.append(check); check()`).
        for (term, line, kind), calls in sorted(call_counts(data).items(), key=lambda item: (item[0][1], item[0][0])):
            if uses[term, line] <= calls:
                rows.pop((term, line, "reference"), None)
            rows[term, line, kind] = None
    # When a large file has more rows than fit, keep definitions and imports, then callers,
    # then references, each in file order, so a late definition is not lost behind them.
    rank = {"definition": 0, "import": 0, "caller": 1}
    ordered = sorted(enumerate(rows), key=lambda item: (rank.get(item[1][2], 2), item[0]))
    result.update(row for _, row in ordered[:MAX_RECORDS])
    return result


def syntax(language, data):
    """Every identifier location in the file, in file order, and how often each name is used
    as a plain reference on each line. The file size bounds the walk."""
    result = {}
    uses = Counter()
    tree = parser(language).parse(data)
    stack = [(tree.root_node, False, False, 0)]
    while stack:
        node, in_import, definition, local = stack.pop()  # local: 0 none, 1 block, 2 function
        name = node.type
        # An inline exported declaration still has ordinary definition/reference children.
        in_import = in_import or (name in IMPORTS and
                                  (name != "export_statement" or node.child_by_field_name("source") is not None))
        if not node.named_child_count and (name.endswith(IDENTIFIERS) or in_import and "string" in name):
            kind = "definition" if definition else "import" if in_import else "reference"
            token = data[node.start_byte:node.end_byte]
            if name.endswith(IDENTIFIERS):
                # `$total`, `total$net` and `#total` are other names than `total`.
                if TERM.fullmatch(token):
                    result[token.decode(), node.start_point.row + 1, kind] = None
                    if kind == "reference":
                        uses[token.decode(), node.start_point.row + 1] += 1
                continue
            for offset, line in enumerate(data[node.start_byte:node.end_byte].split(b"\n"), node.start_point.row + 1):
                for word in WORD.finditer(line):
                    result[word[0].decode(), offset, kind] = None
        else:
            block_local = local == 2 or local == 1 and node.parent is not None and node.parent.type != "variable_declaration"
            declared = () if block_local and name in VARIABLES else declared_names(language, node)
            if name == "computed_property_name":
                # `[methodKey]() {}` names its method with an expression: its parts are references.
                definition, declared = False, ()
            # A namespace body holds exported declarations, not block locals.
            local = max(local, 2 if name in FUNCTION_BODIES else 1 if name in BLOCKS or name == "statement_block" and
                        node.parent is not None and node.parent.type not in {"internal_module", "module"} else 0)
            # A declared name may be a pattern (`const {payout} = ...`) or dotted (`namespace A.B`):
            # its parts are definitions too, except a pattern's property keys and default values.
            stack.extend((child, in_import, child in declared or definition and
                          node.field_name_for_named_child(position) not in {"key", "right"}, local)
                         for position, child in reversed(list(enumerate(node.named_children))))
    return result, uses


def declared_names(language, node):
    if node.type in DECLARATIONS:
        # A JavaScript class field names itself in `property`.
        return node.children_by_field_name("name") or node.children_by_field_name("property")
    if language == "python" and node.type == "assignment":
        left, statement = node.child_by_field_name("left"), node.parent
        while statement is not None and statement.type == "assignment":  # `A = B = None`
            statement = statement.parent
        scope = statement.parent if statement is not None and statement.type == "expression_statement" else None
        if scope is not None and (scope.type == "module" or scope.type == "block" and
                                  scope.parent is not None and scope.parent.type == "class_definition") and \
                left.type in BINDING_TARGETS and all(c.type == "identifier" for c in left.named_children):
            return [left]
    return ()


def local_git(repo):
    args = ["git", "--no-replace-objects", "-C", str(repo)]
    env = child_env() | {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_OPTIONAL_LOCKS": "0"}
    return args, env


def repository_key(args, env):
    # git-sync replaces the current worktree path; its common Git directory is stable.
    common = subprocess.run([*args, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            env=env, capture_output=True, check=True, timeout=1).stdout
    # Bytes, stored as a BLOB: a checkout path need not be UTF-8, and the key must stay lossless.
    return os.fsencode(Path(os.fsdecode(common.removesuffix(b"\n"))).resolve())  # a name may end in "\n"


def resolve(args, env, revision):
    commit = subprocess.run([*args, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}"],
                            env=env, capture_output=True, check=True, timeout=30).stdout.decode().strip()
    if not valid_sha(commit):
        raise ReviewError("Git returned an invalid commit")
    return commit


def inventory(commit, args, env):
    raw = command_prefix([*args, "ls-tree", "-r", "-z", "-l", commit], MAX_TREE + 1, timeout=90, env=env)
    if raw is None or len(raw) > MAX_TREE:
        raise ReviewError("Repository tree unavailable or exceeds index size limit")
    files = []
    objects = defaultdict(dict)
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        meta, _, path_bytes = entry.partition(b"\t")
        mode, kind, oid, size = meta.split()
        if mode not in (b"100644", b"100755") or kind != b"blob" or size.isdigit() and int(size) > MAX_FILE:
            continue
        try:
            path = path_bytes.decode()
        except UnicodeDecodeError:
            continue
        file = Path(path)
        if IGNORE_DIRS.intersection(file.parts[:-1]) or file.name.endswith((".min.js", ".lock")):
            continue
        ext = file.suffix.lower()
        lang = GRAMMARS.get(ext)
        if not lang:
            if ext not in TEXT and file.name not in {"Dockerfile", "Makefile", "Caddyfile", "Procfile"}:
                continue
            lang = "text"
        if not path.isprintable():
            continue
        if not size.isdigit():
            # A partial clone reports an unfetched blob's size as `BAD`. Publish no snapshot of
            # this commit rather than one that later builds would reuse with this file missing.
            raise ReviewError("Repository blobs are not available locally")
        blob = oid.decode("ascii")
        files.append((commit, path, lang, blob))
        objects[blob][lang] = int(size)
    if len(files) > 25000 or sum(sum(v.values()) for v in objects.values()) > MAX_BYTES:
        raise ReviewError("Indexable source exceeds repository index limit")
    return files, objects


SCHEMA = """
CREATE TABLE IF NOT EXISTS owners(seq INTEGER PRIMARY KEY, checkout TEXT, revision TEXT,
                                  UNIQUE(checkout, revision));
CREATE INDEX IF NOT EXISTS owner_revision ON owners(revision);
CREATE TABLE IF NOT EXISTS files(revision TEXT, path TEXT, lang TEXT, oid TEXT,
                                 PRIMARY KEY(revision,path)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS blob_paths ON files(revision,lang,oid,path);
CREATE INDEX IF NOT EXISTS referenced_blobs ON files(lang,oid);
CREATE TABLE IF NOT EXISTS blobs(lang TEXT, oid TEXT, count INTEGER, PRIMARY KEY(lang,oid)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS postings(lang TEXT, oid TEXT, term TEXT, line INTEGER, kind TEXT,
                                    PRIMARY KEY(lang,oid,term,line,kind)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS term_kinds ON postings(term,kind,lang,oid);
"""


def index_blobs(db, objects, args, env):
    missing = {}
    total = 0
    for oid, modes in objects.items():
        for lang in modes:
            count = db.execute("SELECT count FROM blobs WHERE lang=? AND oid=?", (lang, oid)).fetchone()
            if count is None:
                missing.setdefault(oid, []).append(lang)
            else:
                total += count[0]
    new = list(missing)
    for pos in range(0, len(new), 32):
        group = new[pos:pos + 32]
        proc = subprocess.run([*args, "cat-file", "--batch"], env=env, timeout=60, check=True,
                              input=("\n".join(group) + "\n").encode(), capture_output=True)
        offset = 0
        for oid in group:
            size = next(iter(objects[oid].values()))
            header = f"{oid} blob {size}\n".encode()
            if not proc.stdout.startswith(header, offset):
                raise ReviewError("Git batch omitted an indexed blob")
            offset += len(header)
            data = proc.stdout[offset:offset + size]
            offset += size + 1
            for lang in missing[oid]:
                rows = postings(lang, data)
                total += len(rows)
                if total > MAX_POSTINGS:
                    raise ReviewError("Repository exceeds index postings limit")
                db.execute("INSERT INTO blobs VALUES(?,?,?)", (lang, oid, len(rows)))
                db.executemany("INSERT INTO postings VALUES(?,?,?,?,?)",
                               ((lang, oid, term, line, kind) for term, line, kind in sorted(rows)))
    if total > MAX_POSTINGS:
        raise ReviewError("Repository exceeds index postings limit")
    return len(new)


def build(repo, revision, cache_dir):
    """Publish a whole snapshot transactionally. Keep the two latest revisions per checkout."""
    args, env = local_git(Path(repo).resolve(strict=True))
    checkout = repository_key(args, env)
    commit = resolve(args, env, revision)
    # git-sync can replace and delete this worktree while the build runs. The commit is
    # resolved; read its objects through the stable common Git directory.
    args = ["git", "--no-replace-objects", "--git-dir=" + os.fsdecode(checkout)]
    path = Path(cache_dir) / DATABASE
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=60)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        parsed = 0
        if not db.execute("SELECT 1 FROM owners WHERE revision=?", (commit,)).fetchone():
            files, objects = inventory(commit, args, env)
            parsed = index_blobs(db, objects, args, env)
            db.executemany("INSERT INTO files VALUES(?,?,?,?)", files)
        file_count, = db.execute("SELECT count(*) FROM files WHERE revision=?", (commit,)).fetchone()
        db.execute("INSERT OR REPLACE INTO owners(checkout,revision) VALUES(?,?)", (checkout, commit))
        expired = db.execute("""DELETE FROM owners WHERE checkout=? AND seq NOT IN
                      (SELECT seq FROM owners WHERE checkout=? ORDER BY seq DESC LIMIT 2)""", (checkout, checkout))
        if expired.rowcount:
            db.execute("DELETE FROM files WHERE revision NOT IN (SELECT revision FROM owners)")
            db.execute("DELETE FROM blobs WHERE NOT EXISTS (SELECT 1 FROM files WHERE files.lang=blobs.lang AND files.oid=blobs.oid)")
            db.execute("DELETE FROM postings WHERE NOT EXISTS (SELECT 1 FROM blobs WHERE blobs.lang=postings.lang AND blobs.oid=postings.oid)")
    return commit, file_count, parsed


def indexed_ancestor(cache_dir, checkout, revision):
    """Nearest indexed commit on this checkout's first-parent chain (up to 512 commits)."""
    if not valid_sha(revision):
        return None
    path = Path(cache_dir) / DATABASE
    if not path.is_file():
        return None
    try:
        args, env = local_git(Path(checkout).resolve(strict=True))
        owner = repository_key(args, env)
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.15)) as db:
            revisions = {r for r, in db.execute(
                "SELECT revision FROM owners WHERE checkout=? ORDER BY seq DESC LIMIT 2", (owner,))}
        if revision in revisions:
            return revision
        if revisions:
            history = subprocess.run([*args, "rev-list", "--first-parent", "--max-count=512", revision, "--"],
                                     env=env, capture_output=True, check=True, timeout=1).stdout
            return next((r for r in history.decode("ascii").splitlines() if r in revisions), None)
    except (OSError, sqlite3.Error, UnicodeError, subprocess.SubprocessError):
        pass
    return None


def lookup(cache_dir, revision, terms, *, kinds=(), limit=24):
    """Find exact identifier matches in one prewarmed commit. A missing/busy cache is a normal miss."""
    if not valid_sha(revision) or limit < 1:
        return []
    # Keep the caller's order: when more than 32 terms are given, the first ones are searched.
    words = list(dict.fromkeys(v for v in terms if isinstance(v, str) and v.isascii() and TERM.fullmatch(v.encode())))[:32]
    if not words:
        return []
    ranked = ("definition", "caller", "import", "reference", "text")
    if not set(kinds) <= set(ranked):
        raise ValueError("Unknown repository index location kind")
    selected = [kind for kind in ranked if not kinds or kind in kinds]
    query = """SELECT DISTINCT f.path,p.line,p.kind FROM postings p JOIN files f
               ON f.lang=p.lang AND f.oid=p.oid WHERE f.revision=? AND p.term=? AND p.kind=?
               ORDER BY f.path, p.line LIMIT ?"""
    uri = (Path(cache_dir) / DATABASE).resolve().as_uri() + "?mode=ro"
    cap = min(limit, 256)
    hits = []
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0.15)) as db:
            end = time.monotonic() + LOOKUP_SECONDS
            deadline = end
            db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
            # Each term gets an equal share of the time left, so a very common term that runs
            # out of time does not discard the other terms' hits. Within a term, one query per
            # kind, definitions first: a term's many references cannot cost it its definition.
            for left, word in zip(range(len(words), 0, -1), words):
                now = time.monotonic()
                deadline = now + max(end - now, 0) / left
                rows = []
                hits.append(rows)
                for kind in selected:
                    try:
                        rows += db.execute(query, (revision, word, kind, cap - len(rows))).fetchall()
                    except sqlite3.OperationalError as error:
                        if "interrupted" not in str(error):
                            raise
                        break
                    if len(rows) >= cap:
                        break
    except sqlite3.Error:
        return []
    # Take each term's best rows in turn (definitions first), so one common term cannot
    # fill the result, then return them in path order.
    found = set()
    for rank in range(cap):
        for rows in hits:
            if len(found) >= cap:
                return sorted(found)
            if rank < len(rows):
                found.add(rows[rank])
    return sorted(found)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    sources = cli.add_mutually_exclusive_group(required=True)
    sources.add_argument("--repo", type=Path, help="local trusted checkout")
    sources.add_argument("--projects", type=Path, help="reviewer's projects.json; index managed checkouts")
    cli.add_argument("--revision", default="HEAD", help="local base revision (default: synced HEAD)")
    cli.add_argument("--cache-dir", type=Path, required=True, help="the same cache directory passed to cursor-review")
    options = cli.parse_args()
    if options.repo:
        repos = [options.repo]
    else:
        from .config import parse_projects
        rows = json.loads(options.projects.read_text())["projects"]
        managed = [r for r in rows if r.get("managed") is True]
        repos = [p.checkout for p in parse_projects(managed).values()] if managed else []
    failed = False
    for repo in repos:
        shown = str(repo).encode("utf-8", "backslashreplace").decode()
        try:
            commit, files, parsed = build(repo, options.revision, options.cache_dir)
            print(f"{shown}: {commit} ({files} files, {parsed} new blobs)")
        except Exception as error:  # one repository must never stop the others
            print(f"{shown}: index unavailable ({type(error).__name__})")
            failed = True
    return int(failed)
