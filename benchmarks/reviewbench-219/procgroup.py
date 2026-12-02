"""Run a child in its own process group and stop the whole group when it ends or is abandoned.

Model CLIs start helper processes of their own (the npm `codex` launcher runs a native binary).
Killing only the direct child leaves those running, still spending subscription usage and
holding pipes open, so every caller here stops the child's entire process group instead."""
import os
import signal
import subprocess
import threading
import time

_lock = threading.Lock()
_live = set()
_closed = False


def _signal(group, sig):
    """Send sig to the group. False once the group has no members left."""
    try:
        os.killpg(group, sig)
    except ProcessLookupError:
        return False
    except PermissionError:
        # macOS refuses a group that still holds an unreaped zombie; members remain.
        return True
    return True


def stop(child, grace=10.0):
    """Stop the child's process group, SIGTERM then SIGKILL, and reap the child.

    Once the group has been seen empty the child is marked stopped and never signalled again,
    so a repeated stop cannot reach a process that has since reused the ID."""
    with _lock:
        if getattr(child, "_group_stopped", False):
            child.wait()
            return
    group = child.pid
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with _lock:
            gone = getattr(child, "_group_stopped", False) or not _signal(group, sig)
        if gone:
            break
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            child.poll()  # Reap the leader so only live members keep the group in existence.
            with _lock:
                gone = getattr(child, "_group_stopped", False) or not _signal(group, 0)
            if gone:
                break
            time.sleep(0.05)
        if gone:
            break
    else:
        child.wait()
        raise RuntimeError(f"process group {group} did not exit")
    with _lock:
        child._group_stopped = True
    child.wait()


def start(command, **kwargs):
    """Start command as the leader of a new process group, unless stop_all has run."""
    with _lock:
        if _closed:
            raise RuntimeError("shutting down; not starting another process")
        child = subprocess.Popen(command, start_new_session=True, **kwargs)
        _live.add(child)
    return child


def forget(child):
    """Drop a stopped child from the set stop_all covers."""
    with _lock:
        _live.discard(child)


def run(command, timeout=None, grace=10.0, **kwargs):
    """Run command to completion and return its exit code; its whole group is stopped afterwards."""
    child = start(command, **kwargs)
    try:
        return child.wait(timeout)
    finally:
        try:
            stop(child, grace)
        finally:
            forget(child)


def stop_all(grace=10.0):
    """Stop every running group and refuse to start new ones."""
    global _closed
    with _lock:
        _closed = True
        children = list(_live)
    for child in children:
        try:
            stop(child, grace)
        finally:
            forget(child)


def exit_on_signals(signals=(signal.SIGTERM, signal.SIGHUP, signal.SIGINT)):
    """Turn the first of these signals into SystemExit and ignore the rest, so cleanup can finish."""
    def interrupted(signum, _frame):
        for sig in signals:
            signal.signal(sig, signal.SIG_IGN)
        raise SystemExit(128 + signum)
    for sig in signals:
        signal.signal(sig, interrupted)
