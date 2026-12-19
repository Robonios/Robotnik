#!/usr/bin/env python3
"""
Unit tests for scripts/remove_history_bars.py. Synthetic fixtures only (no vendor data);
the trading calendar is the real exchange_calendars XTAI calendar.

Run:  python3 scripts/remove_history_bars_test.py      (verbose: add -v)
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import remove_history_bars as rb  # noqa: E402

# Taipei: 3 August 2023 (Typhoon Khanun) and 25 July 2024 (Typhoon Gaemi) were closures;
# 2 and 4 August 2023 and 26 July 2024 were sessions.
DATES = ["2023-08-02", "2023-08-03", "2023-08-04", "2024-07-23", "2024-07-25", "2024-07-26"]


def bars(ds):
    return [{"date": d, "close": 1.0 + i, "native_close": 30.0 + i, "volume": 5} for i, d in enumerate(ds)]


class RemoveTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "2049.json")
        with open(self.path, "w") as f:
            json.dump({"ticker": "2049", "marketstack_symbol": "2049.TW", "series": bars(DATES)}, f)

    def series(self):
        with open(self.path) as f:
            return [r["date"] for r in json.load(f)["series"]]

    def test_removes_exactly_the_listed_closure_bars_and_is_idempotent(self):
        entries = [{"ticker": "2049", "date": "2023-08-03"}, {"ticker": "2049", "date": "2024-07-25"}]
        removed, refused, already = rb.remove(entries, self.dir, apply=False)
        self.assertEqual((len(removed), refused), (2, []))
        self.assertEqual(self.series(), DATES)          # a dry run writes nothing
        rb.remove(entries, self.dir, apply=True)
        self.assertEqual(self.series(), ["2023-08-02", "2023-08-04", "2024-07-23", "2024-07-26"])
        removed, refused, already = rb.remove(entries, self.dir, apply=True)
        self.assertEqual((removed, refused, len(already)), ([], [], 2))

    def test_refuses_a_date_the_calendar_counts_as_a_session(self):
        removed, refused, _ = rb.remove([{"ticker": "2049", "date": "2024-07-26"}], self.dir, apply=True)
        self.assertEqual((removed, refused), ([], [("2049", "2024-07-26")]))
        self.assertIn("2024-07-26", self.series())

    def test_a_missing_history_is_left_alone(self):
        removed, refused, already = rb.remove([{"ticker": "ZZZ", "date": "2023-08-03"}], self.dir, apply=True)
        self.assertEqual((removed, refused, already), ([], [], [("ZZZ", "2023-08-03")]))

    def test_the_register_lists_only_closures_with_a_source(self):
        from history_gaps import off_session_dates
        symbols = {"2049": "2049.TW"}        # a bare registry id takes its exchange from its symbol
        for e in rb.load_entries():
            self.assertIn("http", e.get("source", ""))
            doc = {"marketstack_symbol": symbols[e["ticker"]]} if " " not in e["ticker"] else {}
            self.assertIn(e["date"], off_session_dates(e["ticker"], doc, [e["date"]]))

    def test_bars_on_a_registered_closure_are_removed_without_a_per_bar_entry(self):
        # 31 October 2024 (Typhoon Kong-rey) is in data/registries/exchange_closures.json; the
        # calendar alone counts it as a session.
        path = os.path.join(self.dir, "3037_TT.json")
        days = ["2024-10-30", "2024-10-31", "2024-11-01"]
        with open(path, "w") as f:
            json.dump({"ticker": "3037 TT", "marketstack_symbol": "3037.TW", "series": bars(days)}, f)
        entries = rb.closure_entries(self.dir)
        self.assertIn({"ticker": "3037 TT", "date": "2024-10-31",
                       "reason": "exchange closure (exchange_closures.json)"}, entries)
        self.assertFalse([e for e in entries if e["ticker"] == "2049"])   # no bar of 2049 on a closure
        removed, refused, _ = rb.remove(entries, self.dir, apply=True)
        self.assertEqual((removed, refused), ([("3037 TT", "2024-10-31")], []))
        with open(path) as f:
            self.assertEqual([r["date"] for r in json.load(f)["series"]], ["2024-10-30", "2024-11-01"])


if __name__ == "__main__":
    unittest.main()
