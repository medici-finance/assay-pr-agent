"""Run a single project-scoped shepherd worker. Its private journal survives process restarts."""
from contextlib import ExitStack
from dataclasses import replace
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

from . import buildinfo, failures, gitlab_tls, providers, receipt, shepherd_behavior
from .setting_references import repeated_notice, resolved_groups
from .config import MAX_INTERVAL_SECONDS, MAX_TOKENS, environment_integer, load_config
from .credentials import private_directory, durable_private_file, validate_token
from .setup import max_input_tokens, saved_integer, state_dir
from .shepherd_evidence import FIELDS, complete_review, corroborated, open_policy_findings
from .shepherd_forge import Budget, Forge, Handoff
from .shepherd_git import Workspace
from .shepherd_journal import journal_name, parse_journal
from .shepherd_client import NotGranted, RECOVERY_RECEIPTS, RemoteQueue, Unavailable
from .shepherd_repair import MAX_DIFF, eligible, propose
from .shepherd_recheck import GuidanceMoved, check_once, missing_check, positive
from .source import valid_sha
from .shepherd_settings import SettingsUnavailable, ensure_current, locked_settings, read_settings


log = logging.getLogger(__name__)



def repair_agent(commit, result):
    """What the repair notice names: the agent version, the provider and the model(s) that proposed `commit`."""
    models = result.models if isinstance(getattr(result, "models", None), tuple) else ()
    names = [name for name in models if isinstance(name, str) and name]
    configured = providers.public_model(os.getenv("REVIEW_MODEL") or "") or ""
    if not names and configured and configured.lower() != "auto":
        names = [configured]
    return {"commit": commit, "agent_version": buildinfo.version(), "provider": providers.provider(),
            **receipt.models_record(names or [None])}


def repair_attribution(record, commit, kind):
    """The notice's last line for a pushed repair whose proposal the journal recorded, else None."""
    agent = record.get("repair_agent")
    if kind != "repair" or not isinstance(agent, dict) or agent.get("commit") != commit:
        return None
    return receipt.attribution(agent, lead="Repair proposed by")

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

    def authorized_actor(self, job):
        actor = self.queue.requester(job)
        ensure_current(self.settings)
        if actor in self.forge.project.requesters and (self.settings is None or self.settings.permits(actor)):
            return actor
        return None

    def save(self, job, record):
        durable_private_file(self.path(job), json.dumps(record))

    def read_journal(self, job):
        return parse_journal(self.path(job).read_bytes())

    def path(self, job):
        return self.directory / journal_name(job)

    def check(self, job, snapshot, deadline=None):
        if self.authorized_actor(job) is None:
            raise Handoff("Adoption has stopped or the requester lost access.")
        live = self.forge.snapshot(job[1]) if deadline is None else self.forge.snapshot(job[1], targeted_deadline=deadline)
        if replace(live, behavior=(), behavior_status="") != replace(snapshot, behavior=(), behavior_status=""):
            raise Handoff("The change or its evidence moved during this operation.")
        return live

    def process(self, job):
        self.settings = read_settings()
        if isinstance(self.queue, RemoteQueue):
            self.queue.bind_settings(self.settings)
        limits = self.budget, self.total, self.attempts
        budget, total, attempts = self.settings.limits(*limits) if self.settings else limits
        try:
            record = self.read_journal(job)
        except FileNotFoundError:
            record = {"started": time.time(), "commits": []}
        snap = None
        try:
            actor = self.authorized_actor(job)
            if actor is None:
                raise Handoff("Adoption has stopped or the requester lost access.")
            if record.get("proposal") and not record.get("candidate"):
                proposal = record["proposal"]
                raise Handoff(f"Repair inference completed for head `{proposal['head']}` before admission. "
                              f"The validated patch and its base are in the private worker journal "
                              f"`{self.path(job).name}` under `proposal`. Check the current policy and head before using it.")
            snap = self.forge.snapshot(job[1])
            if "branch" not in record:
                record.update(branch=snap.branch, target=snap.target, expected=snap.head,
                              adoption={"source": "authorized-human", "actor": actor, "comment": job[2]})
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
            if record.get("awaiting_admission") and record.get("candidate"):
                raise Handoff("Push admission was interrupted. This worker did not send the candidate. Inspect the ledger before readopting.")
            if (not isinstance(self.queue, RemoteQueue) and record.get("candidate")
                    and not self.queue.admitted(job, record["candidate"])):
                # The worker stopped after saving the candidate but before admission committed,
                # so no push started. Resume from the journal as it was before the candidate.
                record = record.get("unprepared") or {k: v for k, v in record.items() if k not in ("candidate", "kind")}
                self.save(job, record)
            if record.get("candidate"):
                raise Handoff("A previous push has an uncertain outcome. Inspect the source branch.")
            if record.get("inference_head"):
                raise Handoff("Repair reservation or inference was interrupted. Inspect the retained debit before readopting.")
            if time.time() - record["started"] > 86400:
                raise Handoff("The change has waited 24 hours for complete evidence.")
            if snap.human:
                raise Handoff("A human reviewer has an outstanding decision.")
            if self.settings is not None and isinstance(self.queue, RemoteQueue):
                obligation = missing_check(snap)
                if obligation is not None:
                    try:
                        self.queue.hold_check(job, obligation)
                    except Unavailable:
                        pass  # An older ledger or interrupted request does not change active CI waiting.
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
                    if open_policy_findings(review):
                        raise Handoff("The review reported a review-policy finding. A maintainer must decide it.")
                    groups = review.get("setting_groups", ())
                    known_groups = set(record.get("repaired_setting_groups", ()))
                    if repeated := [group for group in groups if group["id"] in known_groups]:
                        self.check(job, snap)
                        record["remaining_setting_groups"] = repeated
                        raise Handoff(repeated_notice(repeated))
                    evidence = review["findings"]
                    if snap.evidence or any(not corroborated(item, snap.head, common) for item in evidence):
                        raise Handoff("Unresolved advisory feedback lacks trusted corroboration. A maintainer must inspect it.")
                    if not evidence:
                        verified = self.check(job, snap)
                        self.finish(job, record, "ready", "Ready for maintainer review.", verified)
                        return
                    trigger_paths = {item["path"] for item in evidence if item["path"] in self.paths
                                     and eligible(item["path"])}
                    if not trigger_paths:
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
                        if isinstance(self.queue, RemoteQueue):
                            # The handoff server checks the revision inside its own admission lock.
                            if self.authorized_actor(job) is None:
                                return False
                            record["inference_head"] = snap.head
                            self.save(job, record)
                            try:
                                return self.queue.reserve(job, tokens, head=snap.head, token_limit=total, attempt_limit=attempts)
                            except NotGranted:
                                # The first request was rejected before any debit or provider invocation.
                                record.pop("inference_head", None)
                                self.save(job, record)
                                raise
                        # Hold the revision lock through the debit, as push admission does, so a
                        # lower cap accepted meanwhile cannot be bypassed by this reservation.
                        with locked_settings() as current:
                            if current != self.settings:
                                raise SettingsUnavailable("Shepherd settings changed before the reservation")
                            actor = self.queue.requester(job)
                            if actor not in self.forge.project.requesters or (
                                    current is not None and not current.permits(actor)):
                                return False
                            return self.queue.reserve(job, tokens, head=snap.head, token_limit=total, attempt_limit=attempts)

                    self.check(job, snap)
                    result = propose(Path(directory), base=common, head=snap.head, evidence=blob,
                                     model=os.getenv("REVIEW_MODEL"), max_input_tokens=budget, allowed_paths=self.paths,
                                     reserve=reserve, trigger_paths=trigger_paths)
                    if result.status != "proposed":
                        reason = {"over-budget": "The attempt or token budget is exhausted.",
                                  "needs-human": "The findings require a maintainer's edit.",
                                  "unavailable": "The configured repair provider is unavailable."}
                        if result.status == "unavailable":
                            # The cause in fixed words on the change; its detail only in this log.
                            category, detail = result.failure
                            failures.report(category, log, provider=os.getenv("REVIEW_PROVIDER", "cursor"),
                                            forge=self.forge.project.provider,
                                            change=f"{self.forge.project.slug}#{job[1]}", detail=detail,
                                            subject="repair failed")
                            if cause := failures.sentence(category):
                                raise Handoff(reason["unavailable"] + " " + cause)
                        raise Handoff(reason[result.status])
                    if isinstance(self.queue, RemoteQueue):
                        if not isinstance(result.patch, bytes) or not 0 < len(result.patch) <= MAX_DIFF:
                            raise Handoff("The repair provider did not return a bounded patch.")
                        record["proposal"] = {"head": snap.head, "base": common, "patch": result.patch.decode("utf-8"),
                                              "policy": self.queue.revision,
                                              "evidence_sha256": hashlib.sha256(blob.encode()).hexdigest()}
                        record.pop("inference_head", None)
                        self.save(job, record)
                    commit = repo.repair_commit(snap.head, result.patch)
                    if self.forge.targeted and any(shepherd_behavior.protected(path, self.forge.targeted_paths)
                                                   for path in repo.changed_paths(snap.head, commit)):
                        # The evidence would no longer be independent of the change it judges.
                        raise Handoff("The repair changes a file that defines a targeted check. "
                                      "A maintainer must make this edit.")
                    kind = "repair"
                    resolved = resolved_groups(groups, repo.repo, snap.head, commit, result.path)
                    update = {"repaired_feedback": feedback_keys,
                              "repaired_setting_groups": sorted(known_groups | resolved),
                              "repair_agent": repair_agent(commit, result)}
                # Each parent read has its own bounded budget, which starts after its required reads.
                parent_deadline = Budget(Forge.TARGETED_SECONDS) if self.forge.targeted else None
                verified = self.check(job, snap, parent_deadline)
                earlier = record.get("behavior_parent")
                keep = bool(earlier) and earlier["candidate"] == verified.head and earlier["base"] == verified.base
                if kind == "repair" and self.forge.targeted and not keep and verified.behavior_status == "pending":
                    # The parent is never read again once the candidate is pushed: give its results one more read,
                    # once, with a fresh budget, since the first usually went pending by spending its own.
                    verified = self.check(job, snap, Budget(Forge.TARGETED_SECONDS))
                if kind == "repair" and self.forge.targeted:
                    if keep:
                        # A further repair of our own candidate keeps the original parent as the baseline.
                        update["behavior_parent"] = dict(earlier, candidate=commit)
                    else:
                        update["behavior_parent"] = {"head": verified.head, "base": verified.base,
                                                     "candidate": commit, "checks": list(verified.behavior),
                                                     "status": verified.behavior_status}
                prepared = dict(record, candidate=commit, kind=kind, unprepared=record, **update)
                prepared.pop("inference_head", None)
                if isinstance(self.queue, RemoteQueue):
                    prepared["awaiting_admission"] = True
                self.save(job, prepared)
                try:
                    with locked_settings() as current:
                        if current != self.settings:
                            raise SettingsUnavailable("Shepherd settings changed before push admission")
                        admitted = self.queue.admit_push(job, snap.head, commit, kind=kind)
                except (SettingsUnavailable, NotGranted, sqlite3.Error):
                    # Nothing has been admitted. Restore the earlier journal so a later
                    # authorized attempt can proceed, whether the revision changed or the
                    # handoff was busy. Its inference debit stays in the ledger.
                    self.save(job, record)
                    raise
                record = prepared
                if not admitted:
                    raise Handoff("The push was canceled or already admitted.")
                if record.pop("awaiting_admission", False):
                    self.save(job, record)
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

    def remember_push(self, job, record, commit, kind):
        commits = record.setdefault("commits", [])
        if commit not in commits:
            commits.append(commit)
        if record.get("candidate") == commit:
            # The replaced head is remembered until the forge confirms the push (see process).
            record.update(previous=record.get("expected"), expected=commit,
                          undo="git revert " + ("-m 1 " if kind == "merge" else "") + commit)
            record.pop("stale_reads", None)
            record.pop("candidate")
            record.pop("unprepared", None)
            record.pop("awaiting_admission", None)
            record.pop("proposal", None)
        self.save(job, record)

    def landed(self, job, record, commit):
        kind = record["kind"]
        if isinstance(self.queue, RemoteQueue):
            if not self.queue.landed(job, commit):
                raise Handoff("The landed commit has no matching admission in the ledger.")
            self.remember_push(job, record, commit, kind)
            self.deliver_receipts()
            return
        undo = "git revert " + ("-m 1 " if kind == "merge" else "") + commit
        self.queue.request_review(job, commit)
        disposition = ("Readiness requires an independent review of this commit."
                       if self.queue.requester(job) is not None else "Adoption ended.")
        self.queue.settle_push(job, commit)
        self.remember_push(job, record, commit, kind)
        self.notify(job, f"Pushed {kind} commit `{commit}`. {disposition} Undo with `{undo}`.",
                    footer=repair_attribution(record, commit, kind))

    def observation_path(self, job, candidate):
        project = hashlib.sha256(job[0].encode()).hexdigest()
        return self.directory / f"probe-{project}-{job[1]}-{job[2]}-{candidate}.pending"

    def report_observation(self, path):
        # This retries only the ledger acknowledgement. The observed tip and ancestry
        # result were synced before the first request; replay never reads the forge.
        try:
            observation = json.loads(path.read_text())
            job = self.forge.project.key, observation["number"], observation["comment"]
            candidate = observation["candidate"]
            if (path != self.observation_path(job, candidate) or not valid_sha(candidate) or not valid_sha(observation["tip"])
                    or not all(type(n) is int and n > 0 for n in job[1:]) or type(observation["present"]) is not bool
                    or type(observation["reports"]) is not int or not 0 <= observation["reports"] <= 3
                    or observation.get("inconclusive", False) is not False):
                # An inconclusive final probe must never be replayed into a settlement.
                raise ValueError("Invalid private probe observation")
            if observation["reports"] < 3:
                observation["reports"] += 1
                durable_private_file(path, json.dumps(observation))
                try:
                    accepted = (self.queue.landed(job, candidate) if observation["present"]
                                else self.queue.settle_push(job, candidate))
                except Unavailable:
                    accepted = False
                if accepted:
                    path.replace(path.with_suffix(".reported"))
                    return
            if observation["reports"] >= 3:
                path.replace(path.with_suffix(".needs-human"))
                log.warning("Handoff probe acknowledgement needs inspection for %s %s", *job[:2])
        except (ValueError, TypeError, KeyError, RecursionError):
            log.warning("Malformed probe observation needs inspection: %s", path.name)
            try:
                path.replace(path.with_suffix(".needs-human"))
            except OSError:
                log.warning("Could not mark the private observation for inspection")
        except OSError:
            log.warning("Cannot update private probe observation %s", path.name)

    def recheck(self, job):
        """Use the original adoption's one-shot check allowance without opening any repair path."""
        self.queue.bind_settings(read_settings())
        observation = self.queue.take_recheck(job)
        if not observation or "result" in observation:
            return observation
        try:
            result = check_once(self.forge, job[1], observation)
        except GuidanceMoved:
            # The allowance is spent as by an interrupted read, and the command reports unavailable.
            return None
        except (Handoff, httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError):
            result = "unconfirmed"
        return self.queue.complete_recheck(job, result)

    def reconcile_inactive(self):
        project = self.forge.project.key
        remote = isinstance(self.queue, RemoteQueue)
        if remote:
            prefix = hashlib.sha256(project.encode()).hexdigest()
            for path in self.directory.glob(f"probe-{prefix}-*.pending"):
                self.report_observation(path)
        for number, comment, candidate in self.queue.inactive_pushes(project):
            job = project, number, comment
            try:
                probe = 0
                if remote:
                    path = self.observation_path(job, candidate)
                    if path.exists() or path.with_suffix(".needs-human").exists():
                        continue
                    # The ledger numbers its reserved probes: a probe whose forge read failed is
                    # still spent, and the last permitted one must leave an observation.
                    probe = self.queue.reserve_probe(job, candidate)
                    if not probe:
                        continue
                record = self.read_journal(job)
                if not isinstance(self.queue, RemoteQueue) and record.get("recheck_after", 0) > time.time():
                    continue
                tip = self.forge.last_change_head(number)
                present = self.forge.contains_commit(tip, candidate)
                if not present:
                    record["unconfirmed_push"] = candidate
                    record["negative_reads"] = record.get("negative_reads", 0) + 1
                    record["recheck_after"] = time.time() + 60
                    record["observed_tip"] = tip
                    if not remote or probe < 3:
                        self.save(job, record)
                    if (probe if remote else record["negative_reads"]) < 3:
                        continue
                    if record["negative_reads"] < 3:
                        # The last permitted probe arrived after earlier forge reads failed. Absence
                        # is settled only on three successful negative reads, so keep this one for
                        # the operator instead of reporting it for settlement.
                        durable_private_file(path.with_suffix(".needs-human"), json.dumps({
                            "number": number, "comment": comment, "candidate": candidate, "tip": tip,
                            "present": False, "reports": 0, "inconclusive": True,
                            "negative_reads": record["negative_reads"]}))
                        log.warning("Inconclusive final probe needs inspection for %s %s", project, number)
                        continue
                if remote:
                    durable_private_file(path, json.dumps({"number": number, "comment": comment, "candidate": candidate,
                                                           "tip": tip, "present": present, "reports": 0}))
                    self.report_observation(path)
                else:
                    if present and record.get("candidate") == candidate:
                        self.landed(job, record, candidate)
                    self.queue.settle_push(job, candidate)
            except (Handoff, httpx.HTTPError, ValueError, TypeError, KeyError, OSError, RecursionError, sqlite3.Error):
                log.warning("Could not reconcile inactive shepherd push on %s %s", project, number)

    def notify(self, job, message, *, usage=None, footer=None):
        try:
            attempts, tokens = usage if usage is not None else self.queue.usage(job)
            self.forge.notice(job[1], f"Assay PR Shepherd · request {job[2]}\n\n{message}\n\n"
                              f"Repair attempts: {attempts}. Reserved input tokens: {tokens}."
                              + (f"\n\n{footer}" if footer else ""))
            return True
        except (ValueError, KeyError, TypeError, Handoff, httpx.HTTPError, sqlite3.Error):
            log.warning("Could not publish shepherd receipt for %s %s", *job[:2])
            return False

    def deliver_receipts(self):
        # The ledger outbox survives a lost finish response. Once a post might have reached the
        # forge, leave its delivery uncertain for the operator instead of posting a duplicate.
        for number, comment, state, reason, head in self.queue.pending_receipts():
            job = self.forge.project.key, number, comment
            recovery = state in RECOVERY_RECEIPTS
            footer = None
            if recovery:
                event, message = f"{state}:{head}", reason
            else:
                pushed = state in ("merge", "repair")
                event = head if pushed else "terminal"
                message = reason if pushed or not head else f"{reason} Observed head `{head}`."
                try:
                    try:
                        record = self.read_journal(job)
                    except FileNotFoundError:
                        if pushed:
                            raise
                        record = {}
                    if pushed:
                        self.remember_push(job, record, head, state)
                        footer = repair_attribution(record, head, state)
                    else:
                        record.update(state=state, reason=reason)
                        self.save(job, record)
                except (ValueError, OSError, RecursionError):
                    # The outbox still owns delivery. An unreadable journal is operator evidence.
                    log.warning("Could not record a handoff receipt in the private journal for %s %s", *job[:2])
            usage = self.queue.usage(job)
            if not self.queue.take_receipt(job, event):
                continue
            if recovery and not self.queue.receipt_current(job, event):
                continue
            # Handoff state can still change after the fence while the forge accepts the post.
            if self.notify(job, message, usage=usage, footer=footer):
                self.queue.delivered(job, event)

    def finish(self, job, record, state, reason, snap):
        if self.forge.targeted:
            reason += shepherd_behavior.evidence(record, snap, self.forge.targeted)
        if isinstance(self.queue, RemoteQueue):
            record["diagnosis"] = reason
            try:
                self.save(job, record)
            except OSError as error:
                state = "blocked"
                reason = f"Private worker journal could not be written (errno {error.errno}). Inspect the existing evidence. {reason}"
                log.warning("Could not save terminal diagnosis for %s %s", *job[:2])
            self.queue.finish(job, state, reason=reason, head=snap.head if snap else None)
            self.deliver_receipts()
            return
        if self.queue.finish(job, state, reason=reason, head=snap.head if snap else None):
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
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, OSError, RecursionError, subprocess.TimeoutExpired) as err:
            log.warning("Shepherd handoff for %s %s (%s)", *job[:2], type(err).__name__)
            try:
                record = self.read_journal(job)
            except FileNotFoundError:
                record = {}
            except (OSError, ValueError, RecursionError):
                if isinstance(self.queue, RemoteQueue):
                    if self.queue.requester(job) is None:
                        return
                    self.queue.finish(job, "blocked", reason="Private journal is unreadable. Preserve it for inspection.", head=None)
                    self.deliver_receipts()
                    return
                record = {}
            try:
                self.finish(job, record, "blocked", f"Worker could not verify the operation ({type(err).__name__}).", None)
            except sqlite3.Error:
                log.warning("Shepherd handoff for %s %s is busy; the job is retried next cycle", *job[:2])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--recheck", nargs=2, type=int, metavar=("CHANGE", "ADOPTION"),
                      help="one evidence-only check of the original terminal GitHub adoption")
    args = parser.parse_args()
    if args.recheck and not all(positive(n) for n in args.recheck):
        parser.error("--recheck expects positive GitHub change and adoption comment IDs")
    state = state_dir()
    if not (args.once or args.recheck):
        # Only the continuous loop waits; a single poll or a recheck never reads the interval.
        try:
            interval = saved_integer(state, "REVIEW_POLL_SECONDS", 120, MAX_INTERVAL_SECONDS)
        except ValueError as err:
            parser.exit(2, f"Shepherd configuration: {err}\n")
    directory = private_directory(os.environ["SHEPHERD_STATE_DIR"])
    project = load_config(state)[os.environ["SHEPHERD_PROJECT"]]
    prefix = os.environ["SHEPHERD_BRANCH_PREFIX"]
    if not prefix.endswith("/") or prefix.startswith("/") or prefix == "refs/heads/":
        raise ValueError("Set a nonempty project-specific source branch prefix ending in /")
    required = json.loads(os.getenv("SHEPHERD_REQUIRED_CHECKS", "[]"))
    if not isinstance(required, list) or any(not isinstance(c, str) or not c for c in required):
        raise ValueError("SHEPHERD_REQUIRED_CHECKS must be a JSON list of app-ID/check names")
    targeted = json.loads(os.getenv(shepherd_behavior.CONFIG, "{}"))
    if targeted is None:
        raise ValueError(f"{shepherd_behavior.CONFIG} must be a JSON object")
    budget = max_input_tokens(state)
    total = environment_integer("SHEPHERD_MAX_INPUT_TOKENS", min(budget * 5, MAX_TOKENS), MAX_TOKENS)
    attempts = int(os.getenv("SHEPHERD_MAX_ATTEMPTS", "2"))
    if not 0 < attempts <= 5 or not 0 < total < 2**63:
        raise ValueError("Use a positive token ceiling and one to five repair attempts")
    paths = json.loads(os.getenv("SHEPHERD_REPAIR_PATHS", "[]"))
    if not isinstance(paths, list) or any(not isinstance(path, str) or not path for path in paths):
        raise ValueError("SHEPHERD_REPAIR_PATHS must be a JSON list of approved source paths")
    evidence_paths = shepherd_behavior.evidence_paths_setting(
        os.getenv(shepherd_behavior.PATHS_CONFIG, "[]"), targeted, paths)
    token_path = Path(os.environ["SHEPHERD_TOKEN_FILE"])
    token = validate_token(token_path.read_text().strip())
    with ExitStack() as stack:
        if args.recheck:
            if project.provider != "github" or not (directory / "handoff-holder").is_file():
                parser.error("a recheck requires the original GitHub worker's existing holder")
        else:
            lock = stack.enter_context((directory / (hashlib.sha256(project.key.encode()).hexdigest()+".worker")).open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        queue = RemoteQueue.from_env(project.key, directory, existing=bool(args.recheck))
        stack.callback(queue.client.close)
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
        forge = Forge(project, token, verify, prefix, set(required), targeted=targeted, targeted_paths=evidence_paths,
                      trust_record=directory / (hashlib.sha256(project.key.encode()).hexdigest() + ".gitlab-trust"))
        stack.callback(forge.client.close)
        worker = Worker(queue, forge, directory, lambda path: Workspace(path, url, token, forge.github, ca),
                        budget, total, attempts, frozenset(paths))
        if args.recheck:
            try:
                report = worker.recheck((project.key, *args.recheck))
            except (Unavailable, SettingsUnavailable):
                report = None
            report = report or {"result": "unavailable"}
            print(json.dumps({"project": project.key, "change": args.recheck[0], "adoption": args.recheck[1], **report}))
            return 0 if report["result"] == "passed" else 2
        while True:
            try:
                queue.bind_settings(read_settings())
                worker.reconcile_inactive()
                worker.deliver_receipts()
                for job in queue.active():
                    worker.run_job(job)
            except (Unavailable, SettingsUnavailable):
                log.warning("Shepherd handoff paused until the API and settings are available")
                if args.once:
                    raise
            except sqlite3.Error:
                # A busy shared handoff is retried on the next cycle rather than ending the worker.
                log.warning("Shepherd handoff is busy; will retry")
                if args.once:
                    raise
            if args.once:
                break
            time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
