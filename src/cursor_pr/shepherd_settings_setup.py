"""Loopback operator endpoint for the single pre-created shepherd settings ConfigMap."""
import argparse
import base64
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import ssl

import httpx

from .shepherd_settings import MAX_BYTES, MAX_REVISION, document, parse

NAME = "pr-agent-shepherd-settings"
KEY = "settings.json"
MAX_REQUEST_BYTES = 128 * 1024  # The operator envelope may contain a pretty-printed document.
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
# The largest revision increase one save may make. Revisions stop below MAX_REVISION (2**64)
# and a runtime refuses any revision below its checkpoint, so a single save near the ceiling
# would end every later edit. At 1000 per save, reaching the ceiling takes over 10**16 saves,
# while one save still covers a restored ConfigMap a few hundred revisions behind and a few
# saves cover one further behind. A mistyped extra digit or two on a revision is refused.
# Only this editor enforces the step: a runtime that was stopped or lagged behind the
# projection must still accept the sum of many routine saves.
MAX_REVISION_STEP = 1000
# A fresh operator credential is written here at each start. Only the setup container can read it,
# so an operator obtains it with `kubectl exec`, which Kubernetes RBAC grants per user. Anyone else
# on the operator's host who reaches the port-forwarded loopback port gets no access without it.
TOKEN_FILE = Path("/run/pr-agent-setup/editor-token")


class Store:
    def __init__(self):
        namespace = os.environ["POD_NAMESPACE"]
        if not re.fullmatch(r"[a-z0-9-]{1,63}", namespace):
            raise ValueError("Invalid Pod namespace")
        address = ipaddress.ip_address(os.environ["KUBERNETES_SERVICE_HOST"])
        host = f"[{address}]" if address.version == 6 else str(address)
        port = int(os.environ["KUBERNETES_SERVICE_PORT_HTTPS"])
        if not 1 <= port <= 65535:
            raise ValueError("Invalid Kubernetes service port")
        self.url = f"https://{host}:{port}/api/v1/namespaces/{namespace}/configmaps/{NAME}"

    def request(self, method, **options):
        # Projected ServiceAccount tokens rotate while the setup process is running.
        token = (SERVICE_ACCOUNT / "token").read_text().strip()
        with httpx.Client(verify=ssl.create_default_context(cafile=str(SERVICE_ACCOUNT / "ca.crt")),
                          trust_env=False, timeout=10) as client:
            response = client.request(method, self.url, headers={"Authorization": f"Bearer {token}",
                                      "Content-Type": "application/merge-patch+json"}, **options)
        response.raise_for_status()
        return response.json()

    def get(self):
        resource = self.request("GET")
        try:
            data = resource.get("data") or {}
            if KEY in data:
                raw = data[KEY].encode()
            else:
                # Both ConfigMap fields project to the same file. Preserve the revision
                # check on a valid binaryData value when normalizing it back to text.
                raw = base64.b64decode((resource.get("binaryData") or {}).get(KEY, ""), validate=True)
            value = document(raw)
            parse(value)
        except (ValueError, RecursionError):
            # Preserve the write precondition even when an operator needs to repair bad data.
            value = None
        return {"resourceVersion": resource["metadata"]["resourceVersion"], "settings": value}

    def put(self, body):
        if not isinstance(body, dict) or set(body) != {"resourceVersion", "settings"}:
            raise ValueError("Expected resourceVersion and settings")
        proposed = parse(body["settings"])
        encoded = json.dumps(body["settings"], separators=(",", ":"))
        if len(encoded.encode()) > MAX_BYTES:
            raise ValueError("Settings exceed 16 KiB")
        current = self.get()
        if body["resourceVersion"] != current["resourceVersion"]:
            raise Conflict
        # A missing or invalid stored document counts as revision 0, so a repair cannot skip the step.
        stored = 0 if current["settings"] is None else current["settings"]["revision"]
        highest = min(stored + MAX_REVISION_STEP, MAX_REVISION - 1)
        if highest <= stored:
            raise RevisionRefused(f"The stored revision {stored} is the highest allowed. Reset the "
                                  "runtime checkpoints as the setup guide describes.")
        if not stored < proposed.revision <= highest:
            raise RevisionRefused(f"Supply a revision from {stored + 1} to {highest}. "
                                  f"One save may raise the stored revision {stored} by at most "
                                  f"{MAX_REVISION_STEP}.")
        # Include the GET precondition in the write. A second operator may have saved since get().
        saved = self.request("PATCH", json={"metadata": {"resourceVersion": current["resourceVersion"]},
                             "data": {KEY: encoded}, "binaryData": {KEY: None}})
        return {"resourceVersion": saved["metadata"]["resourceVersion"], "settings": body["settings"]}


class Conflict(Exception):
    pass


class RevisionRefused(ValueError):
    """A valid document whose revision this save cannot make; the message names the allowed range."""


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def respond(self, status, body, headers=None):
        data = json.dumps(body).encode()
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authorized(self):
        token = getattr(self.server, "token", None)
        if not token:  # Without a credential to compare with, refuse every request.
            return False
        presented = self.headers.get("Authorization", "")
        return hmac.compare_digest(presented.encode(), f"Bearer {token}".encode())

    def handle_settings(self, write):
        if self.path != "/settings":
            return self.respond(404, {"error": "Unknown endpoint"})
        if (not re.fullmatch(r"(localhost|127\.0\.0\.1)(:[0-9]+)?", self.headers.get("Host", ""))
                or self.headers.get("Origin") is not None):
            return self.respond(403, {"error": "Use an operator port-forward to localhost"})
        # Before any read of the request body or of the ConfigMap.
        if not self.authorized():
            return self.respond(401, {"error": "Supply the editor token as a Bearer credential"},
                                {"WWW-Authenticate": "Bearer"})
        try:
            if write:
                if self.headers.get_content_type() != "application/json":
                    return self.respond(415, {"error": "Expected application/json"})
                size = int(self.headers.get("Content-Length", "-1"))
                if not 0 < size <= MAX_REQUEST_BYTES:
                    return self.respond(413, {"error": "Missing or oversized settings"})
                raw = self.rfile.read(size)
                if len(raw) != size:  # The client closed before sending its announced body.
                    return self.respond(400, {"error": "Incomplete settings request"})
                body = self.server.store.put(document(raw, limit=MAX_REQUEST_BYTES))
            else:
                body = self.server.store.get()
        except Conflict:
            return self.respond(409, {"error": "Settings changed. Read the new resourceVersion."})
        except httpx.HTTPStatusError as err:
            if err.response.status_code == 409:
                return self.respond(409, {"error": "Settings changed. Read the new resourceVersion."})
            return self.respond(502, {"error": "Kubernetes refused the settings request"})
        except RevisionRefused as err:
            return self.respond(400, {"error": str(err)})
        except (ValueError, RecursionError):
            return self.respond(400, {"error": "Invalid settings or revision"})
        except (OSError, httpx.HTTPError, KeyError):
            return self.respond(503, {"error": "Settings unavailable"})
        self.respond(200, body)

    def do_GET(self):
        self.handle_settings(False)

    def do_PUT(self):
        self.handle_settings(True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["serve"])
    parser.parse_args()
    store = Store()
    token = issue_token()
    with HTTPServer(("127.0.0.1", 8765), Handler) as server:
        server.store = store
        server.token = token
        server.serve_forever()


def issue_token(path=TOKEN_FILE):
    """Write a new editor credential, readable by this user only, and return it."""
    token = secrets.token_urlsafe(32)
    staged = path.with_name(path.name + ".new")
    staged.unlink(missing_ok=True)
    descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(token + "\n")
    # A restarted container replaces the previous credential, which stops working with it.
    os.replace(staged, path)
    return token
