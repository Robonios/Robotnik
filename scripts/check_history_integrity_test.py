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
    def run_rebuild(self, prim, sec, stored=None, apply=False):
        tmp = tempfile.mkdtemp()
        h = {"ticker": "SPIR", "native_currency": "USD", "marketstack_symbol": "SPIR", "country": "US",
             "series": stored if stored is not None else
             [{"date": d, "open": 1, "high": 1, "low": 1, "close": 1.0, "volume": 1} for d in DS]}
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
            ok = chi.rebuild(["SPIR"], apply=apply)
        finally:
            chi.hist_path, chi.sources, chi.off_session_dates, chi.time.sleep = orig
            chi.say = say
        self.doc = json.loads(path.read_text())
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


class RebuildKeepsConfirmedSessionsTest(unittest.TestCase):
    """A stored bar on a session the source lacks is kept where the second vendor confirms it
    (19 December 2026, in the preview: MarketStack rebuilds of 2308 TT and 2317 TT dropped the
    sessions MarketStack lacks), and dropped where it doesn't."""

    def setUp(self):
        self.stored = [dict(b, native_close=b["close"]) for b in vendor().values()]
        self.prim = {d: b for d, b in vendor().items() if d not in (DS[10], DS[11])}
        self.case = RebuildMoveTest()

    def dates(self):
        return [r["date"] for r in self.case.doc["series"]]

    def test_a_session_the_second_vendor_confirms_is_kept(self):
        ok, msg = self.case.run_rebuild(self.prim, vendor(), self.stored, apply=True)
        self.assertTrue(ok, msg)
        self.assertIn("2 stored dates not in the source (0 on days the exchange was closed; "
                      "2 kept, Yahoo confirming them)", msg)
        self.assertEqual(self.dates(), DS)

    def test_a_session_the_second_vendor_lacks_or_contradicts_is_dropped(self):
        prim = {d: b for d, b in vendor().items() if d != DS[10]}
        lacks = {d: b for d, b in vendor().items() if d != DS[10]}
        contradicts = dict(vendor(), **{DS[10]: dict(vendor()[DS[10]], close=vendor()[DS[10]]["close"] * 1.02)})
        for sec in (lacks, contradicts):
            ok, msg = self.case.run_rebuild(prim, sec, self.stored, apply=True)
            self.assertTrue(ok, msg)
            self.assertIn("1 stored dates not in the source (0 on days the exchange was closed; "
                          "0 kept, Yahoo confirming them)", msg)
            self.assertEqual(self.dates(), [d for d in DS if d != DS[10]])


class TwoOwnersTest(unittest.TestCase):
    def setUp(self):
        import marketstack_client as ms
        import fetch_price_history_marketstack as fpm
        self.ms, self.fpm = ms, fpm
        self.orig = (ms.route_for_ticker, fpm.route_for_ticker, fpm.writes_history, chi.ROOT)
        tmp = Path(tempfile.mkdtemp())
        (tmp / "data" / "registries").mkdir(parents=True)
        (tmp / "data" / "registries" / "data_source_overrides.json").write_text(json.dumps({
            "_meta": {},
            "BOTH KS": {"provider": "yahoo", "yahoo_symbol": "BOTH.KS", "applies_to_vendors": ["marketstack"]},
            "YONLY KS": {"provider": "yahoo", "yahoo_symbol": "YONLY.KS", "applies_to_vendors": ["marketstack"]},
        }))
        (tmp / "data" / "registries" / "corporate_action_route.json").write_text(json.dumps({
            "tickers": {"CA FP": {"yahoo_symbol": "CA.PA"}}}))
        route = lambda t, c: ("X", "v2", t != "YONLY KS")
        ms.route_for_ticker = fpm.route_for_ticker = route
        chi.ROOT = tmp

    def tearDown(self):
        self.ms.route_for_ticker, self.fpm.route_for_ticker, self.fpm.writes_history, chi.ROOT = self.orig

    def test_an_override_with_a_marketstack_route_has_one_owner(self):
        # Since 18 December 2026 the MarketStack writer leaves every Yahoo-owned history alone.
        self.assertEqual(chi.two_owners(["BOTH KS", "YONLY KS", "CA FP", "MSONLY"]), [])

    def test_a_writer_that_drifts_from_the_owner_rule_is_named(self):
        self.fpm.writes_history = lambda t, c, owned=None: t != "YONLY KS"   # ignores the owner
        self.assertEqual(chi.two_owners(["BOTH KS", "YONLY KS", "CA FP", "MSONLY"]), ["BOTH KS", "CA FP"])

class VendorEpisodeTest(unittest.TestCase):
    """H3: wrong closes from the stored history's own vendor, seen only against the second vendor."""
    DAYS = sessions("2025-05-01", 60)

    def bars(self, wrong=(), factor=1.02):
        out, v = {}, 100.0
        for d in self.DAYS:
            c = v * (factor if d in wrong else 1.0)
            out[d] = {"date": d, "open": c, "high": c, "low": c, "close": c, "volume": 1}
            v *= 1.002
        return out

    def run_check(self, wrong_by_ticker, defects=(), second="Yahoo"):
        tmp = Path(tempfile.mkdtemp())
        files = {}
        for t in wrong_by_ticker:
            stored = self.bars(wrong_by_ticker[t])      # the stored history: the vendor's wrong closes
            h = {"ticker": t, "native_currency": "JPY", "marketstack_symbol": t.split()[0] + ".T",
                 "series": [{"date": d, "close": b["close"] / 150, "native_close": b["close"]} for d, b in stored.items()]}
            files[t] = tmp / (t.replace(" ", "_") + ".json")
            files[t].write_text(json.dumps(h))
        orig = (chi.hist_path, chi.sources, chi.time.sleep, chi.load_defects, chi.say)
        msgs = []
        chi.hist_path = lambda t: files[t]
        # the primary (the stored history's own vendor) holds the same wrong closes; the second is right
        chi.sources = lambda h: ("MarketStack", self.bars(wrong_by_ticker[h["ticker"]]), second, self.bars())
        chi.time.sleep = lambda s: None
        chi.load_defects = lambda: list(defects)
        chi.say = lambda m, level=None: msgs.append((level, m))
        try:
            failed = chi.check(list(wrong_by_ticker))
        finally:
            chi.hist_path, chi.sources, chi.time.sleep, chi.load_defects, chi.say = orig
        return failed, msgs

    def test_wrong_closes_at_several_members_on_one_exchange_fail(self):
        june = [d for d in self.DAYS if d.startswith("2025-06")]
        wrong = {"4004 JP": june[2::5], "6645 JP": june[3::5], "6857 JP": june[4::5]}
        failed, msgs = self.run_check(wrong)
        self.assertEqual(failed, ["H3 JP 2025-06"])
        self.assertTrue(any(level == "error" and "H3 vendor episode on JP in 2025-06" in m for level, m in msgs))

    def test_a_listed_episode_of_the_second_vendor_is_left_out(self):
        june = [d for d in self.DAYS if d.startswith("2025-06")]
        wrong = {"4004 JP": june[2::5], "6645 JP": june[3::5], "6857 JP": june[4::5]}
        listed = [{"id": "x", "vendor": "MarketStack", "exchanges": ["JP"], "from": "2025-05-01", "to": "2025-08-31"}]
        failed, _ = self.run_check(wrong, defects=listed, second="MarketStack")
        self.assertEqual(failed, [])

    def test_a_scatter_at_one_member_is_counted_not_failed(self):
        june = [d for d in self.DAYS if d.startswith("2025-06")]
        failed, msgs = self.run_check({"4004 JP": june[1::2], "6645 JP": [], "6857 JP": []})
        self.assertEqual(failed, [])
        self.assertTrue(any("not an episode" in m for _l, m in msgs))

    def test_a_basis_difference_is_not_an_off_day(self):
        q2 = {d: 0.03 for d in self.DAYS}                  # an adjustment one vendor applies throughout
        self.assertEqual(chi.off_second(q2), [])
        q2[self.DAYS[30]] = 0.0                            # one day that happens to agree
        self.assertEqual(chi.off_second(q2), [])

    def test_episode_thresholds(self):
        off = {("JP", "2025-06"): {"A": 4, "B": 3, "C": 3}, ("KS", "2025-09"): {"A": 6, "B": 5},
               ("TT", "2025-08"): {"A": 2, "B": 2, "C": 2}}
        self.assertEqual(chi.episodes(off), [("JP", "2025-06", 3, 10)])

    def test_the_listed_episodes_parse(self):
        ds = chi.load_defects()
        self.assertTrue(ds)
        self.assertTrue(chi.known_defect(ds, "MarketStack", "JP", "2025-06-16"))
        self.assertFalse(chi.known_defect(ds, "Yahoo", "JP", "2025-06-16"))
        self.assertFalse(chi.known_defect(ds, "MarketStack", "GR", "2025-06-16"))
        # an episode confined to named tickers covers only those
        named = [{"vendor": "MarketStack", "exchanges": ["US"], "tickers": ["MCHP"], "from": "2025-02-21", "to": "2025-02-21"}]
        self.assertTrue(chi.known_defect(named, "MarketStack", "US", "2025-02-21", "MCHP"))
        self.assertFalse(chi.known_defect(named, "MarketStack", "US", "2025-02-21", "NVDA"))
        # the placeholder episode covers GR in 2025 but never silences other wrong closes there
        self.assertTrue(any(x.get("kind") == "stale_repeats" and "GR" in x["exchanges"] for x in ds))


if __name__ == "__main__":
    unittest.main(verbosity=1 if "-v" not in sys.argv else 2)
