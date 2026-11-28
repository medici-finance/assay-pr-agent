"""Run a single project-scoped shepherd worker. Its private journal survives process restarts."""
from contextlib import ExitStack
import argparse
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import httpx

from . import gitlab_tls
from .config import load_config
from .credentials import private_file, validate_token
from .setup import max_input_tokens, state_dir
from .shepherd_forge import Forge, Handoff
from .shepherd_git import Workspace
from .shepherd_queue import ShepherdQueue
from .shepherd_repair import propose


log = logging.getLogger(__name__)


class Worker:
    def __init__(self, queue, forge, directory, workspace, budget, total, attempts):
        self.queue = queue
        self.forge = forge
        self.directory = directory
        self.workspace = workspace
        self.budget = budget
        self.total = total
        self.attempts = attempts

    def authorized(self, job):
        return self.queue.requester(job) in self.forge.project.requesters

    def save(self, job, record):
        path = self.path(job)
        private_file(path, json.dumps(record))

    def path(self, job):
        return self.directory / (hashlib.sha256(json.dumps(job).encode()).hexdigest() + ".json")

    def check(self, job, snapshot):
        if not self.authorized(job):
            raise Handoff("Adoption has stopped or the requester lost access.")
        live = self.forge.snapshot(job[1])
        if live != snapshot:
            raise Handoff("The change or its evidence moved during this operation.")

    def process(self, job):
        path = self.path(job)
        record = json.loads(path.read_text()) if path.exists() else {"started": time.time(), "commits": []}
        snap = None
        try:
            if not self.authorized(job):
                raise Handoff("Adoption has stopped or the requester lost access.")
            snap = self.forge.snapshot(job[1])
            if "branch" not in record:
                record.update(branch=snap.branch, target=snap.target, expected=snap.head)
                self.save(job, record)
            if (snap.branch, snap.target) != (record["branch"], record["target"]):
                raise Handoff("The change was retargeted.")
            if snap.head != record["expected"]:
                if snap.head == record.get("candidate"):
                    record["expected"] = snap.head
                    record["commits"].append(snap.head)
                    record.pop("candidate")
                    self.save(job, record)
                else:
                    raise Handoff("Another writer moved the source branch.")
            if record.get("candidate"):
                raise Handoff("A previous push has an uncertain outcome. Inspect the source branch.")
            if time.time() - record["started"] > 86400:
                raise Handoff("The change has waited 24 hours for complete evidence.")
            if snap.pending:
                return
            self.queue.request_review(job, snap.head)
            review = self.queue.review_result(job, snap.head)
            if review is None:
                return
            if review["head"] != snap.head or review["state"] not in ("reviewed", "empty"):
                raise Handoff("Independent review is incomplete. Inspect its state and remaining budget.")
            with tempfile.TemporaryDirectory(prefix="shepherd-objects-") as directory:
                repo = self.workspace(Path(directory))
                common = repo.fetch(snap)
                if common != snap.base:
                    if record.get("merged"):
                        raise Handoff("The target moved again. A maintainer must reconcile the branches.")
                    record["merged"] = True
                    commit = repo.merge_base_tip(snap)
                    kind = "merge"
                else:
                    evidence = list(snap.evidence) + review["findings"]
                    if not evidence:
                        if snap.human:
                            raise Handoff("A human reviewer has an outstanding decision.")
                        self.check(job, snap)
                        self.finish(job, record, "ready", "Ready for maintainer review.", snap)
                        return
                    blob = json.dumps(evidence, ensure_ascii=True)
                    feedback_key = hashlib.sha256(blob.encode()).hexdigest()
                    if record.get("repaired_feedback") == feedback_key:
                        raise Handoff("The same feedback remains after a repair. A maintainer must review it.")
                    result = propose(Path(directory), base=common, head=snap.head, evidence=blob,
                                     model=os.getenv("REVIEW_MODEL"), max_input_tokens=self.budget,
                                     reserve=lambda n: self.queue.reserve(job, n, token_limit=self.total,
                                                                          attempt_limit=self.attempts))
                    if result.status != "proposed":
                        reason = {"over-budget": "The attempt or token budget is exhausted.",
                                  "needs-human": "The findings require a maintainer's edit.",
                                  "unavailable": "The configured repair provider is unavailable."}
                        raise Handoff(reason[result.status])
                    commit = repo.repair_commit(snap.head, result.patch)
                    kind = "repair"
                    record["repaired_feedback"] = feedback_key
                self.check(job, snap)
                record.update(candidate=commit, kind=kind)
                self.save(job, record)
                repo.push(snap, commit)
                record["expected"] = commit
                record["commits"].append(commit)
                record.pop("candidate")
                self.save(job, record)
                self.queue.request_review(job, commit)
                undo = "git revert " + ("-m 1 " if kind == "merge" else "") + commit
                self.notify(job, f"Pushed {kind} commit `{commit}`. Independent review requested. Undo with `{undo}`.")
        except Handoff as error:
            self.finish(job, record, "blocked", str(error), snap)

    def notify(self, job, message):
        attempts, tokens = self.queue.usage(job)
        try:
            self.forge.notice(job[1], f"Assay PR Shepherd · request {job[2]}\n\n{message}\n\n"
                              f"Repair attempts: {attempts}. Reserved input tokens: {tokens}.")
        except (ValueError, Handoff, httpx.HTTPError):
            log.warning("Could not publish shepherd receipt for %s %s", *job[:2])

    def finish(self, job, record, state, reason, snap):
        record.update(state=state, reason=reason)
        self.save(job, record)
        if self.queue.finish(job, state) and snap is not None:
            self.notify(job, reason + f" Observed head `{snap.head}`.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    directory = Path(os.environ["SHEPHERD_STATE_DIR"])
    queue = ShepherdQueue(directory)
    state = state_dir()
    project = load_config(state)[os.environ["SHEPHERD_PROJECT"]]
    prefix = os.environ["SHEPHERD_BRANCH_PREFIX"]
    if not prefix.endswith("/") or prefix.startswith("/") or prefix == "refs/heads/":
        raise ValueError("Set a nonempty project-specific source branch prefix ending in /")
    required = json.loads(os.getenv("SHEPHERD_REQUIRED_CHECKS", "[]"))
    if not isinstance(required, list) or any(not isinstance(c, str) or not c for c in required):
        raise ValueError("SHEPHERD_REQUIRED_CHECKS must be a JSON list of app-ID/check names")
    budget = max_input_tokens(state)
    total = int(os.getenv("SHEPHERD_MAX_INPUT_TOKENS", budget * 5))
    attempts = int(os.getenv("SHEPHERD_MAX_ATTEMPTS", "2"))
    if not 0 < attempts <= 5 or not 0 < total < 2**63:
        raise ValueError("Use a positive token ceiling and one to five repair attempts")
    token_path = Path(os.environ["SHEPHERD_TOKEN_FILE"])
    token = validate_token(token_path.read_text().strip())
    with ExitStack() as stack:
        lock = stack.enter_context((directory / (hashlib.sha256(project.key.encode()).hexdigest()+".worker")).open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        url = project.url + ".git"
        ca = None
        verify = True
        if project.provider == "gitlab" and os.getenv("SHEPHERD_TLS_DIR"):
            trust = Path(os.environ["SHEPHERD_TLS_DIR"])
            verify = gitlab_tls.context(trust)
            bundle = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            for name in gitlab_tls.NAMES.values():
                if (trust / name).exists():
                    shutil.copyfile(trust / name, bundle / name)
            base = project.url.removesuffix("/" + project.slug)
            relay = stack.enter_context(gitlab_tls.transport(base, bundle))
            if relay:
                from urllib.parse import urlsplit
                url = relay["REVIEW_GITLAB_LOCAL_ORIGIN"] + urlsplit(url).path
                ca = relay["REVIEW_GITLAB_LOCAL_CA"]
        forge = Forge(project, token, verify, prefix, set(required))
        stack.callback(forge.client.close)
        worker = Worker(queue, forge, directory, lambda path: Workspace(path, url, token, forge.github, ca),
                        budget, total, attempts)
        while True:
            for job in queue.active():
                if job[0] == project.key:
                    try:
                        worker.process(job)
                    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, OSError, subprocess.TimeoutExpired) as err:
                        # The API's diagnostics may carry private evidence. Store only the failure class.
                        record_path = worker.path(job)
                        record = json.loads(record_path.read_text()) if record_path.exists() else {}
                        worker.finish(job, record, "blocked", f"Worker could not verify the operation ({type(err).__name__}).", None)
            if args.once:
                break
            time.sleep(max(1, int(os.getenv("REVIEW_POLL_SECONDS", "120"))))


if __name__ == "__main__":
    main()
