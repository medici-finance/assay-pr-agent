"""List tracked findings and record an operator's confirmed disposition."""
import argparse
import json
import re
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit

from . import outcomes
from .setup import state_dir
from .source import valid_sha


def change_url(value):
    try:
        url = urlsplit(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use the canonical GitHub pull request or GitLab merge request URL") from exc
    if (url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment
            or not re.fullmatch(r"/[^/]+(?:/[^/]+)+/(?:pull|-/merge_requests)/[1-9][0-9]{0,18}", url.path)
            or int(url.path.rsplit("/", 1)[-1]) > 2**63 - 1):
        raise argparse.ArgumentTypeError("Use the canonical GitHub pull request or GitLab merge request URL")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=state_dir(), help="The reviewer's state directory")
    parser.add_argument("--change", type=change_url, required=True, help="The canonical pull or merge request URL")
    parser.add_argument("--finding", help="A finding ID from the listing")
    parser.add_argument("--head", help="The latest recorded head from the listing")
    parser.add_argument("--disposition", choices=("fixed", "dismissed", "pending"))
    args = parser.parse_args(argv)
    if args.disposition:
        if not args.finding or not re.fullmatch(r"[0-9a-f]{24}", args.finding) or not valid_sha(args.head):
            parser.error("--disposition requires a finding ID and its recorded --head SHA")
    elif args.head is not None or args.finding is not None:
        parser.error("--finding and --head are used with --disposition")
    try:
        state = args.state_dir.expanduser()
        if args.disposition:
            result = outcomes.record_disposition(state, args.change, args.finding, args.head, args.disposition)
            report = {"outcomes": result}
        else:
            report = outcomes.disposition_report(state, args.change)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
