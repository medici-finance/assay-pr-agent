"""Token-free advisory for a same-repository JSON Schema configuration contract."""
import asyncio
from dataclasses import dataclass
from itertools import islice
import json
import os
import re
from urllib.parse import quote, unquote

import httpx
from jsonschema import Draft7Validator, Draft201909Validator, Draft202012Validator
from jsonschema.exceptions import SchemaError

from .gitlab_tls import client_options, local_url
from .scanners import fence, withheld
from .source import ReviewError, reviewer_token, valid_sha

CONFIG = "config.schema.json"
SCHEMA_PATH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\.schema\.json")
FRAGMENT = re.compile(r"(?:[A-Za-z0-9._!$&'()*+,;=:@~/?-]|%[0-9a-fA-F]{2})*")
DRAFT7 = "http://json-schema.org/draft-07/schema#"
DIALECTS = {
    DRAFT7: Draft7Validator,
    "https://json-schema.org/draft/2019-09/schema": Draft201909Validator,
    "https://json-schema.org/draft/2020-12/schema": Draft202012Validator,
}
# Each dialect is also commonly declared with, or without, an empty fragment.
DIALECTS.update({uri.removesuffix("#") if uri.endswith("#") else uri + "#": validator
                 for uri, validator in list(DIALECTS.items())})
URI_PATH = re.compile(r"(?:[A-Za-z0-9._!$&'()*+,;=:@~/-]|%[0-9a-fA-F]{2})+")
URI_ESCAPE = re.compile(r"%[0-9a-fA-F]{2}")
URI_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
ALTERNATE_REFS = ("$dynamicRef", "$recursiveRef")
REFERENCE_KEYWORDS = ("$ref", *ALTERNATE_REFS)
# Each supported dialect's keywords that hold subschemas, and those that map names to subschemas.
# Every other keyword, including unknown and extension keywords such as x-*, holds data that the
# dialect never evaluates as a schema. Only these dialects pass schema(), so no document lacks one.
APPLICATORS = frozenset({"allOf", "anyOf", "oneOf", "not", "if", "then", "else", "additionalProperties",
                         "propertyNames", "contains"})
SUBSCHEMA_KEYWORDS = {
    Draft7Validator: (APPLICATORS | {"items", "additionalItems"},
                      frozenset({"properties", "patternProperties", "dependencies", "definitions"})),
    Draft201909Validator: (APPLICATORS | {"items", "additionalItems", "unevaluatedItems", "unevaluatedProperties",
                                          "contentSchema"},
                           frozenset({"properties", "patternProperties", "dependentSchemas", "$defs",
                                      "definitions"})),
    Draft202012Validator: (APPLICATORS | {"prefixItems", "items", "unevaluatedItems", "unevaluatedProperties",
                                          "contentSchema"},
                           frozenset({"properties", "patternProperties", "dependentSchemas", "$defs",
                                      "definitions"})),
}
# The python-jsonschema resolver (referencing) still finds embedded resources under definitions in
# 2019-09 and 2020-12, so those maps follow it.
DEFINITIONS = frozenset({"$defs", "definitions"})
MAX_SIBLINGS = 6
MAX_FILES = 24
MAX_REFS = 8
MAX_RESPONSE = 256 * 1024
# Change reads carry descriptions, repository objects and file patches that the check never reads.
MAX_LISTING = 4 * 1024 * 1024
MAX_SCHEMA_NODES = 1024
MAX_NAME = 80
DEADLINE = 15
MISSING = object()


def eligible(path):
    return isinstance(path, str) and SCHEMA_PATH.fullmatch(path) is not None


class Unavailable(ReviewError):
    pass


class Capped(Unavailable):
    pass


def distinct_fields(items):
    result = {}
    for name, value in items:
        if name in result:
            raise ValueError("duplicate JSON member")
        result[name] = value
    return result


def invalid_constant(_value):
    raise ValueError("non-JSON numeric constant")


def schema(value):
    # An alternate base changes the meaning of a relative reference.
    if (not isinstance(value, dict) or not isinstance(value.get("$schema"), str)
            or value["$schema"] not in DIALECTS or "$id" in value):
        raise Unavailable("unsupported JSON Schema")
    pending = [(value, 1)]
    nodes = 0
    while pending:
        item, depth = pending.pop()
        nodes += 1
        children = item.values() if isinstance(item, dict) else item if isinstance(item, list) else ()
        if depth > 32 or nodes + len(pending) + len(children) > MAX_SCHEMA_NODES:
            raise Capped("schema validation exceeded comparison limits")
        pending.extend((child, depth + 1) for child in children)
    try:
        # Meta-schemas are bundled in jsonschema. Checking the document as a schema does not
        # evaluate its instances or retrieve its references.
        DIALECTS[value["$schema"]].check_schema(value)
    except (SchemaError, OverflowError, re.error) as error:
        # The format checker compiles each pattern: a repetition bound past the engine's limit
        # raises OverflowError rather than a schema error.
        raise Unavailable("invalid JSON Schema") from error
    return value


def properties(document):
    fields = document.get("properties")
    return fields if isinstance(fields, dict) else {}


def usable_name(name):
    return len(name) <= MAX_NAME and all(char.isprintable() for char in name)


def segment(name):
    return name.replace("~", "~0").replace("/", "~1")


def unreserved(match):
    char = chr(int(match[0][1:], 16))
    return char if re.fullmatch(r"[A-Za-z0-9._~-]", char) else match[0]


def local_resource(path, location):
    if not location:
        return path
    if not URI_PATH.fullmatch(location) or location.startswith("/"):
        return None
    location = URI_ESCAPE.sub(unreserved, location)
    if URI_SCHEME.match(location) or location.endswith(("/", "/.", "/..")):
        return None
    parts = []
    for part in location.split("/"):
        if part == "..":
            if not parts:
                return None  # A path that walks above the repository cannot name its schema.
            parts.pop()
        elif part != ".":
            parts.append(part)
    return "/".join(parts) or None


def refkey(path, ref, coverage):
    if not isinstance(ref, str):
        return None
    location, marker, fragment = ref.partition("#")
    if not marker or local_resource(path, location) != CONFIG:
        return None
    if not FRAGMENT.fullmatch(fragment):
        return None
    try:
        pointer = unquote(fragment, errors="strict")
    except UnicodeDecodeError:
        return None
    if not pointer.startswith("/properties/"):
        return None
    item = pointer.removeprefix("/properties/")
    if "/" in item or re.search(r"~(?![01])", item):
        return None
    name = item.replace("~1", "/").replace("~0", "~")
    if not usable_name(name):
        coverage["capped"] = True
        return None
    return name


def ignores_properties(document):
    return DIALECTS[document["$schema"]] is Draft7Validator and isinstance(document.get("$ref"), str)


def dialect(document):
    return DIALECTS[document["$schema"]]


def subschemas(node, skip, validator):
    """The schemas directly under one schema node in its dialect, leaving out data and the keywords in skip."""
    keywords, maps = SUBSCHEMA_KEYWORDS[validator]
    for name, value in node.items():
        if name in skip:
            continue
        if name in maps and isinstance(value, dict):
            # Draft 7 dependencies may also map a name to a list of property names, which is data.
            values = value.values()
        elif name in keywords:
            values = value if isinstance(value, list) else (value,)
        else:
            continue
        yield from (item for item in values if isinstance(item, dict))


def nested_schemas(document, validator, omit=(), skip=DEFINITIONS):
    # The validated document already has a node and depth limit.
    pending = list(subschemas(document, {*skip, *omit}, validator))
    while pending:
        child = pending.pop()
        yield child
        pending.extend(subschemas(child, skip, validator))


def nested_reference(document, validator, omit=()):
    # Look beyond direct sites to establish whether a nested schema might already refer to the
    # same configuration key. Example and default values are data, not references. A nested schema
    # that declares its own dialect could read its keywords differently, so it counts as one too.
    return any("$schema" in child or any(isinstance(child.get(keyword), str) for keyword in REFERENCE_KEYWORDS)
               for child in nested_schemas(document, validator, omit))


def foreign_base(path, document):
    """Whether an embedded resource could take the place of the configuration schema for a reference."""
    validator = dialect(document)
    for child in nested_schemas(document, validator, skip=()):
        if "$schema" in child:
            return True  # An embedded resource in another dialect is read by rules not followed here.
        identifier = child.get("$id")
        if identifier is None or (validator is Draft7Validator and isinstance(child.get("$ref"), str)):
            # Draft 7 ignores every keyword beside $ref, $id included.
            continue
        if not isinstance(identifier, str):
            return True
        location = identifier.partition("#")[0]
        # A fragment-only identifier is an anchor in this same resource.
        if not location:
            continue
        if URI_SCHEME.match(location):
            # An absolute identifier names another resource unless its last segment repeats one of
            # these two names, which a retrieval base could make equal.
            if URI_ESCAPE.sub(unreserved, location.rstrip("/").rsplit("/", 1)[-1]) in (CONFIG, path):
                return True
            continue
        # A relative one replaces the configuration schema or this file's own URI. One that cannot be
        # normalized here may still reach either.
        if local_resource(path, location) in (None, CONFIG, path):
            return True
    return False


def references(path, document, coverage):
    sites = []
    uncomparable = set()
    if any(keyword in document for keyword in ALTERNATE_REFS) or nested_reference(document, dialect(document),
                                                                                    omit=("properties",)):
        coverage["indirection"] = True
        uncomparable.add("/$ref")
    else:
        sites.append((document.get("$ref"), "/$ref"))
    if not ignores_properties(document):
        for name, node in properties(document).items():
            if not isinstance(node, dict):
                continue
            indirect = any(keyword in node for keyword in ALTERNATE_REFS) or nested_reference(node, dialect(document))
            if "$ref" not in node and not indirect:
                continue
            if not usable_name(name):
                coverage["capped"] = True
                continue
            pointer = "/properties/" + segment(name) + "/$ref"
            if "$id" in node or "$schema" in node:
                # An unsupported reference scope may already resolve to this same key.
                coverage["unsupported_reference_scope"] = True
                uncomparable.add(pointer)
            elif indirect:
                coverage["indirection"] = True
                uncomparable.add(pointer)
            else:
                sites.append((node["$ref"], pointer))
    result = set()
    for ref, pointer in sites:
        if not isinstance(ref, str):
            continue
        if (key := refkey(path, ref, coverage)) is not None:
            result.add((key, pointer))
            continue
        # An existing reference we cannot resolve cannot establish the absence of this dependency.
        uncomparable.add(pointer)
        location = ref.partition("#")[0]
        resource = local_resource(path, location)
        if resource in (path, CONFIG):
            # Locally scoped anchors, indirection and whole documents may already reach the key.
            coverage["indirection"] = True
        else:
            coverage["unsupported_reference_scope"] = True
    return result, uncomparable


@dataclass(frozen=True)
class Snapshot:
    number: int
    head: str
    target: str
    base: str
    files: int | None


@dataclass
class Contract:
    removed: set[str]
    uses: list[tuple[str, str, str]]
    paths: frozenset[str]


class Forge:
    def __init__(self, project, client):
        self.project = project
        self.client = client
        self.github = project.provider == "github"
        if self.github:
            self.root = "https://api.github.com/repos/" + project.slug
            self.changes = "/pulls"
        else:
            base = project.url.removesuffix("/" + project.slug) + "/api/v4"
            if os.getenv("GITLAB_API_BASE", "").rstrip("/") != base:
                raise Unavailable("GitLab API does not match the configured project")
            self.root = base + "/projects/" + quote(project.slug, safe="")
            if "REVIEW_GITLAB_LOCAL_CA" in os.environ:
                self.root = local_url(self.root)
            self.changes = "/merge_requests"

    async def identify(self):
        if not self.github:
            info, _ = await self.get("")
            self.project_id = info["id"]
            if type(self.project_id) is not int or self.project_id < 1:
                raise Unavailable("GitLab did not identify the project")

    async def get(self, path, *, params=None, raw=False, missing=False, limit=MAX_RESPONSE):
        headers = {"Accept": "application/vnd.github.raw+json"} if raw and self.github else None
        async with self.client.stream("GET", self.root + path, params=params, headers=headers,
                                      timeout=3) as response:
            if missing and response.status_code == 404:
                return MISSING, False
            response.raise_for_status()
            if response.headers.get("content-encoding", "identity") != "identity":
                raise Unavailable("forge did not return an uncompressed response")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > limit:
                    raise Capped("forge response exceeded comparison limits")
                body.extend(chunk)
            more = bool(response.headers.get("x-next-page")) or 'rel="next"' in response.headers.get("link", "")
        return json.loads(body, object_pairs_hook=distinct_fields, parse_constant=invalid_constant), more

    async def snapshot(self, number):
        row, _ = await self.get(f"{self.changes}/{number}", limit=MAX_LISTING)
        if row.get("html_url" if self.github else "web_url") != self.project.change_url(number):
            raise Unavailable("forge resolved a different change")
        if self.github:
            source, target = row["head"], row["base"]
            if (row["state"] != "open" or row["number"] != number
                    or any((side.get("repo") or {}).get("full_name") != self.project.slug
                           for side in (source, target))):
                return None
            head, branch, base, count = source["sha"], target["ref"], target["sha"], row["changed_files"]
        else:
            if (row["state"] != "opened" or row["iid"] != number or row.get("confidential", False) is not False
                    or any(row.get(side) != self.project_id for side in ("source_project_id", "target_project_id"))):
                return None
            head, branch = row["sha"], row["target_branch"]
            refs = row.get("diff_refs") or {}
            base = refs.get("base_sha") if refs.get("head_sha") == head else None
            reported = row.get("changes_count")
            count = int(reported) if isinstance(reported, str) and re.fullmatch(r"[0-9]{1,7}", reported) else None
        if not valid_sha(head) or not valid_sha(base) or not isinstance(branch, str) or not branch:
            raise Unavailable("forge did not identify the source and target")
        return Snapshot(number, head, branch, base, count)

    async def target_tip(self, snapshot):
        # GitHub's base SHA records the target at the change's last push, not the live target.
        branch, _ = await self.get(("/branches/" if self.github else "/repository/branches/")
                                   + quote(snapshot.target, safe=""))
        tip = branch["commit"]["sha" if self.github else "id"]
        if branch.get("name") != snapshot.target or not valid_sha(tip):
            raise Unavailable("forge did not identify the target tip")
        return tip

    async def siblings(self, current):
        params = {"state": "open", "base": current.target} if self.github else {
            "state": "opened", "target_branch": current.target, "scope": "all",
        }
        rows, more = await self.get(self.changes, params={**params, "per_page": MAX_SIBLINGS + 2}, limit=MAX_LISTING)
        field = "number" if self.github else "iid"
        numbers = list(dict.fromkeys(row[field] for row in rows))
        if any(type(number) is not int or number < 1 for number in numbers):
            raise Unavailable("forge did not identify the sibling changes")
        others = [number for number in numbers if number != current.number]
        return others[:MAX_SIBLINGS], more or len(others) > MAX_SIBLINGS

    async def paths(self, snapshot, tip):
        if not self.github and snapshot.base != tip:
            # The merge request's own diff starts at its lagging recorded base and so also lists what
            # the target changed since. Compare the live tip, which the head contains, with the head.
            result, more = await self.get("/repository/compare", params={"from": tip, "to": snapshot.head},
                                          limit=MAX_LISTING)
            rows = result["diffs"]
            # A comparison GitLab cut short lists only part of the change.
            if (more or result.get("compare_timeout") is not False or not isinstance(rows, list)
                    or len(rows) > MAX_FILES):
                raise Capped("sibling file inventory exceeded comparison limits")
            return self.inventory(rows)
        suffix = "files" if self.github else "diffs"
        rows, more = await self.get(f"{self.changes}/{snapshot.number}/{suffix}", params={"per_page": MAX_FILES + 1},
                                    limit=MAX_LISTING)
        if more or len(rows) > MAX_FILES or type(snapshot.files) is not int or len(rows) != snapshot.files:
            raise Capped("sibling file inventory exceeded comparison limits")
        return self.inventory(rows)

    def inventory(self, rows):
        paths = {}
        for row in rows:
            path = row["filename" if self.github else "new_path"]
            previous = row.get("previous_filename" if self.github else "old_path")
            if previous != path and eligible(previous):
                paths[previous] = "renamed"
            if not eligible(path):
                continue
            if self.github:
                status = row["status"]
            elif row["renamed_file"]:
                status = "renamed"
            elif row["new_file"]:
                status = "added"
            elif row["deleted_file"]:
                status = "removed"
            else:
                status = "modified"
            paths[path] = status
        return paths

    async def document(self, revision, path):
        name = quote(path, safe="")
        if self.github:
            endpoint, param = "/contents/" + name, "ref"
        else:
            endpoint, param = "/repository/files/" + name + "/raw", "ref"
        body, _ = await self.get(endpoint, params={param: revision}, raw=True, missing=True)
        return None if body is MISSING else schema(body)

    async def common_base(self, left, right):
        if self.github:
            # Only the first page carries every changed file and its patch; later pages keep the merge base.
            result, _ = await self.get(f"/compare/{left}...{right}", params={"per_page": 1, "page": 2})
            base = result["merge_base_commit"]["sha"]
        else:
            result, _ = await self.get("/repository/merge_base", params=[("refs[]", left), ("refs[]", right)])
            base = result["id"]
        if not valid_sha(base):
            raise Unavailable("forge did not identify the common preimage")
        return base


def status_of(status):
    return {"A": "added", "D": "removed", "deleted": "removed", "M": "modified"}.get(status, status)


def config_keys(document, coverage):
    if ignores_properties(document):
        if document["$ref"].startswith("#"):
            coverage["indirection"] = True
        raise Unavailable("draft-7 reference hides the configuration properties")
    names = {name for name in properties(document) if usable_name(name)}
    if len(names) != len(properties(document)):
        coverage["capped"] = True
    return names


async def contract(forge, snapshot, paths, baseline, original_keys, coverage, *, selected=()):
    if len(paths) > MAX_FILES:
        raise Capped("file inventory exceeded comparison limits")
    config = await forge.document(snapshot.head, CONFIG)
    config_status = status_of(paths.get(CONFIG))
    if config is None and config_status != "removed":
        raise Unavailable("source configuration schema missing")
    if config is not None and config_status not in (None, "modified"):
        raise Unavailable("unsupported configuration file change")
    names = config_keys(config, coverage) if config is not None else set()
    removed = original_keys - names if CONFIG in paths and (not selected or CONFIG in selected) else set()
    uses = []
    for path, status in sorted(paths.items()):
        if selected and path not in selected:
            continue
        status = status_of(status)
        if status == "removed":
            continue
        try:
            if status not in ("added", "modified"):
                raise Unavailable("unsupported consumer file change")
            old = await baseline(path)
            if old is None and status != "added":
                raise Unavailable("consumer preimage missing")
            new = config if path == CONFIG else await forge.document(snapshot.head, path)
            if new is None:
                raise Unavailable("consumer source missing")
            before, uncomparable = references(path, old, coverage) if old is not None else (set(), set())
            after, _ = references(path, new, coverage)
            if "/$ref" in uncomparable:
                # A root indirection can supply the preimage of any direct property site.
                continue
            if (old is not None and foreign_base(path, old)) or foreign_base(path, new):
                # An embedded resource named like the configuration schema can answer its references.
                coverage["unsupported_reference_scope"] = True
                continue
            for key, pointer in sorted(after - before):
                if pointer not in uncomparable and key in names and key in original_keys:
                    uses.append((key, path, pointer))
        except Capped:
            coverage["capped"] = True
        except FAILURES:
            coverage["unavailable_files"] = coverage.get("unavailable_files", 0) + 1
    return Contract(removed, uses, frozenset(paths))


FAILURES = (httpx.HTTPError, ReviewError, OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError)


async def current_with(forge, snapshot, tip):
    if not forge.github:
        if snapshot.base == tip:
            return True
        if await forge.common_base(snapshot.base, tip) != snapshot.base:
            # A recorded base the target no longer contains (a rewound target) makes the tip-to-head
            # comparison list rewound target commits as the change's own.
            return False
    # A recorded base can lag the target, so ask whether the head already contains the live tip.
    return await forge.common_base(tip, snapshot.head) == tip


def behind(result):
    # A change that has not merged the live target is expected, not a problem with its snapshot.
    result["behind"] = result.get("behind", 0) + 1


async def compare(forge, number, head, selected, result):
    label = "#" if forge.github else "!"
    result["change_prefix"] = label
    result["siblings_unread"] = True  # Until the listing is read, every sibling is unchecked.
    await forge.identify()
    current = await forge.snapshot(number)
    if current is None:
        return
    if current.head != head:
        result["stale"] += 1
        return
    tip = await forge.target_tip(current)
    if not await current_with(forge, current, tip):
        result["current_behind"] = True
        return
    current_paths = await forge.paths(current, tip)
    if await forge.snapshot(number) != current:
        result["stale"] += 1
        return
    if not current_paths or (selected and not set(current_paths).intersection(selected)):
        return
    cache = {}

    async def baseline(path):
        if path not in cache:
            cache[path] = await forge.document(tip, path)
        return cache[path]

    original = await baseline(CONFIG)
    if original is None or not (original_keys := config_keys(original, result)):
        if await forge.snapshot(current.number) != current or await forge.target_tip(current) != tip:
            result["stale"] += 1
        return
    ours = await contract(forge, current, current_paths, baseline, original_keys, result, selected=selected)
    if not (ours.removed or ours.uses):
        if await forge.snapshot(current.number) != current or await forge.target_tip(current) != tip:
            result["stale"] += 1
        return
    siblings, capped = await forge.siblings(current)
    result.pop("siblings_unread", None)
    result["capped"] |= capped
    negatives = []
    kept = []
    for index, number in enumerate(siblings):
        # Siblings the deadline could still leave unchecked: this one, those after it, and the
        # negative results that have not been confirmed yet.
        result["unchecked"] = len(siblings) - index + len(negatives)
        try:
            sibling = await forge.snapshot(number)
            if sibling is None or sibling.target != current.target:
                continue
            if not await current_with(forge, sibling, tip):
                behind(result)
                continue
            paths = await forge.paths(sibling, tip)
            # The file-list API follows a mutable change, even though blob reads are SHA-pinned.
            if await forge.snapshot(number) != sibling:
                result["stale"] += 1
                continue
            theirs = await contract(forge, sibling, paths, baseline, original_keys, result)
            pairs = ((current, sibling, ours, theirs), (sibling, current, theirs, ours))
            rows = []
            overlap = 0
            for left, right, produced, consumed in pairs:
                matches = ((key, path, pointer) for key, path, pointer in consumed.uses if key in produced.removed)
                for key, path, pointer in islice(matches, MAX_REFS + 1):
                    if path in produced.paths:
                        overlap += 1
                        continue
                    rows.append({"producer": left.number, "producer_head": left.head, "consumer": right.number,
                                 "consumer_head": right.head, "key": key,
                                 "producer_path": CONFIG, "producer_pointer": "/properties/" + segment(key),
                                 "consumer_path": path,
                                 "consumer_pointer": pointer})
            if rows or overlap:
                base = await forge.common_base(current.head, sibling.head)
                if base in (current.head, sibling.head):
                    rows, overlap = [], 0  # Explicit commit ancestry establishes a stack.
                elif base != tip:
                    result["stale"] += 1  # Already disclosed, so not a negative result to confirm.
                    continue
            if not (rows or overlap):
                negatives.append(sibling)
                continue
            # The final pass confirms this sibling, the change and the target once for every candidate.
            if overlap:
                result["overlap"] = result.get("overlap", 0) + overlap
            # Every confirmed row is kept until the final recheck: the row limit applies to what survives.
            added, held = [], 0
            for row in rows[:MAX_REFS]:
                if withheld(advisory(row, label)):
                    held += 1
                else:
                    added.append(row)
            # Kept together with its record below, so a failure while rendering rows keeps none.
            result["advisories"].extend(added)
            if added:
                result["target_head"] = tip
            if held:
                result["withheld"] = result.get("withheld", 0) + held
            over = len(rows) + overlap > MAX_REFS
            result["_over"] = result.get("_over", 0) + over
            kept.append((sibling, added, overlap, held, over))
        except Capped:
            result["capped"] = True
        except FAILURES:
            result["unavailable"] += 1
    for index, (sibling, *contribution) in enumerate(kept):
        # A sibling can move after its advisory was confirmed, while later siblings are compared.
        # Until it is read again it counts as unchecked, as do the negatives still to confirm.
        result["unchecked"] = len(kept) - index + len(negatives)
        try:
            if await forge.snapshot(sibling.number) != sibling:
                withdraw(result, *contribution)
        except Capped:
            result["capped"] = True
            withdraw(result, *contribution, stale=False)
        except FAILURES:
            result["unavailable"] += 1
            withdraw(result, *contribution, stale=False)
    for index, sibling in enumerate(negatives):
        # A negative result rests on the snapshot it read, so a change that moved since is disclosed.
        result["unchecked"] = len(negatives) - index
        try:
            if await forge.snapshot(sibling.number) != sibling:
                result["stale"] += 1
        except Capped:
            result["capped"] = True
        except FAILURES:
            result["unavailable"] += 1
    result.pop("unchecked", None)
    if await forge.snapshot(current.number) != current or await forge.target_tip(current) != tip:
        drop_results(result)
    limit_rows(result)


def withdraw(result, added, overlap, held, over, *, stale=True):
    """Remove what one sibling contributed, once its snapshot no longer holds or cannot be read."""
    result["stale"] += stale
    result["advisories"] = [row for row in result["advisories"] if not any(row is item for item in added)]
    for name, amount in (("overlap", overlap), ("withheld", held), ("_over", over)):
        if amount and (left := result.get(name, 0) - amount) > 0:
            result[name] = left
        elif amount:
            result.pop(name, None)
    if not result["advisories"]:
        result.pop("target_head", None)


def drop_results(result):
    result["stale"] += 1
    result["advisories"] = []
    for name in ("overlap", "withheld", "target_head", "unchecked", "_over", "siblings_unread"):
        result.pop(name, None)


def limit_rows(result):
    """Apply the row limit to the advisories that survived, once, however the run ended."""
    over = result.pop("_over", 0)
    result["capped"] |= bool(over) or len(result["advisories"]) > MAX_REFS
    del result["advisories"][MAX_REFS:]


async def within_deadline(work, result, deadline=None):
    finished = False
    try:
        async with asyncio.timeout(DEADLINE if deadline is None else deadline):
            await work
        finished = True
        result.pop("siblings_unread", None)
    except TimeoutError:
        result["timed_out"] = True
    except Capped:
        raise  # Disclosed as the coverage limit.
    except (httpx.HTTPError, ReviewError, OSError):
        result["read_failed"] = True
        raise
    finally:
        if not finished:
            # The deadline or a read error ended the run before its final read of the change and the
            # target, so no advisory is confirmed against the final target.
            if count := len(result["advisories"]):
                result["unconfirmed"] = count
            result["advisories"] = []
            for name in ("target_head", "_over", "overlap", "withheld"):
                result.pop(name, None)
        limit_rows(result)


async def checked_compare(project, number, head, paths, result, headers, options):
    async with httpx.AsyncClient(headers={**headers, "Accept-Encoding": "identity"},
                                 follow_redirects=False, **options) as client:
        await within_deadline(compare(Forge(project, client), number, head, paths, result), result)


def check(project, number, head, paths):
    result = {"advisories": [], "capped": False, "stale": 0, "unavailable": 0}
    try:
        token = reviewer_token(project.provider, project.slug, project.checkout)
        if project.provider == "github":
            headers, options = {"Authorization": "Bearer " + token}, {}
        else:
            headers, options = {"PRIVATE-TOKEN": token}, client_options()
        asyncio.run(checked_compare(project, number, head, paths, result, headers, options))
    except (Capped, TimeoutError):
        result["capped"] = True
    except FAILURES:
        if not result.get("read_failed"):  # A forge read failure is already disclosed as such.
            result["unavailable"] += 1
    return result


def advisory(row, label):
    producer = fence(row.get("producer_pointer", "/properties/" + segment(row["key"])))
    consumer = fence(row["consumer_pointer"])
    return (f"- Change {label}{row['producer']} ({row['producer_head']}) removes {producer} "
            f"from {fence(row.get('producer_path', CONFIG))}. "
            f"Change {label}{row['consumer']} ({row['consumer_head']}) adds a reference at {consumer} "
            f"in {fence(row['consumer_path'])}.")


def summary(result):
    lines = []
    if result["advisories"]:
        lines.append("Sibling configuration advisories from a same-target snapshot:")
    lines.extend(advisory(row, result.get("change_prefix", "#")) for row in result["advisories"])
    if result.get("overlap"):
        lines.append("Sibling configuration comparison omitted references in schema files edited by both changes.")
    if count := result.get("withheld"):
        lines.append(f"Sibling configuration comparison left out {count} advisory(ies) the forge would refuse to publish.")
    if result["stale"]:
        lines.append(f"Sibling configuration comparison skipped {result['stale']} stale or diverged snapshot(s).")
    if result.get("current_behind"):
        lines.append("Sibling configuration comparison did not run: this change is not current with the target.")
    if count := result.get("behind"):
        lines.append(f"Sibling configuration comparison skipped {count} change(s) not current with the target.")
    if result.get("timed_out"):
        unchecked = result.get("unchecked")
        rest = f" with up to {unchecked} sibling change(s) unchecked" if unchecked else ""
        if result.get("siblings_unread"):
            rest = " before it read the sibling changes"
        lines.append(f"Sibling configuration comparison did not finish: it reached its time limit{rest}.")
    elif result.get("read_failed"):
        lines.append("Sibling configuration comparison did not finish: a forge read failed.")
    if count := result.get("unconfirmed"):
        lines.append(f"Sibling configuration comparison left out {count} advisory(ies) not confirmed against "
                     "the final target.")
    if result["capped"]:
        lines.append("Sibling configuration comparison reached its coverage limit.")
    if result.get("indirection"):
        lines.append("Sibling configuration comparison skipped a local indirect schema reference.")
    if result.get("unsupported_reference_scope"):
        lines.append("Sibling configuration comparison skipped a reference with an unsupported location, base or dialect.")
    if count := result.get("unavailable_files"):
        lines.append(f"Sibling configuration comparison could not read {count} schema file(s).")
    if result["unavailable"]:
        lines.append(f"Sibling configuration comparison could not read {result['unavailable']} snapshot(s).")
    return lines
