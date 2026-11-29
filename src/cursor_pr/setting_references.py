"""Group direct Python reads of a renamed environment setting in immutable source."""
import ast
from collections import Counter
import hashlib
import importlib.util
import json
import re
import symtable
import time
import warnings

from unidiff.errors import UnidiffParseError

from .scanners import fence, withheld
from .source import ReviewError, blob_entry, blob_prefix, command_prefix, hunks, valid_sha

SETTING_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,79}")
MODES = (b"100644", b"100755")
MODIFIED = ("M", "modified")
RENAMED = ("R", "renamed")
ADDED = ("A", "added", "unchanged")
MAX_BYTES = 128 * 1024
MAX_FILES = 512
MAX_CHANGED_FILES = 512
MAX_PATCH_BYTES = 256 * 1024
MAX_REQUEST_PATCH_BYTES = 1024 * 1024
MAX_GROUPS = 8
MAX_LOCATIONS = 32
SCAN_SECONDS = 8


def replacements(file):
    """Pair one removed and one added single-line declaration within the same hunk."""
    try:
        patch = hunks(file)
    except (ReviewError, UnidiffParseError, ValueError):
        return None
    pairs, unpaired = [], []
    for hunk in patch:
        before, after = [], []
        for row in hunk:
            if not (row.is_removed or row.is_added) or "setdefault" not in row.value:
                continue
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    statements = ast.parse(row.value.strip()).body
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                # The parser raises MemoryError for source nested past its stack limit.
                continue
            if (len(statements) != 1 or not isinstance(statements[0], ast.Expr)
                    or not environ_method(statements[0].value, "setdefault")):
                continue
            key = literal(call_argument(statements[0].value))
            if key is not None and SETTING_NAME.fullmatch(key):
                if row.is_removed:
                    before.append((key, row.source_line_no))
                else:
                    after.append((key, row.target_line_no))
        if not before:
            continue
        if len(before) == len(after) == 1 and before[0][0] != after[0][0]:
            pairs.append((before[0], after[0]))
        elif Counter(key for key, _ in before) != Counter(key for key, _ in after):
            # A hunk with no head lines, as in a deleted file, is located in the base revision.
            location = ((hunk.source_start, True) if not hunk.target_length else (hunk.target_start, False))
            unpaired.append((location, {key for key, _ in before}))
    return pairs, unpaired


def source_tree(repo, oid, filename, deadline):
    raw = blob_prefix(repo, oid, MAX_BYTES + 1, deadline)
    if raw is None or len(raw) > MAX_BYTES:
        return None, "blob unavailable or too large", ""
    try:
        # Apply Python's BOM and coding-cookie rules, as the interpreter does when it imports the file.
        text = importlib.util.decode_source(raw)
        with warnings.catch_warnings():
            # Repository content must not reach the reviewer's logs or turn into errors under -W error.
            warnings.simplefilter("ignore")
            tree = ast.parse(text, filename=filename)
            symbols = symtable.symtable(text, filename, "exec")
    except (SyntaxError, UnicodeDecodeError, LookupError, RecursionError, ValueError, MemoryError):
        return None, "Python source could not be parsed", ""
    top_level = {node for node in tree.body if isinstance(node, ast.Import)}
    direct_imports = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if (alias.asname or alias.name.split(".", 1)[0]) == "os":
                    # `import os.path` binds `os` to the os module, as `import os` does.
                    if node not in top_level or (alias.asname and alias.name != "os"):
                        return None, "os binding could not be established", ""
                    direct_imports += 1
                elif alias.name == "os":
                    # An aliased module can declare or read a setting the literal search cannot see.
                    return None, "os binding could not be established", ""
        elif isinstance(node, ast.ImportFrom):
            if any(alias.name == "*" or (alias.asname or alias.name) == "os"
                   or (node.module == "os" and alias.name in ("environ", "getenv")) for alias in node.names):
                return None, "os binding could not be established", ""
        elif isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load):
            if (os_attribute(node, "getenv") or os_attribute(node, "environ")
                    or (node.attr in ("get", "setdefault") and os_attribute(node.value, "environ"))):
                return None, "the environment lookup API is reassigned or deleted", ""
    # Check every binding first: a module may bind `os` by assignment without importing it.
    pending = [symbols]
    while pending:
        block = pending.pop()
        if "os" in block.get_identifiers():
            symbol = block.lookup("os")
            if (symbol.is_assigned() or symbol.is_parameter() or symbol.is_namespace()
                    or (block is not symbols and symbol.is_imported())):
                return None, "os binding could not be established", ""
        pending.extend(block.get_children())
    if not direct_imports:
        return (), "", text
    return tree.body, "", text


def character_column(lines, line, offset):
    """Convert an AST UTF-8 byte offset to a one-based character column."""
    if not 0 < line <= len(lines):
        return offset + 1
    return len(lines[line - 1].encode("utf-8")[:offset].decode("utf-8", "replace")) + 1


WALK_CHECK = 1024


def file_reads(body, keys, deadline):
    """Declared keys and literal reads of `keys`, or None when the deadline passes mid-file."""
    declared, locations = set(), {}
    visited = 0
    for statement in body:
        for node in ast.walk(statement):
            visited += 1
            if visited % WALK_CHECK == 0 and time.monotonic() >= deadline:
                return None
            if key := default_key(node):
                declared.add(key)
            if (read := direct_read(node)) and read[0] in keys:
                key, start, end, offset = read
                # Byte offsets sort like character columns; only retained rows are converted.
                locations.setdefault(key, []).append((start, end, offset))
    return declared, locations


def os_attribute(node, name):
    return (isinstance(node, ast.Attribute) and node.attr == name
            and isinstance(node.value, ast.Name) and node.value.id == "os")


def literal(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def environ_method(node, name):
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == name and os_attribute(node.func.value, "environ"))


def call_argument(node):
    if node.args:
        return node.args[0]
    return next((keyword.value for keyword in node.keywords if keyword.arg == "key"), None)


def declaration(node):
    if not isinstance(node, ast.Expr) or not environ_method(node.value, "setdefault"):
        return None
    call = node.value
    parameters = ("key", "value")
    if len(call.args) > len(parameters) or any(isinstance(arg, ast.Starred) for arg in call.args):
        return None
    bound = dict(zip(parameters, call.args))
    for keyword in call.keywords:
        if keyword.arg not in parameters or keyword.arg in bound:
            return None
        bound[keyword.arg] = keyword.value
    key = literal(bound.get("key"))
    return (key, bound["value"]) if key and "value" in bound else None


def default_at(body, key, line):
    for node in body:
        if (getattr(node, "lineno", None) == line and node.end_lineno == line
                and (definition := declaration(node)) and definition[0] == key):
            try:
                return ast.dump(definition[1])
            except RecursionError:
                return None
    return None


def file_body(root, revision, path, deadline):
    entry = blob_entry(root, revision, path, deadline).split()
    if len(entry) != 3 or entry[0] not in MODES:
        return None
    return source_tree(root, entry[2].decode("ascii"), path, deadline)[0]


def default_key(node):
    if environ_method(node, "setdefault"):
        return literal(call_argument(node))
    return None


def subscript_argument(node):
    if isinstance(node, ast.Subscript) and os_attribute(node.value, "environ"):
        return node.slice
    return None


def direct_read(node):
    if isinstance(node, ast.AugAssign):
        argument = subscript_argument(node.target)
    elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
        argument = subscript_argument(node)
    elif isinstance(node, ast.Call) and (os_attribute(node.func, "getenv") or environ_method(node, "get")):
        argument = call_argument(node)
    else:
        return None
    if key := literal(argument):
        return key, argument.lineno, argument.end_lineno, argument.col_offset
    return None


def scan(root, head, files, *, base_root, base):
    deadline = time.monotonic() + SCAN_SECONDS
    discovery = dict(groups=[], unpaired_hunks=0, unpaired_locations=[])
    candidates = []
    ambiguous_keys = set()
    changed_paths = set()
    unknown = 0
    changed_files = 0
    remaining_patch = MAX_REQUEST_PATCH_BYTES
    unparsed = 0
    files = list(files)

    def undisclosed():
        return discovery["unpaired_hunks"] or unparsed or discovery.get("moved_declarations")

    def limited(reason):
        # A limit matters only when some changed Python patch could hold a setting declaration.
        if not any("setdefault" in (file.patch or "") for file in files
                   if file.path.endswith(".py") or (file.previous or "").endswith(".py")):
            return None
        return dict(discovery, reason=reason)

    for file in files:
        python_path = file.path.endswith(".py") or bool(file.previous and file.previous.endswith(".py"))
        if not python_path or file.status in ADDED:
            continue
        changed_files += 1
        if changed_files > MAX_CHANGED_FILES:
            return limited("changed Python file limit reached while looking for possible renames")
        if time.monotonic() >= deadline:
            return limited("time limit reached while looking for possible renames")
        if file.status not in (*MODIFIED, *RENAMED, "D", "removed", "deleted"):
            # A copy or type change may replace an old declaration this scan cannot compare.
            unknown += 1
            if "setdefault" in (file.patch or ""):
                unparsed += 1
                discovery["unavailable_patches"] = discovery.get("unavailable_patches", 0) + 1
            continue
        old_path = file.previous if file.status in RENAMED else file.path
        if old_path:
            changed_paths.add(old_path)
        else:
            unknown += 1
        if not file.patch or file.absent:
            # A verified text-free change (such as an unchanged rename) has nothing to pair.
            if not (file.absent and file.known_no_text):
                discovery["unavailable_patches"] = discovery.get("unavailable_patches", 0) + 1
            continue
        if "setdefault" not in file.patch:
            # Only a patch that reaches the hunk parser uses the patch budget.
            continue
        patch_room = min(remaining_patch, MAX_PATCH_BYTES)
        if (len(file.patch) > patch_room
                or (patch_bytes := len(file.patch.encode("utf-8", errors="surrogatepass"))) > patch_room):
            return limited("patch size limit reached while looking for possible renames")
        remaining_patch -= patch_bytes
        result = replacements(file)
        if result is None:
            # This patch mentions a setting default, so a rename it holds must stay disclosed.
            unparsed += 1
            discovery["unavailable_patches"] = discovery.get("unavailable_patches", 0) + 1
            continue
        pairs, unpaired = result
        discovery["unpaired_hunks"] += len(unpaired)
        left = 10 - len(discovery["unpaired_locations"])
        for (line, in_base), _ in unpaired[:left]:
            if in_base:
                discovery["unpaired_locations"].append(dict(path=old_path or file.path, line=line, base=True))
            else:
                discovery["unpaired_locations"].append(dict(path=file.path, line=line))
        for _, keys in unpaired:
            ambiguous_keys.update(keys)
        if file.status in RENAMED:
            ambiguous_keys.update(old for (old, _), _ in pairs)
            if pairs:
                discovery["moved_declarations"] = discovery.get("moved_declarations", 0) + len(pairs)
            continue
        if len(candidates) + len(pairs) > MAX_GROUPS:
            return dict(discovery, reason="too many possible declaration renames")
        candidates.extend((file.path, before, after) for before, after in pairs)
    if not candidates:
        return discovery if undisclosed() else None
    if not (valid_sha(base) and valid_sha(head)):
        return dict(discovery, reason="comparison commits unavailable")
    old_bodies = {}
    old_defaults = Counter()
    for path in sorted(changed_paths):
        body = file_body(base_root, base, path, deadline)
        if body is None and base_root != root:
            body = file_body(root, base, path, deadline)
        old_bodies[path] = body
        if body is not None:
            old_defaults.update(key for statement in body for node in ast.walk(statement)
                                if (key := default_key(node)))
    unknown += sum(body is None for body in old_bodies.values())
    if unknown:
        discovery["unavailable_old_sources"] = unknown
    groups = []
    seen = set()
    for path, (old, old_line), (new, line) in candidates:
        before = old_bodies[path]
        after = file_body(root, head, path, deadline)
        if before is None or after is None:
            return dict(discovery, reason="could not inspect possible declaration rename")
        default = default_at(before, old, old_line)
        if default is None or default != default_at(after, new, line):
            ambiguous_keys.add(old)
            continue
        candidate = path, old, new
        if candidate not in seen:
            seen.add(candidate)
            group_id = hashlib.sha256(json.dumps([path, old]).encode()).hexdigest()
            groups.append(dict(id=group_id, declaration=path, line=line, old=old, new=new,
                               references=[], reference_count=0))
    if not groups:
        return discovery if undisclosed() else None
    if unknown:
        for group in groups:
            group["ambiguous"] = "unavailable old Python sources may contain competing declarations"
        return dict(discovery, groups=groups)

    if time.monotonic() >= deadline:
        for group in groups:
            group["ambiguous"] = "the time limit was reached before old-key reads were searched"
        return dict(discovery, groups=groups, reason="time limit reached before the head tree was listed")
    listing = command_prefix(["git", "--no-replace-objects", "-C", str(root),
                              "ls-tree", "-r", "-z", "--full-tree", head],
                             1024 * 1024 + 1, timeout=max(0, deadline - time.monotonic()))
    result = dict(discovery, groups=groups, checked=0, skipped=0, skipped_paths=[])
    if listing is None or len(listing) > 1024 * 1024 or (listing and not listing.endswith(b"\0")):
        for group in groups:
            group["ambiguous"] = "the head tree could not be listed for old-key reads"
        return dict(result, reason="head tree listing unavailable or above the size limit")
    existing_keys = set()
    olds = {group["old"] for group in groups}
    for row in listing.split(b"\0"):
        entry, _, raw_path = row.partition(b"\t")
        mode, _, oid = (entry.split(b" ") if entry else (b"", b"", b""))
        if not raw_path.endswith(b".py") and mode != b"160000":
            continue
        try:
            path, readable = raw_path.decode("utf-8"), True
        except UnicodeDecodeError:
            # A replacement character would name a path that does not exist.
            path, readable = raw_path.decode("utf-8", "backslashreplace"), False
        if not readable:
            body, reason, text = None, "path is not valid UTF-8", ""
        elif mode not in MODES:
            body, reason, text = None, "submodule or non-regular source", ""
        elif result["checked"] + result["skipped"] >= MAX_FILES or time.monotonic() >= deadline:
            body, reason, text = None, "file or time limit reached", ""
            result["search_limited"] = True
        else:
            body, reason, text = source_tree(root, oid.decode("ascii"), path, deadline)
        if body is None:
            result["skipped"] += 1
            if len(result["skipped_paths"]) < 10:
                result["skipped_paths"].append(dict(path=path, reason=reason))
            continue
        found = file_reads(body, olds, deadline)
        if found is None:
            result["search_limited"] = True
            result["skipped"] += 1
            if len(result["skipped_paths"]) < 10:
                result["skipped_paths"].append(dict(path=path, reason="file or time limit reached"))
            continue
        result["checked"] += 1
        declared, locations = found
        existing_keys.update(declared)
        lines = None
        for group in groups:
            rows = sorted(locations.get(group["old"], ()))
            group["reference_count"] += len(rows)
            line_counts = Counter(start for start, _, _ in rows)
            left = MAX_LOCATIONS - len(group["references"])
            for start, end, offset in rows[:left]:
                reference = dict(path=path, line=start)
                if end > start:
                    reference["end_line"] = end
                if line_counts[start] > 1:
                    lines = lines if lines is not None else re.split(r"\r\n|\r|\n", text)
                    reference["column"] = character_column(lines, start, offset)
                group["references"].append(reference)
    claims = Counter(group["old"] for group in groups)
    for group in groups:
        old = group["old"]
        if old in existing_keys or old_defaults[old] > 1 or claims[old] > 1 or old in ambiguous_keys:
            reason = ("another default for the old key remains" if old in existing_keys else
                      "the old key has competing declaration changes")
            group.update(references=[], reference_count=0, ambiguous=reason)
    return result


def continuity(result):
    """Retain bounded current locations without turning a scope advisory into repair authority."""
    if result.get("reason") or result.get("skipped") or result.get("unavailable_old_sources"):
        # A skipped file may declare this same key for a separate consumer. Keep visible
        # advisory coverage, without using it as evidence that a repair failed to resolve this group.
        return []
    groups = []
    remaining = 24 * 1024
    for group in result.get("groups", []):
        count = group["reference_count"]
        if not count or group.get("ambiguous"):
            continue
        locations = []
        for ref in group["references"]:
            size = len(json.dumps(ref))
            if size <= remaining:
                remaining -= size
                locations.append(ref)
        groups.append(dict(id=group["id"], old=group["old"], new=group["new"], references=locations,
                           reference_count=count,
                           incomplete=bool(len(locations) < count or result.get("unpaired_hunks"))))
    return groups


def resolved_groups(groups, root, before, after, path):
    """Link a repair to literal lookups that actually disappeared from its edited file."""
    if not groups or not path.endswith(".py"):
        return set()
    deadline = time.monotonic() + SCAN_SECONDS
    counts = []
    for revision in (before, after):
        body = file_body(root, revision, path, deadline)
        if body is None:
            return set()
        counts.append(Counter(read[0] for statement in body for node in ast.walk(statement)
                              if (read := direct_read(node))))
    old, new = counts
    return {group["id"] for group in groups if old[group["old"]] > new[group["old"]]}


def shown_reference(reference, path_limit=200):
    location = f"{shown_path(reference['path'], path_limit)}:{reference['line']}"
    if "column" in reference:
        location += f":{reference['column']}"
    return location


def repeated_notice(groups):
    # The full bounded locations remain in the worker journal and in the review's JSON.
    count = sum(group["reference_count"] for group in groups)
    locations = []
    room = 750
    for group in groups:
        for ref in group["references"]:
            if len(locations) == 5:
                break
            location = f"{shown_path(group['old'], 60)} at {shown_reference(ref, 65)}"
            size = len(location.encode("utf-8")) + 2
            if size <= room:
                room -= size
                locations.append(location)
    label = f"Environment setting references survived the previous repair. {count} searched read(s) remain"
    if locations:
        label += ". " + ", ".join(locations)
    label += ". See the private journal for the retained locations and coverage."
    if any(group["incomplete"] for group in groups):
        label += " Search coverage was incomplete."
    return label


def summary(result):
    rows = ["", "Environment setting rename advisory for direct Python lookups."]
    if "checked" in result and "reason" not in result:
        rows.append(f"Examined {result['checked']} tracked Python files and skipped {result['skipped']} paths.")
    if "reason" in result:
        rows.append(f"Coverage incomplete ({result['reason']}).")
    if result.get("search_limited"):
        rows.append("Coverage incomplete. The head search stopped at its file or time limit.")
    if unavailable := result.get("unavailable_patches"):
        rows.append(f"Coverage incomplete. Could not inspect {unavailable} changed Python patches for "
                    "competing declarations.")
    if unavailable := result.get("unavailable_old_sources"):
        rows.append(f"Coverage incomplete. Could not inspect {unavailable} old Python sources for competing declarations.")
    if moved := result.get("moved_declarations"):
        rows.append(f"Coverage incomplete. Did not group {moved} declaration renames in moved Python files.")
    if unpaired := result.get("unpaired_hunks"):
        rows.append(f"Coverage incomplete. Could not pair changed declarations in {unpaired} Python hunks.")
        rows.extend(f"- Unpaired setting declarations near {shown_path(item['path'])}:{item['line']}"
                    + (" in the base revision." if item.get("base") else ".")
                    for item in result["unpaired_locations"])
    for item in result.get("skipped_paths", ()):
        rows.append(f"- Skipped {shown_path(item['path'])} ({item['reason']}).")
    for group in result["groups"]:
        location = f"{shown_path(group['declaration'])}:{group['line']}"
        old, new = shown_path(group["old"]), shown_path(group["new"])
        rename = f"Possible rename from {old} to {new}"
        if reason := group.get("ambiguous"):
            rows.append(f"- {rename} at {location}. Reads left ungrouped because {reason}.")
            continue
        count = group["reference_count"]
        rows.append(f"- {rename} at {location}. Located {count} direct reads of the old name in the searched source.")
        rows.extend(f"- {rename}. Old-key read at {shown_reference(item)}."
                    for item in group["references"])
        if count > len(group["references"]):
            rows.append(f"- {rename}. {count - len(group['references'])} additional read locations omitted.")
    return rows


def shown_path(value, limit=200):
    normalized = " ".join(value.splitlines())
    return "a withheld identifier" if withheld(normalized) else fence(normalized, limit)
