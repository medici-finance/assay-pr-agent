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


def plural(count, noun):
    return f"{count} {noun}" + ("" if count == 1 else "s")


def digest(rows):
    """The line that stands for the findings past the cap in a summary's retry keys: it names the rows, not
    how many of them a rendering holds, so a summary posted with or without them is recognised as posted and
    one with other findings past the cap is not."""
    import hashlib
    return [f"{TITLE}: {hashlib.sha256(chr(10).join(rows).encode('utf-8')).hexdigest()}"] if rows else []


def pointer(count, cap):
    """The line a summary always keeps, even when it has no room for the section: where the findings past the
    cap are."""
    return (f"{plural(count, 'more finding')} past the {cap}-finding cap "
            f"{'follows' if count == 1 else 'follow'} the others, under {TITLE} below, and in follow-up comments "
            "when this one cannot hold them.")


def section(rows, cap, shown):
    """The section's lines with the first `shown` rows and a pointer to the follow-up comments for the rest."""
    lines = ["", f"<details><summary>{TITLE}: {len(rows)} past the {cap}-finding cap</summary>", "", *rows[:shown]]
    if left := len(rows) - shown:
        lines.append(f"{plural(left, 'more finding')} in the follow-up comments below (at most {MAX_FOLLOW_UPS}; "
                     "the last counts any they cannot hold).")
    return [*lines, "", "</details>"]


def fitted_section(rows, cap, spare):
    """The section with as many leading rows as fit in `spare` bytes, or no lines when not even its pointer fits."""
    best = []
    for shown in range(len(rows) + 1 if rows else 0):
        # Not a break at the first miss: showing every row drops the pointer line, so it can be the shorter.
        if size_of(text(lines := section(rows, cap, shown))) <= spare:
            best = lines
    return best


def shown_in(body, rows, cap):
    """How many rows the posted `body` holds in its section: the follow-ups carry the rest."""
    for shown in range(len(rows), -1, -1):
        if text(section(rows, cap, shown)) in body:
            return shown
    return 0


def follow_ups(heading, rows, *, first, total, cap):
    """The follow-up comments for `rows`: the findings past the cap from the `first` of them (1-based) of `total`."""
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
    withheld = sum(len(chunk) for chunk in chunks[MAX_FOLLOW_UPS:])
    chunks = chunks[:MAX_FOLLOW_UPS]
    comments, number = [], first
    for index, chunk in enumerate(chunks, 1):
        last = number + len(chunk) - 1
        lines = [f"{heading}, continued ({index} of {len(chunks)})",
                 f"{TITLE} {number} to {last} of the {total} past the {cap}-finding cap, continued from the summary.",
                 "", *chunk]
        if withheld and index == len(chunks):
            lines += ["", f"{plural(withheld, 'more finding')} not posted: past the limit of {MAX_FOLLOW_UPS} "
                          "follow-up comments. The JSON report lists every finding."]
        comments.append(text(lines))
        number = last + 1
    return comments
