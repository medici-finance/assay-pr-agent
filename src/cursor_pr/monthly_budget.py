"""Atomically reserve estimated input tokens before starting a fresh provider call."""
from contextlib import closing
from datetime import datetime, timezone
import os
import sqlite3

from .credentials import INSTALL_ID
from .source import ReviewError

ENV = "REVIEW_MONTHLY_INPUT_TOKENS"
NAME = "monthly-review-budget.sqlite3"
MAX_TOKENS = 2**63 - 1

# Why a call was refused when no limit was reached. Fixed text: `failures` reports it as it is.
INVALID = "Monthly review allowance configuration is invalid"
UNCHECKED = "Monthly review allowance could not be checked"
UNRESERVABLE = "The estimated input size cannot be reserved"
REFUSALS = frozenset({INVALID, UNCHECKED, UNRESERVABLE})


class Denied(ReviewError):
    """The shared allowance did not authorize a new provider call."""


class Exhausted(Denied):
    """An allowance limit was reached before any debit."""


def installation_cap():
    """The installation's monthly limit from the environment, or None when it is not set."""
    value = os.getenv(ENV)
    if value is None:
        return None
    try:
        cap = int(value)
    except ValueError:
        cap = 0
    if not 0 < cap <= MAX_TOKENS:
        raise ValueError(f"{ENV} must be a positive SQLite-sized integer")
    return cap


def limits(project):
    cap = installation_cap()
    allocation = project.monthly_input_tokens
    values = []
    if cap is not None:
        instance = (os.getenv(INSTALL_ID, "default") if project.provider == "github"
                    else project.url.removesuffix("/" + project.slug))
        values.append((f"installation/{project.provider}/{instance}", cap))
    if allocation is not None:
        values.append(("repository/" + project.key, allocation))
    return values


def reserve_project(state, project, tokens):
    try:
        scopes = limits(project)
    except ValueError as err:
        raise Denied(INVALID) from err
    reserve(state, scopes, tokens)


def reserve(state, scopes, tokens):
    """Take both allowances or neither. Interrupted calls retain their reservation."""
    if type(tokens) is not int or not 0 < tokens <= MAX_TOKENS:
        raise Denied(UNRESERVABLE)
    try:
        database = state / NAME
        fd = os.open(database, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(database, timeout=2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            month = datetime.now(timezone.utc).strftime("%Y-%m")
            db.execute("""CREATE TABLE IF NOT EXISTS allowances (
                scope TEXT NOT NULL, month TEXT NOT NULL, reserved INTEGER NOT NULL,
                PRIMARY KEY (scope, month))""")
            for scope, limit in scopes:
                old = db.execute("SELECT reserved FROM allowances WHERE scope=? AND month=?", (scope, month)).fetchone()
                if (old[0] if old else 0) + tokens > limit:
                    name = "Repository" if scope.startswith("repository/") else "Installation"
                    raise Exhausted(f"{name} monthly review input allowance exhausted for {month}")
            db.executemany("""INSERT INTO allowances VALUES (?,?,?)
                ON CONFLICT (scope, month) DO UPDATE SET reserved=reserved+excluded.reserved""",
                           [(scope, month, tokens) for scope, _ in scopes])
    except (OSError, sqlite3.Error) as err:
        raise Denied(UNCHECKED) from err
