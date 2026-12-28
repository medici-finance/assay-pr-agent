"""Findings past a review's cap.

The summary lists the first findings up to the cap as it always has. Every other validated finding follows
in a collapsed "More findings" section of the same comment, with the leading rows that fit, and the rest in
follow-up comments posted with the summary. Each follow-up says what it continues. Rows are single lines
of already quoted text, so this module only lays them out.
"""

TITLE = "More findings"
# The pr-agent-forge publication limit of one comment.
COMMENT_BYTES = 16 * 1024
# Room kept in a follow-up for its two opening lines and a closing count.
FOLLOW_UP_RESERVE = 1024
# The largest row a caller may pass: it fits any follow-up with room to spare.
ROW_BYTES = 8 * 1024
# Follow-up comments one summary may have. Findings past them are counted, never left out silently.
MAX_FOLLOW_UPS = 5


def size_of(text):
    return len(text.encode("utf-8"))


def text(lines):
    return "".join(line + "\n" for line in lines)


def plural(count, noun, many=None):
    """The count with its noun, singular for one: many is the plural when it is not noun + "s"."""
    return f"{count} {noun if count == 1 else many or noun + 's'}"


def beyond(cap):
    """What sets these findings apart from the listed ones: the cap, a number, or the caller's own words for it."""
    return cap if isinstance(cap, str) else f"past the {cap}-finding cap"


def pointer(count, cap):
    """The line a summary always keeps, even when it has no room for the section: where the findings past the
    cap are."""
    return (f"{plural(count, 'more finding')} {beyond(cap)} "
            f"{'follows' if count == 1 else 'follow'} the others, in this comment or in follow-up comments.")


def section(rows, cap, shown):
    """The section's lines with the first `shown` rows and a pointer to the follow-up comments for the rest."""
    lines = ["", f"<details><summary>{TITLE}: {len(rows)} {beyond(cap)}</summary>", "", *rows[:shown]]
    if left := len(rows) - shown:
        lines.append(f"{plural(left, 'more finding')} in the follow-up comments below (at most {MAX_FOLLOW_UPS}; "
                     "the last counts any they cannot hold).")
    return [*lines, "", "</details>"]


def fitted_section(rows, cap, spare, held=None):
    """The section with as many leading rows as fit in `spare` bytes, or no lines when not even its pointer fits.
    `held`, when given, is set to how many rows the section holds."""
    best, count = [], 0
    for shown in range(len(rows) + 1 if rows else 0):
        # Not a break at the first miss: showing every row drops the pointer line, so it can be the shorter.
        if size_of(text(lines := section(rows, cap, shown))) <= spare:
            best, count = lines, shown
    if held is not None:
        held["shown"] = count
    return best


def follow_ups(heading, rows, *, first, total, cap, limit=MAX_FOLLOW_UPS):
    """The follow-up comments for `rows`: the findings past the cap from the `first` of them (1-based) of `total`."""
    return [body for body, _ in follow_up_chunks(heading, rows, first=first, total=total, cap=cap, limit=limit)]


def follow_up_chunks(heading, rows, *, first, total, cap, limit=MAX_FOLLOW_UPS):
    """(body, how many of `rows` it carries, in order) for each follow-up comment."""
    room = COMMENT_BYTES - FOLLOW_UP_RESERVE
    chunks, current, used = [], [], 0
    for row in rows:
        size = size_of(row) + 1
        if current and used + size > room:
            chunks.append(current)
            current, used = [], 0
        current.append(row)
        used += size
    if current:
        chunks.append(current)
    # `limit`: the follow-ups this summary may still have, after those an earlier run posted.
    withheld = sum(len(chunk) for chunk in chunks[max(limit, 0):])
    chunks = chunks[:max(limit, 0)]
    comments, number = [], first
    for index, chunk in enumerate(chunks, 1):
        last = number + len(chunk) - 1
        lines = [f"{heading}, continued ({index} of {len(chunks)})",
                 f"{TITLE} {number} to {last} of the {total} {beyond(cap)}, continued from the summary.",
                 "", *chunk]
        if withheld and index == len(chunks):
            lines += ["", f"{plural(withheld, 'more finding')} not posted: past the limit of {MAX_FOLLOW_UPS} "
                          "follow-up comments. The JSON report lists every finding."]
        comments.append((text(lines), len(chunk)))
        number = last + 1
    return comments
