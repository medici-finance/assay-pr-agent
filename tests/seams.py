"""Seams the split of cli.py (#321) left in two or more modules.

Code that moved out of cli.py calls its dependencies by its own module's name, so a mock patched
onto `cli` alone no longer reaches those calls. `seam` puts one mock on cli and on every module
named: a test keeps intercepting each call, in the order the code makes them, and sees them together."""
import contextlib
from contextlib import contextmanager
from unittest.mock import patch

from cursor_pr import cli


@contextmanager
def seam(name, *modules, **options):
    """Patch `name` on cli and on each of `modules` with one mock made as `patch.object` makes it."""
    with patch.object(cli, name, **options) as mock:
        with contextlib.ExitStack() as held:
            for module in modules:
                held.enter_context(patch.object(module, name, mock))
            yield mock
