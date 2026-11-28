"""Exercise the worker's production HTTPS client against a real loopback handoff server."""
import hashlib
import json
import os
from pathlib import Path
import socket
import ssl
import stat
import subprocess
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from cursor_pr.config import Project
from cursor_pr.shepherd_client import RemoteQueue, Unavailable
from cursor_pr.shepherd_handoff import Handler, Server, Service
from cursor_pr.shepherd_queue import ShepherdQueue


class HandoffTLSTests(unittest.TestCase):
    def test_client_durably_syncs_holder_before_creating_connection(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            env = {"SHEPHERD_HANDOFF_URL": "https://localhost", "SHEPHERD_HANDOFF_CA_FILE": "unused"}
            modes = []
            def fail_directory(fd):
                mode = os.fstat(fd).st_mode
                modes.append(mode)
                if stat.S_ISDIR(mode):
                    raise OSError("fixture directory sync failure")
            with patch.dict(os.environ, env), patch("os.fsync", side_effect=fail_directory), \
                 patch("httpx.Client") as client, self.assertRaises(OSError):
                RemoteQueue.from_env("fixture", directory)
            self.assertEqual([stat.S_ISREG(modes[0]), stat.S_ISDIR(modes[1])], [True, True])
            client.assert_not_called()

    def test_project_scoping_and_revocation_over_verified_https(self):
        with tempfile.TemporaryDirectory() as tmp, Server(("127.0.0.1", 0), Handler) as server:
            root = Path(tmp)
            cert, key = root / "tls.crt", root / "tls.key"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                            "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
            server.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.context.load_cert_chain(cert, key)
            projects = [Project(provider="github", url="https://github.com/org/" + name, slug="org/" + name,
                                checkout=root, requesters=frozenset({7})) for name in ("one", "two")]
            queue = ShepherdQueue(root / "ledger")
            for project in projects:
                queue.commands(project.key, 11, [(31, 7, "/shepherd")])
            server.service = Service(queue, {p.key: p for p in projects}, 100, 300, 2, settings=lambda: None)
            token = "a" * 64
            server.identities = root / "identities.json"
            server.identities.write_text(json.dumps({projects[0].key: hashlib.sha256(token.encode()).hexdigest()}))
            worker_dir = root / "worker"
            worker_dir.mkdir(mode=0o700)
            token_file = root / "token"
            token_file.write_text(token)
            env = {"SHEPHERD_HANDOFF_URL": f"https://127.0.0.1:{server.server_port}",
                   "SHEPHERD_HANDOFF_CA_FILE": str(cert), "SHEPHERD_HANDOFF_TOKEN_FILE": str(token_file)}
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            # Hold one ordinary connection before its TLS handshake. The unrelated
            # worker below must still authenticate while this slot is occupied.
            pending = socket.create_connection(server.server_address, timeout=3)
            try:
                with patch.dict(os.environ, env):
                    client = RemoteQueue.from_env(projects[0].key, worker_dir)
                with client.client:
                    self.assertEqual(client.client.get("/readyz").status_code, 204)
                    job = [projects[0].key, 11, 31]
                    self.assertEqual(client.active(), [job])
                    self.assertEqual(client.requester(job), 7)
                    # A stale project-A token/holder installed on project B must not
                    # read A's receipts or post them to the same PR number on B.
                    with patch.dict(os.environ, env):
                        wrong = RemoteQueue.from_env(projects[1].key, worker_dir)
                    with wrong.client, self.assertRaises(Unavailable):
                        wrong.pending_receipts()
                    server.identities.write_text("{")
                    self.assertEqual(client.client.get("/readyz").status_code, 503)
                    server.identities.write_text("{}")
                    self.assertEqual(client.client.get("/readyz").status_code, 503)
                    with self.assertRaises(Unavailable):
                        client.requester(job)
                with ssl.create_default_context(cafile=str(cert)).wrap_socket(
                        pending, server_hostname="127.0.0.1"):
                    pass
                self.assertFalse((worker_dir / "shepherd.sqlite3").exists())
            finally:
                pending.close()
                server.shutdown()
                thread.join()
