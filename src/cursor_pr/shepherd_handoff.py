"""Project-scoped HTTPS service for the reviewer's private shepherd ledger."""
from contextlib import nullcontext
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import ssl
import sys

from .config import DEFAULT_MAX_INPUT_TOKENS, MAX_TOKENS, environment_integer, parse_projects
from .shepherd_client import NOT_COMMITTED, recovery_receipt
from .shepherd_evidence import complete_review, corroborated_review, open_policy_findings
from .shepherd_queue import ShepherdQueue
from .shepherd_recheck import RESULTS, valid_obligation
from .shepherd_settings import locked_settings
from .shepherd_tls_server import Server
from .source import valid_sha

log = logging.getLogger(__name__)
MAX_REQUEST = 8192
STATIC = "static"
VERBS = {
    "active": (), "inactive": (), "claim": (), "usage": (), "reserve": ("head", "tokens", "operation"),
    "request-review": ("head",), "review": ("head",), "admit": ("head", "candidate", "kind", "operation"),
    "receipts": (), "recovery-receipts": (), "take-receipt": ("operation", "event"), "delivered": ("event",),
    "receipt-current": ("operation", "event"), "landed": ("candidate",),
    "settle": ("candidate",), "probe": ("candidate",), "finish": ("status", "reason", "head"),
    "hold-check": ("obligation",), "take-recheck": (), "complete-recheck": ("result",),
}


class Rejected(Exception):
    def __init__(self, status):
        self.status = status


def validate_identities(identities):
    if (not isinstance(identities, dict)
            or any(not isinstance(d, str) or not re.fullmatch(r"[a-f0-9]{64}", d) for d in identities.values())
            or len(set(identities.values())) != len(identities)):
        raise ValueError("Invalid handoff identity mapping")


def authenticate(header, identities):
    if not header.startswith("Bearer "):
        raise Rejected(401)
    token = header[7:]
    if not 32 <= len(token) <= 512 or not token.isascii() or not token.isprintable():
        raise Rejected(401)
    digest = hashlib.sha256(token.encode()).hexdigest()
    validate_identities(identities)
    for project, expected in identities.items():
        if hmac.compare_digest(digest, expected):
            return project
    raise Rejected(401)


def positive(value):
    return type(value) is int and 0 < value < 2**63


class Service:
    def __init__(self, queue, projects, base, total, attempts, settings=None):
        if not all(positive(n) for n in (base, total, attempts)) or attempts > 5:
            raise ValueError("Invalid handoff budget")
        self.queue = queue
        self.projects = projects
        self.site_limits = base, total, attempts
        self.settings = settings

    def handle(self, project, action, body, *, credential=None):
        """credential, when given, re-checks the caller's token against the current identities
        inside the admission transaction, so a token revoked while its request arrived is refused."""
        if action not in VERBS:
            raise Rejected(404)
        listing = action in ("active", "inactive", "receipts", "recovery-receipts")
        fields = {"holder", "revision", *VERBS[action]}
        if not listing:
            fields.update(("number", "comment"))
        if (not isinstance(body, dict) or set(body) != fields
                or not isinstance(body["holder"], str) or not re.fullmatch(r"[0-9a-f]{32}", body["holder"])):
            raise Rejected(400)
        if not listing and not all(positive(body[k]) for k in ("number", "comment")):
            raise Rejected(400)
        if "operation" in body and (not isinstance(body["operation"], str) or not re.fullmatch("[0-9a-f]{32}", body["operation"])):
            raise Rejected(400)
        if ("event" in body and body["event"] != "terminal" and not valid_sha(body["event"])
                and recovery_receipt(body["event"]) is None):
            raise Rejected(400)
        if action == "finish":
            if (body["status"] not in ("ready", "blocked", "failed") or not isinstance(body["reason"], str)
                    or len(body["reason"].encode("utf-8", errors="replace")) > 1024 or (body["status"] == "ready" and not valid_sha(body["head"]))):
                raise Rejected(400)
        for field in ("head", "candidate"):
            if field in body and not (action == "finish" and body[field] is None) and not valid_sha(body[field]):
                raise Rejected(400)
        if action == "hold-check" and not valid_obligation(body["obligation"]):
            raise Rejected(400)
        if action == "complete-recheck" and body["result"] not in RESULTS:
            raise Rejected(400)
        if action == "admit" and body["kind"] not in ("merge", "repair"):
            raise Rejected(400)
        if action == "reserve" and not positive(body["tokens"]):
            raise Rejected(400)
        if project not in self.projects:
            raise Rejected(403)
        # Validate the entire projected revision at the point where we serialize admissions.
        policy = locked_settings() if self.settings is None else nullcontext(self.settings())
        with policy as settings, self.queue.transaction() as q:
            if body["revision"] != (settings.identity if settings else STATIC):
                raise Rejected(409)
            if credential is not None and credential() != project:
                raise Rejected(401)
            q.expire_handoffs()
            holder = body["holder"]
            if action == "receipts":
                return q.pending_receipts(project, holder)
            if action == "recovery-receipts":
                return q.pending_recovery_receipts(project, holder)
            if action == "inactive":
                return q.pending_probes(project, holder)
            if action == "active":
                jobs = []
                for key, number, comment, actor in q.available(project, holder):
                    job = key, number, comment
                    if self.authorized(project, actor, settings):
                        jobs.append(job)
                    else:
                        q.finish(job, "blocked", reason="The adoption was disabled or its requester was revoked.")
                return jobs
            job = project, body["number"], body["comment"]
            actor = q.requester(job)
            if actor is not None and not self.authorized(project, actor, settings):
                q.finish(job, "blocked", reason="The adoption was disabled or its requester was revoked.")
                actor = None
            if action == "claim":
                return actor if actor is not None and q.claim(job, holder) else None
            if not q.owns(job, holder):
                raise Rejected(403)
            fingerprint = json.dumps(body, sort_keys=True)
            if action == "take-receipt":
                return q.grant(job, action, body["operation"], fingerprint, lambda: q.take_receipt(job, body["event"]))
            if action == "delivered":
                return q.set_delivery(job, body["event"], "uncertain", "delivered")
            if action == "receipt-current":
                event = body["event"]
                return q.receipt_current(job, event) and q.grant(
                    job, action, body["operation"], fingerprint,
                    lambda: q.set_delivery(job, event, "claimed", "uncertain"))
            if action == "usage":
                return q.usage(job)
            if action == "probe":
                return q.reserve_probe(job, body["candidate"])
            if action == "landed":
                return q.landed(job, body["candidate"], self.authorized(project, actor, settings))
            if action == "settle":
                return q.settle_absent(job, body["candidate"])
            if action in ("hold-check", "take-recheck", "complete-recheck"):
                configured = self.projects[project]
                if settings is None or configured.provider != "github":
                    return None
                pinned = q.recheck_policy(project, settings.identity)
                if not pinned:
                    return None
                if action == "hold-check":
                    return self.authorized(project, actor, settings) and q.hold_check(
                        job, body["obligation"], settings.identity, pinned)
                return q.recheck(job, configured, settings, pinned, result=body.get("result"))
            if not self.authorized(project, actor, settings):
                return None if action == "review" else False
            head = body["head"]
            base, total, attempts = settings.limits(*self.site_limits) if settings else self.site_limits
            if action == "request-review":
                return q.can_request_head(job, head) and q.request_review(job, head)
            review = q.review_result(job, head) if head else None
            if action == "admit":
                if body["kind"] == "repair" and not corroborated_review(review, head):
                    return False
                spent_attempts, spent_tokens = q.usage(job)
                return spent_attempts <= attempts and spent_tokens <= total and q.grant(
                    job, action, body["operation"], fingerprint,
                    lambda: q.admit_candidate(job, head, body["candidate"], body["kind"]))
            if action == "review":
                return review
            if action == "finish":
                if body["status"] == "ready" and (not complete_review(review, head) or review["findings"]
                                                   or open_policy_findings(review) or not q.can_finish_head(job, head)):
                    return False
                return q.finish(job, body["status"], reason=body["reason"], head=head)
            spent_attempts, spent_tokens = q.usage(job)
            return bool(corroborated_review(review, head) and q.can_finish_head(job, head) and body["tokens"] <= base
                        and spent_tokens <= total and spent_attempts <= attempts and q.grant(
                            job, action, body["operation"], fingerprint,
                            lambda: q.reserve_head(job, head, body["tokens"], token_limit=total, attempt_limit=attempts)))

    def authorized(self, project, actor, settings):
        return actor in self.projects[project].requesters and (settings is None or settings.permits(actor))


class Handler(BaseHTTPRequestHandler):
    def identities(self):
        value = json.loads(self.server.identities.read_text(encoding="utf-8"))
        validate_identities(value)
        if not value or value.keys() - self.server.service.projects.keys():
            raise ValueError("Expected identities for configured projects")
        return value

    def do_GET(self):
        if self.path != "/readyz":
            return self.send_error(404)
        try:
            self.identities()
        except (OSError, ValueError, RecursionError):
            self.send_response(503)
        else:
            self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        committed = False
        try:
            identities = self.identities()
            project = authenticate(self.headers.get("Authorization", ""), identities)
            if self.headers.get("X-Assay-Project-SHA256") != hashlib.sha256(project.encode()).hexdigest():
                raise Rejected(403)
            if self.headers.get("Transfer-Encoding") or not self.path.startswith("/v1/"):
                raise Rejected(400)
            length = self.headers.get("Content-Length", "")
            if not re.fullmatch(r"[0-9]{1,5}", length) or not 0 < int(length) <= MAX_REQUEST:
                raise Rejected(413)
            try:
                body = json.loads(self.rfile.read(int(length)))
            except (ValueError, RecursionError):
                raise Rejected(400) from None
            header = self.headers.get("Authorization", "")
            result = self.server.service.handle(project, self.path[4:], body,
                                                credential=lambda: authenticate(header, self.identities()))
            committed = True
            response = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)
        except Rejected as err:
            self.send_error(err.status)
        except (OSError, ValueError, sqlite3.Error):
            log.warning("Shepherd handoff could not complete request")
            # A failure before handle() returned rolled its transaction back: nothing was
            # granted, so tell the worker it may clear its markers and retry (NOT_COMMITTED).
            self.send_error(503 if committed else NOT_COMMITTED)

    def log_message(self, format, *args):
        # A caller controls the path and headers.
        pass


def main():
    try:
        rows = json.loads(os.environ["REVIEW_PROJECTS"])
        # Bootstrap only the forge addresses and human identities. The ledger service has no checkout.
        # A row that is not an object is passed on as it is, for parse_projects to name.
        projects = parse_projects([row | {"managed": True} if isinstance(row, dict) else row for row in rows]
                                  if isinstance(rows, list) else rows)
        base = environment_integer("REVIEW_MAX_INPUT_TOKENS", DEFAULT_MAX_INPUT_TOKENS, MAX_TOKENS)
        total = environment_integer("SHEPHERD_MAX_INPUT_TOKENS", min(5 * base, MAX_TOKENS), MAX_TOKENS)
    except ValueError as err:
        print(f"Handoff configuration: {err}", file=sys.stderr)
        return 2
    service = Service(ShepherdQueue(os.environ["SHEPHERD_STATE_DIR"]), projects, base, total,
                      int(os.getenv("SHEPHERD_MAX_ATTEMPTS", "2")))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(os.environ["SHEPHERD_HANDOFF_CERT_FILE"], os.environ["SHEPHERD_HANDOFF_KEY_FILE"])
    with Server(("0.0.0.0", 8443), Handler) as server:
        server.identities = Path(os.environ["SHEPHERD_HANDOFF_IDENTITIES_FILE"])
        server.service = service
        server.context = context
        server.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
