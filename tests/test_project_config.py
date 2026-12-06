import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr import setup, shepherd_handoff, sync
from cursor_pr.config import load_config, parse_projects

ROW = dict(provider="github", url="https://github.com/org/repo", requester_ids=[7], managed=True)

# Each malformed project list, with the words the error must contain.
MALFORMED = (
    ({"projects": [ROW]}, "not an object with a projects key"),
    ("x", "Expected a list of projects"),
    (["x"], "projects[0] must be an object"),
    ([ROW, {k: v for k, v in ROW.items() if k != "url"}], "projects[1] has no url"),
    ([{k: v for k, v in ROW.items() if k != "provider"}], "projects[0] has no provider"),
    ([{k: v for k, v in ROW.items() if k != "requester_ids"}], "projects[0] has no requester_ids"),
    ([{k: v for k, v in ROW.items() if k != "managed"}], "projects[0] has no checkout"),
    ([ROW | {"url": 5}], "projects[0] url must be a string"),
    ([ROW | {"managed": False, "checkout": 5}], "projects[0] checkout must be a string"),
    ([ROW | {"gitlab_base": ["x"]}], "projects[0] gitlab_base must be a string"),
)


class ProjectListShapeTest(unittest.TestCase):
    def test_a_malformed_list_names_the_project_and_the_field(self):
        for rows, words in MALFORMED:
            with self.subTest(rows=rows), self.assertRaises(ValueError) as raised:
                parse_projects(rows)
            self.assertIn(words, str(raised.exception))

    def test_a_well_formed_list_still_parses(self):
        self.assertEqual([p.slug for p in parse_projects([ROW]).values()], ["org/repo"])

    def test_null_stands_for_a_missing_optional_field_as_before(self):
        self.assertEqual(len(parse_projects([ROW | {"gitlab_base": None, "checkout": None}])), 1)
        with self.assertRaisesRegex(ValueError, r"projects\[0\] has no url"):
            parse_projects([ROW | {"url": None}])

    def test_setup_reports_the_field_before_looking_up_usernames(self):
        for rows, words in MALFORMED:
            with self.subTest(rows=rows), self.assertRaises(ValueError) as raised:
                setup.validate_rows(rows)
            self.assertIn(words, str(raised.exception))


class ConfigurationSourceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)

    def test_environment_variable_holding_the_file_shape_is_named(self):
        value = json.dumps({"projects": [ROW]})
        with patch.dict(os.environ, {"REVIEW_PROJECTS": value}), self.assertRaises(ValueError) as raised:
            load_config(self.state)
        self.assertIn("not an object with a projects key", str(raised.exception))

    def test_file_without_a_projects_list_is_named(self):
        for content in ("[]", "{}", '"x"'):
            with self.subTest(content=content), patch.dict(os.environ), self.assertRaises(ValueError) as raised:
                os.environ.pop("REVIEW_PROJECTS", None)
                (self.state / "projects.json").write_text(content)
                load_config(self.state)
            self.assertEqual(str(raised.exception), "projects.json must be an object with a projects list")

    def test_sync_service_prints_one_line_instead_of_a_traceback(self):
        with patch("cursor_pr.sync.state_dir", return_value=self.state), \
             patch("cursor_pr.sync.ConfigurationWatch"), patch("cursor_pr.sync.apply_saved_setup"), \
             patch.dict(os.environ, {"REVIEW_PROJECTS": '[{"provider": "github"}]'}), \
             patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(sync.main(), 2)
        self.assertEqual(err.getvalue(), "Sync configuration: projects[0] has no url\n")

    def test_handoff_service_prints_one_line_instead_of_a_traceback(self):
        for value, words in (('["x"]', "projects[0] must be an object"),
                             ('{"projects": []}', "not an object with a projects key"),
                             ('[{"provider": "github"}]', "projects[0] has no url")):
            with self.subTest(value=value), patch.dict(os.environ, {"REVIEW_PROJECTS": value}), \
                 patch("cursor_pr.shepherd_handoff.Service") as service, \
                 patch("sys.stderr", new_callable=io.StringIO) as err:
                self.assertEqual(shepherd_handoff.main(), 2)
            service.assert_not_called()
            self.assertTrue(err.getvalue().startswith("Handoff configuration: "), err.getvalue())
            self.assertIn(words, err.getvalue())
            self.assertEqual(err.getvalue().count("\n"), 1)

    def test_handoff_service_refuses_a_token_ceiling_beyond_sqlite(self):
        row = {k: v for k, v in ROW.items() if k != "managed"}
        for name in ("REVIEW_MAX_INPUT_TOKENS", "SHEPHERD_MAX_INPUT_TOKENS"):
            with self.subTest(name=name), patch.dict(os.environ, {"REVIEW_PROJECTS": json.dumps([row]),
                                                                  "SHEPHERD_STATE_DIR": "unused", name: str(2**63)}), \
                 patch("cursor_pr.shepherd_handoff.Service") as service, \
                 patch("sys.stderr", new_callable=io.StringIO) as err:
                self.assertEqual(shepherd_handoff.main(), 2)
            service.assert_not_called()
            self.assertEqual(err.getvalue(), f"Handoff configuration: {name} must be an integer from 1 to {2**63 - 1}\n")

    def test_handoff_service_needs_no_checkout(self):
        row = {k: v for k, v in ROW.items() if k != "managed"}
        with patch.dict(os.environ, {"REVIEW_PROJECTS": json.dumps([row]), "SHEPHERD_STATE_DIR": "unused"}), \
             patch("cursor_pr.shepherd_handoff.ShepherdQueue"), \
             patch("cursor_pr.shepherd_handoff.Service", side_effect=RuntimeError("started")) as service, \
             self.assertRaisesRegex(RuntimeError, "started"):
            shepherd_handoff.main()
        self.assertEqual([p.slug for p in service.call_args.args[1].values()], ["org/repo"])




class DefaultBranchTest(unittest.TestCase):
    def test_a_default_branch_is_optional_and_kept(self):
        self.assertEqual(next(iter(parse_projects([ROW]).values())).default_branch, "")
        for name in ("main", "release/1.x", "dev_2"):
            with self.subTest(name=name):
                self.assertEqual(next(iter(parse_projects([ROW | {"default_branch": name}]).values())).default_branch,
                                 name)

    def test_an_unsafe_default_branch_is_refused(self):
        for name in (5, "", "-main", "/main", "main/", "a..b", "a//b", "a b", "a~1", "a^", "a:b", "a?", "a*", "a[",
                     "a\\b", "a.lock", "a@{1}", "@", ".hidden", "a/.b", "x" * 256, "maïn",
                     "HEAD", "refs/heads/main", "a.lock/b"):
            with self.subTest(name=name), self.assertRaises(ValueError) as raised:
                parse_projects([ROW | {"default_branch": name}])
            self.assertIn("default_branch", str(raised.exception))

    def test_a_saved_project_list_keeps_its_default_branch(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("REVIEW_PROJECTS", None)
            state = Path(tmp)
            (state / "hooks.json").write_text(json.dumps({"projects": [ROW | {"default_branch": "trunk"}]}))
            projects = load_config(state)
            self.assertEqual(next(iter(projects.values())).default_branch, "trunk")
            self.assertEqual(json.loads((state / "projects.json").read_text())["projects"][0]["default_branch"], "trunk")


if __name__ == "__main__":
    unittest.main()
