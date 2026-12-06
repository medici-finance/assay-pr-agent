from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr import failures, monthly_budget


class MonthlyBudgetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.installation = "installation/github/123"
        self.repo = "repository/github/github.com/acme/service"

    def test_atomic_installation_and_repository_allocations_across_threads(self):
        scopes = [(self.installation, 1000), (self.repo, 400)]

        def reserve(_):
            try:
                monthly_budget.reserve(self.state, scopes, 100)
                return True
            except monthly_budget.Denied:
                return False

        with patch.object(monthly_budget, "datetime") as clock, ThreadPoolExecutor(max_workers=6) as threads:
            clock.now.return_value = datetime(2026, 11, 1, tzinfo=timezone.utc)
            self.assertEqual(sum(threads.map(reserve, range(12))), 4)
        with closing(sqlite3.connect(self.state / monthly_budget.NAME)) as db:
            self.assertEqual(dict(db.execute("SELECT scope,reserved FROM allowances")), {
                self.installation: 400, self.repo: 400,
            })

    def test_failed_reservation_does_not_charge_either_scope_and_month_rolls_over(self):
        scopes = [(self.installation, 60), (self.repo, 100)]
        with patch.object(monthly_budget, "datetime") as clock:
            clock.now.return_value = datetime(2026, 11, 30, tzinfo=timezone.utc)
            monthly_budget.reserve(self.state, scopes, 50)
            with self.assertRaisesRegex(monthly_budget.Denied, "Installation"):
                monthly_budget.reserve(self.state, scopes, 20)
            clock.now.return_value = datetime(2026, 12, 1, tzinfo=timezone.utc)
            monthly_budget.reserve(self.state, scopes, 60)
        with closing(sqlite3.connect(self.state / monthly_budget.NAME)) as db:
            self.assertEqual(db.execute("SELECT month,SUM(reserved) FROM allowances GROUP BY month ORDER BY month").fetchall(),
                             [("2026-11", 100), ("2026-12", 120)])

    def test_an_estimate_larger_than_what_is_left_is_exhaustion(self):
        # The limit is what stops the call, whether it is nearly spent or smaller than one prompt.
        monthly_budget.reserve(self.state, [(self.installation, 100)], 90)
        with self.assertRaises(monthly_budget.Exhausted):
            monthly_budget.reserve(self.state, [(self.installation, 100)], 20)
        with self.assertRaises(monthly_budget.Exhausted):
            monthly_budget.reserve(self.state, [(self.repo, 100)], 101)
        self.assertEqual(failures.classify(monthly_budget.Exhausted("x"))[0], failures.MONTHLY_ALLOWANCE)

    def test_refusals_that_are_not_a_reached_limit_are_reported_as_internal(self):
        project = SimpleNamespace(monthly_input_tokens=None, provider="github", key="github/acme/service")
        broken = self.state / "not-a-directory"
        broken.write_text("")
        cases = [
            (lambda: monthly_budget.reserve_project(self.state, project, 10), {monthly_budget.ENV: "1e6"},
             monthly_budget.INVALID),
            (lambda: monthly_budget.reserve(broken, [(self.installation, 100)], 10), {}, monthly_budget.UNCHECKED),
            (lambda: monthly_budget.reserve(self.state, [(self.installation, 100)], 0), {},
             monthly_budget.UNRESERVABLE),
        ]
        for call, env, detail in cases:
            with self.subTest(detail=detail), patch.dict(os.environ, env):
                with self.assertRaises(monthly_budget.Denied) as refused:
                    call()
                self.assertNotIsInstance(refused.exception, monthly_budget.Exhausted)
                self.assertEqual(failures.classify(refused.exception), (failures.INTERNAL, detail))

    def test_installation_cap(self):
        for value, cap in ((None, None), ("1", 1), ("1000000", 1000000), (str(2**63 - 1), 2**63 - 1)):
            with self.subTest(value=value), patch.dict(os.environ):
                os.environ.pop(monthly_budget.ENV, None)
                if value is not None:
                    os.environ[monthly_budget.ENV] = value
                self.assertEqual(monthly_budget.installation_cap(), cap)
        for value in ("1e6", "", " ", "0", "-1", str(2**63), "1.5"):
            with self.subTest(value=value), patch.dict(os.environ, {monthly_budget.ENV: value}), \
                 self.assertRaisesRegex(ValueError, f"^{monthly_budget.ENV} must be an integer from 1 to {2**63 - 1}$"):
                monthly_budget.installation_cap()
