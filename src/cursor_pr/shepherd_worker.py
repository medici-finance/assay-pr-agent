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
import sqlite3
import subprocess
import tempfile
import time

import httpx

from . import gitlab_tls
from .config import load_config
from .credentials import private_file, validate_token
from .setup import max_input_tokens, state_dir
from .shepherd_evidence import FIELDS, complete_review, corroborated
from .shepherd_forge import Forge, Handoff
from .shepherd_git import Workspace
from .shepherd_queue import ShepherdQueue
from .shepherd_repair import eligible, propose
from .shepherd_settings import SettingsUnavailable, ensure_current, locked_settings, read_settings


log = logging.getLogger(__name__)


class Worker:
    def __init__(self, queue, forge, directory, workspace, budget, total, attempts, paths):
        self.queue = queue
        self.forge = forge
        self.directory = directory
        self.workspace = workspace
        self.budget = budget
        self.total = total
        self.attempts = attempts
        self.paths = paths
        self.settings = None

    def authorized(self, job):
        actor = self.queue.requester(job)
        ensure_current(self.settings)
        return actor in self.forge.project.requesters and (self.settings is None or self.settings.permits(actor))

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
        self.settings = read_settings()
        limits = self.budget, self.total, self.attempts
        budget, total, attempts = self.settings.limits(*limits) if self.settings else limits
        path = self.path(job)
        record = json.loads(path.read_text()) if path.exists() else {"started": time.time(), "commits": []}
        if not isinstance(record, dict):
            raise ValueError("Invalid shepherd journal")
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
                    self.landed(job, record, snap.head)
                elif snap.head == record.get("previous") and record.get("stale_reads", 0) < 3:
                    # The forge can briefly report the head this worker just replaced.
                    record["stale_reads"] = record.get("stale_reads", 0) + 1
                    self.save(job, record)
                    return
                else:
                    raise Handoff("Another writer moved the source branch.")
            elif "previous" in record or "stale_reads" in record:
                # The forge has confirmed the push: a later return to the old head is a human's.
                record.pop("previous", None)
                record.pop("stale_reads", None)
                self.save(job, record)
            if record.get("candidate") and not self.queue.admitted(job, record["candidate"]):
                # The worker stopped after saving the candidate but before admission committed,
                # so no push started. Resume from the journal as it was before the candidate.
                record = record.get("unprepared") or {k: v for k, v in record.items() if k not in ("candidate", "kind")}
                self.save(job, record)
            if record.get("candidate"):
                raise Handoff("A previous push has an uncertain outcome. Inspect the source branch.")
            if time.time() - record["started"] > 86400:
                raise Handoff("The change has waited 24 hours for complete evidence.")
            if snap.human:
                raise Handoff("A human reviewer has an outstanding decision.")
            same_base = record.get("current") == [snap.head, snap.base]
            if same_base:
                if snap.pending:
                    return
                self.queue.request_review(job, snap.head)
                if self.queue.review_result(job, snap.head) is None:
                    return
            if snap.pending:
                # Neither a merge nor a repair replaces a head whose required CI has not finished.
                return
            with tempfile.TemporaryDirectory(prefix="shepherd-objects-") as directory:
                repo = self.workspace(Path(directory))
                common = repo.fetch(snap)
                if common != snap.base:
                    review = self.queue.review_result(job, snap.head)
                    if review is not None and not complete_review(review, snap.head):
                        raise Handoff("The previous review is incomplete. A maintainer must inspect it before source synchronization.")
                    if snap.evidence or (review and any(not corroborated(item, snap.head, common)
                                                         for item in review["findings"])):
                        raise Handoff("Known advisory feedback needs a maintainer decision before synchronizing the source branch.")
                    if record.get("merged"):
                        raise Handoff("The target moved again. A maintainer must reconcile the branches.")
                    update = {"merged": True}
                    commit = repo.merge_base_tip(snap)
                    kind = "merge"
                else:
                    if not same_base:
                        record["current"] = [snap.head, snap.base]
                        self.save(job, record)
                    if snap.pending:
                        return
                    self.queue.request_review(job, snap.head)
                    review = self.queue.review_result(job, snap.head)
                    if review is None:
                        return
                    if not complete_review(review, snap.head):
                        raise Handoff("Independent review is incomplete. Inspect its state and remaining budget.")
                    evidence = review["findings"]
                    if snap.evidence or any(not corroborated(item, snap.head, common) for item in evidence):
                        raise Handoff("Unresolved advisory feedback lacks trusted corroboration. A maintainer must inspect it.")
                    if not evidence:
                        self.check(job, snap)
                        self.finish(job, record, "ready", "Ready for maintainer review.", snap)
                        return
                    if not any(item["path"] in self.paths and eligible(item["path"]) for item in evidence):
                        raise Handoff("Corroborated findings are outside the permitted repair paths.")
                    blob = json.dumps(evidence, ensure_ascii=True)
                    # Provenance is tied to each head. Keep it out of the repeat identity so the
                    # same unresolved finding after our push does not acquire another attempt.
                    feedback_keys = [hashlib.sha256(json.dumps({field: item[field] for field in FIELDS},
                                                              sort_keys=True).encode()).hexdigest()
                                     for item in evidence]
                    if set(record.get("repaired_feedback", [])).intersection(feedback_keys):
                        raise Handoff("Remaining feedback matches a previous repair. A maintainer must check the unresolved cause.")
                    def reserve(tokens):
                        # Hold the revision lock through the debit, as push admission does, so a
                        # lower cap accepted meanwhile cannot be bypassed by this reservation.
                        with locked_settings() as current:
                            if current != self.settings:
                                raise SettingsUnavailable("Shepherd settings changed before the reservation")
                            actor = self.queue.requester(job)
                            if actor not in self.forge.project.requesters or (
                                    current is not None and not current.permits(actor)):
                                return False
                            return self.queue.reserve(job, tokens, token_limit=total, attempt_limit=attempts)

                    self.check(job, snap)
                    result = propose(Path(directory), base=common, head=snap.head, evidence=blob,
                                     model=os.getenv("REVIEW_MODEL"), max_input_tokens=budget, allowed_paths=self.paths,
                                     reserve=reserve)
                    if result.status != "proposed":
                        reason = {"over-budget": "The attempt or token budget is exhausted.",
                                  "needs-human": "The findings require a maintainer's edit.",
                                  "unavailable": "The configured repair provider is unavailable."}
                        raise Handoff(reason[result.status])
                    commit = repo.repair_commit(snap.head, result.patch)
                    kind = "repair"
                    update = {"repaired_feedback": feedback_keys}
                self.check(job, snap)
                prepared = dict(record, candidate=commit, kind=kind, unprepared=record, **update)
                self.save(job, prepared)
                try:
                    with locked_settings() as current:
                        if current != self.settings:
                            raise SettingsUnavailable("Shepherd settings changed before push admission")
                        admitted = self.queue.admit_push(job, snap.head, commit)
                except (SettingsUnavailable, sqlite3.Error):
                    # Nothing has been admitted. Restore the earlier journal so a later
                    # authorized attempt can proceed, whether the revision changed or the
                    # handoff was busy. Its inference debit stays in the ledger.
                    self.save(job, record)
                    raise
                record = prepared
                if not admitted:
                    raise Handoff("The push was canceled or already admitted.")
                # Admission is the final authorization boundary. Once admitted, finish the push
                # so a subsequent revision cannot strand an unattempted candidate in the journal.
                try:
                    repo.push(snap, commit)
                except (Handoff, OSError, subprocess.TimeoutExpired):
                    # A lost acknowledgement is indistinguishable from a successful write.
                    # Keep the job active so the next poll can reconcile its durable candidate.
                    return
                self.landed(job, record, commit)
        except Handoff as error:
            self.finish(job, record, "blocked", str(error), snap)

    def landed(self, job, record, commit):
        kind = record["kind"]
        undo = "git revert " + ("-m 1 " if kind == "merge" else "") + commit
        self.queue.request_review(job, commit)
        disposition = ("Readiness requires an independent review of this commit."
                       if self.queue.requester(job) is not None else "Adoption ended.")
        self.notify(job, f"Pushed {kind} commit `{commit}`. {disposition} Undo with `{undo}`.")
        record.update(previous=record["expected"], expected=commit, undo=undo)
        record.pop("stale_reads", None)
        record["commits"].append(commit)
        record.pop("candidate")
        record.pop("unprepared", None)
        self.save(job, record)
        self.queue.settle_push(job, commit)

    def reconcile_inactive(self):
        project = self.forge.project.key
        for number, comment, candidate in self.queue.inactive_pushes(project):
            job = project, number, comment
            try:
                record = json.loads(self.path(job).read_text())
                if not isinstance(record, dict):
                    raise ValueError("Invalid shepherd journal")
                if record.get("recheck_after", 0) > time.time():
                    continue
                tip = self.forge.last_change_head(number)
                if self.forge.contains_commit(tip, candidate):
                    if record.get("candidate") == candidate:
                        self.landed(job, record, candidate)
                else:
                    record["unconfirmed_push"] = candidate
                    record["negative_reads"] = record.get("negative_reads", 0) + 1
                    record["recheck_after"] = time.time() + 60
                    self.save(job, record)
                    if record["negative_reads"] < 3:
                        continue
                self.queue.settle_push(job, candidate)
            except (Handoff, httpx.HTTPError, ValueError, TypeError, KeyError, OSError, sqlite3.Error):
                log.warning("Could not reconcile inactive shepherd push on %s %s", project, number)

    def notify(self, job, message):
        try:
            attempts, tokens = self.queue.usage(job)
            self.forge.notice(job[1], f"Assay PR Shepherd · request {job[2]}\n\n{message}\n\n"
                              f"Repair attempts: {attempts}. Reserved input tokens: {tokens}.")
        except (ValueError, KeyError, TypeError, Handoff, httpx.HTTPError, sqlite3.Error):
            log.warning("Could not publish shepherd receipt for %s %s", *job[:2])

    def finish(self, job, record, state, reason, snap):
        if self.queue.finish(job, state, reason=reason):
            record.update(state=state, reason=reason)
            try:
                self.save(job, record)
            except OSError:
                # The terminal state is already in the ledger; still tell the change.
                log.warning("Could not record the terminal state in the journal for %s %s", *job[:2])
            self.notify(job, reason + (f" Observed head `{snap.head}`." if snap is not None else ""))

    def run_job(self, job):
        try:
            self.process(job)
        except SettingsUnavailable as err:
            log.warning("Deferring shepherd job %s %s: %s", *job[:2], err)
        except sqlite3.Error as err:
            # The poller can hold the shared handoff past the connection timeout. The job stays
            # active and its journal says where to resume, so retry it on a later cycle.
            log.warning("Shepherd handoff for %s %s is busy (%s); will retry", *job[:2], type(err).__name__)
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, OSError, subprocess.TimeoutExpired) as err:
            log.warning("Shepherd handoff for %s %s (%s)", *job[:2], type(err).__name__)
            try:
                record = json.loads(self.path(job).read_text())
                if not isinstance(record, dict):
                    record = {}
            except (OSError, ValueError):
                record = {}
            try:
                self.finish(job, record, "blocked", f"Worker could not verify the operation ({type(err).__name__}).", None)
            except sqlite3.Error:
                log.warning("Shepherd handoff for %s %s is busy; the job is retried next cycle", *job[:2])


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
    paths = json.loads(os.getenv("SHEPHERD_REPAIR_PATHS", "[]"))
    if not isinstance(paths, list) or any(not isinstance(path, str) or not path for path in paths):
        raise ValueError("SHEPHERD_REPAIR_PATHS must be a JSON list of approved source paths")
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
                        budget, total, attempts, frozenset(paths))
        while True:
            try:
                worker.reconcile_inactive()
                for job in queue.active():
                    if job[0] == project.key:
                        worker.run_job(job)
            except sqlite3.Error:
                # A busy shared handoff is retried on the next cycle rather than ending the worker.
                log.warning("Shepherd handoff is busy; will retry")
            if args.once:
                break
            time.sleep(max(1, int(os.getenv("REVIEW_POLL_SECONDS", "120"))))


if __name__ == "__main__":
    main()
