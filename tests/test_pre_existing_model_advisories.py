"""The opt-in lane for model-identified pre-existing defects, evaluated on a diff that holds both a
pre-existing defect and a true regression, with a stubbed provider answer."""
from collections import Counter
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cursor_pr import checks, cli, comment, engine, publication, source
sys.path.insert(0, str(Path(__file__).resolve().parent))  # seams.py, a helper beside the tests
import seams  # noqa: E402

BASE_SOURCE = ("def mean(items):\n"
               "    count = 0\n"
               "    for item in items:\n"
               "        count += item\n"
               "    return count / len(items)\n")
HEAD_SOURCE = BASE_SOURCE + ("\n"
                             "def first(items):\n"
                             "    return items[1]\n")
REGRESSION = {"relevant_file": "stats.py", "start_line": 8, "end_line": 8, "severity": "high",
              "issue_header": "Off by one", "issue_content": "first() returns the second item, and fails on one item.",
              "relevant_code": "    return items[1]"}
PRE_EXISTING = {"relevant_file": "stats.py", "start_line": 5, "end_line": 5, "severity": "medium",
                "issue_header": "Empty input", "issue_content": "mean([]) raises ZeroDivisionError.",
                "relevant_code": "    return count / len(items)"}
# Cites a line the change adds: the lane never takes one, whatever the model calls it.
MISLABELED = dict(REGRESSION, issue_header="Mislabeled", issue_content="Reported as pre-existing.")


class ModelAdvisoryLaneTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        (self.root / "stats.py").write_text(BASE_SOURCE)
        self.git("add", "stats.py")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        (self.root / "stats.py").write_text(HEAD_SOURCE)
        self.git("commit", "-qam", "Add first()")
        self.head = self.git("rev-parse", "HEAD")
        self.prompts = self.root / "prompts"
        self.prompts.mkdir()
        self.answer(pre_existing=[PRE_EXISTING, MISLABELED])
        env = patch.dict(os.environ, {"PATH": str(self.root) + os.pathsep + os.environ["PATH"], "GH_TOKEN": "fixture",
                                      "REVIEW_STATE_DIR": str(self.root / "state")})
        env.start()
        self.addCleanup(env.stop)
        for name in ("REVIEW_MAX_INPUT_TOKENS", *cli.FINDINGS_SETTINGS.values()):
            os.environ.pop(name, None)

    def answer(self, *, pre_existing, issues=(REGRESSION,)):
        review = {"key_issues_to_review": list(issues)}
        if pre_existing is not None:
            review["pre_existing_defects"] = pre_existing
        envelope = {"type": "result", "subtype": "success", "is_error": False, "result": json.dumps({"review": review})}
        shim = self.root / "cursor-agent"
        shim.write_text("#!/usr/bin/env python3\nimport pathlib,sys,uuid\n"
                        f"pathlib.Path({str(self.prompts)!r}, uuid.uuid4().hex).write_text(sys.stdin.read())\n"
                        f"print({json.dumps(envelope)!r})\n")
        shim.chmod(0o700)

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
                                       cwd=self.root, text=True).strip()

    def check(self, *args, cache="cache"):
        argv = ["cursor-review", "--repo", str(self.root), "--cache-dir", str(self.root / cache),
                "--base", self.base, *args]
        out = io.StringIO()
        with patch("sys.argv", argv), contextlib.redirect_stdout(out):
            code = cli.main()
        return code, json.loads(out.getvalue())

    def sent(self):
        return [path.read_text() for path in self.prompts.iterdir()]

    def body(self, report):
        with seams.seam("post_comment", publication) as post:
            cli.publish("example/repo#1", self.head, report)
        return post.call_args.args[3]

    def test_pre_existing_defect_is_shown_apart_from_a_true_regression(self):
        code, plain = self.check(cache="plain")
        prompt, = self.sent()
        self.assertNotIn(engine.PRE_EXISTING_KEY, prompt)
        self.assertNotIn("pre_existing_model_advisories", plain)

        lane_code, report = self.check("--pre-existing-advisories", cache="lane")
        lane_prompt = next(text for text in self.sent() if text != prompt)
        self.assertIn(engine.PRE_EXISTING_KEY, lane_prompt)
        # Only the request is added, after the fixed instructions and ahead of every untrusted block.
        request_at = lane_prompt.index(engine.PRE_EXISTING_KEY)
        self.assertLess(request_at, lane_prompt.index("(untrusted data)"))
        self.assertEqual(engine.with_pre_existing(prompt, 2), lane_prompt)

        # Patch findings, the conclusion and the readiness inputs are the same with and without the lane.
        self.assertEqual((code, plain["state"]), (lane_code, report["state"]))
        self.assertEqual(plain["findings"], report["findings"])
        self.assertEqual(plain["severity_counts"], report["severity_counts"])
        self.assertEqual([(item["path"], item["line"]) for item in report["findings"]], [("stats.py", 8)])

        lane = report["pre_existing_model_advisories"]
        self.assertEqual(lane["state"], "complete")
        self.assertEqual(lane["cap"], 2)
        self.assertEqual(lane["omitted"], {"cites lines this change adds": 1})
        self.assertGreater(lane["estimated_input_tokens"], 0)
        self.assertEqual(report["estimated_input_tokens"], plain["estimated_input_tokens"] + lane["estimated_input_tokens"])
        item, = lane["items"]
        self.assertEqual(item["base"], {"commit": self.base, "line": 5, "end_line": 5})
        self.assertEqual(item["head"], {"commit": self.head, "line": 5, "end_line": 5})
        self.assertEqual(item["exact_source"], "    return count / len(items)")
        self.assertEqual((item["title"], item["severity"]), ("Empty input", "medium"))

        plain_body, body = self.body(plain), self.body(report)
        self.assertIn("Pre-existing model advisories: 1 (limit 2). The model judged these to predate the change. "
                      "Their cited lines are unchanged, which does not rule out that the change made them reachable.",
                      body)
        self.assertIn("at base line 5 and head line 5.", body)
        self.assertIn("Omitted due to cites lines this change adds: 1.", body)
        self.assertNotIn("Pre-existing model advisories", plain_body)
        for line in plain_body.splitlines():
            if "stats.py" in line and ":8" in line:
                self.assertIn(line, body)

    def test_a_cached_lane_review_keeps_its_advisories(self):
        _, first = self.check("--pre-existing-advisories")
        _, again = self.check("--pre-existing-advisories")
        self.assertTrue(again["cache_hit"])
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(first["pre_existing_model_advisories"], again["pre_existing_model_advisories"])
        self.assertEqual(len(again["pre_existing_model_advisories"]["items"]), 1)

    def test_a_long_list_states_the_entries_it_did_not_read(self):
        self.answer(pre_existing=[MISLABELED] * 13)
        _, report = self.check("--pre-existing-advisories")
        self.assertEqual(report["pre_existing_model_advisories"]["omitted"],
                         {"cites lines this change adds": 12, "entries past the first 12 not read": 1})

    def test_a_missing_list_is_disclosed_and_an_empty_one_is_an_answer(self):
        for listed, cache, expected in ((None, "missing", ("omitted", "the answer holds no advisory list")),
                                        ([], "empty", ("complete", None))):
            with self.subTest(listed=listed):
                self.answer(pre_existing=listed)
                if listed is None:
                    self.assertNotIn("pre_existing_defects", (self.root / "cursor-agent").read_text())
                _, report = self.check("--pre-existing-advisories", cache=cache)
                lane = report["pre_existing_model_advisories"]
                self.assertEqual((lane["state"], lane.get("reason")), expected)
                self.assertEqual(lane["items"], [])
                body = self.body(report)
                if listed is None:
                    self.assertIn("Pre-existing model advisories omitted: the answer holds no advisory list.", body)
                else:
                    self.assertIn("Pre-existing model advisories: 0 (limit 2).", body)

    def test_advisories_never_shorten_a_patch_finding_in_the_comment(self):
        _, report = self.check("--pre-existing-advisories")
        regression, = report["findings"]
        lane = report["pre_existing_model_advisories"]
        item = lane["items"][0]
        scanner = {"cap": 3, "omitted": {}, "items": [
            {"path": "stats.py", "rule": "SC2086", "message": "Quote.", "base": item["base"], "head": item["head"],
             "exact_source": item["exact_source"]}] * 3}
        plain = dict(report, pre_existing_model_advisories=None, pre_existing_advisories=None)
        # Add patch findings while the plain comment still shows every one in full: the last one that fits
        # leaves less room than the advisory sections need.
        findings = []
        while True:
            message = f"Finding {len(findings)}: " + "detail " * 60
            candidate = [*findings, dict(regression, line=8, message=message)]
            if "shortened" in self.body(dict(plain, findings=candidate)):
                break
            findings = candidate
        self.assertGreater(len(findings), 3)
        slack = cli.FORGE_COMMENT_BYTES - len(self.body(dict(plain, findings=findings)).encode())
        self.assertLess(slack, 1000)
        many = [dict(item, message="m" * 300, title=f"Advisory {index}") for index in range(4)]
        heavy = dict(report, findings=findings, pre_existing_advisories=scanner,
                     pre_existing_model_advisories=dict(lane, items=many, cap=4))
        body = self.body(heavy)
        self.assertLessEqual(len(body.encode()), cli.FORGE_COMMENT_BYTES)
        self.assertNotIn("shortened", body)
        for issue in findings:
            self.assertIn(issue["message"], body)
        self.assertNotIn("Advisory 3", body)
        # With a little more room the section shows what fits and counts the rest.
        lighter = self.body(dict(heavy, findings=findings[:-3]))
        self.assertNotIn("shortened", lighter)
        self.assertIn("Pre-existing scanner advisories: 3 (limit 3).", lighter)
        self.assertIn("lines of the pre-existing model advisory section omitted from this comment.", lighter)
        # Rows are kept in order: the shown model rows are the heading and the items right after it.
        shown = [line for line in lighter.splitlines() if "Advisory " in line]
        if shown:
            self.assertIn("Pre-existing model advisories: 4 (limit 4).", lighter)
        indexes = [int(line.split("Advisory ")[1][0]) for line in shown]
        self.assertEqual(indexes, list(range(len(indexes))))

    def test_a_section_that_fits_whole_is_shown_without_room_for_a_notice(self):
        heading = "Pre-existing scanner advisories: 0 (limit 3)."
        label = "lines of the pre-existing scanner advisory section"
        self.assertGreater(len(cli.lines_notice(1, label)), 60)
        self.assertEqual(cli.fit_section([heading], 60, label), heading + "\n")
        self.assertEqual(cli.fit_section([heading, "x" * 200], 60, label), "")
        self.assertEqual(cli.fit_section([], 60, label), "")

    def test_advisory_rows_fit_in_order(self):
        rows = ["Heading", "x" * 200, "short"]
        text = cli.fit_leading_rows(rows, len("Heading\n2 lines of a section omitted from this comment.\n") + 10,
                                    "lines of a section")
        self.assertEqual(text, "Heading\n2 lines of a section omitted from this comment.\n")
        self.assertEqual(cli.fit_leading_rows(["x" * 80], 60, "lines of a section"),
                         "1 line of a section omitted from this comment.\n")
        self.assertNotIn("short", text)
        self.assertEqual(cli.fit_leading_rows(rows, 1000, "lines of a section"), "Heading\n" + "x" * 200 + "\nshort\n")

    def test_a_malformed_advisory_list_leaves_the_findings_alone(self):
        _, plain = self.check(cache="plain")
        self.answer(pre_existing="not a list")
        _, report = self.check("--pre-existing-advisories", cache="malformed")
        self.assertEqual(plain["findings"], report["findings"])
        lane = report["pre_existing_model_advisories"]
        self.assertEqual((lane["items"], lane["omitted"]), ([], {"malformed advisory list": 1}))

    def test_lane_is_omitted_with_a_reason_when_the_budget_has_no_room(self):
        _, estimate = self.check("--estimate")
        exact = str(estimate["estimated_input_tokens"])
        code, report = self.check("--pre-existing-advisories", "--max-input-tokens", exact)
        self.assertEqual(code, 0)
        prompt, = self.sent()
        self.assertNotIn(engine.PRE_EXISTING_KEY, prompt)
        self.assertEqual(report["estimated_input_tokens"], estimate["estimated_input_tokens"])
        lane = report["pre_existing_model_advisories"]
        self.assertEqual(lane["state"], "omitted")
        self.assertTrue(lane["reason"].startswith("token budget: the first prompt would be "), lane["reason"])
        self.assertIn("Pre-existing model advisories omitted: token budget", self.body(report))
        planned = dict(report["pre_existing_model_advisories"], state="planned")
        self.assertIn("Pre-existing model advisories were not evaluated.",
                      self.body(dict(report, pre_existing_model_advisories=planned)))
        self.assertEqual([(item["path"], item["line"]) for item in report["findings"]], [("stats.py", 8)])

    def test_a_finding_past_the_cap_still_blocks_an_advisory_on_its_lines(self):
        low = dict(PRE_EXISTING, severity="low", issue_header="Regression on an unchanged line")
        self.answer(pre_existing=[PRE_EXISTING], issues=(REGRESSION, low))
        _, report = self.check("--pre-existing-advisories", "--max-findings", "1")
        self.assertEqual([(item["line"], item.get("beyond_cap", False)) for item in report["findings"]],
                         [(8, False), (PRE_EXISTING["start_line"], True)])
        lane = report["pre_existing_model_advisories"]
        self.assertEqual((lane["items"], lane["omitted"]), ([], {"overlaps a patch finding": 1}))

    def test_lane_failures_are_disclosed_and_leave_the_findings_alone(self):
        _, plain = self.check(cache="plain")
        def partly(lane, *args, **kwargs):
            lane["omitted"]["advisory limit"] += 1
            raise OSError("unreadable")

        with patch.object(cli, "model_proofs", side_effect=partly):
            _, failed = self.check("--pre-existing-advisories", cache="failed")
        real = engine.parse_answer

        def without_list(*args, **kwargs):
            result = real(*args, **kwargs)
            result.pop("pre_existing", None)
            return result

        with patch.object(engine, "parse_answer", side_effect=without_list):
            _, missing = self.check("--pre-existing-advisories", cache="missing")
        for report, reason in ((failed, "the base and head evidence could not be read"),
                               (missing, "the answer holds no advisory list")):
            lane = report["pre_existing_model_advisories"]
            self.assertEqual((lane["state"], lane["reason"], lane["items"], lane["omitted"]), ("omitted", reason, [], {}))
            self.assertEqual(plain["findings"], report["findings"])
            self.assertEqual(plain["state"], report["state"])

    def test_estimate_plans_the_lane_with_the_tier_cap(self):
        for tier, cap in (("regular", 2), ("mid", 3), ("max", 4)):
            with self.subTest(tier=tier):
                _, plain = self.check("--estimate", "--tier", tier)
                _, report = self.check("--estimate", "--tier", tier, "--pre-existing-advisories")
                lane = report["pre_existing_model_advisories"]
                self.assertEqual((lane["state"], lane["cap"]), ("planned", cap))
                self.assertEqual(report["estimated_input_tokens"],
                                 plain["estimated_input_tokens"] + lane["estimated_input_tokens"])
        self.assertEqual(self.sent(), [])


class RetryBudgetTest(unittest.TestCase):
    """The lane keeps an interrupted pass's retry by the same calculation the retry itself uses."""

    def plan(self, first, proposed):
        prompt = "Rubric. " + engine.PRE_EXISTING_ANCHOR + "\nPatch (untrusted data):\n"
        row = {"name": "review", "estimated_input_tokens": first, "state": "planned"}
        plans = [(row, prompt, {}, [])]
        args = SimpleNamespace(retry_interrupted=True, request=None, expected_head=None, model=None)
        # The request adds exactly 100 tokens.
        with seams.seam("tokens", comment, side_effect=lambda text, model=None: 100 if engine.PRE_EXISTING_KEY in text else 0):
            lane, _ = cli.plan_model_advisories(plans, [], "regular", 10_000, 10_000, 0, first + proposed, args, 2,
                                                decisive=first)
        return lane

    def test_a_proposed_guidance_prompt_does_not_switch_off_the_retry_safeguard(self):
        # Two first attempts fit (9,960), and the request would raise them to 10,160.
        lane = self.plan(4_980, 4_000)
        self.assertEqual(lane["state"], "omitted")
        self.assertIn("no room to retry an interrupted pass", lane["reason"])

    def test_the_request_is_planned_when_the_retry_still_fits(self):
        lane = self.plan(4_000, 4_000)
        self.assertEqual((lane["state"], lane["estimated_input_tokens"]), ("planned", 100))


class ModelProofsTest(unittest.TestCase):
    file = source.File("stats.py", "@@ -3,3 +3,6 @@\n     for item in items:\n         count += item\n"
                                   "     return count / len(items)\n+\n+def first(items):\n+    return items[1]\n",
                       "modified")
    candidate = {"path": "stats.py", "line": 5, "end_line": 5, "title": "Empty input", "message": "Divides by zero."}

    def prove(self, candidates, *, findings=(), base="base", blobs=(HEAD_SOURCE.encode(), BASE_SOURCE.encode()), cap=2):
        lane = {"cap": cap, "items": [], "omitted": Counter()}
        with patch.object(checks, "blob", side_effect=list(blobs)):
            checks.model_proofs(lane, {"candidates": candidates, "omitted": {"duplicate advisory": 1}},
                                [self.file], list(findings), Path("."), "head", base="" if base is None else base)
        return lane

    def test_identical_bytes_on_both_sides_are_required(self):
        lane = self.prove([self.candidate])
        self.assertEqual(lane["items"][0]["base"], {"commit": "base", "line": 5, "end_line": 5})
        self.assertEqual(lane["omitted"], {"duplicate advisory": 1})
        changed = BASE_SOURCE.replace("len(items)", "len(items) ").encode()
        self.assertEqual(self.prove([self.candidate], blobs=(HEAD_SOURCE.encode(), changed))["omitted"],
                         {"duplicate advisory": 1, "base and head differ": 1})

    def test_insufficient_evidence_is_omitted_with_its_reason(self):
        cases = (
            (dict(findings=[{"path": "stats.py", "line": 4, "end_line": 6}]), "overlaps a patch finding"),
            (dict(base=None), "unavailable base revision"),
            (dict(blobs=(None, BASE_SOURCE.encode())), "head source unavailable or over the size limit"),
            (dict(blobs=(HEAD_SOURCE.encode(), None)), "base source unavailable or over the size limit"),
            (dict(blobs=(b"short\n", BASE_SOURCE.encode())), "head source unavailable or over the size limit"),
        )
        for options, reason in cases:
            with self.subTest(reason=reason):
                lane = self.prove([self.candidate], **options)
                self.assertEqual(lane["items"], [])
                self.assertEqual(lane["omitted"][reason], 1)
        spans_added = dict(self.candidate, end_line=6)
        self.assertEqual(self.prove([spans_added])["omitted"]["no contiguous base lines"], 1)

    def test_sources_are_read_within_the_size_limit_and_only_cited_lines_are_kept(self):
        reads = []

        def read(root, revision, path, limit=None, **kwargs):
            reads.append((revision, limit))
            return {"head": HEAD_SOURCE, "base": BASE_SOURCE}[revision].encode()

        second = dict(self.candidate, line=4, end_line=4, title="Other")
        lane = {"cap": 2, "items": [], "omitted": Counter()}
        with patch.object(checks, "blob", side_effect=read):
            checks.model_proofs(lane, {"candidates": [self.candidate, second]}, [self.file], [], Path("."), "head",
                                base="base")
        self.assertEqual(len(lane["items"]), 2)
        self.assertEqual(reads, [("head", checks.MODEL_SOURCE_BYTES), ("base", checks.MODEL_SOURCE_BYTES)] * 2)
        self.assertEqual(checks.cited_lines(b"a\nb\nc\nd", 2, 3), [b"b", b"c"])
        self.assertIsNone(checks.cited_lines(b"a\nb", 2, 3))

    def test_the_cap_counts_shown_advisories_only(self):
        second = dict(self.candidate, line=4, end_line=4, title="Other")
        lane = self.prove([self.candidate, second], cap=1)
        self.assertEqual(len(lane["items"]), 1)
        self.assertEqual(lane["omitted"]["advisory limit"], 1)


class CandidateParsingTest(unittest.TestCase):
    def test_a_plain_review_never_reads_the_list(self):
        patch_text = "@@ -1,2 +1,3 @@\n a = 1\n b = 2\n+c = a / 0\n"
        file = source.File("calc.py", patch_text, "modified")
        prompt, anchors, _, _ = engine.pack([file], [])
        review = {"key_issues_to_review": [], "pre_existing_defects": [
            {"relevant_file": "calc.py", "start_line": 1, "end_line": 1, "issue_header": "Old",
             "issue_content": "Old defect.", "relevant_code": "a = 1"},
            {"relevant_file": "calc.py", "start_line": 2, "end_line": 2, "issue_header": "Misquoted",
             "issue_content": "Quote differs.", "relevant_code": "b = 3"},
            {"relevant_file": "calc.py", "start_line": 2, "end_line": 2, "issue_header": "Unquoted",
             "issue_content": "No quote."}]}
        raw = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                          "result": json.dumps({"review": review})})
        self.assertNotIn("pre_existing", engine.parse_answer(raw, anchors))
        lane = engine.parse_answer(raw, anchors, pre_existing=True)["pre_existing"]
        self.assertEqual([item["title"] for item in lane["candidates"]], ["Old"])
        self.assertEqual(lane["omitted"], {"quoted code does not match the cited lines": 1,
                                           "no exact quote of the cited lines": 1})
        # An entry that fails in an unexpected way is left out alone; the valid one before it stays.
        real = engine.finding
        calls = iter((real, None, real, real))

        def odd(*args, **kwargs):
            chosen = next(calls)
            if chosen is None:
                raise TypeError("odd entry")
            return chosen(*args, **kwargs)

        with patch.object(engine, "finding", side_effect=odd):
            lane = engine.parse_answer(raw, anchors, pre_existing=True)["pre_existing"]
        self.assertEqual([item["title"] for item in lane["candidates"]], ["Old"])
        self.assertEqual(lane["omitted"], {"malformed advisory": 1, "no exact quote of the cited lines": 1})
        self.assertIsNone(engine.with_pre_existing("Patch (untrusted data):\n" + engine.PRE_EXISTING_ANCHOR, 2))


if __name__ == "__main__":
    unittest.main()
