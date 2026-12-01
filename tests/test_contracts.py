import asyncio
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import httpx

from cursor_pr import contracts
from cursor_pr.config import Project

BASE, PRODUCER, CONSUMER, MOVED = (letter * 40 for letter in "abcd")
DIALECT = "https://json-schema.org/draft/2020-12/schema"
CONFIG = contracts.CONFIG
USE = "service.schema.json"
SECOND, OTHER_USE = "e" * 40, "worker.schema.json"
TARGET = "main"


def schema(**members):
    return {"$schema": DIALECT, **members}


class TestSiblingContracts(unittest.TestCase):
    def compare(self, *, use=None, head_reads=None, common=BASE, sibling_repo=None, producer=1,
                sibling_branches=None, many=False, gitlab=False, extra=None, statuses=None,
                inventory_count=None, consumer_path=USE, producer_paths=None, selected=(),
                preimages=None, tip=BASE, listing_body="", bulky=False, environment=None,
                recorded_base=BASE, hanging=False, deadline=None, lagging_inventory=None,
                compare_timeout=False, rewound=None, third_use=None, hang_read=None, fail_read=None):
        provider = "gitlab" if gitlab else "github"
        origin = "https://gitlab.example/prefix" if gitlab else "https://github.com"
        project = Project(provider, origin + "/org/repo", "org/repo", Path("."), frozenset({1}))
        config = schema(properties={"region": {"type": "string"}, "other": {"type": "string"}})
        documents = {
            (BASE, CONFIG): config,
            (PRODUCER, CONFIG): schema(properties={"other": {"type": "string"}}),
            (CONSUMER, CONFIG): config,
            (CONSUMER, USE): schema(properties={"select": {"$ref": "config.schema.json#/properties/region"}})
            if use is None else use,
        }
        if extra:
            documents.update(extra)
        changes = {1: PRODUCER, 2: CONSUMER}
        paths = {1: producer_paths or {CONFIG: "modified"}, 2: {consumer_path: "added" if consumer_path == USE else "modified"}}
        if third_use is not None:
            # A second consumer, listed after the first.
            changes[3] = SECOND
            paths[3] = {OTHER_USE: "added"}
            documents.update({(SECOND, CONFIG): config, (SECOND, OTHER_USE): third_use})
        for number, status in (statuses or {}).items():
            for path in paths[number]:
                paths[number][path] = status
        calls, reads, pages = [], {}, []
        prefix = "/prefix/api/v4/projects/org/repo" if gitlab else "/repos/org/repo"
        collection = "/merge_requests" if gitlab else "/pulls"
        repo = project.slug if sibling_repo is None else sibling_repo

        async def respond(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.host, "gitlab.example" if gitlab else "api.github.com")
            path = request.url.path.removeprefix(prefix)
            calls.append(path)
            result, headers = None, None
            if path == "":
                result = {"id": 7}
            elif path == collection:
                result = [{"iid" if gitlab else "number": n, "description" if gitlab else "body": listing_body}
                          for n in ((1, 2, 3) if hanging or third_use is not None else (1, 2))]
                if many:
                    headers = {"X-Next-Page": "2"}
            elif path == collection + "/3" and hanging:
                await asyncio.sleep(30)
            elif path in (collection + "/1", collection + "/2", collection + "/3"):
                number = int(path[-1])
                reads[number] = reads.get(number, 0) + 1
                if (number, reads[number]) == hang_read:
                    await asyncio.sleep(30)
                if (number, reads[number]) == fail_read:
                    return httpx.Response(502)
                head = (head_reads or {}).get((number, reads[number]), changes[number])
                branch = (sibling_branches or {}).get(number, TARGET)
                if gitlab:
                    result = {"web_url": project.change_url(number), "iid": number, "state": "opened",
                              "sha": head, "target_branch": branch, "source_project_id": 7,
                              "target_project_id": 7, "changes_count": str(len(paths[number])) if inventory_count is None else inventory_count,
                              "diff_refs": {"head_sha": head, "base_sha": recorded_base}}
                    if bulky:
                        result["description"] = "d" * contracts.MAX_RESPONSE
                else:
                    result = {"html_url": project.change_url(number), "number": number, "state": "open",
                              "head": {"sha": head, "repo": {"full_name": repo if number == 2 else project.slug}},
                              "base": {"sha": BASE, "ref": branch, "repo": {"full_name": project.slug}},
                              "changed_files": len(paths[number])}
                    if bulky:
                        result["body"] = "d" * contracts.MAX_RESPONSE
            elif path == "/repository/compare" and gitlab:
                self.assertEqual(request.url.params["from"], tip)
                number = next(n for n, sha in changes.items() if sha == request.url.params["to"])
                result = {"compare_timeout": compare_timeout, "diffs": [{"new_path": name, "old_path": name, "new_file": status == "added",
                                     "deleted_file": status == "removed", "renamed_file": False}
                                    for name, status in paths[number].items()]}
            elif path.endswith(("/files", "/diffs")):
                files = paths[int(path.split("/")[2])]
                # A diff from a lagging base also lists what the target changed since.
                files = {**files, **(lagging_inventory or {}).get(int(path.split("/")[2]), {})}
                if gitlab:
                    result = [{"new_path": name, "new_file": status == "added", "deleted_file": status == "removed",
                               "renamed_file": False} for name, status in files.items()]
                else:
                    result = [{"filename": name, "status": status} for name, status in files.items()]
                key = "diff" if gitlab else "patch"
                for row in result if bulky else ():
                    row[key] = "+" * contracts.MAX_RESPONSE
            elif path.startswith("/contents/"):
                self.assertEqual(request.headers["Accept"], "application/vnd.github.raw+json")
                result = documents.get((request.url.params["ref"], path.removeprefix("/contents/")))
            elif path.startswith("/repository/files/"):
                name = path.removeprefix("/repository/files/").removesuffix("/raw")
                result = documents.get((request.url.params["ref"], name))
            elif path == "/branches/main" and not gitlab:
                result = {"name": TARGET, "commit": {"sha": tip}}
            elif path == "/repository/branches/main":
                result = {"name": TARGET, "commit": {"id": BASE}}
            elif path == "/repository/merge_base":
                refs = request.url.params.get_list("refs[]")
                if refs == [recorded_base, tip]:
                    result = {"id": recorded_base if rewound is None else rewound}
                elif refs[0] == tip:
                    result = {"id": (preimages or {}).get(refs[1], BASE)}
                else:
                    self.assertTrue(set(refs) <= set(changes.values()))
                    result = {"id": common}
            elif path.startswith("/compare/"):
                left, right = path.removeprefix("/compare/").split("...")
                pages.append(request.url.params.get("page"))
                if left in (BASE, tip):
                    result = {"merge_base_commit": {"sha": (preimages or {}).get(right, BASE)}}
                else:
                    self.assertTrue({left, right} <= set(changes.values()))
                    result = {"merge_base_commit": {"sha": common}}
                if request.url.params.get("page") in (None, "1"):
                    # The first page lists every changed file with its patch.
                    result["files"] = [{"filename": "uv.lock", "patch": "+" * contracts.MAX_RESPONSE}]
            if result is None:
                return httpx.Response(404)
            return httpx.Response(200, content=json.dumps(result), headers=headers)

        report = {"advisories": [], "capped": False, "stale": 0, "unavailable": 0}
        env = {"GITLAB_API_BASE": origin + "/api/v4"} if gitlab else {}
        env.update(environment or {})
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                work = contracts.compare(contracts.Forge(project, client), producer, changes[producer], selected, report)
                await contracts.within_deadline(work, report, 30 if deadline is None else deadline)
        with patch.dict(os.environ, env, clear=True):
            try:
                asyncio.run(run())
            except contracts.Capped:
                report["capped"] = True
            except (contracts.Unavailable, httpx.HTTPError):
                report["unavailable"] += 1
        self.pages = pages
        return report, calls

    def test_github_reads_the_live_target_tip_not_the_recorded_base(self):
        # Both changes record BASE, but the target has since moved to MOVED and neither head contains it.
        report, calls = self.compare(tip=MOVED)
        self.assertIn("/branches/main", calls)
        self.assertEqual(report["advisories"], [])
        self.assertTrue(report["current_behind"])
        self.assertNotIn("behind", report)
        self.assertIn("did not run: this change is not current with the target",
                      "\n".join(contracts.summary(report)))

    def test_gitlab_lagging_diff_base_asks_whether_the_head_contains_the_live_tip(self):
        # GitLab still records OLD as the diff base, but the target fast-forwarded to BASE inside both heads.
        report, calls = self.compare(gitlab=True, recorded_base=MOVED)
        self.assertIn("/repository/merge_base", calls)
        self.assertEqual(len(report["advisories"]), 1, report)
        self.assertNotIn("behind", report)
        report, _ = self.compare(gitlab=True, recorded_base=MOVED, preimages={CONSUMER: MOVED})
        self.assertEqual(report["advisories"], [])
        self.assertEqual(report["behind"], 1)

    def test_gitlab_lagging_diff_base_reads_the_inventory_from_the_live_tip(self):
        # The producer's own diff still lists the consumer file the target edited since its recorded base.
        lagging = {1: {USE: "modified"}}
        report, calls = self.compare(gitlab=True, recorded_base=MOVED, lagging_inventory=lagging)
        self.assertIn("/repository/compare", calls)
        self.assertEqual(len(report["advisories"]), 1, report)
        self.assertNotIn("overlap", report)
        # A merge request whose recorded base is the tip keeps reading its own diff.
        report, calls = self.compare(gitlab=True)
        self.assertNotIn("/repository/compare", calls)

    def test_diverged_sibling_is_counted_once_and_not_left_unchecked(self):
        report, _ = self.compare(common=MOVED, hanging=True, deadline=0.5)
        self.assertEqual(report["stale"], 1)
        self.assertEqual(report["unchecked"], 1)

    def test_gitlab_comparison_cut_short_is_capped_not_taken_as_the_inventory(self):
        for timeout in (True, None):
            with self.subTest(compare_timeout=timeout):
                report, _ = self.compare(gitlab=True, recorded_base=MOVED, compare_timeout=timeout)
                self.assertEqual(report["advisories"], [])
                self.assertTrue(report["capped"])

    def test_gitlab_recorded_base_the_target_no_longer_contains_is_not_current(self):
        # The target was reset behind the recorded base: their merge base is the tip, not the recorded base.
        report, calls = self.compare(gitlab=True, recorded_base=MOVED, rewound=BASE)
        self.assertEqual(report["advisories"], [])
        self.assertTrue(report["current_behind"])
        self.assertNotIn("/repository/compare", calls)

    def test_deadline_counts_negative_results_not_yet_confirmed(self):
        report, _ = self.compare(hanging=True, deadline=0.5, use=schema(description="unrelated"))
        self.assertTrue(report["timed_out"])
        self.assertEqual(report["advisories"], [])
        self.assertEqual(report["unchecked"], 2)

    def test_example_data_with_a_reference_key_is_not_indirection(self):
        previously = schema(allOf=[{"examples": [{"$ref": "#/definitions/sample"}],
                                    "default": {"nested": {"$ref": "x"}}}],
                            properties={"select": {"type": "string",
                                                   "examples": [{"$ref": "#/sample"}]}})
        report, _ = self.compare(extra={(BASE, USE): previously}, statuses={2: "modified"})
        self.assertEqual(len(report["advisories"]), 1, report)
        self.assertNotIn("indirection", report)
        # A reference in a real subschema is still indirection.
        previously = schema(allOf=[{"$ref": "#/definitions/sample"}])
        report, _ = self.compare(extra={(BASE, USE): previously}, statuses={2: "modified"})
        self.assertEqual(report["advisories"], [])
        self.assertTrue(report["indirection"])

    def test_property_named_like_a_data_keyword_is_still_searched(self):
        previously = schema(properties={"select": {"type": "object", "properties": {
            "examples": {"$ref": "config.schema.json#/properties/region"}}}})
        report, _ = self.compare(extra={(BASE, USE): previously}, statuses={2: "modified"})
        self.assertEqual(report["advisories"], [])
        self.assertTrue(report["indirection"])

    def test_embedded_resource_named_like_the_configuration_schema_is_uncomparable(self):
        embedded = {"$id": "config.schema.json", "properties": {"region": {"type": "string"}}}
        for side in ("preimage", "head"):
            with self.subTest(side=side):
                use = schema(**{"$defs": {"cfg": embedded}},
                             properties={"select": {"$ref": "config.schema.json#/properties/region"}})
                extra = {(BASE, USE): schema(**{"$defs": {"cfg": embedded}})} if side == "preimage" else {}
                report, _ = self.compare(use=use, extra=extra, statuses={2: "modified"} if extra else None)
                self.assertEqual(report["advisories"], [])
                self.assertTrue(report["unsupported_reference_scope"])
        # An embedded resource under another name leaves the configuration reference intact.
        use = schema(**{"$defs": {"other": {"$id": "other.schema.json"}}},
                     properties={"select": {"$ref": "config.schema.json#/properties/region"}})
        report, _ = self.compare(use=use)
        self.assertEqual(len(report["advisories"]), 1, report)

    def test_unrelated_absolute_or_other_embedded_id_keeps_the_file_comparable(self):
        for identifier in ("https://example.com/schemas/address.json", "urn:example:address", "other.schema.json"):
            with self.subTest(identifier=identifier):
                use = schema(**{"$defs": {"address": {"$id": identifier, "type": "object"}}},
                             properties={"select": {"$ref": "config.schema.json#/properties/region"}})
                report, _ = self.compare(use=use)
                self.assertEqual(len(report["advisories"]), 1, report)
                self.assertNotIn("unsupported_reference_scope", report)
        # One that resolves to the configuration schema or to this file's own URI still blocks it.
        for identifier in ("config.schema.json", USE, "https://example.com/config.schema.json", "../config.schema.json",
                           "https://example.com/config%2Eschema.json"):
            with self.subTest(identifier=identifier):
                use = schema(**{"$defs": {"cfg": {"$id": identifier}}},
                             properties={"select": {"$ref": "config.schema.json#/properties/region"}})
                report, _ = self.compare(use=use)
                self.assertEqual(report["advisories"], [])
                self.assertTrue(report["unsupported_reference_scope"])

    def test_rows_limit_applies_after_a_sibling_that_filled_it_moves(self):
        many = schema(properties={f"site{n}": {"$ref": "config.schema.json#/properties/region"}
                                  for n in range(contracts.MAX_REFS)})
        one = schema(properties={"select": {"$ref": "config.schema.json#/properties/region"}})
        # Sibling 2 fills the limit, then moves before the final recheck.
        report, _ = self.compare(use=many, third_use=one, head_reads={(2, 3): MOVED})
        self.assertEqual([row["consumer"] for row in report["advisories"]], [3], report)
        self.assertFalse(report["capped"])
        self.assertNotIn("_over", report)
        # When nothing moves, the limit still holds and is disclosed.
        report, _ = self.compare(use=many, third_use=one)
        self.assertEqual(len(report["advisories"]), contracts.MAX_REFS)
        self.assertTrue(report["capped"])

    def test_deadline_during_the_final_recheck_counts_kept_and_negative_siblings(self):
        # Sibling 2 is kept, sibling 3 has no interaction; the deadline hits sibling 2's final read.
        report, _ = self.compare(third_use=schema(description="unrelated"), hang_read=(2, 3), deadline=0.5)
        self.assertTrue(report["timed_out"])
        self.assertEqual(report["advisories"], [])
        self.assertEqual(report["unconfirmed"], 1)
        self.assertEqual(report["unchecked"], 2)

    def test_subschema_keywords_follow_the_declared_dialect(self):
        # Draft 7 has no prefixItems, so its value is extension data there; 2020-12 evaluates it.
        for dialect, counts in ((contracts.DRAFT7, True), (DIALECT, False)):
            with self.subTest(dialect=dialect):
                previously = {"$schema": dialect, "prefixItems": [{"$ref": "#/elsewhere"}],
                              "$defs" if dialect == DIALECT else "x-defs": {}}
                use = {"$schema": dialect, "prefixItems": [{"$id": "config.schema.json"}],
                       "properties": {"select": {"$ref": "config.schema.json#/properties/region"}}}
                report, _ = self.compare(use=use, extra={(BASE, USE): previously}, statuses={2: "modified"})
                self.assertEqual(len(report["advisories"]), 1 if counts else 0, report)
        # Draft 7 does evaluate additionalItems and definitions-free dependencies schemas.
        previously = {"$schema": contracts.DRAFT7, "dependencies": {"a": {"$ref": "#/elsewhere"}, "b": ["a"]}}
        report, _ = self.compare(use={"$schema": contracts.DRAFT7, "properties": {
            "select": {"$ref": "config.schema.json#/properties/region"}}},
            extra={(BASE, USE): previously}, statuses={2: "modified"})
        self.assertEqual(report["advisories"], [])
        self.assertTrue(report["indirection"])

    def test_definitions_hold_embedded_resources_in_newer_dialects_too(self):
        use = schema(definitions={"cfg": {"$id": "config.schema.json"}},
                     properties={"select": {"$ref": "config.schema.json#/properties/region"}})
        report, _ = self.compare(use=use)
        self.assertEqual(report["advisories"], [])
        self.assertTrue(report["unsupported_reference_scope"])

    def test_nested_schema_with_its_own_dialect_fails_closed(self):
        use = schema(allOf=[{"$schema": contracts.DRAFT7, "type": "object"}],
                     properties={"select": {"$ref": "config.schema.json#/properties/region"}})
        report, _ = self.compare(use=use)
        self.assertEqual(report["advisories"], [])
        self.assertTrue(report["unsupported_reference_scope"])

    def test_extension_keyword_data_is_neither_a_reference_nor_an_embedded_resource(self):
        use = schema(**{"x-metadata": {"$id": "config.schema.json", "owner": {"$ref": "#/elsewhere"}}},
                     properties={"select": {"$ref": "config.schema.json#/properties/region"},
                                 "other": {"type": "string", "x-origin": {"$ref": "#/a"}}})
        previously = schema(**{"x-metadata": {"$id": "config.schema.json", "$ref": "#/b"}},
                            properties={"other": {"type": "string", "x-origin": {"$ref": "#/a"}}})
        report, _ = self.compare(use=use, extra={(BASE, USE): previously}, statuses={2: "modified"})
        self.assertEqual(len(report["advisories"]), 1, report)
        self.assertNotIn("unsupported_reference_scope", report)
        self.assertNotIn("indirection", report)

    def test_sibling_that_moves_after_its_advisory_is_confirmed_is_withdrawn(self):
        # Reads of sibling 2: listing snapshot, after its inventory, and the final recheck.
        report, _ = self.compare(head_reads={(2, 3): MOVED})
        self.assertEqual(report["advisories"], [])
        self.assertEqual(report["stale"], 1)
        self.assertNotIn("target_head", report)
        # Without that move the same run keeps the advisory.
        report, _ = self.compare()
        self.assertEqual(len(report["advisories"]), 1)
        self.assertEqual(report["stale"], 0)

    def test_deadline_drops_advisories_not_confirmed_against_the_final_target(self):
        # Sibling 2 produces an advisory; the deadline ends the run while sibling 3 is read.
        report, _ = self.compare(hanging=True, deadline=0.5)
        self.assertTrue(report["timed_out"])
        self.assertEqual(report["advisories"], [])
        self.assertNotIn("target_head", report)
        self.assertEqual(report["unconfirmed"], 1)
        self.assertEqual(report["unchecked"], 1)
        text = "\n".join(contracts.summary(report))
        self.assertNotIn("Change #2", text)
        self.assertIn("did not finish: it reached its time limit with up to 1 sibling change(s) unchecked", text)
        self.assertIn("left out 1 advisory(ies) not confirmed against the final target", text)

    def test_a_matching_sibling_costs_no_reads_beyond_the_final_pass(self):
        report, calls = self.compare()
        self.assertEqual(len(report["advisories"]), 1)
        # Each change: its first read, the read after its inventory, and one in the final pass.
        self.assertEqual(calls.count("/pulls/1"), 3)
        self.assertEqual(calls.count("/pulls/2"), 3)
        self.assertEqual(calls.count("/branches/main"), 2)

    def test_draft7_ignores_an_id_beside_a_reference(self):
        site = {"$ref": "config.schema.json#/properties/other", "$id": "config.schema.json"}
        previously = {"$schema": contracts.DRAFT7, "properties": {"existing": site}}
        use = {"$schema": contracts.DRAFT7, "properties": {
            "existing": site, "select": {"$ref": "config.schema.json#/properties/region"}}}
        report, _ = self.compare(use=use, extra={(BASE, USE): previously}, statuses={2: "modified"})
        self.assertEqual(len(report["advisories"]), 1, report)
        # 2020-12 evaluates both keywords, so the same identifier still blocks the file.
        site2020 = {"allOf": [site]}
        report, _ = self.compare(use=schema(properties={"existing": site2020, "select": {
            "$ref": "config.schema.json#/properties/region"}}), extra={(BASE, USE): schema(properties={"existing": site2020})},
            statuses={2: "modified"})
        self.assertEqual(report["advisories"], [])

    def test_read_error_on_the_final_check_discloses_the_failure_and_count(self):
        report, _ = self.compare(fail_read=(1, 3))
        text = "\n".join(contracts.summary(report))
        self.assertIn("did not finish: a forge read failed", text)
        self.assertIn("left out 1 advisory(ies) not confirmed against the final target", text)
        self.assertNotIn("time limit", text)

    def test_one_failed_forge_read_is_reported_once(self):
        project = Project("github", "https://github.com/org/repo", "org/repo", Path("."), frozenset({1}))

        async def failing(forge, number, head, paths, result):
            raise httpx.ConnectError("refused")
        with patch.object(contracts, "reviewer_token", return_value="fixture"), \
             patch.object(contracts, "compare", failing):
            report = contracts.check(project, 1, PRODUCER, {CONFIG: "modified"})
        self.assertEqual(report["unavailable"], 0)
        self.assertEqual(contracts.summary(report), ["Sibling configuration comparison did not finish: a forge read failed."])

    def test_snapshots_unread_before_a_failed_forge_read_are_still_counted(self):
        project = Project("github", "https://github.com/org/repo", "org/repo", Path("."), frozenset({1}))

        async def failing(forge, number, head, paths, result):
            result["unavailable"] += 1
            raise httpx.ConnectError("refused")
        with patch.object(contracts, "reviewer_token", return_value="fixture"), \
             patch.object(contracts, "compare", failing):
            report = contracts.check(project, 1, PRODUCER, {CONFIG: "modified"})
        self.assertEqual(report["unavailable"], 1)
        self.assertEqual(contracts.summary(report), [
            "Sibling configuration comparison did not finish: a forge read failed.",
            "Sibling configuration comparison could not read 1 snapshot(s).",
        ])

    def test_an_ending_that_is_not_a_read_failure_is_not_reported_as_one(self):
        report = {"advisories": [], "capped": False, "stale": 0, "unavailable": 0}

        async def broken():
            report["advisories"].append({"producer": 1})
            raise RuntimeError("bug")
        with self.assertRaises(RuntimeError):
            asyncio.run(contracts.within_deadline(broken(), report, 5))
        self.assertNotIn("read_failed", report)
        self.assertEqual(report["unconfirmed"], 1)
        self.assertNotIn("forge read failed", "\n".join(contracts.summary(report)))

    def test_read_error_on_the_final_check_publishes_nothing(self):
        report, _ = self.compare(fail_read=(1, 3))
        self.assertEqual(report["advisories"], [])
        self.assertNotIn("target_head", report)
        self.assertEqual(report["unconfirmed"], 1)

    def test_failure_while_rendering_a_siblings_rows_keeps_none_of_them(self):
        two = schema(properties={"one": {"$ref": "config.schema.json#/properties/region"},
                                 "two": {"$ref": "config.schema.json#/properties/region"}})
        with patch.object(contracts, "withheld", side_effect=[False, ValueError("render")]):
            report, _ = self.compare(use=two)
        self.assertEqual(report["advisories"], [])
        self.assertEqual(report["unavailable"], 1)

    def test_timeout_before_the_sibling_listing_says_so(self):
        report, _ = self.compare(hang_read=(1, 1), deadline=0.5)
        self.assertTrue(report["timed_out"])
        self.assertIn("time limit before it read the sibling changes", "\n".join(contracts.summary(report)))
        report, _ = self.compare()
        self.assertNotIn("siblings_unread", report)

    def test_deadline_on_the_final_target_read_publishes_nothing(self):
        # Reads of change 1: start, after its inventory, and the final check.
        report, _ = self.compare(hang_read=(1, 3), deadline=0.5)
        self.assertTrue(report["timed_out"])
        self.assertEqual(report["advisories"], [])
        self.assertEqual(report["unconfirmed"], 1)

    def test_github_merge_base_reads_skip_the_first_page_of_file_patches(self):
        report, _ = self.compare()
        self.assertEqual(len(report["advisories"]), 1, report)
        self.assertFalse(report["capped"])
        self.assertTrue(self.pages)
        self.assertEqual(set(self.pages), {"2"})

    def test_large_descriptions_and_patches_do_not_cap_change_or_inventory_reads(self):
        for gitlab in (False, True):
            with self.subTest(gitlab=gitlab):
                report, _ = self.compare(gitlab=gitlab, bulky=True)
                self.assertEqual(len(report["advisories"]), 1, report)
                self.assertFalse(report["capped"])

    def test_pattern_past_the_regex_engine_limit_is_an_unreadable_schema_not_a_crash(self):
        use = schema(properties={"select": {"$ref": "config.schema.json#/properties/region"},
                                 "other": {"type": "string", "pattern": "a{4294967296}"}})
        report, _ = self.compare(use=use)
        self.assertEqual(report["advisories"], [])
        self.assertEqual(report["unavailable_files"], 1)

    def test_dialects_are_accepted_with_or_without_an_empty_fragment(self):
        use = {"$schema": "http://json-schema.org/draft-07/schema",
               "properties": {"select": {"$ref": "config.schema.json#/properties/region"}}}
        config = {"$schema": DIALECT + "#",
                  "properties": {"region": {"type": "string"}, "other": {"type": "string"}}}
        report, _ = self.compare(use=use, extra={(BASE, CONFIG): config, (CONSUMER, CONFIG): config})
        self.assertEqual(len(report["advisories"]), 1, report)
        self.assertEqual(report["unavailable"], 0)

    def test_stacked_pair_does_not_disclose_an_overlap(self):
        baseline = schema(properties={"select": {"type": "string"}})
        consumer = schema(properties={"select": {"$ref": "config.schema.json#/properties/region"}})
        report, _ = self.compare(extra={(BASE, USE): baseline, (PRODUCER, USE): baseline},
                                 producer_paths={CONFIG: "modified", USE: "modified"}, use=consumer,
                                 statuses={2: "modified"}, common=PRODUCER)
        self.assertEqual(report["advisories"], [])
        self.assertNotIn("overlap", report)

    def test_withheld_advisory_is_disclosed_rather_than_dropped_silently(self):
        report, _ = self.compare(environment={"REVIEW_WITHHELD_IDENTIFIERS": USE})
        self.assertEqual(report["advisories"], [])
        self.assertEqual(report["withheld"], 1)
        self.assertIn("left out 1 advisory", "\n".join(contracts.summary(report)))

    def test_long_change_descriptions_do_not_cap_the_sibling_listing(self):
        for gitlab in (False, True):
            with self.subTest(gitlab=gitlab):
                report, _ = self.compare(gitlab=gitlab, listing_body="d" * (contracts.MAX_RESPONSE // 2))
                self.assertEqual(len(report["advisories"]), 1, report)
                self.assertFalse(report["capped"])

    def test_reports_both_heads_and_locations_from_either_side_on_both_forges(self):
        for gitlab in (False, True):
            for number in (1, 2):
                with self.subTest(gitlab=gitlab, current=number):
                    report, _ = self.compare(producer=number, gitlab=gitlab)
                    self.assertEqual(report["target_head"], BASE)
                    self.assertEqual(report["advisories"], [
                        {"producer": 1, "producer_head": PRODUCER, "consumer": 2, "consumer_head": CONSUMER,
                         "key": "region", "producer_path": CONFIG, "producer_pointer": "/properties/region",
                         "consumer_path": USE, "consumer_pointer": "/properties/select/$ref"}
                    ])
                    text = "\n".join(contracts.summary(report))
                    label = "!" if gitlab else "#"
                    for fragment in (f"Change {label}1", f"Change {label}2", PRODUCER, CONSUMER, CONFIG,
                                     "/properties/region", USE, "/properties/select/$ref"):
                        self.assertIn(fragment, text)

    def test_ignores_text_wrong_key_different_target_and_stacked_heads(self):
        for options in (
            {"use": schema(description="config.schema.json#/properties/region")},
            {"use": schema(**{"$ref": "config.schema.json#/properties/other"})},
            {"sibling_branches": {2: "release"}},
            {"common": PRODUCER},
        ):
            with self.subTest(options=options):
                report, _ = self.compare(**options)
                self.assertEqual(report["advisories"], [])
                self.assertEqual(report["unavailable"], 0)

    def test_discloses_moved_heads_and_capped_discovery(self):
        for number in (1, 2):
            with self.subTest(number=number):
                report, _ = self.compare(head_reads={(number, 3 if number == 1 else 2): MOVED}, many=True)
                self.assertEqual(report["advisories"], [])
                self.assertEqual(report["stale"], 1)
                self.assertTrue(report["capped"])

    def test_never_reads_files_from_a_fork(self):
        report, calls = self.compare(sibling_repo="fork/repo")
        self.assertEqual(report["advisories"], [])
        self.assertNotIn("/pulls/2/files", calls)

    def test_escaped_consumer_pointer_and_preexisting_use_at_another_pointer(self):
        ref = {"$ref": "config.schema.json#/properties/region~1a~0b"}
        key = "region/a~b"
        config = schema(properties={key: {"type": "string"}, "other": {}})
        paths = {"existing": ref, "field/~": ref}
        documents = {(BASE, CONFIG): config, (CONSUMER, CONFIG): config,
                     (BASE, USE): schema(properties={"existing": ref})}
        report, _ = self.compare(use=schema(properties=paths), extra=documents, statuses={2: "modified"})
        row, = report["advisories"]
        self.assertEqual((row["key"], row["consumer_pointer"]), (key, "/properties/field~1~0/$ref"))
        self.assertEqual((row["producer_path"], row["producer_pointer"]), (CONFIG, "/properties/region~1a~0b"))
        self.assertIn("/properties/region~1a~0b", contracts.advisory(row, "#"))

    def test_unreadable_or_unsupported_preimage_yields_no_advisory(self):
        for previous in (None, {"properties": {}}, schema(**{"$id": "https://external.example"}),
                         schema(properties={"bad": {"type": "nonsense"}})):
            with self.subTest(previous=previous):
                report, _ = self.compare(extra={(BASE, USE): previous}, statuses={2: "modified"})
                self.assertEqual(report["advisories"], [])
                self.assertEqual(report["unavailable_files"], 1)

    def test_confirmed_deletion_and_same_file_consumer(self):
        report, _ = self.compare(extra={(PRODUCER, CONFIG): None}, statuses={1: "removed"})
        self.assertEqual(len(report["advisories"]), 1)
        report, _ = self.compare(extra={(PRODUCER, CONFIG): None})
        self.assertEqual(report["advisories"], [])
        self.assertEqual(report["unavailable"], 1)
        consumer = schema(properties={"region": {"type": "string"}, "select": {"$ref": "#/properties/region"}})
        report, _ = self.compare(extra={(CONSUMER, CONFIG): consumer}, consumer_path=CONFIG)
        self.assertEqual(report["advisories"], [])
        self.assertEqual(report["overlap"], 1)

    def test_draft7_ignores_properties_next_to_a_root_reference(self):
        use = {"$schema": contracts.DRAFT7, "$ref": "#/definitions/main",
               "properties": {"select": {"$ref": "config.schema.json#/properties/region"}}}
        report, _ = self.compare(use=use)
        self.assertEqual(report["advisories"], [])
        self.assertEqual(report["unavailable"], 0)
        self.assertTrue(report["indirection"])

    def test_moved_negative_inventory_is_disclosed_after_analysis(self):
        report, _ = self.compare(use=schema(description="unrelated"), head_reads={(2, 3): MOVED})
        self.assertEqual(report["advisories"], [])
        self.assertEqual(report["stale"], 1)

    def test_gitlab_partial_or_uninitialized_inventory_is_disclosed(self):
        for count in ("2", "", "1000+"):
            with self.subTest(count=count):
                report, _ = self.compare(inventory_count=count, gitlab=True)
                self.assertEqual(report["advisories"], [])
                self.assertTrue(report["capped"])

    def test_timeout_interrupts_a_request_waiting_for_headers(self):
        project = Project("github", "https://github.com/org/repo", "org/repo", Path("."), frozenset({1}))
        async def delayed_headers(request):
            await asyncio.sleep(10)
            self.fail("comparison should have cancelled the request")
        client = httpx.AsyncClient(transport=httpx.MockTransport(delayed_headers))
        with patch.object(contracts.httpx, "AsyncClient", return_value=client), \
             patch.object(contracts, "reviewer_token", return_value="fixture"), patch.object(contracts, "DEADLINE", 0.01):
            report = contracts.check(project, 1, PRODUCER, {CONFIG: "modified"})
        self.assertTrue(report["timed_out"])
        self.assertIn("reached its time limit", "\n".join(contracts.summary(report)))
        self.assertEqual(report["advisories"], [])

    def test_does_not_report_if_producer_also_edits_the_consumer_even_in_scoped_review(self):
        baseline = schema(properties={"select": {"type": "string"}})
        producer = {"$schema": contracts.DRAFT7, "$ref": "#/definitions/shape", **{
            "properties": baseline["properties"],
        }}
        consumer = schema(properties={"select": {"$ref": "config.schema.json#/properties/region"}})
        report, _ = self.compare(extra={(BASE, USE): baseline, (PRODUCER, USE): producer},
                                 producer_paths={CONFIG: "modified", USE: "modified"}, selected=(CONFIG,),
                                 use=consumer, statuses={2: "modified"})
        self.assertEqual(report["advisories"], [])
        self.assertEqual(report["overlap"], 1)

    def test_equivalent_paths_and_invalid_utf8_do_not_make_a_false_or_lost_advisory(self):
        previously = schema(properties={"one": {"$ref": "././nested//../../con%66ig.schema.json#%2Fpr%6Fperties%2Fregion"}})
        use = schema(properties={"one": {"$ref": "config.schema.json#/properties/region"},
                                 "bad": {"$ref": "./config.schema.json#/properties/%FF"},
                                 "new": {"$ref": "./config.schema.json#/properties/region"}})
        report, _ = self.compare(use=use, extra={(BASE, USE): previously}, statuses={2: "modified"})
        row, = report["advisories"]
        self.assertEqual(row["consumer_pointer"], "/properties/new/$ref")

    def test_draft7_same_document_indirection_cannot_be_counted_as_a_new_use(self):
        old = {"$schema": contracts.DRAFT7,
               "definitions": {"old": {"$ref": "config.schema.json#/properties/region"}},
               "properties": {"one": {"$ref": f"././{USE}#/definitions/old"}}}
        new = {"$schema": contracts.DRAFT7, "properties": {"one": {"$ref": "config.schema.json#/properties/region"}}}
        report, _ = self.compare(use=new, extra={(BASE, USE): old}, statuses={2: "modified"})
        self.assertEqual(report["advisories"], [])
        self.assertTrue(report["indirection"])

    def test_property_reference_with_its_own_base_does_not_establish_absence(self):
        exact = {"$ref": "config.schema.json#/properties/region"}
        old = schema(properties={"one": exact | {"$id": "local-service-shape"}})
        new = schema(properties={"one": exact})
        report, _ = self.compare(use=new, extra={(BASE, USE): old}, statuses={2: "modified"})
        self.assertEqual(report["advisories"], [])
        self.assertTrue(report["unsupported_reference_scope"])

    def test_anchor_preimage_does_not_hide_a_distinct_new_reference_site(self):
        config = schema(properties={"region": {"$anchor": "region", "type": "string"}})
        old = schema(properties={"existing": {"$ref": "config.schema.json#region"}})
        exact = {"$ref": "config.schema.json#/properties/region"}
        new = schema(properties={"existing": exact, "added": exact})
        report, _ = self.compare(use=new, extra={(BASE, CONFIG): config, (CONSUMER, CONFIG): config, (BASE, USE): old},
                                 statuses={2: "modified"})
        self.assertTrue(report["indirection"])
        row, = report["advisories"]
        self.assertEqual(row["consumer_pointer"], "/properties/added/$ref")

    def test_relative_reference_cannot_walk_above_the_repository(self):
        for target in ("../config.schema.json", "./nested/../../config.schema.json", "%2e%2e/config.schema.json"):
            with self.subTest(target=target):
                report, _ = self.compare(use=schema(properties={"cfg": {"$ref": target + "#/properties/region"}}))
                self.assertEqual([], report["advisories"])

    def test_unsupported_existing_uri_does_not_prove_a_new_dependency(self):
        old = schema(properties={"existing": {"$ref": "/config.schema.json#/properties/region"}})
        new = schema(properties={"existing": {"$ref": "config.schema.json#/properties/region"}})
        result, _ = self.compare(use=new, extra={(BASE, USE): old}, statuses={2: "modified"})
        self.assertEqual([], result["advisories"])
        self.assertTrue(result["unsupported_reference_scope"])

    def test_dynamic_pointer_is_not_treated_as_absence_at_the_same_site(self):
        target = "config.schema.json#/properties/region"
        old = schema(properties={"existing": {"$dynamicRef": target}})
        new = schema(properties={"existing": {"$ref": target}, "added": {"$ref": target}})
        report, _ = self.compare(use=new, extra={(BASE, USE): old}, statuses={2: "modified"})
        self.assertTrue(report["indirection"])
        row, = report["advisories"]
        self.assertEqual(row["consumer_pointer"], "/properties/added/$ref")

    def test_nested_reference_does_not_look_like_a_new_dependency(self):
        exact = {"$ref": "config.schema.json#/properties/region"}
        old = schema(properties={"existing": {"allOf": [exact]}, "example": {"examples": [exact]}})
        new = schema(properties={"existing": exact, "example": exact})
        report, _ = self.compare(use=new, extra={(BASE, USE): old}, statuses={2: "modified"})
        self.assertTrue(report["indirection"])
        row, = report["advisories"]
        self.assertEqual(row["consumer_pointer"], "/properties/example/$ref")

    def test_root_composition_cannot_prove_absence_of_a_new_direct_property_use(self):
        exact = {"$ref": "config.schema.json#/properties/region"}
        old = schema(allOf=[{"properties": {"existing": exact}}])
        new = schema(properties={"existing": exact})
        report, _ = self.compare(use=new, extra={(BASE, USE): old}, statuses={2: "modified"})
        self.assertTrue(report["indirection"])
        self.assertEqual([], report["advisories"])

    def test_control_character_in_a_direct_reference_site_discloses_coverage(self):
        target = {"$ref": "config.schema.json#/properties/region"}
        report, _ = self.compare(use=schema(properties={"not\nprintable": target, "plain": target}))
        self.assertTrue(report["capped"])
        row, = report["advisories"]
        self.assertEqual(row["consumer_pointer"], "/properties/plain/$ref")

    def test_schema_validation_remains_bounded(self):
        value = schema(examples=list(range(contracts.MAX_SCHEMA_NODES)))
        with self.assertRaises(contracts.Capped):
            contracts.schema(value)

    def test_discloses_diverged_negative_snapshot_and_refetches_current_inventory(self):
        report, calls = self.compare(use=schema(description="unrelated"), preimages={CONSUMER: MOVED})
        self.assertEqual(report["advisories"], [])
        self.assertEqual(report["stale"], 0)
        self.assertEqual(report["behind"], 1)
        self.assertIn("1 change(s) not current with the target", "\n".join(contracts.summary(report)))
        self.assertIn("/pulls/1/files", calls)
        self.assertNotIn("/pulls/2/files", calls)

    def test_invalid_unrelated_schema_does_not_hide_a_known_removal_or_overlap(self):
        invalid = "unavailable.schema.json"
        for constant in (float("nan"), float("inf"), -float("inf")):
            with self.subTest(constant=constant):
                report, _ = self.compare(extra={(BASE, invalid): schema(),
                                                (PRODUCER, invalid): schema(examples=[constant])},
                                         producer_paths={CONFIG: "modified", invalid: "modified"})
                self.assertEqual(len(report["advisories"]), 1)
                self.assertEqual(report["unavailable_files"], 1)
        report, _ = self.compare(extra={(BASE, USE): schema(), (PRODUCER, USE): {}},
                                 producer_paths={CONFIG: "modified", USE: "modified"}, statuses={2: "modified"})
        self.assertEqual(report["advisories"], [])
        self.assertEqual(report["unavailable_files"], 1)
        self.assertEqual(report["overlap"], 1)

    def test_direct_reference_site_name_cap_discloses_omission_without_hiding_other_site(self):
        ref = {"$ref": "config.schema.json#/properties/region"}
        use = schema(properties={"n" * (contracts.MAX_NAME + 1): ref, "visible": ref})
        report, _ = self.compare(use=use)
        self.assertTrue(report["capped"])
        row, = report["advisories"]
        self.assertEqual(row["consumer_pointer"], "/properties/visible/$ref")

    def test_moved_head_is_disclosed_even_when_baseline_has_no_contract(self):
        for original in (None, schema()):
            with self.subTest(original=original):
                report, _ = self.compare(extra={(BASE, CONFIG): original}, head_reads={(1, 3): MOVED})
                self.assertEqual(report["advisories"], [])
                self.assertEqual(report["stale"], 1)
