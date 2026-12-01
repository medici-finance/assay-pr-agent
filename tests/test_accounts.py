import unittest
from unittest.mock import patch

import httpx

from cursor_pr import accounts
from cursor_pr.config import project_from


def serve(status, payload, headers=None):
    """Route accounts.httpx.get through a mock transport; return the recorded requests."""
    calls = []

    def handler(request):
        calls.append(request)
        if isinstance(payload, str):
            return httpx.Response(status, text=payload, headers=headers)
        return httpx.Response(status, json=payload, headers=headers)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    patcher = patch.object(accounts.httpx, "get",
                           lambda url, **kwargs: client.get(url, **{k: v for k, v in kwargs.items() if k != "verify"}))
    patcher.start()
    return calls, patcher.stop


class AccountTests(unittest.TestCase):
    def setUp(self):
        accounts.cache.clear()

    def test_requester_tokens_are_ids_or_usernames(self):
        self.assertEqual(accounts.requester_id(" 12 "), 12)
        self.assertEqual(accounts.requester_id("alice"), "alice")
        for bad in ("", "0", "007", "alice bob", "-alice", "alice,bob", "alice:1"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                accounts.requester_id(bad)

    def test_prompt_reasks_after_an_unknown_github_username(self):
        from cursor_pr.config import prompt_config
        answers = ["github", "https://github.com/org/repo", "/repos/x", "ghost,27", "alice,27", "", "n"]
        with patch("builtins.input", side_effect=answers), patch("cursor_pr.config.notice") as notice, \
                patch.object(accounts, "github_id", side_effect=[ValueError("GitHub has no user account named 'ghost'"), 13]):
            rows = prompt_config()["projects"]
        self.assertEqual(rows[0]["requester_ids"], [13, 27])
        self.assertEqual([str(c.args[0]) for c in notice.call_args_list],
                         ["GitHub has no user account named 'ghost'", "Resolved GitHub user alice to account 13."])

    def test_prompt_reasks_an_unknown_forge_before_any_forge_question(self):
        from cursor_pr.config import prompt_config
        answers = ["gh", "GitHub", "https://github.com/org/repo", "/repos/x", "27", "", "n"]
        with patch("builtins.input", side_effect=answers) as asked, patch("cursor_pr.config.notice") as notice:
            rows = prompt_config()["projects"]
        self.assertEqual(rows[0]["provider"], "github")
        self.assertEqual(rows[0]["requester_ids"], [27])
        labels = [c.args[0] for c in asked.call_args_list]
        self.assertEqual(labels[:3], ["Forge (github/gitlab): ", "Forge (github/gitlab): ", "Full HTTPS project URL: "])
        self.assertIn("Trusted Go analysis GitHub Actions workflow filename or ID (blank to skip): ", labels)
        self.assertEqual([str(c.args[0]) for c in notice.call_args_list], ["Choose github or gitlab"])

    def test_prompt_reasks_with_the_reason_when_github_refuses_the_lookup(self):
        from cursor_pr.config import prompt_config
        _, stop = serve(403, {"message": "Forbidden"})
        self.addCleanup(stop)
        answers = ["github", "https://github.com/org/repo", "/repos/x", "octocat", "583231", "", "n"]
        with patch("builtins.input", side_effect=answers), patch("cursor_pr.config.notice") as notice:
            rows = prompt_config()["projects"]
        self.assertEqual(rows[0]["requester_ids"], [583231])
        self.assertRegex(str(notice.call_args_list[0].args[0]), "^GitHub refused the username lookup\\. Enter numeric IDs instead")

    def test_runtime_config_still_requires_numeric_ids(self):
        row = dict(provider="github", url="https://github.com/org/repo", requester_ids=["alice"], managed=True)
        with self.assertRaisesRegex(ValueError, "positive numeric IDs"):
            project_from(row)

    def test_github_lookup_accepts_human_accounts_and_caches(self):
        calls, stop = serve(200, {"id": 1024025, "type": "User"})
        self.addCleanup(stop)
        self.assertEqual(accounts.github_id("torvalds"), 1024025)
        self.assertEqual(accounts.github_id("Torvalds"), 1024025)
        self.assertEqual([(c.url.host, c.url.path) for c in calls], [("api.github.com", "/users/torvalds")])

    def test_github_lookup_rejects_unknown_or_non_user_accounts(self):
        for payload in ({"message": "Not Found"}, {"id": 1, "type": "Organization"}):
            with self.subTest(payload=payload):
                accounts.cache.clear()
                _, stop = serve(404 if "message" in payload else 200, payload)
                self.addCleanup(stop)
                with self.assertRaisesRegex(ValueError, "no user account named 'ghost'"):
                    accounts.github_id("ghost")

    def test_gitlab_lookup_needs_an_exact_visible_match(self):
        calls, stop = serve(200, [{"id": 7, "username": "alice"}])
        self.addCleanup(stop)
        self.assertEqual(accounts.gitlab_id("Alice", "https://gitlab.example", "pat"), 7)
        self.assertEqual(calls[0].url.path, "/api/v4/users")
        self.assertEqual(calls[0].url.params["username"], "Alice")
        self.assertEqual(calls[0].headers["PRIVATE-TOKEN"], "pat")
        for payload in ([], [{"id": 7, "username": "alicia"}], [{"id": 7, "username": "alice"}, {"id": 8, "username": "Alice"}]):
            with self.subTest(payload=payload):
                accounts.cache.clear()
                _, stop = serve(200, payload)
                self.addCleanup(stop)
                with self.assertRaisesRegex(ValueError, "no user named 'alice'"):
                    accounts.gitlab_id("alice", "https://gitlab.example", "pat")

    def test_failed_lookups_are_not_reported_as_unknown_users(self):
        cases = [
            ("github", 403, {"message": "API rate limit exceeded for 203.0.113.9."}, "GitHub is limiting requests",
             {"X-RateLimit-Remaining": "0"}),
            ("github", 403, {"message": "You have exceeded a secondary rate limit."}, "GitHub is limiting requests",
             {"Retry-After": "60", "X-RateLimit-Remaining": "4999"}),
            ("github", 403, {"message": "You have exceeded a secondary rate limit. Please wait a few minutes before you try again.",
                             "documentation_url": "https://docs.github.com/rest/overview/rate-limits-for-the-rest-api#about-secondary-rate-limits"},
             "GitHub is limiting requests", {"X-RateLimit-Remaining": "4999"}),
            ("github", 403, {"message": "API rate limit exceeded for 203.0.113.9."}, "GitHub is limiting requests"),
            ("github", 403, {"message": "Forbidden",
                             "documentation_url": "https://docs.github.com/rest/overview/rate-limits-for-the-rest-api#about-secondary-rate-limits"},
             "GitHub is limiting requests"),
            ("github", 403, {"message": "Forbidden"}, r"^GitHub refused the username lookup\. Enter"),
            ("github", 200, {"id": "1", "type": "User"}, "GitHub gave an unexpected answer"),
            ("gitlab", 200, [{"id": "7", "username": "alice"}], "GitLab gave an unexpected answer"),
            ("github", 200, [1], "GitHub gave an unexpected answer"),
            ("github", 200, {"message": "Please sign in to the proxy"}, "GitHub gave an unexpected answer"),
            ("github", 200, "<html>proxy sign-in</html>", "GitHub gave an unexpected answer"),
            ("github", 401, {"message": "Bad credentials"}, r"^GitHub refused the username lookup\. Enter"),
            ("github", 429, {"message": "Too Many Requests"}, "GitHub is limiting requests"),
            ("github", 502, {"message": "Server Error"}, r"GitHub could not answer the username lookup \(HTTP 502\)"),
            ("github", 400, {"message": "Bad Request"}, r"GitHub could not answer the username lookup \(HTTP 400\)"),
            ("gitlab", 401, {"message": "401 Unauthorized"}, "GitLab refused the username lookup"),
            ("gitlab", 403, {"message": "403 Forbidden"}, "GitLab refused the username lookup"),
            ("gitlab", 429, {"message": "Retry later"}, "GitLab is limiting requests"),
            ("gitlab", 503, {"message": "Service Unavailable"}, r"GitLab could not answer the username lookup \(HTTP 503\)"),
            ("gitlab", 404, {"message": "404 Not Found"}, r"GitLab could not answer the username lookup \(HTTP 404\)"),
            ("gitlab", 200, "<html>proxy sign-in</html>", "GitLab gave an unexpected answer"),
            ("gitlab", 200, {"message": "not a list"}, "GitLab gave an unexpected answer"),
        ]
        for forge, status, payload, message, *headers in cases:
            with self.subTest(forge=forge, status=status, payload=payload):
                accounts.cache.clear()
                _, stop = serve(status, payload, *headers)
                self.addCleanup(stop)
                with self.assertRaises(ValueError) as caught:
                    if forge == "github":
                        accounts.github_id("octocat")
                    else:
                        accounts.gitlab_id("alice", "https://gitlab.example", "pat")
                error = str(caught.exception)
                self.assertRegex(error, message)
                self.assertNotIn("no user", error)
                self.assertIn("numeric", error)
                self.assertEqual(accounts.cache, {})

    def test_failed_operator_lookup_suggests_the_explicit_form(self):
        _, stop = serve(403, {"message": "API rate limit exceeded"})
        self.addCleanup(stop)
        with self.assertRaisesRegex(ValueError, "username:numeric-id"):
            accounts.resolve_operator("octocat", {"github"})

    def test_resolve_leaves_gitlab_names_pending_until_a_token_exists(self):
        _, stop = serve(200, {"id": 1024025, "type": "User"})
        self.addCleanup(stop)
        seen = []
        rows = [dict(provider="github", url="https://github.com/org/repo", requester_ids=["torvalds", 5]),
                dict(provider="gitlab", url="https://gitlab.com/group/proj", requester_ids=["alice"])]
        first = accounts.resolve(rows, notice=seen.append)
        self.assertEqual([row["requester_ids"] for row in first], [[1024025, 5], ["alice"]])
        self.assertEqual(accounts.pending(first), ["alice"])
        self.assertEqual(seen, ["Resolved GitHub user torvalds to account 1024025."])
        self.assertEqual(rows[0]["requester_ids"], ["torvalds", 5])
        with patch.object(accounts, "gitlab_id", return_value=7) as lookup:
            second = accounts.resolve(first, token="pat", notice=seen.append)
        lookup.assert_called_once_with("alice", "https://gitlab.com", "pat", verify=True)
        self.assertEqual(second[1]["requester_ids"], [7])
        self.assertEqual(accounts.pending(second), [])
        self.assertEqual(seen[-1], "Resolved GitLab user alice to account 7.")

    def test_operator_username_resolves_on_the_configured_forge(self):
        _, stop = serve(200, {"id": 1024025, "type": "User"})
        self.addCleanup(stop)
        self.assertEqual(accounts.resolve_operator("alice:123", {"github", "gitlab"}), "alice:123")
        self.assertEqual(accounts.resolve_operator("torvalds", {"github"}), "torvalds:1024025")
        self.assertEqual(accounts.resolve_operator("alice", {"gitlab"}), "alice")
        with patch.object(accounts, "gitlab_id", return_value=7) as lookup:
            self.assertEqual(accounts.resolve_operator("alice", {"gitlab"}, base="https://gitlab.com", token="pat"), "alice:7")
        lookup.assert_called_once_with("alice", "https://gitlab.com", "pat", verify=True)
        with self.assertRaisesRegex(ValueError, "username:numeric-id"):
            accounts.resolve_operator("alice", {"github", "gitlab"})
        for bad in ("bad name", "alice:", ":123", "alice:0"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                accounts.resolve_operator(bad, {"github"})
