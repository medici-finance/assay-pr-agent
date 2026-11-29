"""List tracked findings and record an operator's confirmed disposition."""
import argparse
from datetime import datetime, timezone
import getpass
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import outcomes
from .setup import state_dir
from .source import valid_sha


def change_url(value):
    try:
        url = urlsplit(value)
        url.port  # An invalid port is refused here, not read as another change.
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use the canonical GitHub pull request or GitLab merge request URL") from exc
    if (url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment
            or not re.fullmatch(r"/[^/]+(?:/[^/]+)+/(?i:pull|-/merge_requests)/[1-9][0-9]{0,18}/?", url.path)
            or int(url.path.rstrip("/").rsplit("/", 1)[-1]) > 2**63 - 1):
        raise argparse.ArgumentTypeError("Use the canonical GitHub pull request or GitLab merge request URL")
    return value


def usable_name(name):
    return bool(name.strip()) and len(name) <= 200 and name.isprintable()


def operator():
    try:
        name = getpass.getuser()
    except (OSError, KeyError):  # No login name and no account entry, as in some containers.
        name = ""
    # The login name comes from the environment, so it is held to the same rule as --by.
    return name if usable_name(name) else f"uid {os.getuid()}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=state_dir(), help="The reviewer's state directory")
    parser.add_argument("--change", type=change_url, required=True, help="The canonical pull or merge request URL")
    parser.add_argument("--finding", help="A finding ID from the listing")
    parser.add_argument("--head", help="The finding's head from the listing")
    parser.add_argument("--disposition", choices=outcomes.DISPOSITIONS)
    parser.add_argument("--by", help="Who confirmed the disposition (default: the local account name)")
    args = parser.parse_args(argv)
    if args.disposition:
        if args.finding is None or not re.fullmatch(r"[0-9a-f]{24}", args.finding) or not valid_sha(args.head):
            parser.error("--disposition requires a finding ID and its recorded --head SHA")
        if args.by is not None and not usable_name(args.by):
            parser.error("--by takes a printable name of at most 200 characters")
    elif args.head is not None or args.finding is not None or args.by is not None:
        parser.error("--finding, --head and --by are used with --disposition")
    project, number = outcomes.scope(args.change)
    try:
        state = args.state_dir.expanduser()
        if not args.disposition:
            with outcomes.ledger(state, persist=False) as db:
                report = outcomes.finding_report(db, outcomes.resolve(db, project, number), number)
        elif not (state / outcomes.NAME).exists():
            # A confirmation never creates a ledger: there is nothing to confirm.
            raise ValueError("Unknown finding for this change")
        else:
            # A writing open sets an unsupported ledger aside. Refuse it unchanged instead, as a listing does.
            with outcomes.ledger(state, persist=False):
                pass
            with outcomes.ledger(state, persist=True) as db:
                # Taken once the write lock is held, so the recorded times follow the order rows are added in.
                at = datetime.fromtimestamp(time.time(), timezone.utc).isoformat()
                project = outcomes.resolve(db, project, number)
                outcomes.record_disposition(db, project, number, args.finding, args.head, args.disposition,
                                            args.by if args.by is not None else operator(), at)
                # Read before the ledger commits on leaving, so a failed read records nothing.
                report = {"outcomes": outcomes.summary(db, project, number),
                          "dispositions": outcomes.acceptance(db, project, number)}
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
