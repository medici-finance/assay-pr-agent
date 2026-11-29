import base64
import http.client
from http.server import HTTPServer
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch

from cursor_pr.shepherd_settings import CHECKPOINT, MAX_BYTES, SettingsUnavailable, document, parse, read_settings
from cursor_pr.shepherd_settings_setup import (Conflict, Handler, KEY, MAX_REVISION_STEP, RevisionRefused,
                                               Store, issue_token)

TOKEN = "editor-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class SettingsTests(unittest.TestCase):
    seed = {"schema": 1, "revision": 1, "enabled": True}
    cluster = dict(POD_NAMESPACE="pr-agent-isolated", KUBERNETES_SERVICE_HOST="10.96.0.1",
                   KUBERNETES_SERVICE_PORT_HTTPS="443")

    def test_projection_reopens_file_and_refuses_reused_or_older_revisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            first, second = Path(tmp) / "a", Path(tmp) / "b"
            first.write_text(json.dumps(self.seed))
            path.symlink_to(first)
            with patch.dict(os.environ, SHEPHERD_STATE_DIR=str(tmp), SHEPHERD_SETTINGS_FILE=str(path)):
                self.assertTrue(read_settings().permits(27))
                second.write_text(json.dumps(self.seed | {"revision": 2, "requester_ids": [28]}))
                path.unlink()
                path.symlink_to(second)
                self.assertFalse(read_settings().permits(27))
                second.write_text(json.dumps(self.seed | {"revision": 2}))
                with self.assertRaises(SettingsUnavailable):
                    read_settings()
                path.unlink()
                path.symlink_to(first)
                with self.assertRaises(SettingsUnavailable):
                    read_settings()
                path.unlink()
                with self.assertRaises(SettingsUnavailable):
                    read_settings()

    def test_private_checkpoint_serializes_conflicting_processes_and_survives_restart(self):
        probe = ("from cursor_pr.shepherd_settings import read_settings, SettingsUnavailable\n"
                 "input()\ntry: read_settings()\nexcept SettingsUnavailable: raise SystemExit(1)")
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            settings = [directory / "first", directory / "second"]
            for path, enabled in zip(settings, [True, False]):
                path.write_text(json.dumps(self.seed | {"enabled": enabled, "revision": 9}))
            env = os.environ | {"SHEPHERD_STATE_DIR": tmp}
            def reader(path):
                return subprocess.Popen([sys.executable, "-c", probe], stdin=subprocess.PIPE,
                                        env=env | {"SHEPHERD_SETTINGS_FILE": str(path)})
            processes = [reader(path) for path in settings]
            try:
                for process in processes:
                    process.stdin.write(b"\n")
                    process.stdin.close()
                results = [process.wait(timeout=10) for process in processes]
            finally:
                for process in processes:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
            self.assertEqual(sorted(results), [0, 1])
            winner = settings[results.index(0)]
            with patch.dict(os.environ, env | {"SHEPHERD_SETTINGS_FILE": str(winner)}):
                self.assertEqual(read_settings().revision, 9)
                winner.write_text(json.dumps(self.seed | {"revision": 8}))
                with self.assertRaises(SettingsUnavailable):
                    read_settings()
                (directory / CHECKPOINT).write_text("null")
                with self.assertRaises(SettingsUnavailable):
                    read_settings()
                (directory / CHECKPOINT).unlink()
                (directory / CHECKPOINT).symlink_to(directory / "missing")
                with self.assertRaises(SettingsUnavailable):
                    read_settings()
            self.assertFalse((directory / "shepherd.sqlite3").exists())

    def test_missing_private_state_fails_closed_and_disabled_site_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "projection"
            path.write_text(json.dumps(self.seed))
            with patch.dict(os.environ, {"SHEPHERD_SETTINGS_FILE": str(path)}, clear=True):
                with self.assertRaises(SettingsUnavailable):
                    read_settings()
            with patch.dict(os.environ, {"SHEPHERD_STATE_DIR": tmp}, clear=True):
                self.assertIsNone(read_settings())
                self.assertFalse((Path(tmp) / CHECKPOINT).exists())

    def test_maximum_integer_revision_can_advance_again(self):
        with patch.dict(os.environ, self.cluster):
            store = Store()
        stored = json.dumps(self.seed | {"revision": 2**63 - 1})
        store.request = Mock(return_value={"metadata": {"resourceVersion": "3"}, "data": {KEY: stored}})
        body = {"resourceVersion": "3", "settings": self.seed | {"revision": 2**63}}
        self.assertEqual(store.put(body)["settings"]["revision"], 2**63)

    def put_over_http(self, store, body):
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            server.store, server.token = store, TOKEN
            thread = Thread(target=server.handle_request)
            thread.start()
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            try:
                with patch.object(Handler, "log_message"):
                    conn.request("PUT", "/settings", json.dumps(body), {"Content-Type": "application/json"} | AUTH)
                    response = conn.getresponse()
                    return response.status, json.loads(response.read())
            finally:
                conn.close()
                thread.join(3)

    def test_editor_refuses_a_revision_step_beyond_the_limit_and_writes_nothing(self):
        self.assertEqual(MAX_REVISION_STEP, 1000)
        with patch.dict(os.environ, self.cluster):
            store = Store()
        resource = {"metadata": {"resourceVersion": "5"}, "data": {KEY: json.dumps(self.seed | {"revision": 40})}}
        store.request = Mock(return_value=resource)
        for revision in (1041, 2**64 - 1):
            with self.subTest(revision=revision):
                status, body = self.put_over_http(store, {"resourceVersion": "5",
                                                          "settings": self.seed | {"revision": revision}})
                self.assertEqual(status, 400)
                self.assertEqual(body["error"], "Supply a revision from 41 to 1040. One save may raise "
                                 "the stored revision 40 by at most 1000.")
        for revision in (40, 39):  # The editor still refuses a reused or lower revision.
            with self.subTest(revision=revision), self.assertRaises(RevisionRefused):
                store.put({"resourceVersion": "5", "settings": self.seed | {"revision": revision}})
        self.assertNotIn(("PATCH",), [call.args for call in store.request.call_args_list])
        saved = store.put({"resourceVersion": "5", "settings": self.seed | {"revision": 1040}})
        self.assertEqual(saved["settings"]["revision"], 1040)
        self.assertEqual(store.request.call_args.args, ("PATCH",))
        self.assertEqual(json.loads(store.request.call_args.kwargs["json"]["data"][KEY])["revision"], 1040)

    def test_refusal_near_the_ceiling_names_only_saveable_revisions(self):
        with patch.dict(os.environ, self.cluster):
            store = Store()
        for stored, message in ((2**64 - 3, "from 18446744073709551614 to 18446744073709551615. "),
                                (2**64 - 1, "is the highest allowed. Reset the runtime checkpoints")):
            with self.subTest(stored=stored):
                store.request = Mock(return_value={"metadata": {"resourceVersion": "3"},
                                                   "data": {KEY: json.dumps(self.seed | {"revision": stored})}})
                with self.assertRaisesRegex(RevisionRefused, message):
                    store.put({"resourceVersion": "3", "settings": self.seed | {"revision": stored}})
                self.assertEqual([call.args for call in store.request.call_args_list], [("GET",)])

    def test_repairing_an_invalid_document_counts_from_revision_zero(self):
        with patch.dict(os.environ, self.cluster):
            store = Store()
        store.request = Mock(return_value={"metadata": {"resourceVersion": "3"}, "data": {KEY: "broken"}})
        with self.assertRaisesRegex(RevisionRefused, "from 1 to 1000"):
            store.put({"resourceVersion": "3", "settings": self.seed | {"revision": 2**64 - 1}})
        self.assertEqual([call.args for call in store.request.call_args_list], [("GET",)])
        store.put({"resourceVersion": "3", "settings": self.seed | {"revision": 1000}})
        self.assertEqual(store.request.call_args.args, ("PATCH",))

    def test_runtime_accepts_routine_saves_made_while_it_was_stopped(self):
        # The step limit is per save. A runtime that missed many saves accepts their total.
        with tempfile.TemporaryDirectory() as tmp:
            projection = Path(tmp) / "settings.json"
            with patch.dict(os.environ, SHEPHERD_STATE_DIR=tmp, SHEPHERD_SETTINGS_FILE=str(projection)):
                for revision in (3, 3 + 5 * MAX_REVISION_STEP):
                    projection.write_text(json.dumps(self.seed | {"revision": revision}))
                    self.assertEqual(read_settings().revision, revision)
                projection.write_text(json.dumps(self.seed | {"revision": 4}))
                with self.assertRaises(SettingsUnavailable):
                    read_settings()

    def test_revisions_are_bounded_below_the_decoder_limit(self):
        self.assertEqual(parse(self.seed | {"revision": 2**64 - 1}).revision, 2**64 - 1)
        for value in (2**64, 10**4300 - 1):
            with self.subTest(digits=len(str(value))), self.assertRaises(ValueError):
                parse(self.seed | {"revision": value})

    def test_only_allowlisted_fields_and_positive_caps(self):
        for value in ({"schema": True}, {"revision": 0}, {"enabled": 1}, {"max_attempts": 6},
                      {"max_total_tokens": 2**63}, {"requester_ids": [True]}, {"requester_ids": None},
                      {"max_input_tokens": None}, {"host": "different"}, {"model": "other"},
                      {"token": "secret"}, {"repair_paths": ["new"]}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse(self.seed | value)
        with self.assertRaises(ValueError):
            document('{"enabled": true, "enabled": false}')
        with self.assertRaises(ValueError):
            document(b" " * 16385)
        settings = parse(self.seed | {"max_input_tokens": 900, "max_total_tokens": 20, "max_attempts": 1})
        self.assertEqual(settings.limits(100, 1000, 3), (100, 20, 1))

    def test_store_uses_resource_version_in_patch_and_enforces_monotonic_revision(self):
        with patch.dict(os.environ, self.cluster):
            store = Store()
        self.assertTrue(store.url.endswith("/pr-agent-isolated/configmaps/pr-agent-shepherd-settings"))
        resource = {"metadata": {"resourceVersion": "7"}, "data": {KEY: json.dumps(self.seed)}}
        store.request = Mock(return_value=resource)
        update = {"resourceVersion": "7", "settings": self.seed | {"revision": 2}}
        with self.assertRaises(Conflict):
            store.put(update | {"resourceVersion": "6"})
        with self.assertRaises(ValueError):
            store.put(update | {"settings": self.seed})
        self.assertEqual([call.args for call in store.request.call_args_list], [("GET",), ("GET",)])
        store.put(update)
        self.assertEqual(store.request.call_args.args, ("PATCH",))
        payload = store.request.call_args.kwargs["json"]
        self.assertEqual(payload["metadata"], {"resourceVersion": "7"})
        self.assertEqual(list(payload["data"]), [KEY])

    def test_resource_version_guarded_forward_jump_recovers_a_restored_configmap(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, self.cluster):
            projection = Path(tmp) / "settings.json"
            store = Store()
            resource = {"metadata": {"resourceVersion": "27"}, "data": {KEY: json.dumps(self.seed)}}
            store.request = Mock(return_value=resource)
            with patch.dict(os.environ, SHEPHERD_STATE_DIR=tmp, SHEPHERD_SETTINGS_FILE=str(projection)):
                projection.write_text(json.dumps(self.seed | {"revision": 81}))
                self.assertEqual(read_settings().revision, 81)
                projection.write_text(resource["data"][KEY])
                with self.assertRaises(SettingsUnavailable):
                    read_settings()
                forward = {"resourceVersion": "27", "settings": self.seed | {"revision": 82}}
                with self.assertRaises(Conflict):
                    store.put(forward | {"resourceVersion": "26"})
                store.put(forward)
                saved = store.request.call_args.kwargs["json"]
                self.assertEqual(saved["metadata"], {"resourceVersion": "27"})
                projection.write_text(saved["data"][KEY])
                self.assertEqual(read_settings().revision, 82)

    def test_setup_uses_injected_ipv4_or_ipv6_api_endpoint_without_dns(self):
        for address, expected in [("10.96.0.1", "10.96.0.1"), ("fd00::1", "[fd00::1]")]:
            with patch.dict(os.environ, self.cluster | {"KUBERNETES_SERVICE_HOST": address,
                                                        "KUBERNETES_SERVICE_PORT_HTTPS": "6443"}):
                self.assertEqual(Store().url, f"https://{expected}:6443/api/v1/namespaces/"
                                 "pr-agent-isolated/configmaps/pr-agent-shepherd-settings")

    def test_cas_can_repair_a_missing_or_malformed_settings_document(self):
        with patch.dict(os.environ, self.cluster):
            store = Store()
        update = {"resourceVersion": "14", "settings": self.seed | {"revision": 17}}
        for data in ({}, {KEY: "{"}, {KEY: '{"token":"sensitive"}'}):
            with self.subTest(data=data):
                store.request = Mock(return_value={"metadata": {"resourceVersion": "14"}, "data": data})
                self.assertEqual(store.get(), {"resourceVersion": "14", "settings": None})
                with self.assertRaises(Conflict):
                    store.put(update | {"resourceVersion": "13"})
                store.put(update)
                self.assertEqual(store.request.call_args.args, ("PATCH",))
                self.assertEqual(store.request.call_args.kwargs["json"]["metadata"], {"resourceVersion": "14"})

    def test_binary_settings_revision_is_checked_and_collision_removed_in_the_same_patch(self):
        with patch.dict(os.environ, self.cluster):
            store = Store()
        encoded = base64.b64encode(json.dumps(self.seed).encode()).decode()
        resource = {"metadata": {"resourceVersion": "8"}, "binaryData": {KEY: encoded, "keep": "YQ=="}}
        store.request = Mock(return_value=resource)
        update = {"resourceVersion": "8", "settings": self.seed}
        self.assertEqual(store.get(), update)
        with self.assertRaises(ValueError):
            store.put(update)
        for value in (encoded, "AA=="):
            resource["binaryData"][KEY] = value
            store.put(update | {"settings": self.seed | {"revision": 2}})
            payload = store.request.call_args.kwargs["json"]
            self.assertEqual(payload["metadata"], {"resourceVersion": "8"})
            self.assertEqual(payload["binaryData"], {KEY: None})
            self.assertEqual(json.loads(payload["data"][KEY])["revision"], 2)

    def test_size_limit_is_on_projected_document_and_not_on_operator_envelope(self):
        with patch.dict(os.environ, self.cluster):
            store = Store()
        store.request = Mock(return_value={"metadata": {"resourceVersion": "3"}, "data": {KEY: json.dumps(self.seed)}})
        settings = self.seed | {"revision": 2, "requester_ids": []}
        space = MAX_BYTES - len(json.dumps(settings, separators=(",", ":")))
        settings["requester_ids"] = [1] * (space // 2)
        body = {"resourceVersion": "3", "settings": settings}
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            server.store, server.token = store, TOKEN
            thread = Thread(target=server.handle_request)
            thread.start()
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            try:
                raw = json.dumps(body, indent=2)
                self.assertGreater(len(raw), MAX_BYTES)
                with patch.object(Handler, "log_message"):
                    conn.request("PUT", "/settings", raw, {"Content-Type":"application/json"} | AUTH)
                    response = conn.getresponse()
                    response.read()
                    self.assertEqual(response.status, 200)
            finally:
                conn.close()
                thread.join(3)
        settings["requester_ids"] += [2, 3, 4]
        with self.assertRaises(ValueError):
            store.put(body)

    def test_short_request_body_is_refused_before_saving(self):
        body = json.dumps({"resourceVersion": "3", "settings": self.seed | {"revision": 2}}).encode()
        with HTTPServer(("127.0.0.1", 0), Handler) as server, patch.object(Handler, "log_message"):
            server.store, server.token = Mock(), TOKEN
            thread = Thread(target=server.handle_request)
            thread.start()
            with socket.create_connection(server.server_address, timeout=3) as conn:
                conn.sendall(b"PUT /settings HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                             b"Authorization: Bearer " + TOKEN.encode() + b"\r\n"
                             b"Content-Length: %d\r\n\r\n%s" % (len(body) + 10, body))
                conn.shutdown(socket.SHUT_WR)
                with conn.makefile("rb") as stream:
                    response = stream.read()
            thread.join(3)
        self.assertTrue(response.startswith(b"HTTP/1.0 400"), response[:40])
        self.assertIn(b"Incomplete settings request", response)
        server.store.put.assert_not_called()

    def test_port_forward_http_refuses_browser_origins_and_handles_save_conflicts(self):
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            server.store, server.token = Mock(), TOKEN
            server.store.put.side_effect = Conflict()
            serving = Thread(target=server.serve_forever, daemon=True)
            serving.start()
            def put(headers):
                conn = http.client.HTTPConnection(*server.server_address, timeout=2)
                try:
                    conn.request("PUT", "/settings", "{}", headers)
                    response = conn.getresponse()
                    response.read()
                    return response.status
                finally:
                    conn.close()
            try:
                with patch.object(Handler, "log_message"):
                    self.assertEqual(put({"Host": "remote.test"}), 403)
                    self.assertEqual(put({"Origin": "https://remote.test"}), 403)
                    self.assertEqual(put({"Content-Type": "text/plain"} | AUTH), 415)
                    self.assertEqual(put({"Content-Type": "application/json"} | AUTH), 409)
                    self.assertEqual(server.store.put.call_count, 1)
            finally:
                server.shutdown()
                serving.join(2)

    def test_editor_requires_its_token_before_reading_or_writing_settings(self):
        with patch.dict(os.environ, self.cluster):
            store = Store()
        resource = {"metadata": {"resourceVersion": "5"}, "data": {KEY: json.dumps(self.seed)}}
        store.request = Mock(return_value=resource)
        save = json.dumps({"resourceVersion": "5", "settings": self.seed | {"revision": 2}})
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            server.store = store
            serving = Thread(target=server.serve_forever, daemon=True)
            serving.start()
            def call(method, headers, token=TOKEN):
                server.token = token
                conn = http.client.HTTPConnection(*server.server_address, timeout=2)
                try:
                    body = save if method == "PUT" else None
                    conn.request(method, "/settings", body, {"Content-Type": "application/json"} | headers)
                    response = conn.getresponse()
                    return response.status, response.getheader("WWW-Authenticate"), json.loads(response.read())
                finally:
                    conn.close()
            try:
                with patch.object(Handler, "log_message"):
                    refused = [{}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN},
                               {"Authorization": f"bearer {TOKEN}"}, {"Authorization": f"Bearer {TOKEN}x"}]
                    for method in ("GET", "PUT"):
                        for headers in refused:
                            with self.subTest(method=method, headers=headers):
                                status, challenge, body = call(method, headers)
                                self.assertEqual(status, 401)
                                self.assertEqual(challenge, "Bearer")
                                self.assertNotIn("resourceVersion", body)
                        # A server without a credential refuses even an empty Bearer value.
                        self.assertEqual(call(method, {"Authorization": "Bearer "}, token="")[0], 401)
                        self.assertEqual(call(method, {"Authorization": "Bearer None"}, token=None)[0], 401)
                    store.request.assert_not_called()
                    status, _, body = call("GET", AUTH)
                    self.assertEqual((status, body["resourceVersion"]), (200, "5"))
                    status, _, body = call("PUT", AUTH)
                    self.assertEqual((status, body["settings"]["revision"]), (200, 2))
                    self.assertEqual([c.args[0] for c in store.request.call_args_list], ["GET", "GET", "PATCH"])
            finally:
                server.shutdown()
                serving.join(2)

    def test_each_start_issues_a_new_private_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "editor-token"
            first = issue_token(path)
            self.assertEqual(path.read_text(), first + "\n")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertGreaterEqual(len(first), 40)
            second = issue_token(path)
            self.assertNotEqual(first, second)
            self.assertEqual(path.read_text(), second + "\n")
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["editor-token"])
