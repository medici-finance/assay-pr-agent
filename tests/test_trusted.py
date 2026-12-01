import contextlib
from dataclasses import replace
from datetime import datetime, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr import trusted
from cursor_pr.config import project_from
from cursor_pr.poll import Jobs, cycle

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "ci" / "trusted.py"
HEAD = "c0ffee" + "0" * 34
DEFAULT_FILE = trusted.DEFAULT_FILE  # Before the tests replace it.


def load_script():
    spec = importlib.util.spec_from_file_location("trusted_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TrustedListTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        # The developer's own list, in the environment or the checkout's .env, plays no part.
        self.env = patch.dict(os.environ)
        self.env.start()
        self.addCleanup(self.env.stop)
        for name in (trusted.NAME, trusted.FILE):
            os.environ.pop(name, None)
        default = patch("cursor_pr.trusted.DEFAULT_FILE", self.dir / ".env")
        default.start()
        self.addCleanup(default.stop)
        reported = patch("cursor_pr.trusted._reported", set())
        reported.start()
        self.addCleanup(reported.stop)

    def test_entries_are_parsed_strictly_and_errors_never_quote_them(self):
        self.assertEqual(trusted.parse(" github:octo-cat:583231 , gitlab:j.doe_2:12"), {
            trusted.Submitter("github", "octo-cat", 583231), trusted.Submitter("gitlab", "j.doe_2", 12)})
        for value in ("github:secret-login", "bitbucket:secret-login:1", "github:secret-login:0",
                      "github:secret-login:-1", "github:secret-login:12x", "github::1", "github:secret-login:1,",
                      "github:secret login:1", f"github:secret-login:{2**63}", "github:secret-login:1;gitlab:a:2"):
            with self.subTest(value=value), self.assertRaises(trusted.TrustError) as caught:
                trusted.parse(value)
            self.assertNotIn("secret", str(caught.exception))
        with self.assertRaisesRegex(trusted.TrustError, "more than once"):
            trusted.parse("github:a:1,github:b:1")
        # The same number on the two forges is two accounts.
        self.assertEqual(len(trusted.parse("github:a:1,gitlab:a:1")), 2)

    def test_no_list_keeps_the_old_behaviour_and_a_broken_one_trusts_nobody(self):
        self.assertIsNone(trusted.submitters())
        self.assertIsNone(trusted.ids("github"))
        for value in ("", " ", "github:a:1,nonsense"):
            with self.subTest(value=value), patch.dict(os.environ, {trusted.NAME: value}), \
                    patch("cursor_pr.trusted._reported", set()), self.assertLogs("cursor_pr.trusted", "ERROR") as logs:
                self.assertEqual(trusted.ids("github"), frozenset())
                self.assertEqual(trusted.ids("github"), frozenset())
            # One line, once, naming the problem and not the entries.
            self.assertEqual(len(logs.output), 1)
            self.assertIn("nobody is trusted", logs.output[0])
            self.assertNotIn("github:a:1", logs.output[0])

    def test_the_environment_wins_over_the_file(self):
        (self.dir / ".env").write_text("OTHER=1\nREVIEW_TRUSTED_SUBMITTERS=github:file:1\n")
        self.assertEqual(trusted.ids("github"), {1})
        with patch.dict(os.environ, {trusted.NAME: "github:env:2"}):
            self.assertEqual(trusted.ids("github"), {2})

    def test_the_dotenv_file_is_read_strictly_for_its_own_line_only(self):
        path = self.dir / ".env"
        for text, expected in (
                ("# a comment\nexport REVIEW_TRUSTED_SUBMITTERS='github:a:1,gitlab:b:2'\nOTHER=x y $z\n", {1}),
                ('REVIEW_TRUSTED_SUBMITTERS = "github:a:1"\n', {1}),
                ("OTHER=1\n# REVIEW_TRUSTED_SUBMITTERS=github:a:1\n", None),
                ("REVIEW_TRUSTED_SUBMITTERS=github:a:1\nREVIEW_TRUSTED_SUBMITTERS=github:b:2\n", frozenset()),
                ("REVIEW_TRUSTED_SUBMITTERS='github:a:1\n", frozenset()),
                ("REVIEW_TRUSTED_SUBMITTERS=github:a:1 # trailing comment\n", frozenset()),
                ("REVIEW_TRUSTED_SUBMITTERS=$LIST\n", frozenset()),
                ("REVIEW_TRUSTED_SUBMITTERS\n", frozenset()),
                ("\ufeffREVIEW_TRUSTED_SUBMITTERS=github:a:1\n", {1}),
                ("REVIEW_TRUSTED_SUBMITTERS: github:a:1\n", frozenset()),
                ("export\tREVIEW_TRUSTED_SUBMITTERS github:a:1\n", frozenset()),
                # Another variable whose name or value contains this one's is not this one.
                ("OLD_REVIEW_TRUSTED_SUBMITTERS=github:a:1\nNOTE=see REVIEW_TRUSTED_SUBMITTERS\n", None),
                ("REVIEW_TRUSTED_SUBMITTERS=\n", frozenset())):
            with self.subTest(text=text), patch("cursor_pr.trusted._reported", set()), \
                    self.assertLogs("cursor_pr.trusted", "ERROR") if expected == frozenset() else contextlib.nullcontext():
                path.write_text(text)
                self.assertEqual(trusted.ids("github"), expected)
        path.write_bytes(b"REVIEW_TRUSTED_SUBMITTERS=github:a:1\n\xff\n")
        with self.assertLogs("cursor_pr.trusted", "ERROR"):
            self.assertEqual(trusted.ids("github"), frozenset())

    def test_a_named_file_must_be_absolute_present_and_readable(self):
        named = self.dir / "trusted.env"
        named.write_text("REVIEW_TRUSTED_SUBMITTERS=github:a:5\n")
        with patch.dict(os.environ, {trusted.FILE: str(named)}):
            self.assertEqual(trusted.ids("github"), {5})
        for value, problem in (("trusted.env", "absolute"), (str(self.dir / "missing.env"), "does not exist"),
                               (str(self.dir), "cannot be read")):
            with self.subTest(value=value), patch.dict(os.environ, {trusted.FILE: value}), \
                    self.assertRaisesRegex(trusted.TrustError, problem):
                trusted.load()
        # The default file may be absent: then there is no list.
        self.assertIsNone(trusted.load())

    def test_the_current_directory_is_never_read(self):
        # The poller runs review children inside a checkout of the reviewed change.
        (self.dir / "checkout").mkdir()
        (self.dir / "checkout" / ".env").write_text("REVIEW_TRUSTED_SUBMITTERS=github:intruder:66\n")
        cwd = os.getcwd()
        os.chdir(self.dir / "checkout")
        self.addCleanup(os.chdir, cwd)
        self.assertIsNone(trusted.load())

    def test_the_default_file_is_the_repository_root_dotenv_which_git_and_docker_ignore(self):
        self.assertEqual(DEFAULT_FILE, Path(trusted.__file__).resolve().parents[2] / ".env")
        if Path(trusted.__file__).resolve().parent == ROOT / "src" / "cursor_pr":  # a source checkout
            self.assertEqual(DEFAULT_FILE, ROOT / ".env")
        self.assertIn(".env", (ROOT / ".gitignore").read_text().splitlines())
        # The image takes only what .dockerignore lets in; .env is not among it.
        self.assertNotIn("!.env", (ROOT / ".dockerignore").read_text())
        example = (ROOT / ".env.example").read_text()
        value = trusted.dotenv_value(example)
        self.assertTrue(trusted.parse(value))


class DeploymentTests(unittest.TestCase):
    """The deployments pass the list to the poller without holding a value of their own."""

    def test_compose_passes_the_variable_through_only_when_it_is_set(self):
        import yaml
        reviewer = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]["reviewer"]
        # A key without a value: Compose takes it from the shell or .env, and leaves it unset otherwise.
        self.assertIn(trusted.NAME, reviewer["environment"])
        self.assertIsNone(reviewer["environment"][trusted.NAME])

    def test_kubernetes_reads_the_variable_from_an_optional_secret(self):
        import yaml
        documents = [d for d in yaml.safe_load_all((ROOT / "k8s" / "pr-agent.yaml").read_text()) if d]
        containers = [c for d in documents if d.get("kind") in ("Deployment", "StatefulSet")
                      for c in d["spec"]["template"]["spec"]["containers"]]
        reviewer = next(c for c in containers if c["name"] == "reviewer")
        entry = next(e for e in reviewer["env"] if e["name"] == trusted.NAME)
        self.assertEqual(entry, {"name": trusted.NAME, "valueFrom": {"secretKeyRef": {
            "name": "pr-agent-trusted", "key": "submitters", "optional": True}}})


class ManualRequestTests(unittest.TestCase):
    """A listed requester asks for a review of any author's change; the trusted list plays no part."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.project = project_from(dict(provider="github", url="https://github.com/acme/api", requester_ids=[9],
                                         checkout=tmp.name,
                                         auto_review=dict(mode="on-push", target_branches=["main"])))
        self.since = datetime(2026, 11, 15, tzinfo=timezone.utc)

    def run_cycle(self, actor, body):
        note = dict(authorId=actor, databaseId=81, authorType="User", body=body,
                    createdAt="2026-11-15T11:11:00Z", updatedAt="2026-11-15T11:11:00Z",
                    url=self.project.change_url(3) + "#issuecomment-81")
        change = dict(url=self.project.change_url(3), state="open", draft=False, authorId=7, sourceRepoId=22,
                      targetRepoId=22, headSha=HEAD, baseRef="main")

        def forge(verb, project, *, numbers=(), timeout):
            if verb == "open":
                return dict(numbers=[3], capped=False)
            if verb == "comments":
                return dict(items=[dict(number=3, comments=[note])], partial=[])
            self.assertEqual(verb, "automatic-review-context")
            return change

        reviews = []
        with patch.dict(os.environ, {trusted.NAME: "github:bob:8"}), \
                patch("cursor_pr.discovery.run_forge", side_effect=forge), \
                patch("cursor_pr.poll.refresh_auto_preferences", return_value=True), \
                patch("cursor_pr.poll.post_comment"):
            jobs = Jobs(self.state)
            cycle({self.project.key: self.project}, self.state, jobs, {self.project.key: self.since},
                  lambda project, number, state, *rest, **options: reviews.append((number, rest[:1])) or "reviewed")
        return reviews

    def test_a_listed_requester_queues_every_tier_on_an_untrusted_authors_change(self):
        for body in ("/review", "/review-mid", "/review-max", "/security-review", "/visual-review"):
            with self.subTest(body=body):
                self.state = Path(tempfile.mkdtemp(dir=self.state))
                project = self.project
                if body == "/security-review":
                    self.project = replace(project, security_review=True)
                try:
                    self.assertEqual(len(self.run_cycle(9, body)), 1)
                finally:
                    self.project = project

    def test_an_untrusted_authors_own_request_is_ignored(self):
        self.assertEqual(self.run_cycle(7, "/review"), [])


class TrustedScriptTests(unittest.TestCase):
    def setUp(self):
        self.script = load_script()
        self.env = patch.dict(os.environ, {trusted.NAME: "github:Maintainer:100,gitlab:other:200"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def run_script(self, *args, answer=None, returncode=0, stderr=""):
        calls = []

        def gh(argv, **options):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, returncode, answer if isinstance(answer, str) else json.dumps(answer),
                                               stderr)

        out, err = io.StringIO(), io.StringIO()
        with patch.object(self.script.subprocess, "run", side_effect=gh), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.script.main(["trusted.py", *args])
        return code, out.getvalue() + err.getvalue(), calls

    def test_check_answers_by_id_and_looks_a_github_login_up(self):
        for account, code in (("github:id:100", 0), ("github:id:200", 1), ("gitlab:id:200", 0), ("gitlab:id:100", 1)):
            with self.subTest(account=account):
                result, _, calls = self.run_script("check", account)
                self.assertEqual(result, code)
                self.assertEqual(calls, [])
        # A login is resolved to the ID it belongs to now: a login that changed hands is not trusted.
        # A bare value is a login even when it is all digits: a login can equal a trusted account's ID.
        for login, answer, code in (("Maintainer", "100\n", 0), ("Maintainer", "555\n", 1), ("100", "555\n", 1)):
            with self.subTest(login=login, answer=answer):
                result, _, calls = self.run_script("check", f"github:{login}", answer=answer)
                self.assertEqual(result, code)
                self.assertEqual(calls, [["gh", "api", f"users/{login}", "--jq", ".id"]])
        for answer, returncode in (("", 1), ("not a number\n", 0)):
            with self.subTest(answer=answer):
                self.assertEqual(self.run_script("check", "github:maintainer", answer=answer, returncode=returncode)[0], 2)

    def test_the_script_refuses_anything_else(self):
        for argv in (["check"], ["check", "github:a", "extra"], ["check", "--provider=github"], ["--help"],
                     ["verify", "github:a"], ["check", "bitbucket:a"], ["check", "gitlab:other"], ["item", "acme/api"],
                     ["check", "github:a/../b"], ["check", "github:id:0"], ["check", "github:id:x"]):
            with self.subTest(argv=argv):
                code, _, calls = self.run_script(*argv)
                self.assertEqual(code, 2)
                self.assertEqual(calls, [])

    def test_a_missing_or_broken_list_is_a_configuration_error(self):
        with patch.dict(os.environ, {trusted.NAME: "github:a"}):
            code, output, _ = self.run_script("check", "github:a")
        self.assertEqual(code, 2)
        self.assertNotIn("github:a ", output)
        with patch.dict(os.environ), patch("cursor_pr.trusted.DEFAULT_FILE", Path("/nonexistent/.env")):
            del os.environ[trusted.NAME]
            code, output, _ = self.run_script("check", "github:a")
        self.assertEqual(code, 2)
        self.assertIn("no trusted list is configured", output)

    def pull(self, comments=(), *, author=7, **changes):
        node = dict(__typename="PullRequest", author=dict(login="stranger", databaseId=author),
                    createdAt="2026-11-01T10:00:00Z", lastEditedAt=None, headRefOid=HEAD,
                    renamed=dict(nodes=[]), pushed=dict(nodes=[]),
                    commits=dict(nodes=[dict(commit=dict(oid=HEAD))]),
                    comments=dict(nodes=list(comments)))
        return dict(data=dict(repository=dict(issueOrPullRequest=node | changes)))

    @staticmethod
    def comment(at, body="Admitted.", account=100, kind="User"):
        return dict(author=dict(__typename=kind, login="maintainer", databaseId=account), createdAt=at, body=body)

    def test_item_accepts_a_trusted_author_and_never_reads_the_code(self):
        code, output, calls = self.run_script("item", "acme/api#5", answer=self.pull(author=100))
        self.assertEqual(code, 0, output)
        self.assertIn(f"is trusted; act only on head {HEAD}", output)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("committedDate", calls[0][4])
        self.assertEqual(calls[0][:3], ["gh", "api", "graphql"])
        self.assertIn("number=5", calls[0])
        # Owner and name are strings even when they look like numbers or booleans to gh -F.
        self.assertEqual(calls[0][calls[0].index("owner=acme") - 1], "-f")
        self.assertEqual(calls[0][calls[0].index("name=api") - 1], "-f")

    def test_a_pull_request_is_admitted_by_a_later_trusted_comment_naming_its_head(self):
        late = "2026-11-03T10:00:00Z"
        cases = (
            ([], 1, "no trusted account"),
            ([self.comment(late, f"ok to run at {HEAD}")], 0, "admitted"),
            # A short prefix can be matched by a new commit made for the purpose.
            ([self.comment(late, f"ok {HEAD[:7]}")], 1, "does not name the full head commit"),
            ([self.comment(late, f"ok {HEAD}0")], 1, "does not name the full head commit"),
            # Commit dates are set by the committer, so a time alone does not bind the admission to the code.
            ([self.comment(late)], 1, "does not name the full head commit"),
            ([self.comment(late, f"ok {HEAD}", account=7)], 1, "no trusted account"),
            ([self.comment(late, f"ok {HEAD}", account=200)], 1, "no trusted account"),  # GitLab ID
            ([self.comment("2026-11-01T09:30:00Z", f"ok {HEAD}")], 1, "no trusted account"),
            ([dict(author=None, createdAt=late, body=HEAD)], 1, "no trusted account"),
            # A trusted bot quoting the commit, such as a review or CI report, admits nothing.
            ([self.comment(late, f"Review of {HEAD}", kind="Bot")], 1, "no trusted account"),
        )
        for comments, code, reason in cases:
            with self.subTest(comments=comments):
                result, output, _ = self.run_script("item", "acme/api#5", answer=self.pull(comments=comments))
                self.assertEqual(result, code, output)
                self.assertIn(reason, output)
                self.assertEqual(len(output.strip().splitlines()), 1)
        # A head commit dated in the future, by mistake or on purpose, does not keep the admission out.
        future = self.pull([self.comment(late, f"ok {HEAD}")], commits=dict(nodes=[dict(commit=dict(
            oid=HEAD, committedDate="2099-01-01T00:00:00Z", authoredDate="2099-01-01T00:00:00Z"))]))
        self.assertEqual(self.run_script("item", "acme/api#5", answer=future)[0], 0)
        result, output, _ = self.run_script("item", "acme/api#5", answer=self.pull([self.comment(late, f"ok {HEAD}")]))
        self.assertIn(f"act only on head {HEAD}", output)
        admitted = [self.comment(late, f"ok {HEAD}")]
        for later in (dict(lastEditedAt="2026-11-04T00:00:00Z"),
                      dict(renamed=dict(nodes=[dict(createdAt="2026-11-04T00:00:00Z")])),
                      dict(pushed=dict(nodes=[dict(createdAt="2026-11-04T00:00:00Z")])),
                      dict(retargeted=dict(nodes=[dict(createdAt="2026-11-04T00:00:00Z")]))):
            with self.subTest(later=later):
                self.assertEqual(self.run_script("item", "acme/api#5", answer=self.pull(admitted, **later))[0], 1)

    def test_an_issue_is_admitted_by_a_trusted_comment_after_its_last_edit(self):
        issue = dict(__typename="Issue", author=dict(login="stranger", databaseId=7),
                     createdAt="2026-11-01T10:00:00Z", lastEditedAt="2026-11-02T10:00:00Z",
                     renamed=dict(nodes=[]), comments=dict(nodes=[self.comment("2026-11-03T10:00:00Z")]))
        answer = dict(data=dict(repository=dict(issueOrPullRequest=issue)))
        self.assertEqual(self.run_script("item", "acme/api#5", answer=answer)[0], 0)
        issue["lastEditedAt"] = "2026-11-04T10:00:00Z"
        self.assertEqual(self.run_script("item", "acme/api#5", answer=answer)[0], 1)

    def test_an_item_that_cannot_be_read_is_undecided(self):
        for answer, returncode in ((None, 1), ({"data": {"repository": {"issueOrPullRequest": None}}}, 0),
                                   ({"errors": []}, 0), (self.pull(headRefOid="d" * 39), 0), (self.pull(headRefOid=None), 0)):
            with self.subTest(answer=answer):
                self.assertEqual(self.run_script("item", "acme/api#5", answer=answer, returncode=returncode,
                                                 stderr="gh: Not Found")[0], 2)


if __name__ == "__main__":
    unittest.main()
