from pathlib import Path
import tempfile
import unittest
from pilot_log import assignment_usage, reviewer_receipt, totals, validate_judge


class Publication(unittest.TestCase):
    def test_judge_provenance(self):
        verdict = dict(eval_model="gpt-6.2-sol", eval_backend="codex-chatgpt-sol62-v1",
                       reasoning_effort="high", prompt_version="criteria-first-v1")
        paid = dict(model="gpt-6.2-sol", effort="high", role="judge", usage={"output_tokens": 1}, completed=True)
        validate_judge(verdict, [paid], 2)
        validate_judge(dict(verdict, verification_method="empty-output"), [], 0)
        with self.assertRaises(ValueError):
            validate_judge(verdict, [], 2)
        with self.assertRaises(ValueError):
            validate_judge(dict(verdict, eval_model="another-judge"), [paid], 2)

    def test_unknown_usage_is_distinct_from_zero(self):
        usage = totals([{"usage": {"input_tokens": 0}}, {"usage": {}}])
        self.assertIsNone(usage["output_tokens"])
        self.assertEqual(usage["input_tokens"], 0)
        self.assertEqual(usage["token_field_coverage"]["input_tokens"], 1)


    def test_relative_and_missing_reviewer_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            record = {"output_dir": "out", "opaque_id": "a"}
            out, result = reviewer_receipt(run, record, False)
            self.assertEqual((out, result), (run / "out", {}))
            with self.assertRaises(ValueError):
                reviewer_receipt(run, record, True)
            out.mkdir()
            (out / "assay-usage.json").write_text('{"calls": 1, "instance_id": "a"}')
            self.assertEqual(reviewer_receipt(run, record, True)[1]["calls"], 1)
            with self.assertRaises(ValueError):
                reviewer_receipt(run, dict(record, opaque_id="b"), True)


    def test_per_assignment_missing_usage(self):
        self.assertEqual(assignment_usage([], "input_tokens"), 0)
        self.assertIsNone(assignment_usage([{"usage": {"output_tokens": 3}}], "input_tokens"))
        self.assertIsNone(assignment_usage([{"usage": None}, {"usage": {"input_tokens": 1}}], "input_tokens"))
