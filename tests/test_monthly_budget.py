from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from cursor_pr import monthly_budget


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
