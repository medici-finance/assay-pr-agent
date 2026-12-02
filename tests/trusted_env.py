"""Keep a developer's own trusted list out of the tests: no REVIEW_TRUSTED_* variable, and the
checkout's .env never read. Tests that need a list set one themselves."""
import os
from pathlib import Path
from unittest.mock import patch

from cursor_pr import trusted


def isolate(case, directory):
    """For one test: no list configured, whatever the environment or the checkout's .env says."""
    env = patch.dict(os.environ)
    env.start()
    case.addCleanup(env.stop)
    for name in (trusted.NAME, trusted.FILE, trusted.LOOPS):
        os.environ.pop(name, None)
    # A missing default file means no list; a named file that is missing would mean nobody trusted.
    default = patch("cursor_pr.trusted.DEFAULT_FILE", Path(directory) / "no-trusted-list.env")
    default.start()
    case.addCleanup(default.stop)
    # No marker armed by another test's poller start.
    armed = patch.dict("cursor_pr.trusted._armed", {"marker": None})
    armed.start()
    case.addCleanup(armed.stop)
