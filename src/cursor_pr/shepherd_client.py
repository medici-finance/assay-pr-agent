"""Shepherd worker transport. No local ledger access or reviewer verbs."""
import hashlib
import logging
import os
from pathlib import Path
import re
import ssl
from urllib.parse import urlsplit
import uuid

import httpx

from .credentials import durable_private_file, validate_token
from .source import valid_sha

log = logging.getLogger(__name__)

# The handoff's definite answer that a request committed nothing, for example a busy ledger.
NOT_COMMITTED = 429
PUSH_UNKNOWN = "push-unknown"
PUSH_ABSENT = "push-absent"
RECOVERY_RECEIPTS = (PUSH_UNKNOWN, PUSH_ABSENT)


def recovery_receipt(event):
    if isinstance(event, str):
        kind, _, candidate = event.partition(":")
        if kind in RECOVERY_RECEIPTS and valid_sha(candidate):
            return kind, candidate


class Unavailable(Exception):
    """A transport failure or config skew. Pause without spending or publishing."""


class NotGranted(Unavailable):
    """The caller can prove that this operation obtained no grant."""


class RemoteQueue:
    def __init__(self, project, holder, client, token_file):
        self.project = project
        self.holder = holder
        self.client = client
        self.token_file = token_file
        self.revision = "static"

    @classmethod
    def from_env(cls, project, directory, *, existing=False):
        url = urlsplit(os.environ["SHEPHERD_HANDOFF_URL"])
        if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
                or url.path not in ("", "/") or url.fragment or url.query):
            raise ValueError("Expected an HTTPS handoff origin")
        identity = directory / "handoff-holder"
        holder = identity.read_text().strip() if existing or identity.exists() else uuid.uuid4().hex
        if not re.fullmatch("[0-9a-f]{32}", holder):
            raise ValueError("Invalid handoff holder in the worker journal")
        # Also finish a prior startup whose directory sync failed after the rename.
        if not existing:
            durable_private_file(identity, holder)
        ca = ssl.create_default_context(cafile=os.environ["SHEPHERD_HANDOFF_CA_FILE"])
        client = httpx.Client(base_url=url.geturl(), verify=ca, trust_env=False, timeout=10)
        return cls(project, holder, client, Path(os.environ["SHEPHERD_HANDOFF_TOKEN_FILE"]))

    def bind_settings(self, settings):
        self.revision = settings.identity if settings else "static"

    def call(self, action, job=None, **fields):
        body = {"holder": self.holder, "revision": self.revision, **fields}
        if job is not None:
            project, body["number"], body["comment"] = job
            if project != self.project:
                raise ValueError("Wrong handoff project")
        try:
            token = validate_token(self.token_file.read_text().strip())
        except (OSError, ValueError) as error:
            raise NotGranted("Cannot read the handoff credential before dispatch") from error
        try:
            headers = {"Authorization": "Bearer " + token,
                       "X-Assay-Project-SHA256": hashlib.sha256(self.project.encode()).hexdigest()}
            response = self.client.post("/v1/" + action, json=body, headers=headers)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, OSError, ValueError) as error:
            raise Unavailable("Handoff unavailable or revision no longer current") from error

    def grant(self, action, job, **fields):
        # Retry transport loss once, with the exact same operation and policy revision.
        # After this stack frame returns, its grant can never authorize another side effect.
        operation = uuid.uuid4().hex
        uncertain = False
        for attempt in range(2):
            try:
                return self.call(action, job, operation=operation, **fields)
            except Unavailable as error:
                cause = error.__cause__
                rejected = isinstance(error, NotGranted) or (
                    isinstance(cause, httpx.HTTPStatusError) and cause.response.status_code in (401, 403, 409, NOT_COMMITTED))
                if rejected:
                    if uncertain:
                        raise Unavailable("An earlier grant response may have been lost") from error
                    raise NotGranted("The request was rejected before admission") from error
                if not isinstance(cause, httpx.TransportError):
                    raise
                if not isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                    uncertain = True
                if attempt:
                    if not uncertain:
                        raise NotGranted("Neither connection attempt dispatched the grant request") from error
                    raise

    def active(self):
        return self.call("active")

    def requester(self, job):
        return self.call("claim", job)

    def reserve(self, job, tokens, *, head, token_limit, attempt_limit):
        # The server enforces its own limits. Only expose the estimated cost.
        return self.grant("reserve", job, head=head, tokens=tokens)

    def admit_push(self, job, head, candidate, *, kind):
        return self.grant("admit", job, head=head, candidate=candidate, kind=kind)

    def request_review(self, job, head):
        return self.call("request-review", job, head=head)

    def review_result(self, job, head):
        return self.call("review", job, head=head)

    def finish(self, job, status, *, reason, head):
        # Leave room for the JSON envelope even when every character needs escaping.
        wire_reason = reason.encode("utf-8", errors="replace")[:1024].decode("utf-8", errors="ignore")
        return self.call("finish", job, status=status, reason=wire_reason, head=head)

    def pending_receipts(self):
        receipts = self.call("receipts")
        try:
            return receipts + self.call("recovery-receipts")
        except Unavailable as error:
            # A handoff that predates recovery receipts has none to list (404). Any other failure
            # leaves them pending for the next poll and must not hold back the receipts above.
            cause = error.__cause__
            if not (isinstance(cause, httpx.HTTPStatusError) and cause.response.status_code == 404):
                log.warning("Could not list shepherd recovery receipts")
            return receipts

    def take_receipt(self, job, event):
        return self.grant("take-receipt", job, event=event)

    def delivered(self, job, event):
        return self.call("delivered", job, event=event)

    def receipt_current(self, job, event):
        return self.grant("receipt-current", job, event=event)

    def landed(self, job, candidate):
        return self.call("landed", job, candidate=candidate)

    def reserve_probe(self, job, candidate):
        return self.call("probe", job, candidate=candidate)

    def settle_push(self, job, candidate):
        return self.call("settle", job, candidate=candidate)

    def hold_check(self, job, obligation):
        return self.call("hold-check", job, obligation=obligation)

    def take_recheck(self, job):
        return self.call("take-recheck", job)

    def complete_recheck(self, job, result):
        return self.call("complete-recheck", job, result=result)

    def usage(self, job):
        return self.call("usage", job)

    def inactive_pushes(self, project):
        if project != self.project:
            raise ValueError("Wrong handoff project")
        return self.call("inactive")
