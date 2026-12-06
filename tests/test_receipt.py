import sys
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cursor_pr import cli, comment, engine, providers, publication, receipt, source
sys.path.insert(0, str(Path(__file__).resolve().parent))  # seams.py, a helper beside the tests
import seams  # noqa: E402


APP = source.File("app.py", "@@ -0,0 +1 @@\n+x = 1\n", "added")
OTHER = source.File("other.py", "@@ -0,0 +1 @@\n+y = 2\n", "added")
LOGO = source.File("logo.png", "", "added", True, known_no_text=True)


def report(**extra):
    base = {"provider": "claude", "state": "reviewed", "model_invocations": 1, "cache_hit": False,
            "estimated_input_tokens": 2314, "max_input_tokens": 6000, "full_input_tokens": 2314, "model_usage": None,
            "findings": [], "checks": [],
            "coverage": {"changed": 3, "text": 3, "reviewed": 3, "skipped": 0, "excluded": 0, "no_text": 0}}
    return dict(base, **extra)


class ReceiptTests(unittest.TestCase):
    def test_usage_is_read_from_each_cli(self):
        self.assertEqual(receipt.usage_totals({"inputTokens": 4, "cacheReadTokens": 66, "cacheWriteTokens": 7,
                                               "outputTokens": 9}),
                         {"input": 4, "cached": 66, "cache_write": 7, "output": 9})
        self.assertEqual(receipt.usage_totals({"input_tokens": 10, "cached_input_tokens": 3, "output_tokens": 2}),
                         {"input": 10, "cached": 3, "output": 2})
        self.assertEqual(receipt.usage_totals({"input_tokens": 7, "cache_read_input_tokens": 5, "cache_creation_input_tokens": 1,
                                               "output_tokens": 1}), {"input": 7, "cached": 5, "cache_write": 1, "output": 1})
        self.assertEqual(receipt.usage_totals({"input_tokens": True, "output_tokens": "9"}), {})
        self.assertEqual(receipt.usage_totals(None), {})

    def test_lines_name_the_cost_and_the_coverage(self):
        lines = receipt.render(receipt.build(report(
            model_usage={"input_tokens": 2900, "output_tokens": 120},
            findings=[{"path": "a", "evidence": "verified"}, {"path": "b", "evidence": "unverified"}],
            checks=[{"state": "complete", "findings": []}, {"state": "could-not-check", "findings": []}],
            static_checks=[{"state": "complete", "findings": [{}, {}]}], dropped=[{}, {}])))
        self.assertEqual(lines, [
            "Receipt: 1 model call. Prompt 2,314 of 6,000 estimated input tokens; the CLI reported 2,900 input and 120 output tokens.",
            "Coverage: 3 of 3 text files reviewed (100%). Skipped for budget: 0. Not reviewable: 0. Outside the selection: 0. "
            "Findings: 2 model and 2 static; 2 dropped; 1 without a quote to check. Checks: 2 of 3 complete."])

    def test_states_without_a_model_call_and_without_text(self):
        estimate = receipt.build(report(state="estimate", model_invocations=0, coverage={"reviewed": 0, "text": 3}))
        self.assertEqual(receipt.render(estimate)[0],
                         "Receipt: estimate only, no model call. Prompt 2,314 of 6,000 estimated input tokens.")
        self.assertEqual(receipt.render(receipt.build(report(
                state="over-budget", model_invocations=0, estimated_input_tokens=9120, full_input_tokens=9120,
                coverage={"reviewed": 0, "text": 4})))[0],
                         "Receipt: over budget, no model call. Prompt 9,120 of 6,000 estimated input tokens.")
        tier_refusal = receipt.build(report(state="over-budget", estimated_input_tokens=11500,
                                            max_input_tokens=12000, prompt_limit=10500))
        self.assertIn("Prompt 11,500 of 10,500 estimated input tokens.", receipt.render(tier_refusal)[0])
        # A degraded review sent less than the whole change, so both sizes are worth stating.
        self.assertEqual(receipt.render(receipt.build(report(
                state="degraded", estimated_input_tokens=5000, full_input_tokens=9120)))[0],
                         "Receipt: 1 model call. Prompt 5,000 of 6,000 estimated input tokens. "
                         "The first pass was estimated at 9,120 tokens before trimming.")
        trimmed = receipt.build(report(state="degraded", estimated_input_tokens=11750, full_input_tokens=11500,
                                       max_input_tokens=12000, first_prompt_limit=10500))
        self.assertIn("The first pass was estimated at 11,500 tokens before trimming.", receipt.render(trimmed)[0])
        self.assertEqual(receipt.render(receipt.build(report(coverage={"reviewed": 0, "text": 0, "no_text": 2})))[1],
                         "Coverage: no text files to review. Skipped for budget: 0. Not reviewable: 2. Outside the selection: 0. "
                         "Findings: 0 model and 0 static; 0 dropped; 0 without a quote to check. "
                         "Checks: 0 of 0 complete.")

    def test_estimate_and_model_failure_review_nothing(self):
        for flags, expected in ((["--estimate"], "estimate"), ([], "model-unavailable")):
            with self.subTest(state=expected), tempfile.TemporaryDirectory() as tmp:
                args = cli.parser().parse_args(["--change", "org/repo#1", "--repo", tmp, "--cache-dir", tmp,
                                                "--max-input-tokens", "6000", *flags])
                with patch.object(cli, "forge_change", return_value=source.Change("a" * 40, [APP], "org/repo#1")), \
                     patch.object(cli, "scan_files", return_value=[]), \
                     patch.object(engine, "invoke", side_effect=source.ReviewError("model failed")):
                    value, _ = cli.run_request(args)
                self.assertEqual(value["state"], expected)
                self.assertEqual((value["coverage"]["reviewed"], value["coverage"]["skipped"]), (0, 0))
                self.assertEqual(value["receipt"]["coverage"], {"reviewed": 0, "text": 1, "percent": 0})
                if expected == "model-unavailable":
                    self.assertEqual(value["failed_coverage"], ["app.py"])
                    with seams.seam("post_comment", publication) as post:
                        cli.publish("org/repo#1", value["head"], value)
                    self.assertIn("- Not reviewed (pass failed): ` app.py `", post.call_args.args[3])

    def test_receipt_reports_cache_reads_and_writes(self):
        line = receipt.render(receipt.build(report(model_usage={"cacheReadTokens": 66})))[0]
        self.assertIn("the CLI reported 66 cache read tokens", line)
        usage = {"input_tokens": 7, "cache_read_input_tokens": 5, "cache_creation_input_tokens": 1, "output_tokens": 2}
        line = receipt.render(receipt.build(report(model_usage=usage)))[0]
        self.assertIn("7 uncached input and 5 cache read and 1 cache write and 2 output tokens", line)

    def test_partial_coverage_does_not_round_to_full_or_zero(self):
        for reviewed, text, percent in ((199, 200, 99.5), (2999, 3000, 99.9), (1, 3000, 0.1)):
            with self.subTest(reviewed=reviewed, text=text):
                value = receipt.build(report(coverage={"reviewed": reviewed, "text": text}))
                self.assertEqual(value["coverage"]["percent"], percent)
                self.assertIn(f"({percent}%)", receipt.render(value)[1])

    def test_a_degraded_review_counts_the_files_it_kept(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        big = source.File("big.py", "@@ -0,0 +1,400 @@\n" + "".join(f"+value_{n} = compute({n})\n" for n in range(400)), "added")
        args = cli.parser().parse_args(["--change", "org/repo#1", "--repo", tmp.name, "--cache-dir", str(Path(tmp.name) / "cache"),
                                        "--max-input-tokens", "2500"])
        with patch.object(cli, "forge_change", return_value=source.Change("a" * 40, [APP, big], "org/repo#1")), \
             patch.object(cli, "scan_files", return_value=[]), \
             patch.object(engine, "invoke", return_value={"findings": [], "dropped": [], "cursor_usage": None}), \
             patch.object(cli.drift, "forge", return_value={"state": "could-not-check", "behind": None, "both": [], "references": []}):
            report, _ = cli.run_request(args)
        self.assertEqual((report["state"], report["degraded"]), ("degraded", ["big.py"]))
        self.assertEqual((report["coverage"]["reviewed"], report["coverage"]["skipped"]), (1, 1))
        self.assertEqual(report["receipt"]["coverage"], {"reviewed": 1, "text": 2, "percent": 50})

    def test_the_lines_carry_nothing_from_the_change(self):
        hostile = report(findings=[{"path": "@all", "title": "[x](https://evil.example)", "message": "y"}],
                         model_usage={"input_tokens": 5})
        text = "".join(receipt.render(receipt.build(hostile)))
        self.assertNotIn("@all", text)
        self.assertNotIn("evil.example", text)

    def test_a_review_ends_its_summary_with_the_receipt(self):
        posts = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        args = cli.parser().parse_args(["--change", "org/repo#1", "--repo", tmp.name, "--cache-dir", str(Path(tmp.name) / "cache"),
                                        "--max-input-tokens", "6000", "--path", "app.py"])

        def invoke(prompt, model, anchors, **kwargs):
            return {"findings": [], "dropped": [], "cursor_usage": {"input_tokens": 2900, "output_tokens": 120}}
        missing = source.File("big.py", "", "modified", absent=True)
        malformed = source.File("truncated.py", "@@ -1,2 +1,2 @@\n+x\n", "modified")
        change = source.Change("a" * 40, [APP, LOGO, OTHER, missing, malformed], "org/repo#1")
        with patch.object(cli, "forge_change", return_value=change), \
             patch.object(cli, "scan_files", return_value=[]), patch.object(engine, "invoke", side_effect=invoke), \
             patch.object(cli.drift, "forge", return_value={"state": "could-not-check", "behind": None, "both": [], "references": []}), \
             patch.object(cli.buildinfo, "version", return_value="v0.11.0"), patch.dict(os.environ, {"REVIEW_PROVIDER": "cursor"}), \
             seams.seam("post_comment", publication, side_effect=lambda *args, **kwargs: posts.append(args[3])):
            report, code = cli.run_request(args)
            cli.publish("org/repo#1", report["head"], report)
        self.assertEqual((code, report["state"]), (2, "partial"))
        self.assertEqual(report["receipt"]["coverage"], {"reviewed": 1, "text": 2, "percent": 50})
        self.assertEqual(report["receipt"]["usage"], {"input": 2900, "output": 120})
        self.assertIn("Coverage: 1 of 2 text files reviewed (50%). Skipped for budget: 0. Not reviewable: 1. Outside the selection: 4. "
                      "Unavailable patches: 2.", posts[0])
        self.assertIn("; the CLI reported 2,900 input and 120 output tokens.", posts[0])
        self.assertTrue(posts[0].endswith("Checks: 0 of 0 complete.\n\nReview by [Assay PR Agent](https://pr-agent.assay.guide/) "
                                          "` v0.11.0 ` · Cursor Agent, provider default model.\n"), posts[0])

    def test_visual_receipt_counts_hunks_shown_and_fits_in_the_comment(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = cli.parser().parse_args(["--change", "org/repo#1", "--repo", tmp, "--cache-dir", tmp,
                                            "--max-input-tokens", "6000", "--visual", "--post"])
            license = source.File("LICENSE", "@@ -0,0 +1 @@\n+License text\n", "added")
            change = source.Change("a" * 40, [APP, license], "org/repo#1")
            result = {"visual": {"summary": "Adds configuration.", "changes": [], "hotspots": []}, "cursor_usage": None}
            with patch.object(cli, "forge_change", return_value=change), \
                 patch.object(cli, "scan_files", return_value=[]), patch.object(engine, "invoke", return_value=result), \
                 seams.seam("evidence", comment, publication, return_value=["line " + "x" * 300] * 100), \
                 patch.object(cli.buildinfo, "version", return_value="main@c9c6c72"), \
                 patch.dict(os.environ, {"REVIEW_PROVIDER": "cursor"}), seams.seam("post_comment", publication) as post:
                value, _ = cli.run_request(args)
        self.assertEqual(value["receipt"]["coverage"], {"reviewed": 1, "text": 2, "percent": 50})
        body = post.call_args.args[3]
        self.assertLessEqual(len(body.encode()), cli.visual.MAX_COMMENT_BYTES)
        self.assertIn("Coverage: 1 of 2 text files reviewed (50%).", body)
        self.assertIn("Text counted only: 1.", body)
        self.assertTrue(body.endswith("\n\nReview by [Assay PR Agent](https://pr-agent.assay.guide/) ` main@c9c6c72 ` · "
                                      "Cursor Agent, provider default model.\n"), body)

    def test_cache_hit_does_not_republish_the_same_review(self):
        project = SimpleNamespace(key="github/org/repo", visibility="private")
        value = report(omitted=["big.py"], coverage={"reviewed": 1, "text": 1, "excluded": 1, "unavailable": 1})
        head = "a" * 40
        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge") as forge:
            for invocations in (1, 0):
                value.update(model_invocations=invocations, cache_hit=not invocations)
                value["receipt"] = receipt.build(value)
                cli.publish("org/repo#1", head, value, project=project, state=Path(tmp))
            value["coverage"].update(text=2, unavailable=0)
            value["receipt"] = receipt.build(value)
            cli.publish("org/repo#1", head, value, project=project, state=Path(tmp))
            first, second, corrected = (call.kwargs["publication"] for call in forge.call_args_list)
            self.assertFalse(first["AlreadyPosted"])
            self.assertTrue(second["AlreadyPosted"])
            self.assertNotEqual(first["Body"], second["Body"])
            self.assertFalse(corrected["AlreadyPosted"])
            self.assertIn("Coverage: 1 of 2 text files reviewed (50%).", corrected["Body"])

    def test_check_count_can_change_without_a_change_in_visible_evidence(self):
        project = SimpleNamespace(key="github/org/repo", visibility="private")
        head = "a" * 40
        finding = {"path": "app.py", "line": 1, "rule": "example", "message": "x" * 200}
        check = {"tool": "example", "state": "complete", "findings": [finding] * 100}
        extra = {"tool": "another", "state": "could-not-check", "reason": "x" * 350, "findings": []}
        reading = {"summary": "Adds configuration.", "changes": [], "hotspots": []}
        diff_map = dict(cli.visual.survey([APP]), shown=[APP.path])
        value = report(head=head, omitted=[], map=diff_map, visual=reading, checks=[check, extra])
        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge") as forge:
            baseline = cli.visual.comment(value, cli.evidence(value))
            value["receipt"] = receipt.build(value)
            cli.publish("org/repo#1", head, value, project=project, state=Path(tmp))
            extra["state"] = "complete"
            extra["findings"] = [finding]
            self.assertEqual(cli.visual.comment(value, cli.evidence(value)), baseline)
            value["receipt"] = receipt.build(value)
            cli.publish("org/repo#1", head, value, project=project, state=Path(tmp))
        updated = forge.call_args.kwargs["publication"]
        self.assertFalse(updated["AlreadyPosted"])
        self.assertIn("Checks: 2 of 2 complete.", updated["Body"])

    def test_evidence_omitted_for_the_receipt_does_not_republish_the_same_comment(self):
        project = SimpleNamespace(key="github/org/repo", visibility="private")
        head = "a" * 40
        rows = [f"evidence {i:03} " + "x" * 200 for i in range(120)]
        diff_map = dict(cli.visual.survey([APP]), shown=[APP.path])
        for mode, extra, evidence_owner, evidence_name in (
            ("visual", {"map": diff_map}, publication, "evidence"),  # publish reads it where it lives now
            ("regular", {"qualgen": {}}, cli.history, "summary"),
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp, \
                 patch.object(evidence_owner, evidence_name, return_value=rows) as evidence:
                value = report(head=head, omitted=[], **extra)
                with seams.seam("post_comment", publication) as post:
                    cli.publish("org/repo#1", head, value)
                    baseline = post.call_args.args[3]
                    value["receipt"] = receipt.build(value)
                    cli.publish("org/repo#1", head, value)
                    fitted = post.call_args.args[3]
                hidden = next(i for i, row in enumerate(rows) if row in baseline and row not in fitted)
                edited = rows.copy()
                edited[hidden] = rows[hidden].replace("x", "y")
                with patch.object(source, "run_forge") as forge:
                    cli.publish("org/repo#1", head, value, project=project, state=Path(tmp))
                    value.update(model_invocations=0, cache_hit=True)
                    value["receipt"] = receipt.build(value)
                    cli.publish("org/repo#1", head, value, project=project, state=Path(tmp))
                    evidence.return_value = edited
                    cli.publish("org/repo#1", head, value, project=project, state=Path(tmp))
                    edited[0] = rows[0].replace("x", "z")
                    cli.publish("org/repo#1", head, value, project=project, state=Path(tmp))
                first, cached, retry, updated = (call.kwargs["publication"] for call in forge.call_args_list)
                self.assertNotEqual(first["Body"], cached["Body"])
                self.assertTrue(cached["AlreadyPosted"])
                self.assertEqual(cached["Body"], retry["Body"])
                self.assertTrue(retry["AlreadyPosted"])
                self.assertNotEqual(first["Body"], updated["Body"])
                self.assertFalse(updated["AlreadyPosted"])

    def test_pending_publication_from_an_older_worker_still_deduplicates(self):
        project = SimpleNamespace(key="github/org/repo", visibility="private")
        head = "a" * 40
        old = report(omitted=[])
        del old["coverage"]
        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge") as forge:
            cli.publish("org/repo#1", head, old, project=project, state=Path(tmp))
            old["receipt"] = receipt.build(old)
            cli.publish("org/repo#1", head, old, project=project, state=Path(tmp))
        retry = forge.call_args.kwargs["publication"]
        self.assertTrue(retry["AlreadyPosted"])
        self.assertIn("Coverage: counts unavailable for this saved review.", retry["Body"])

    def test_cached_retry_recognizes_an_existing_receipt_based_key(self):
        project = SimpleNamespace(key="github/org/repo", visibility="private")
        head = "a" * 40
        rows = [f"evidence {i:03} " + "x" * 200 for i in range(120)]
        value = report(head=head, omitted=[], map=dict(cli.visual.survey([APP]), shown=[APP.path]))
        value["receipt"] = receipt.build(value)
        baseline = "\n".join(cli.visual.comment(value, rows)) + "\n"
        old_body = "\n".join(cli.visual.comment(value, rows, receipt_lines=receipt.render(value["receipt"]))) + "\n"
        old_key = receipt.dedupe_body(baseline, value)
        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge") as forge, \
             seams.seam("evidence", comment, publication, return_value=rows):
            source.post_comment(project, 1, head, old_body, Path(tmp), dedupe_body=old_key)
            value.update(model_invocations=0, cache_hit=True)
            value["receipt"] = receipt.build(value)
            cli.publish("org/repo#1", head, value, project=project, state=Path(tmp))
            self.assertEqual(len(list((Path(tmp) / "publications").glob("*.posted"))), 1)
        first, retried = (call.kwargs["publication"] for call in forge.call_args_list)
        self.assertNotEqual(first["Body"], retried["Body"])
        self.assertTrue(retried["AlreadyPosted"])

    def test_replacement_confirmation_survives_a_failed_deduplication_marker(self):
        project = SimpleNamespace(key="github/org/repo", visibility="private")
        head = "a" * 40
        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge") as forge:
            state = Path(tmp)
            job = (project.key, 1, 81)
            path = source.replacement_receipt(state, job, head)
            with patch.object(source, "private_file", side_effect=OSError("marker write failed")), \
                 self.assertLogs("cursor_pr.source", level="WARNING"):
                source.post_comment(project, 1, head, "Replacement summary", state, legacy_dedupe_body="legacy",
                                    recovery=(path, "reviewed"))
            self.assertEqual(source.receipt_state(path), "reviewed")
            self.assertIsNone(source.receipt_state(source.replacement_receipt(state, job, "b" * 40)))
            self.assertEqual(len(list((state / "publications").glob("*.posted"))), 1)
            path.unlink(missing_ok=True)  # Queue settlement removes the link and keeps the exact summary marker.
            source.post_comment(project, 1, head, "Replacement summary", state)
            source.post_comment(project, 1, head, "Different summary", state)
        self.assertEqual([call.kwargs["publication"]["AlreadyPosted"] for call in forge.call_args_list],
                         [False, True, False])

    def test_replacement_uses_one_confirmation_when_queue_and_publications_are_separate(self):
        project = SimpleNamespace(key="github/org/repo", visibility="private")
        head = "a" * 40
        write_receipt = source.durable_private_file
        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge") as forge:
            original = Path(tmp) / "original"
            state = original / "forge"
            path = source.replacement_receipt(original / "queue", (project.key, 1, 81), head)

            def stop_after_confirmation(record, outcome):
                write_receipt(record, outcome)
                raise cli.Stopped("interrupted after confirmation")

            with patch.object(source, "durable_private_file", side_effect=stop_after_confirmation), \
                 self.assertRaises(cli.Stopped):
                source.post_comment(project, 1, head, "Replacement summary", state, recovery=(path, "reviewed"))
            moved = original.rename(Path(tmp) / "moved")
            state = moved / "forge"
            path = moved / path.relative_to(original)
            self.assertEqual(source.receipt_state(path), "reviewed")
            self.assertTrue(path.is_symlink())
            other = source.replacement_receipt(moved / "queue", (project.key, 1, 82), head)
            other.symlink_to(path.readlink())
            self.assertIsNone(source.receipt_state(other))
            path.unlink()
            source.post_comment(project, 1, head, "Replacement summary", state)
        self.assertEqual([call.kwargs["publication"]["AlreadyPosted"] for call in forge.call_args_list], [False, True])

    def test_replacement_records_confirmation_when_the_durable_write_fails(self):
        project = SimpleNamespace(key="github/org/repo", visibility="private")
        head = "a" * 40
        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge") as forge:
            state = Path(tmp)
            path = source.replacement_receipt(state, (project.key, 1, 81), head)
            with patch.object(source, "durable_private_file", side_effect=OSError("fsync failed")):
                source.post_comment(project, 1, head, "Replacement summary", state, recovery=(path, "reviewed"))
            self.assertEqual(source.receipt_state(path), "reviewed")
            source.post_comment(project, 1, head, "Replacement summary", state)
        self.assertEqual([call.kwargs["publication"]["AlreadyPosted"] for call in forge.call_args_list], [False, True])

    def test_a_marker_write_failure_preserves_the_forges_acknowledgement(self):
        project = SimpleNamespace(key="github/org/repo", visibility="private")
        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge") as forge, \
             patch.object(source, "private_file", side_effect=OSError("marker write failed")), \
             self.assertLogs("cursor_pr.source", level="WARNING"):
            source.post_comment(project, 1, "a" * 40, "Summary", Path(tmp))
        forge.assert_called_once()

    def test_replacement_can_publish_when_the_receipt_link_is_unavailable(self):
        project = SimpleNamespace(key="github/org/repo", visibility="private")
        head = "a" * 40
        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge") as forge:
            state = Path(tmp) / "forge"
            path = source.replacement_receipt(Path(tmp) / "queue", (project.key, 1, 81), head)
            with patch.object(Path, "symlink_to", side_effect=PermissionError("links are unavailable")), \
                 self.assertLogs("cursor_pr.source", level="WARNING"):
                source.post_comment(project, 1, head, "Replacement summary", state, recovery=(path, "reviewed"))
            self.assertIsNone(source.receipt_state(path))
            source.post_comment(project, 1, head, "Replacement summary", state)
        self.assertEqual([call.kwargs["publication"]["AlreadyPosted"] for call in forge.call_args_list], [False, True])

    def test_replacement_syncs_the_queue_receipt_before_posting(self):
        project = SimpleNamespace(key="github/org/repo", visibility="private")
        head = "a" * 40
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "forge"
            path = source.replacement_receipt(Path(tmp) / "queue", (project.key, 1, 81), head)
            synced = []
            sync = os.fsync

            def track_sync(descriptor):
                info = os.fstat(descriptor)
                synced.append((info.st_dev, info.st_ino))
                sync(descriptor)

            def forge(*args, **options):
                for directory in (path.parent, path.parent.parent):
                    info = directory.stat()
                    self.assertIn((info.st_dev, info.st_ino), synced)

            with patch.object(os, "fsync", side_effect=track_sync), patch.object(source, "run_forge", side_effect=forge):
                source.post_comment(project, 1, head, "Replacement summary", state, recovery=(path, "reviewed"))
            self.assertEqual(source.receipt_state(path), "reviewed")

    def test_obsolete_confirmation_directory_does_not_block_publication(self):
        project = SimpleNamespace(key="github/org/repo", visibility="private")
        head = "a" * 40
        list_directory = Path.iterdir
        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge") as forge:
            state = Path(tmp)
            obsolete = state / "publications" / "confirmed"
            obsolete.mkdir(parents=True)
            path = source.replacement_receipt(state, (project.key, 1, 81), head)

            def deny_obsolete(directory):
                if directory == obsolete:
                    raise PermissionError("obsolete confirmation directory is unreadable")
                return list_directory(directory)

            with patch.object(Path, "iterdir", deny_obsolete):
                source.post_comment(project, 1, head, "Ordinary summary", state)
                source.post_comment(project, 1, head, "Replacement summary", state, recovery=(path, "reviewed"))
                self.assertEqual(source.receipt_state(path), "reviewed")
                source.post_comment(project, 1, head, "Replacement summary", state)
        self.assertEqual([call.kwargs["publication"]["AlreadyPosted"] for call in forge.call_args_list],
                         [False, False, True])

    def test_failed_forge_write_cannot_record_a_replacement_confirmation(self):
        project = SimpleNamespace(key="github/org/repo", visibility="private")
        head = "a" * 40
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(source, "run_forge", side_effect=source.ReviewError("forge refused")):
            state = Path(tmp)
            path = source.replacement_receipt(state, (project.key, 1, 81), head)
            with self.assertRaisesRegex(source.ReviewError, "forge refused"):
                source.post_comment(project, 1, head, "Replacement summary", state, recovery=(path, "reviewed"))
            self.assertIsNone(source.receipt_state(path))
            self.assertEqual(list((state / "publications").glob("*.posted")), [])

    def test_legacy_alias_does_not_confirm_a_different_fitted_body(self):
        project = SimpleNamespace(key="github/org/repo", visibility="private")
        head = "a" * 40
        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge") as forge:
            state = Path(tmp)
            source.post_comment(project, 1, head, "First fitted review", state, dedupe_body="first",
                                legacy_dedupe_body="legacy")
            source.post_comment(project, 1, head, "Older worker retry", state, dedupe_body="legacy")
            source.post_comment(project, 1, head, "New visible evidence", state, dedupe_body="second",
                                legacy_dedupe_body="legacy")
            source.post_comment(project, 1, head, "First fitted retry", state, dedupe_body="first",
                                legacy_dedupe_body="legacy")
            source.post_comment(project, 1, head, "Legacy rendering retry", state, dedupe_body="legacy")
        self.assertEqual([call.kwargs["publication"]["AlreadyPosted"] for call in forge.call_args_list],
                         [False, False, False, True, True])

    def test_a_replacement_receipt_is_not_a_legacy_match_for_a_different_summary(self):
        project = SimpleNamespace(key="github/org/repo", visibility="private")
        head = "a" * 40
        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "run_forge") as forge:
            state = Path(tmp)
            receipt = source.replacement_receipt(state, (project.key, 1, 81), head)
            source.post_comment(project, 1, head, "Original replacement", state, dedupe_body="legacy",
                                recovery=(receipt, "reviewed"))
            for _ in range(2):
                source.post_comment(project, 1, head, "Different fitted summary", state, dedupe_body="fitted",
                                    legacy_dedupe_body="legacy")
            self.assertEqual(source.receipt_state(receipt), "reviewed")
        self.assertEqual([call.kwargs["publication"]["AlreadyPosted"] for call in forge.call_args_list],
                         [False, False, True])


if __name__ == "__main__":
    unittest.main()
