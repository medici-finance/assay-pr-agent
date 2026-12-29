"""Fitting the patch and the findings into the budgets: what the review shows and what it leaves out.

Moved unchanged from cli.py (#321). cli.py re-exports every name here."""

from collections import Counter, defaultdict, deque
from .engine import MAX_FINDINGS, pack, rank, render_sections, token_counts, tokens, visible_advisories
from . import context, engine

USED = ("included", "truncated")


def add_history(files, checks, packed, estimate, limit, dropped, advisories, *, model=None, **options):
    """Fit a prefix of the notices without changing the chosen patch scope or tier context."""
    if estimate >= limit:
        return packed, estimate
    notices = visible_advisories(advisories, packed[1])
    skipped = frozenset(dropped)
    smallest, largest = 1, len(notices)
    while smallest <= largest:
        count = (smallest + largest) // 2
        candidate = pack(files, checks, skipped, advisories=notices[:count], **options)
        candidate_size = tokens(candidate[0], model)
        if candidate_size <= limit:
            packed, estimate = candidate, candidate_size
            smallest = count + 1
        else:
            largest = count - 1
    return packed, estimate


def fit(files, checks, limit, cap=MAX_FINDINGS, *, title="", description="", focus="", brief="", advisories=(),
        rendered=None, scoped=False, commit_messages=False, description_truncated=False, model=None):
    """Fill the prompt with reviewable patches first and use spare space for history."""
    if rendered is None:
        rendered = render_sections(files)
    options = dict(max_findings=cap, focus=focus, brief=brief, rendered=rendered, scoped=scoped,
                   commit_messages=commit_messages, description_truncated=description_truncated)
    if advisories:
        original = pack(files, checks, title=title, description=description, advisories=advisories, **options)
        original_size = tokens(original[0], model) if original[3] else 0
        if original_size <= limit:
            return original, original_size, original_size, []

    packed, estimate, full, dropped, has_metadata = fit_patch(files, checks, limit, title, description, model=model, **options)
    if not advisories:
        return packed, estimate, full, dropped
    if estimate > limit:
        return original, original_size, original_size, []
    if not has_metadata:
        title = description = ""
    packed, estimate = add_history(files, checks, packed, estimate, limit, dropped, advisories,
                                   title=title, description=description, model=model, **options)
    return packed, estimate, original_size, dropped


def fit_patch(files, checks, limit, title, description, *, model=None, **options):
    """Pack the prompt, leaving out whole files until it fits the input budget.

    Returns the prompt, token estimates, skipped paths and whether author context was kept.
    """
    full_pack = pack(files, checks, title=title, description=description, **options)
    counts = token_counts(full_pack[0], model) if full_pack[3] else (0,)
    full_counts = counts
    full = max(counts)
    if full <= limit:
        return full_pack, full, full, [], bool(title or description)
    if title or description:
        plain = pack(files, checks, **options)
        plain_estimate = tokens(plain[0], model)
        if plain_estimate <= limit:
            return plain, plain_estimate, full, [], False
    # Measure each file with its scanner evidence before choosing what to leave out.
    # A file that cannot fit alone leaves first, so a smaller file can still be reviewed.
    findings_by_path = defaultdict(list)
    for check in checks:
        for finding in check["findings"]:
            findings_by_path[finding["path"]].append(finding)
    singleton = dict(options, scoped=options["scoped"] or len(files) > 1)
    overhead = token_counts(pack([], [], title=title, description=description, **singleton)[0], model)
    sizes = {}
    fits_alone = set()
    for file in files:
        if options["rendered"][file.path][0] is not None:
            file_checks = [{"findings": findings_by_path.get(file.path, ())}]
            standalone, _, _, _ = pack([file], file_checks, title=title, description=description, **singleton)
            standalone_counts = token_counts(standalone, model)
            if max(standalone_counts) <= limit:
                fits_alone.add(file.path)
            sizes[file.path] = tuple(size - shared for size, shared in zip(standalone_counts, overhead))
    priorities = {path: (path in fits_alone, rank(path)) for path in sizes}
    if len(overhead) == 1:
        queue = deque(sorted(sizes, key=lambda path: (priorities[path], -sizes[path][0], path)))

        def next_path(_counts):
            return queue.popleft()
    else:
        next_path = engine.EncodingDropOrder(sizes, priorities).pop

    def pack_scope(skipped):
        return pack(files, checks, frozenset(skipped), title, description, **options)

    def narrow_prefix(order, first, packed, counted, fixed=frozenset()):
        # Check exact counts because standalone and combined token boundaries differ.
        last = len(order)
        while max(counted) <= limit and first < last:
            length = (first + last) // 2
            candidate = pack_scope(fixed.union(order[:length]))
            candidate_counts = token_counts(candidate[0], model)
            if max(candidate_counts) <= limit:
                packed, counted, last = candidate, candidate_counts, length
            else:
                first = length + 1
        return packed, counted, order[:last]

    packed = full_pack
    dropped = []
    skipped = set()
    batch_start = 0
    while max(counts) > limit and len(skipped) < len(sizes):
        batch_start = len(dropped)
        # The estimates are approximate, so recount before removing the last file.
        while len(dropped) == batch_start or (len(skipped) < len(sizes) - 1 and max(counts) > limit):
            path = next_path(counts)
            counts = tuple(total - size for total, size in zip(counts, sizes[path]))
            skipped.add(path)
            dropped.append(path)
        packed = pack_scope(skipped)
        counts = token_counts(packed[0], model) if packed[3] else (0,)
    packed, counts, dropped = narrow_prefix(dropped, batch_start + 1, packed, counts)
    skipped = set(dropped)
    fits = packed[3] and max(counts) <= limit
    if fits and len(overhead) > 1 and len(skipped) > 1:
        # An earlier greedy choice can become unnecessary after later removals.
        # Plan restorations together and recount once, then trim the batch if needed.
        restored = []
        projected = counts
        for path in reversed(dropped):
            if len(restored) == len(skipped) - 1:
                break  # The full prompt is already known to be over budget.
            added = tuple(total + size for total, size in zip(projected, sizes[path]))
            if path in fits_alone and max(added) <= limit:
                restored.append(path)
                projected = added
        if restored:
            fixed = skipped.difference(restored)
            candidate = pack_scope(fixed)
            candidate_counts = token_counts(candidate[0], model)
            if max(candidate_counts) <= limit:
                packed, counts = candidate, candidate_counts
                skipped = fixed
            else:
                packed, counts, omitted = narrow_prefix(restored[::-1], 1, packed, counts, fixed)
                skipped = fixed.union(omitted)
        if len(skipped) > 2:
            quotas = Counter(priorities[path] for path in skipped)
            pair = engine.complementary_pair(sizes, priorities, quotas, full_counts)
            if pair:
                candidate = pack_scope(pair)
                candidate_counts = token_counts(candidate[0], model)
                if max(candidate_counts) <= limit:
                    packed, counts, pair = narrow_prefix(pair, 1, candidate, candidate_counts)
                    skipped = set(pair)
        if len(skipped) > 1:
            # Large reductions in opposite encodings can work together even when
            # each looks weak on its own. Try one alternate order within the
            # number of removals already made at each priority.
            remaining = Counter(priorities[path] for path in skipped)
            alternate = []
            for path in sorted(sizes, key=lambda path: (priorities[path], -max(sizes[path]), path)):
                priority = priorities[path]
                if remaining[priority]:
                    alternate.append(path)
                    remaining[priority] -= 1
                    if len(alternate) == len(skipped) - 1:
                        break
            candidate = pack_scope(alternate)
            candidate_counts = token_counts(candidate[0], model)
            if max(candidate_counts) <= limit:
                packed, counts, alternate = narrow_prefix(alternate, 1, candidate, candidate_counts)
                skipped = set(alternate)
    if (title or description) and (not fits or len(skipped) > 1):
        fitted, estimate, _, without_metadata, _ = fit_patch(files, checks, limit, "", "", model=model, **options)
        if fitted[3] and estimate <= limit and (not fits or len(without_metadata) < len(skipped)):
            return fitted, estimate, full, without_metadata, False
    if not fits:
        return full_pack, full, full, [], bool(title or description)
    return packed, max(counts), full, sorted(skipped), bool(title or description)


def shown_description(kind, fates):
    state = next((row["state"] for row in fates if row["name"] == "change description"), "empty")
    if state not in USED:
        return ""
    return "truncated" if kind == "author" and state == "truncated" else kind


def with_context(files, checks, packed, estimated, dropped, limit, cap, names, raw, *, rendered, focus="", brief="",
                 scoped=False, description_kind="", model=None):
    """Fit tier-specific context to an already selected scope."""
    room = limit - (120 if focus else 80)
    allowance = tuple(room - count for count in token_counts(packed[0], model))
    text, fates = context.assemble(names, raw, allowance, model=model)
    options = dict(max_findings=cap, focus=focus, brief=brief, rendered=rendered, scoped=scoped)
    baseline = estimated
    if text:
        skipped = frozenset(dropped)
        wider = pack(files, checks, skipped, context=text, **options)
        size = tokens(wider[0], model)
        if size <= limit:
            packed, estimated, baseline = wider, size, size
            kind = shown_description(description_kind, fates)
            if kind:
                guided = pack(files, checks, skipped, context=text, context_description=kind, **options)
                guided_size = tokens(guided[0], model)
                if guided_size <= baseline:
                    packed, estimated = guided, guided_size
        else:
            fates = [dict(row, state="dropped") if row["state"] in USED else row for row in fates]
            text = ""
    return packed, estimated, fates, text, baseline
