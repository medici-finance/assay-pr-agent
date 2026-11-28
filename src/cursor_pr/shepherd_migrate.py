"""Split an offline #79 handoff directory into a reviewer ledger and private worker journals."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3


def export(source: Path, destination: Path):
    source = source.resolve(strict=True)
    destination = destination.resolve()
    if source in destination.parents or destination == source:
        raise ValueError("Select a new destination outside the shared directory")
    db_file = source / "shepherd.sqlite3"
    if db_file.is_symlink() or not db_file.is_file():
        raise ValueError("Missing regular shepherd.sqlite3")
    # mkdir is exclusive. Never overwrite a previous export or consume partial output.
    destination.mkdir(mode=0o700)
    try:
        ledger = destination / "reviewer"
        ledger.mkdir(mode=0o700)
        workers = destination / "workers"
        workers.mkdir(mode=0o700)
        with closing(sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True)) as old:
            with closing(sqlite3.connect(ledger / db_file.name)) as db:
                old.backup(db)
                if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("The ledger failed SQLite integrity checks")
                runs = db.execute("""SELECT project, number, comment, status, attempts, tokens,
                    EXISTS (SELECT 1 FROM pushes p WHERE (p.project,p.number,p.comment) =
                      (r.project,r.number,r.comment) AND p.confirmed=0)
                    FROM runs r""").fetchall()
        remaining = set(source.glob("*.json"))
        projects = {}
        copied = 0
        for project, number, comment, status, attempts, tokens, outstanding in runs:
            name = hashlib.sha256(json.dumps([project, number, comment]).encode()).hexdigest() + ".json"
            journal = source / name
            if journal not in remaining:
                if outstanding or (status == "active" and (attempts or tokens)):
                    raise ValueError(f"Missing journal for in-flight or charged adoption {project} {number} {comment}")
                continue
            remaining.remove(journal)
            if journal.is_symlink() or not journal.is_file():
                raise ValueError(f"Expected a regular journal {name}")
            raw = journal.read_bytes()
            if not isinstance(json.loads(raw), dict):
                raise ValueError(f"Invalid journal {name}")
            project_dir = hashlib.sha256(project.encode()).hexdigest()
            directory = workers / project_dir
            directory.mkdir(mode=0o700, exist_ok=True)
            (directory / name).write_bytes(raw)
            projects[project] = project_dir
            copied += 1
        if remaining:
            raise ValueError("Unattributed journal files found. Inspect the source before retrying.")
        return {"adoptions": len(runs), "journals": copied, "project_directories": projects,
                "active_adoptions": sum(row[3] == "active" for row in runs),
                "adoptions_with_unconfirmed_pushes": sum(row[-1] for row in runs)}
    except BaseException:
        shutil.rmtree(destination)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    print(json.dumps(export(args.source, args.destination), indent=2))


if __name__ == "__main__":
    main()
