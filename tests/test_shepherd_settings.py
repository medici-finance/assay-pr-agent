import http.client
from http.server import HTTPServer
import json
import os
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch

from cursor_pr.shepherd_settings import SettingsUnavailable, document, parse, read_settings
from cursor_pr.shepherd_settings_setup import Conflict, Handler, KEY, Store


class SettingsTests(unittest.TestCase):
    seed = {"schema": 1, "revision": 1, "enabled": True}

    def test_projection_reopens_file_and_refuses_reused_or_older_revisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            first, second = Path(tmp) / "a", Path(tmp) / "b"
            first.write_text(json.dumps(self.seed))
            path.symlink_to(first)
            with patch.dict(os.environ, SHEPHERD_SETTINGS_FILE=str(path)):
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
        with patch.dict(os.environ, POD_NAMESPACE="pr-agent-isolated"):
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

    def test_port_forward_http_refuses_browser_origins_and_handles_save_conflicts(self):
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            server.store = Mock()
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
                    self.assertEqual(put({"Content-Type": "text/plain"}), 415)
                    self.assertEqual(put({"Content-Type": "application/json"}), 409)
                    self.assertEqual(server.store.put.call_count, 1)
            finally:
                server.shutdown()
                serving.join(2)
