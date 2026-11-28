"""Loopback operator endpoint for the single pre-created shepherd settings ConfigMap."""
import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import ssl

import httpx

from .shepherd_settings import MAX_BYTES, document, parse

NAME = "pr-agent-shepherd-settings"
KEY = "settings.json"
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")


class Store:
    def __init__(self):
        namespace = os.environ["POD_NAMESPACE"]
        if not re.fullmatch(r"[a-z0-9-]{1,63}", namespace):
            raise ValueError("Invalid Pod namespace")
        self.url = f"https://kubernetes.default.svc/api/v1/namespaces/{namespace}/configmaps/{NAME}"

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
        value = document(resource["data"][KEY].encode())
        parse(value)
        return {"resourceVersion": resource["metadata"]["resourceVersion"], "settings": value}

    def put(self, body):
        if not isinstance(body, dict) or set(body) != {"resourceVersion", "settings"}:
            raise ValueError("Expected resourceVersion and settings")
        proposed = parse(body["settings"])
        current = self.get()
        if body["resourceVersion"] != current["resourceVersion"]:
            raise Conflict
        if proposed.revision != current["settings"]["revision"] + 1:
            raise ValueError("Increase the settings revision by one")
        # Include the GET precondition in the write. A second operator may have saved since get().
        saved = self.request("PATCH", json={"metadata": {"resourceVersion": current["resourceVersion"]},
                             "data": {KEY: json.dumps(body["settings"], separators=(",", ":"))}})
        return {"resourceVersion": saved["metadata"]["resourceVersion"], "settings": body["settings"]}


class Conflict(Exception):
    pass


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def respond(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_settings(self, write):
        if self.path != "/settings":
            return self.respond(404, {"error": "Unknown endpoint"})
        if (not re.fullmatch(r"(localhost|127\.0\.0\.1)(:[0-9]+)?", self.headers.get("Host", ""))
                or self.headers.get("Origin") is not None):
            return self.respond(403, {"error": "Use an operator port-forward to localhost"})
        try:
            if write:
                if self.headers.get_content_type() != "application/json":
                    return self.respond(415, {"error": "Expected application/json"})
                size = int(self.headers.get("Content-Length", "-1"))
                if not 0 < size <= MAX_BYTES:
                    return self.respond(413, {"error": "Missing or oversized settings"})
                body = self.server.store.put(document(self.rfile.read(size)))
            else:
                body = self.server.store.get()
        except Conflict:
            return self.respond(409, {"error": "Settings changed. Read the new resourceVersion."})
        except httpx.HTTPStatusError as err:
            if err.response.status_code == 409:
                return self.respond(409, {"error": "Settings changed. Read the new resourceVersion."})
            return self.respond(502, {"error": "Kubernetes refused the settings request"})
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
    with HTTPServer(("127.0.0.1", 8765), Handler) as server:
        server.store = Store()
        server.serve_forever()
