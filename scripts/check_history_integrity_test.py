#!/usr/bin/env python3
"""
Unit tests for the rebuild's split-like guard in scripts/check_history_integrity.py.
Synthetic fixtures in the vendors' bar shape only (no vendor calls, no vendor data).

Run:  python3 scripts/check_history_integrity_test.py      (verbose: add -v)
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_history_integrity as chi  # noqa: E402


def sessions(start, n):
    out, d = [], date.fromisoformat(start)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


DS = sessions("2025-02-03", 25)


def vendor(crash_at=None, factor=0.51):
    """{date: bar} as fetch_ms / fetch_yahoo return them (native closes)."""
    out, v = {}, 10.0
    for d in DS:
        if d == crash_at:
            v *= factor
        out[d] = {"date": d, "open": v, "high": v, "low": v, "close": v, "volume": 1}
        v *= 1.001
    return out


class RebuildMoveTest(unittest.TestCase):
    def run_rebuild(self, prim, sec):
        tmp = tempfile.mkdtemp()
        h = {"ticker": "SPIR", "native_currency": "USD", "marketstack_symbol": "SPIR", "country": "US",
             "series": [{"date": d, "open": 1, "high": 1, "low": 1, "close": 1.0, "volume": 1} for d in DS]}
        path = Path(tmp) / "SPIR.json"
        path.write_text(json.dumps(h))
        orig = (chi.hist_path, chi.sources, chi.off_session_dates, chi.time.sleep)
        msgs = []
        chi.hist_path = lambda t: path
        chi.sources = lambda h: ("MarketStack", prim, "Yahoo", sec)
        chi.off_session_dates = lambda t, doc, ds: set()
        chi.time.sleep = lambda s: None
        say = chi.say
        chi.say = lambda m, level=None: msgs.append(m)
        try:
            ok = chi.rebuild(["SPIR"], apply=False)
        finally:
            chi.hist_path, chi.sources, chi.off_session_dates, chi.time.sleep = orig
            chi.say = say
        return ok, msgs[-1]

    def test_a_crash_both_vendors_show_is_a_market_move(self):
        ok, msg = self.run_rebuild(vendor(DS[7]), vendor(DS[7]))
        self.assertTrue(ok, msg)
        self.assertIn("market moves both vendors show: ['{}']".format(DS[7]), msg)
        self.assertIn("dry run", msg)

    def test_a_step_only_the_primary_shows_still_fails(self):
        ok, msg = self.run_rebuild(vendor(DS[7]), vendor())
        self.assertFalse(ok)
        self.assertIn("split-like steps ['{}']".format(DS[7]), msg)
        self.assertIn("NOT written", msg)

    def test_with_no_second_vendor_a_step_fails(self):
        ok, msg = self.run_rebuild(vendor(DS[7]), None)
        self.assertFalse(ok)
        self.assertIn("NOT written", msg)


class TwoOwnersTest(unittest.TestCase):
    def test_a_member_both_fetchers_write_is_named(self):
        import marketstack_client as ms
        import guard_corporate_actions as gca
        orig = (ms.route_for_ticker, gca.load_route, chi.ROOT)
        tmp = Path(tempfile.mkdtemp())
        (tmp / "data" / "registries").mkdir(parents=True)
        (tmp / "data" / "registries" / "data_source_overrides.json").write_text(json.dumps({
            "_meta": {},
            "BOTH KS": {"provider": "yahoo", "yahoo_symbol": "BOTH.KS", "applies_to_vendors": ["marketstack"]},
            "YONLY KS": {"provider": "yahoo", "yahoo_symbol": "YONLY.KS", "applies_to_vendors": ["marketstack"]},
            "CA FP": {"provider": "yahoo", "yahoo_symbol": "CA.PA", "applies_to_vendors": ["marketstack"]},
        }))
        ms.route_for_ticker = lambda t, c: ("X", "v2", t != "YONLY KS")
        gca.load_route = lambda: {"CA FP": {}}
        chi.ROOT = tmp
        try:
            self.assertEqual(chi.two_owners(["BOTH KS", "YONLY KS", "CA FP", "MSONLY"]), ["BOTH KS"])
        finally:
            ms.route_for_ticker, gca.load_route, chi.ROOT = orig


if __name__ == "__main__":
    unittest.main(verbosity=1 if "-v" not in sys.argv else 2)
