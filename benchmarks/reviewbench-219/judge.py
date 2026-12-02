"""Hold the per-run matcher lock until Node and every judge it started have exited."""
import argparse
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import time


def stop_group(group, grace=10.0):
    """Terminate a process group, then kill what is left, and wait until it is empty."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, grace)):
        try:
            os.killpg(group, sig)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            try:
                os.killpg(group, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
    raise RuntimeError(f"judge process group {group} did not exit")


def interrupted(signum, _frame):
    raise SystemExit(128 + signum)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--first", action="store_true")
    parser.add_argument("--follow", action="store_true")
    args = parser.parse_args()
    root = args.run.resolve()
    with (root / "judge.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, "a matching judge is already using this run directory\n")
        command = ["node", "--import", "tsx", "grounded-local.ts", str(root)]
        if args.first:
            command.append("--first")
        if args.follow:
            command.append("--follow")
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(sig, interrupted)
        # Node and its Python judge children share a new process group. When Node stops for any
        # reason, including a kill aimed at Node alone, the whole group is stopped before the lock
        # is released, so no orphaned judge call spends subscription usage without a receipt.
        child = subprocess.Popen(command, cwd=root / "judge-source", pass_fds=(lock.fileno(),),
                                 env=dict(os.environ, ASSAY_MATCH_LOCK_FD=str(lock.fileno())),
                                 start_new_session=True)
        try:
            code = child.wait()
        finally:
            try:
                stop_group(child.pid)
            finally:
                child.wait()
    raise SystemExit(code if code >= 0 else 128 - code)


if __name__ == "__main__":
    main()
