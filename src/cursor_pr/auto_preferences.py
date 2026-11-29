"""Per-change automatic review preferences and their project policy ceiling."""
from dataclasses import replace

COMMANDS = {"/review subscribe": "auto-subscribe", "/review unsubscribe": "auto-unsubscribe",
            "/review status": "auto-status"}
KINDS = frozenset(COMMANDS.values())
RECEIPT_HEADING = "Automatic review setting · request "

SCHEMA = """CREATE TABLE IF NOT EXISTS automatic_review_preferences (
    project TEXT NOT NULL, number INTEGER NOT NULL, preference TEXT NOT NULL,
    actor INTEGER NOT NULL, created REAL NOT NULL, comment INTEGER NOT NULL,
    PRIMARY KEY(project, number))"""


def permitted(project):
    policy = project.auto_review
    return bool(policy.contributors and policy.target_branches)


def read(db, project, number):
    return db.execute("""SELECT preference, actor FROM automatic_review_preferences
                         WHERE project=? AND number=?""", (project.key, number)).fetchone()


def effective(project, preference):
    if not permitted(project) or (preference and preference[0] == "stopped"):
        return "manual"
    if project.auto_review.mode != "manual":
        return project.auto_review.mode
    if preference and preference[0] == "subscribed" and preference[1] in project.requesters:
        return "on-push"
    return "manual"


def as_project(project, mode):
    return project if project.auto_review.mode == mode else replace(
        project, auto_review=replace(project.auto_review, mode=mode))
