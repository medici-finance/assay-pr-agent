"""Build and query local, commit-specific source indexes without executing repository code."""
import argparse
import hashlib
import json
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from functools import lru_cache
import importlib
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

from .python_calls import call_counts
from .source import ReviewError, child_env, command_prefix, valid_sha

# Bump LAYOUT when changing the database schema, and EXTRACTOR when changing extraction rules
# or limits. Together with the Python version (its symbol tables and annotation rules) and the
# grammar packages they name the database file, so a writer with other rules never reads or
# overwrites this one. The index never deletes another key's file: an image still running may
# have it open. An operator deletes the files of retired images.
LAYOUT = "v2"
EXTRACTOR = 2
DATABASE_DIR = Path("repository-index")
GRAMMAR_PACKAGES = ("tree-sitter", "tree-sitter-go", "tree-sitter-java", "tree-sitter-javascript",
                    "tree-sitter-python", "tree-sitter-typescript")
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
                "method_elem", "field_definition", "public_field_definition", "property_signature", "enum_constant",
                "field_declaration", "enum_body", "enum_assignment", "type_alias_statement"}
# Names declared inside a function body are locals, not definitions other code can use.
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
# Files of expired snapshots deleted per cleanup transaction, so cleanup keeps its progress.
DRAIN_ROWS = 500
# A build spends at most this long deleting what expired, so a backlog cannot use up the time
# meant for indexing; the daily cleanup after the builds does the rest.
BUILD_DRAIN_SECONDS = 30
# Postings deleted per cleanup transaction, so the write lock is held only briefly.
POSTINGS_PER_STEP = 20000
LOOKUP_SECONDS = 0.25
# How long a build waits for another build's write lock when it has no deadline of its own.
LOCK_SECONDS = 1800
# With a time limit, each repository still to come keeps this much time for itself.
RESERVE_SECONDS = 60


class DeadBlob(Exception):
    """A blob this build needs was retired while the build ran; the build starts over."""


class IndexLimit(ReviewError):
    """A repository the index refuses by design: over a size limit or out of time."""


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
            # Inside a function body, nested functions, classes and type aliases are locals too.
            declared = () if local == 2 or block_local and name in VARIABLES else declared_names(language, node)
            if name == "computed_property_name":
                # `[methodKey]() {}` names its method with an expression: its parts are references.
                definition, declared = False, ()
            # A namespace body (and TypeScript's `declare global {}`) holds declarations, not block locals.
            local = max(local, 2 if name in FUNCTION_BODIES else 1 if name in BLOCKS or name == "statement_block" and
                        node.parent is not None and
                        node.parent.type not in {"internal_module", "module", "ambient_declaration"} else 0)
            # A declared name may be a pattern (`const {payout} = ...`) or dotted (`namespace A.B`):
            # its parts are definitions too, except a pattern's property keys and default values.
            # A generic alias's type parameters (`type Pay[T] = ...`) are not definitions.
            stack.extend((child, in_import, child in declared or definition and child.type != "type_parameter" and
                          node.field_name_for_named_child(position) not in {"key", "right"}, local)
                         for position, child in reversed(list(enumerate(node.named_children))))
    return result, uses


def declared_names(language, node):
    if node.type == "type_alias_statement":  # Python's `type Payable = int`
        return node.children_by_field_name("left")
    if node.type in DECLARATIONS:
        # A JavaScript class field names itself in `property`; a TypeScript enum body names its members.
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


def resolve(args, env, revision, deadline=None):
    try:
        commit = subprocess.run([*args, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}"],
                                env=env, capture_output=True, check=True,
                                timeout=git_seconds(30, deadline)).stdout.decode().strip()
    except subprocess.TimeoutExpired:
        check_deadline(deadline)
        raise
    if not valid_sha(commit):
        raise ReviewError("Git returned an invalid commit")
    return commit


def git_seconds(limit, deadline):
    """A Git call's timeout: its own limit, cut to the time the build has left."""
    return limit if deadline is None else min(limit, max(deadline - time.monotonic(), 0.1))


def check_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise IndexLimit("Repository index time limit reached")


def inventory(commit, args, env, deadline=None):
    raw = command_prefix([*args, "ls-tree", "-r", "-z", "-l", commit], MAX_TREE + 1,
                         timeout=git_seconds(90, deadline), env=env)
    if raw is None:
        check_deadline(deadline)
        raise ReviewError("Repository tree unavailable")
    if len(raw) > MAX_TREE:
        raise IndexLimit("Repository tree exceeds index size limit")
    files = []
    objects = defaultdict(dict)
    unavailable = 0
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
            # A partial clone reports an unfetched blob's size as `BAD`. The index never fetches:
            # leave the file out and record the snapshot as partial, so a later build redoes it.
            unavailable += 1
            continue
        blob = oid.decode("ascii")
        files.append((commit, path, lang, blob))
        objects[blob][lang] = int(size)
    if unavailable and not partial_clone(args, env, deadline):
        # Only a partial clone may lack blobs by design. Elsewhere it is corruption: fail.
        raise ReviewError("Repository blobs are missing")
    if len(files) > 25000 or sum(sum(v.values()) for v in objects.values()) > MAX_BYTES:
        raise IndexLimit("Indexable source exceeds repository index limit")
    return files, objects, unavailable


def partial_clone(args, env, deadline=None):
    """Whether Git is set up to leave blobs to a promisor remote. Git itself reads each
    `remote.*.promisor` as a boolean, so every spelling it accepts counts."""
    def git(*command):
        try:
            return subprocess.run([*args, "config", *command], env=env, capture_output=True,
                                  timeout=git_seconds(10, deadline))
        except subprocess.TimeoutExpired:
            check_deadline(deadline)
            raise ReviewError("Git configuration unavailable") from None
    # Git reads extensions from the repository's own config only, and honours this one at any
    # repository format version (it predates version 1).
    extension = git("--local", "--get", "extensions.partialclone")
    if extension.returncode == 0:
        return True
    if extension.returncode != 1:
        raise ReviewError("Git configuration unavailable")
    found = git("-z", "--name-only", "--get-regexp", r"^remote\..*\.(promisor|partialclonefilter)$")
    if found.returncode not in (0, 1):
        raise ReviewError("Git configuration unavailable")
    for name in set(filter(None, found.stdout.split(b"\0"))):
        if name.endswith(b".partialclonefilter"):
            return True  # Git makes a remote with a partial-clone filter a promisor too
        # Every entry, not only the last: Git registers a promisor if any of them is true.
        values = git("--type=bool", "--get-all", os.fsdecode(name))
        if values.returncode == 0 and b"true" in values.stdout.split():
            return True
    return False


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
-- The checkouts the scheduled job indexes, by configured path, with the revision it last built.
CREATE TABLE IF NOT EXISTS scheduled(path BLOB PRIMARY KEY, checkout BLOB, revision TEXT);
-- Revisions indexed without some blobs (a partial clone). A later build indexes them again.
CREATE TABLE IF NOT EXISTS partial(revision TEXT PRIMARY KEY) WITHOUT ROWID;
-- Checkouts whose scheduled path went away or now holds another repository, still to release.
-- `seq`: the newest owner row when it was queued; later snapshots (an explicit run) are kept.
CREATE TABLE IF NOT EXISTS orphans(checkout BLOB PRIMARY KEY, seq INTEGER NOT NULL);
-- Revisions no checkout owns any more, whose files and unused blobs are still to delete.
CREATE TABLE IF NOT EXISTS expired(revision TEXT PRIMARY KEY) WITHOUT ROWID;
-- Blobs no snapshot uses, whose postings are still to delete, POSTINGS_PER_STEP at a time.
CREATE TABLE IF NOT EXISTS dead_blobs(lang TEXT, oid TEXT, PRIMARY KEY(lang, oid)) WITHOUT ROWID;
"""


@lru_cache(maxsize=4)
def package_versions(names):
    from importlib.metadata import PackageNotFoundError, version
    found = []
    for name in names:
        try:
            found.append(f"{name}={version(name)}")
        except PackageNotFoundError:
            found.append(f"{name}=-")
    return tuple(found)


def extractor_key():
    python = "{}.{}".format(*sys.version_info[:2])
    return ";".join([LAYOUT, str(EXTRACTOR), python, *package_versions(GRAMMAR_PACKAGES)])


def database():
    """This extractor key's database, relative to the cache directory."""
    digest = hashlib.sha256(extractor_key().encode()).hexdigest()[:16]
    return DATABASE_DIR / f"{LAYOUT}-{digest}.sqlite3"


def index_blobs(db, objects, args, env, deadline=None):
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
        check_deadline(deadline)
        group = new[pos:pos + 32]
        try:
            proc = subprocess.run([*args, "cat-file", "--batch"], env=env, timeout=git_seconds(60, deadline),
                                  check=True, input=("\n".join(group) + "\n").encode(), capture_output=True)
        except subprocess.TimeoutExpired:
            check_deadline(deadline)
            raise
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
                    raise IndexLimit("Repository exceeds index postings limit")
                # The build cleared this blob's queued postings before publishing; if another
                # build has retired it since, start over rather than delete them here.
                if db.execute("SELECT 1 FROM dead_blobs WHERE lang=? AND oid=?", (lang, oid)).fetchone():
                    raise DeadBlob()
                db.execute("INSERT INTO blobs VALUES(?,?,?)", (lang, oid, len(rows)))
                db.executemany("INSERT INTO postings VALUES(?,?,?,?,?)",
                               ((lang, oid, term, line, kind) for term, line, kind in sorted(rows)))
    if total > MAX_POSTINGS:
        raise IndexLimit("Repository exceeds index postings limit")
    return len(new)


def build(repo, revision, cache_dir, *, scheduled=False, deadline=None):
    """Publish a whole snapshot transactionally. Keep the two latest revisions per checkout and,
    for a scheduled build, the revision the schedule last built. `deadline` is a monotonic time."""
    args, env = local_git(Path(repo).resolve(strict=True))
    checkout = repository_key(args, env)
    check_deadline(deadline)
    commit = resolve(args, env, revision, deadline)
    # git-sync can replace and delete this worktree while the build runs. The commit is
    # resolved; read its objects through the stable common Git directory.
    args = ["git", "--no-replace-objects", "--git-dir=" + os.fsdecode(checkout)]
    path = Path(cache_dir) / database()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Another build holds the write lock for its whole run: wait for it rather than fail.
    wait = LOCK_SECONDS if deadline is None else max(deadline - time.monotonic(), 1)
    with closing(sqlite3.connect(path, timeout=wait)) as db:
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
        except sqlite3.OperationalError as error:
            if deadline is None or "locked" not in str(error):
                raise
            raise IndexLimit("Repository index time limit reached waiting for the cache") from error
        for attempt in range(3):
            # Outside the publication: read the tree, and finish deleting the queued postings of
            # any retired blob this commit needs, in bounded transactions. Running out of time
            # here publishes nothing and keeps what was deleted.
            db.isolation_level = None
            plan = None
            if needs_index(db, commit):
                plan = inventory(commit, args, env, deadline)
                revive(db, plan[1], deadline)
            db.isolation_level = ""
            try:
                with db:
                    commit, file_count, parsed = publish(db, repo, checkout, commit, args, env, scheduled,
                                                         deadline, plan)
                break
            except DeadBlob:
                if attempt == 2:  # a cleanup keeps retiring what this commit needs: try next run
                    raise IndexLimit("Index cache changed during the build") from None
        # Deleting what expired is not part of the snapshot: it runs after the commit, in small
        # transactions, until done or the deadline. What is left, the next build or cleanup does.
        db.isolation_level = None
        cap = time.monotonic() + BUILD_DRAIN_SECONDS
        try:
            drain(db, cap if deadline is None else min(deadline, cap))
        except sqlite3.Error:
            pass  # the snapshot is published; what is left, a later run deletes
    return commit, file_count, parsed


def needs_index(db, commit):
    return not db.execute("SELECT 1 FROM owners WHERE revision=?", (commit,)).fetchone() or \
        db.execute("SELECT 1 FROM partial WHERE revision=?", (commit,)).fetchone() is not None


def revive(db, objects, deadline):
    """Delete the queued postings of retired blobs among `objects`, POSTINGS_PER_STEP per
    transaction, so the build can parse them again without deleting inside its publication."""
    needed = [(lang, oid) for oid, langs in objects.items() for lang in langs]
    for blob in needed:
        while db.execute("SELECT 1 FROM dead_blobs WHERE lang=? AND oid=?", blob).fetchone():
            check_deadline(deadline)
            with release_batch(db, deadline):
                delete_dead_postings(db, blob)


def delete_dead_postings(db, blob):
    """One bounded step, inside the caller's write transaction. The marker is checked again
    here, under the lock: another build may have revived and republished the blob since the
    caller looked, and then its postings are live and must stay."""
    if not db.execute("SELECT 1 FROM dead_blobs WHERE lang=? AND oid=?", blob).fetchone():
        return
    # Republished: a build writes the `blobs` row (with every posting) in the same transaction
    # as the `files` rows that use it, and only after this marker is gone.
    if db.execute("SELECT 1 FROM blobs WHERE lang=? AND oid=?", blob).fetchone():
        db.execute("DELETE FROM dead_blobs WHERE lang=? AND oid=?", blob)  # in use again: not dead
        return
    gone = db.execute("""DELETE FROM postings WHERE (lang, oid, term, line, kind) IN
                         (SELECT lang, oid, term, line, kind FROM postings WHERE lang=? AND oid=? LIMIT ?)""",
                      (*blob, POSTINGS_PER_STEP)).rowcount
    if gone < POSTINGS_PER_STEP:
        db.execute("DELETE FROM dead_blobs WHERE lang=? AND oid=?", blob)


def publish(db, repo, checkout, commit, args, env, scheduled, deadline, plan=None):
    """The build's one transaction: index the commit if needed, record its owner, apply retention.
    It never deletes postings: the build cleared what it needs beforehand (`revive`)."""
    if deadline is not None:  # wait for the lock only as long as the build has left
        db.execute(f"PRAGMA busy_timeout={int(max(deadline - time.monotonic(), 0.001) * 1000)}")
    try:
        db.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as error:
        if deadline is None or "locked" not in str(error):
            raise
        raise IndexLimit("Repository index time limit reached waiting for the cache") from error
    parsed = 0
    if needs_index(db, commit):
        files, objects, unavailable = plan or inventory(commit, args, env, deadline)
        # Retired since `revive`? Start over before parsing anything under the lock.
        if any(db.execute("SELECT 1 FROM dead_blobs WHERE lang=? AND oid=?", (lang, oid)).fetchone()
               for oid, langs in objects.items() for lang in langs):
            raise DeadBlob()
        parsed = index_blobs(db, objects, args, env, deadline)
        old = set(db.execute("SELECT DISTINCT lang, oid FROM files WHERE revision=?", (commit,)))
        db.execute("DELETE FROM files WHERE revision=?", (commit,))
        db.executemany("INSERT INTO files VALUES(?,?,?,?)", files)
        db.execute("INSERT OR IGNORE INTO partial VALUES(?)" if unavailable else
                   "DELETE FROM partial WHERE revision=?", (commit,))
        # Only blobs the earlier, partial snapshot of this commit had and this one lacks.
        release_blobs(db, old - {(lang, blob) for _, _, lang, blob in files})
    # Nothing is published past the deadline: the transaction rolls back.
    check_deadline(deadline)
    file_count, = db.execute("SELECT count(*) FROM files WHERE revision=?", (commit,)).fetchone()
    db.execute("INSERT OR REPLACE INTO owners(checkout,revision) VALUES(?,?)", (checkout, commit))
    db.execute("DELETE FROM expired WHERE revision=?", (commit,))
    complete = not db.execute("SELECT 1 FROM partial WHERE revision=?", (commit,)).fetchone()
    if scheduled:
        # Record which checkout the path holds even for a partial build, so it can be released;
        # only a complete snapshot becomes the protected scheduled revision.
        where = os.fsencode(os.path.abspath(repo))
        before = db.execute("SELECT checkout, revision FROM scheduled WHERE path=?", (where,)).fetchone()
        kept = commit if complete else before[1] if before is not None and before[0] == checkout else None
        db.execute("INSERT OR REPLACE INTO scheduled VALUES(?,?,?)", (where, checkout, kept))
        if before is not None and before[0] is not None and before[0] != checkout:
            # The path now holds another repository. The old one's snapshots are released by
            # the run's cleanup, in batches, not inside this build's transaction.
            queue_orphans(db, [before[0]])
    # Keep the two latest complete snapshots, the scheduled one, and the latest partial one
    # while it is newer than every complete one (a later build may complete it): a partial
    # snapshot, which reviews never use, must not evict a complete one, nor outlive them.
    drop_owners(db, """checkout=? AND revision NOT IN (SELECT revision FROM scheduled WHERE checkout=? AND
                                                        revision IS NOT NULL)
                       AND seq NOT IN (SELECT seq FROM owners WHERE checkout=? AND
                                       revision NOT IN (SELECT revision FROM partial) ORDER BY seq DESC LIMIT 2)
                       AND seq NOT IN (SELECT seq FROM owners WHERE checkout=? AND
                                       revision IN (SELECT revision FROM partial) AND
                                       seq > (SELECT coalesce(max(seq), 0) FROM owners WHERE checkout=? AND
                                              revision NOT IN (SELECT revision FROM partial))
                                       ORDER BY seq DESC LIMIT 1)""",
                (checkout,) * 5)
    check_deadline(deadline)  # nothing commits past the deadline
    return commit, file_count, parsed


def drop_owners(db, where, params):
    """Drop these owners. A revision no checkout owns any more is queued in `expired`;
    `drain` deletes its files and blobs later, in small transactions."""
    revisions = {r for r, in db.execute("SELECT revision FROM owners WHERE " + where, params)}
    db.execute("DELETE FROM owners WHERE " + where, params)
    for revision in revisions:
        if not db.execute("SELECT 1 FROM owners WHERE revision=?", (revision,)).fetchone():
            db.execute("INSERT OR IGNORE INTO expired VALUES(?)", (revision,))
    return bool(revisions)


def release_blobs(db, blobs):
    """Retire the parsed blobs no snapshot uses: their `blobs` row goes now, so no build reuses
    them, and their postings are queued for `drain`. Every statement is keyed by blob."""
    for lang, oid in blobs:
        if not db.execute("SELECT 1 FROM files WHERE lang=? AND oid=?", (lang, oid)).fetchone():
            if db.execute("DELETE FROM blobs WHERE lang=? AND oid=?", (lang, oid)).rowcount:
                db.execute("INSERT OR IGNORE INTO dead_blobs VALUES(?,?)", (lang, oid))


def drain(db, deadline=None):
    """Delete expired snapshots' files, DRAIN_ROWS per transaction, and the blobs they alone
    used. Each step commits, so stopping at the deadline or on a busy cache keeps what was
    done. Returns whether everything expired is gone. `db` must be in autocommit mode."""
    while deadline is None or time.monotonic() < deadline:
        if not pending(db):
            return True  # nothing to do: never wait for the write lock
        try:
            with release_batch(db, deadline):
                if not drain_step(db):
                    return True
        except IndexLimit:
            break
    return not pending(db)


def pending(db):
    return db.execute("SELECT 1 FROM expired UNION ALL SELECT 1 FROM dead_blobs LIMIT 1").fetchone() is not None


def drain_step(db):
    """One small step: up to POSTINGS_PER_STEP postings of a retired blob, or else up to
    DRAIN_ROWS files of an expired snapshot. False when there is nothing left."""
    dead = db.execute("SELECT lang, oid FROM dead_blobs LIMIT 1").fetchone()
    if dead is not None:
        delete_dead_postings(db, dead)
        return True
    row = db.execute("SELECT revision FROM expired LIMIT 1").fetchone()
    if row is None:
        return False
    revision, = row
    rows = [] if db.execute("SELECT 1 FROM owners WHERE revision=?", (revision,)).fetchone() else \
        db.execute("SELECT path, lang, oid FROM files WHERE revision=? LIMIT ?", (revision, DRAIN_ROWS)).fetchall()
    if not rows:  # owned again, or no files left
        db.execute("DELETE FROM expired WHERE revision=?", (revision,))
        if not db.execute("SELECT 1 FROM owners WHERE revision=?", (revision,)).fetchone():
            db.execute("DELETE FROM partial WHERE revision=?", (revision,))
        return True
    db.executemany("DELETE FROM files WHERE revision=? AND path=?", ((revision, path) for path, _, _ in rows))
    release_blobs(db, {(lang, oid) for _, lang, oid in rows})
    return True


def queue_orphans(db, checkouts):
    """Queue checkouts for release, with their snapshots as they are now."""
    for checkout in checkouts:
        db.execute("""INSERT INTO orphans VALUES(?, (SELECT coalesce(max(seq), 0) FROM owners WHERE checkout=?))
                      ON CONFLICT(checkout) DO UPDATE SET seq=max(seq, excluded.seq)""", (checkout, checkout))


def reconcile(cache_dir, configured, deadline=None):
    """Release the snapshots of scheduled checkouts that projects.json no longer lists, and
    of checkouts a configured path no longer holds, then drain what expired. Checkouts indexed
    only by an explicit `--repo` run are left alone. Every step is its own small transaction, so
    a run stopped by its deadline (IndexLimit) keeps what it did, and the next run carries on."""
    path = Path(cache_dir) / database()
    if not path.is_file():
        return 0
    keep = {os.fsencode(os.path.abspath(repo)) for repo in configured}
    wait = LOCK_SECONDS if deadline is None else max(deadline - time.monotonic(), 1)
    with closing(sqlite3.connect(path, timeout=wait, isolation_level=None)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dead_blobs'").fetchone():
            db.executescript(SCHEMA)  # creating tables takes the write lock: only when missing
        released = 0

        def unconfigured():
            return [(where, checkout) for where, checkout in db.execute("SELECT path, checkout FROM scheduled")
                    if where not in keep]
        # Look first without the write lock: an idle cleanup must not wait behind a build.
        if unconfigured():
            # Read again and forget the paths in one transaction: a build cannot repoint one in between.
            with release_batch(db, deadline):
                gone = unconfigured()
                db.executemany("DELETE FROM scheduled WHERE path=?", ((where,) for where, _ in gone))
                queue_orphans(db, [checkout for _, checkout in gone if checkout is not None])
        try:
            release_orphans(db, deadline, counted := [])
        except IndexLimit as stopped:
            stopped.released = len(counted)  # committed already: still worth reporting
            raise
        released = len(counted)
        if not drain(db, deadline):
            stopped = IndexLimit("the rest is released by the next run")
            stopped.released = released
            raise stopped
    return released


def release_orphans(db, deadline, counted):
    """Release queued checkouts, one per transaction; append each one that had snapshots."""
    while db.execute("SELECT 1 FROM orphans LIMIT 1").fetchone():
        check_deadline(deadline)
        with release_batch(db, deadline):
            row = db.execute("SELECT checkout, seq FROM orphans LIMIT 1").fetchone()
            if row is None:
                break
            checkout, cutoff = row
            # A scheduled path that holds it again keeps its snapshots, and so does a snapshot
            # an explicit run built after the checkout was queued.
            dropped = False
            if not db.execute("SELECT 1 FROM scheduled WHERE checkout=?", (checkout,)).fetchone():
                dropped = drop_owners(db, "checkout=? AND seq<=?", (checkout, cutoff))
            db.execute("DELETE FROM orphans WHERE checkout=?", (checkout,))
        if dropped:
            counted.append(checkout)  # only once its transaction has committed


@contextmanager
def release_batch(db, deadline):
    if deadline is not None:  # wait for the lock only as long as the run has left
        db.execute(f"PRAGMA busy_timeout={int(max(deadline - time.monotonic(), 0.001) * 1000)}")
    try:
        db.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as error:
        if deadline is None or "locked" not in str(error):
            raise
        raise IndexLimit("another build holds the cache") from error
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")


def indexed_ancestor(cache_dir, checkout, revision):
    """Nearest indexed commit on this checkout's first-parent chain (up to 512 commits)."""
    if not valid_sha(revision):
        return None
    path = Path(cache_dir) / database()
    if not path.is_file():
        return None
    try:
        args, env = local_git(Path(checkout).resolve(strict=True))
        owner = repository_key(args, env)
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.15)) as db:
            # Retention bounds these: the two latest plus the scheduled job's revision. A partial
            # snapshot (a partial clone's unfetched files left out) is never chosen: its misses
            # would read as absent code.
            revisions = {r for r, in db.execute("SELECT revision FROM owners WHERE checkout=?", (owner,))}
            # A cache written before partial snapshots were recorded has no such table yet.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='partial'").fetchone():
                revisions -= {r for r, in db.execute("SELECT revision FROM partial")}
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
    uri = (Path(cache_dir) / database()).resolve().as_uri() + "?mode=ro"
    cap = min(limit, 256)
    hits = []
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0.15, isolation_level=None)) as db:
            # One read transaction: the check below and every query see the same snapshot, so a
            # build that expires and drains this revision meanwhile cannot show half of it.
            db.execute("BEGIN")
            # A partial snapshot's misses would read as absent code; an expired one may be half deleted.
            if db.execute("SELECT 1 FROM partial WHERE revision=? UNION ALL SELECT 1 FROM expired WHERE revision=?",
                          (revision, revision)).fetchone():
                return []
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
    cli.add_argument("--time-limit", type=float, help="seconds for the whole run, shared between repositories")
    options = cli.parse_args()
    scheduled = options.repo is None
    if options.repo:
        repos = [options.repo]
    else:
        from .config import parse_projects
        rows = json.loads(options.projects.read_text())["projects"]
        managed = [r for r in rows if r.get("managed") is True]
        repos = [p.checkout for p in parse_projects(managed).values()] if managed else []
    end = None if options.time_limit is None else time.monotonic() + options.time_limit
    failed = False
    for left, repo in zip(range(len(repos), 0, -1), repos):
        shown = str(repo).encode("utf-8", "backslashreplace").decode()
        extra = {}
        if scheduled:
            extra["scheduled"] = True
        if end is not None:
            # One slow repository must leave time for the ones after it.
            share = end - time.monotonic()
            if share <= 0:
                print(f"{shown}: index skipped (time limit reached)")
                failed = failed or not scheduled
                continue
            extra["deadline"] = time.monotonic() + max(share - RESERVE_SECONDS * (left - 1), share / left)
        try:
            commit, files, parsed = build(repo, options.revision, options.cache_dir, **extra)
            print(f"{shown}: {commit} ({files} files, {parsed} new blobs)")
        except IndexLimit as error:
            # A scheduled run expects some refusals: a repository over the limits or out of
            # time. They are reported, and do not fail the daily Job.
            print(f"{shown}: index unavailable ({error})")
            failed = failed or not scheduled
        except FileNotFoundError as error:
            # Not cloned yet is expected too. A missing `git` is not: it fails the Job.
            missing = not os.path.exists(repo)  # a `current` link may point at nothing yet
            print(f"{shown}: index unavailable ({'checkout not found' if missing else type(error).__name__})")
            failed = failed or not (scheduled and missing)
        except Exception as error:  # one repository must never stop the others
            print(f"{shown}: index unavailable ({type(error).__name__})")
            failed = True
    if scheduled:
        try:
            released = reconcile(options.cache_dir, repos, None if end is None else end + RESERVE_SECONDS)
        except IndexLimit as error:  # the next daily run releases them
            if getattr(error, "released", 0):
                print(f"released the snapshots of {error.released} checkouts no longer scheduled")
            print(f"index cleanup deferred ({error})")
            return int(failed)
        except (OSError, sqlite3.Error) as error:
            print(f"index cleanup unavailable ({type(error).__name__})")
            return 1
        if released:
            print(f"released the snapshots of {released} checkouts no longer scheduled")
    return int(failed)
