"""Hold the per-run matcher lock until Node exits, including after an interruption."""
import argparse
import fcntl
import os
from pathlib import Path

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
    os.set_inheritable(lock.fileno(), True)
    os.environ["ASSAY_MATCH_LOCK_FD"] = str(lock.fileno())
    os.chdir(root / "judge-source")
    command = ["node", "--import", "tsx", "grounded-local.ts", str(root)]
    if args.first:
        command.append("--first")
    if args.follow:
        command.append("--follow")
    os.execvp(command[0], command)
