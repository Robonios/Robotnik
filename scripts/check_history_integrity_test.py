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


class RebuildListedSecondVendorDefectTest(unittest.TestCase):
    """The second vendor's bars inside one of its listed episodes at the history neither confirm
    nor refute the rebuild (MarketStack's Ibiden bars of May to December 2025 at half the
    exchange's split-adjusted closes, its zero-volume RTX bars of 2026)."""

    def setUp(self):
        self.sec = dict(vendor())
        for d in DS[5:10]:
            self.sec[d] = dict(self.sec[d], close=self.sec[d]["close"] * 0.85, volume=0)
        self.case = RebuildMoveTest()
        self.orig = chi.load_defects

    def tearDown(self):
        chi.load_defects = self.orig

    def test_unlisted_the_wrong_bars_refuse_the_rebuild(self):
        chi.load_defects = lambda: []
        ok, msg = self.case.run_rebuild(vendor(), self.sec)
        self.assertFalse(ok, msg)
        self.assertIn("agreement with Yahoo 80%", msg)

    def test_listed_they_are_left_out(self):
        chi.load_defects = lambda: [{"id": "yahoo-x", "vendor": "Yahoo", "exchanges": ["US"], "tickers": ["SPIR"],
                                     "from": DS[5], "to": DS[9], "replacement": "MarketStack"}]
        ok, msg = self.case.run_rebuild(vendor(), self.sec)
        self.assertTrue(ok, msg)
        self.assertIn("agreement with Yahoo 100% (5 days of Yahoo's listed defects left out)", msg)

    def test_an_episode_of_the_primary_or_another_ticker_does_not_count(self):
        for x in ({"vendor": "MarketStack", "tickers": ["SPIR"]}, {"vendor": "Yahoo", "tickers": ["RTX"]}):
            chi.load_defects = lambda x=x: [dict(x, id="x", exchanges=["US"], **{"from": DS[5], "to": DS[9]})]
            ok, msg = self.case.run_rebuild(vendor(), self.sec)
            self.assertFalse(ok, msg)


class RouteScaledAgreementTest(unittest.TestCase):
    """A history on the corporate-action route is compared with the second vendor month by month at
    the month's median ratio: MarketStack misses Advantech's corporate action and sits about 10%
    above Yahoo before it (corporate_action_route.json: old_ratio 1.0999), which put the rebuild of
    19 December 2026 at 60%. Any other history, and a wrong close within a month, still count."""
    AD = sessions("2023-03-01", 120)
    STEP = 48                                          # 40% of the sessions before the corporate action

    def yahoo(self):
        out, v = {}, 300.0
        for i, d in enumerate(self.AD):
            out[d] = {"date": d, "close": v, "volume": 1}
            v *= 1.003 if i % 3 else 0.995
        return out

    def ms(self, factor=1.0999, wrong=()):
        y = self.yahoo()
        out = {}
        for i, d in enumerate(self.AD):
            c = y[d]["close"] * (factor if i < self.STEP else 1.0) * (1.02 if d in wrong else 1.0)
            out[d] = {"date": d, "close": c, "volume": 1}
        return out

    def test_the_ratio_step_counts_against_the_source_at_the_same_level(self):
        share, _ = chi.aligned_agreement(self.yahoo(), self.ms())
        self.assertAlmostEqual(share, 0.60, places=2)

    def test_scaled_month_by_month_only_the_step_s_month_differs(self):
        share, _ = chi.aligned_agreement(self.yahoo(), self.ms(), scaled=True)
        step_month = self.AD[self.STEP][:7]
        minority = sum(1 for i, d in enumerate(self.AD) if d[:7] == step_month and i < self.STEP)
        self.assertAlmostEqual(share, 1 - minority / len(self.AD), places=6)
        self.assertGreaterEqual(share, chi.REBUILD_AGREE)

    def test_a_wrong_close_within_a_month_still_counts(self):
        wrong = self.AD[5:17:2] + self.AD[70:82:2]
        share, _ = chi.aligned_agreement(self.yahoo(), self.ms(factor=1.0, wrong=wrong), scaled=True)
        self.assertAlmostEqual(share, 1 - len(wrong) / len(self.AD), places=6)

    def test_half_price_bars_off_the_route_are_not_scaled_away(self):
        share, _ = chi.aligned_agreement(self.yahoo(), self.ms(factor=0.5))      # Ibiden, 2025
        self.assertAlmostEqual(share, 0.60, places=2)

    def test_the_rebuild_scales_only_a_route_name(self):
        case = RebuildMoveTest()
        orig = (chi.on_corporate_action_route, chi.load_defects)
        chi.load_defects = lambda: []
        try:
            stored = [{"date": d, "open": 1, "high": 1, "low": 1, "close": 1.0, "volume": 1} for d in self.AD]
            chi.on_corporate_action_route = lambda t: False
            ok, msg = case.run_rebuild(self.yahoo(), self.ms(), stored=stored)
            self.assertFalse(ok, msg)
            self.assertIn("agreement with Yahoo 60%", msg)
            chi.on_corporate_action_route = lambda t: True
            ok, msg = case.run_rebuild(self.yahoo(), self.ms(), stored=stored)
            self.assertTrue(ok, msg)
            self.assertIn("(month by month at its median ratio: corporate-action route)", msg)
        finally:
            chi.on_corporate_action_route, chi.load_defects = orig

    def test_the_route_is_read_from_the_registry(self):
        self.assertTrue(chi.on_corporate_action_route("2395 TT"))
        self.assertFalse(chi.on_corporate_action_route("4062 JP"))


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


class KoreanEpisodesTest(unittest.TestCase):
    """The seven Seoul months the preview's check failed on 19 December 2026, rebuilt from the
    diagnosis: in February and March 2022 and February 2023 Yahoo's KOSDAQ bars are stale
    (empty or thin, the previous close repeated or a day late) where MarketStack's match the
    exchange; in May to August 2025 MarketStack's Seoul closes are wrong and Yahoo's match it.
    Each history holds its owner's closes, so the same fault sits in the stored series at one
    owner's members and only in the second vendor at the other's."""
    OWNERS = {"090360 KS": "Yahoo", "098460 KS": "Yahoo", "108490 KS": "MarketStack", "277810 KS": "MarketStack",
              "000660 KS": "Yahoo", "005930 KS": "Yahoo", "012450 KS": "Yahoo", "189300 KS": "Yahoo"}
    # flagged days per member and month, as the failing run counted them
    FLAGGED = {
        "2022-02": {"090360 KS": 4, "098460 KS": 5, "108490 KS": 4, "277810 KS": 1},
        "2022-03": {"090360 KS": 6, "098460 KS": 7, "108490 KS": 2, "277810 KS": 6},
        "2023-02": {"090360 KS": 3, "098460 KS": 2, "108490 KS": 3, "277810 KS": 3},
        "2025-05": {"000660 KS": 2, "005930 KS": 1, "012450 KS": 3, "090360 KS": 3, "098460 KS": 3},
        "2025-06": {"000660 KS": 3, "005930 KS": 3, "012450 KS": 2, "090360 KS": 2, "098460 KS": 1,
                    "277810 KS": 1},
        "2025-07": {"005930 KS": 2, "012450 KS": 3, "090360 KS": 1, "098460 KS": 3, "108490 KS": 2},
        "2025-08": {"000660 KS": 4, "005930 KS": 1, "012450 KS": 3, "090360 KS": 2, "098460 KS": 2,
                    "108490 KS": 1, "189300 KS": 2, "277810 KS": 1},
    }
    KEYS = ["H3 KS " + m for m in sorted(FLAGGED)]

    def vendors(self, t):
        """(Yahoo bars, MarketStack bars) for ticker t: the right closes, with each month's
        flagged days wrong at the vendor at fault (Yahoo in 2022 and 2023, MarketStack in 2025)."""
        right, y, m = {}, {}, {}
        for mth in sorted(self.FLAGGED):
            ds = [d for d in sessions(mth + "-01", 23) if d.startswith(mth)]
            for i, d in enumerate(ds):
                right[d] = 100.0 * (1.002 ** len(right))
            wrong = set(ds[1::2][:self.FLAGGED[mth].get(t, 0)])
            for d in ds:
                c = right[d]
                y[d] = {"date": d, "close": c, "volume": 1000}
                m[d] = {"date": d, "close": c, "volume": 600}
                if d in wrong and mth < "2025":
                    y[d] = {"date": d, "close": c / 1.02, "volume": 0}        # a stale or late print
                elif d in wrong:
                    m[d] = {"date": d, "close": c * 1.02, "volume": 500}      # a wrong close, traded
        return y, m

    def run_check(self, defects, repaired=False):
        """repaired: the stored histories as repair_vendor_defects.py leaves them, each listed
        vendor's closes at the histories it owns replaced from the other vendor."""
        tmp = Path(tempfile.mkdtemp())
        files, bars = {}, {}
        for t, own in self.OWNERS.items():
            y, m = self.vendors(t)
            bars[t] = (y, m)
            stored = dict(y if own == "Yahoo" else m)
            if repaired:
                for d in stored:
                    if own == "Yahoo" and d < "2025":
                        stored[d] = m[d]
                    elif own == "MarketStack" and d >= "2025":
                        stored[d] = y[d]
            h = {"ticker": t, "native_currency": "KRW",
                 "series": [{"date": d, "close": b["close"] / 1400, "native_close": b["close"]}
                            for d, b in sorted(stored.items())]}
            files[t] = tmp / (t.replace(" ", "_") + ".json")
            files[t].write_text(json.dumps(h))
        orig = (chi.hist_path, chi.sources, chi.time.sleep, chi.load_defects, chi.say)
        msgs = []
        chi.hist_path = lambda t: files[t]

        def sources(h):
            y, m = bars[h["ticker"]]
            return ("Yahoo", y, "MarketStack", m) if self.OWNERS[h["ticker"]] == "Yahoo" else \
                ("MarketStack", m, "Yahoo", y)
        chi.sources = sources
        chi.time.sleep = lambda s: None
        chi.load_defects = lambda: list(defects)
        chi.say = lambda m, level=None: msgs.append((level, m))
        try:
            failed = chi.check(list(self.OWNERS))
        finally:
            chi.hist_path, chi.sources, chi.time.sleep, chi.load_defects, chi.say = orig
        return failed, msgs

    def registry(self):
        return json.loads((chi.ROOT / "data" / "registries" / "vendor_defects.json").read_text())["defects"]

    def before(self):
        """The registry as it stood before the Seoul episodes were listed."""
        out = []
        for x in self.registry():
            if x.get("vendor") == "Yahoo":
                continue
            out.append(dict(x, exchanges=[e for e in x.get("exchanges", []) if e != "KS"])
                       if x.get("id") == "marketstack-asia-2025-05" else x)
        return out

    # The eight members' routing entries as the registries held them on 19 December 2026,
    # the failing run's day. The live registries are left out: the weekly corporate-action
    # sweep maintains corporate_action_route.json, so a name's owner can change after the
    # episode (Robotis's was moved on 22 December and back on 23 December).
    REGISTRIES_ON_THE_DAY = {
        "data_source_overrides.json": {
            t: {"yahoo_symbol": t.split()[0] + sfx, "provider": "yahoo", "applies_to_vendors": ["marketstack"]}
            for t, sfx in [("090360 KS", ".KQ"), ("098460 KS", ".KQ"), ("000660 KS", ".KS"),
                           ("005930 KS", ".KS"), ("012450 KS", ".KS"), ("189300 KS", ".KQ")]},
        "corporate_action_route.json": {"tickers": {"189300 KS": {"yahoo_symbol": "189300.KQ"}}},
    }

    def test_the_owners_are_the_owner_rule_s_on_the_day(self):
        from history_owner import owner
        root = Path(tempfile.mkdtemp())
        (root / "data" / "registries").mkdir(parents=True)
        for name, doc in self.REGISTRIES_ON_THE_DAY.items():
            (root / "data" / "registries" / name).write_text(json.dumps(doc))
        for t, own in self.OWNERS.items():
            self.assertEqual(owner(t, str(root)), own, t)

    def test_the_fixture_reproduces_the_failing_run(self):
        failed, msgs = self.run_check(self.before())
        self.assertEqual(failed, self.KEYS)
        feb = next(m for level, m in msgs if level == "error" and "on KS in 2022-02" in m)
        # the 2022 fault is Yahoo's: named from the thin bars, with the histories each vendor owns
        self.assertIn("Yahoo's bars are thin", feb)
        self.assertIn("108490 KS, 277810 KS hold MarketStack's closes", feb)
        self.assertIn("090360 KS, 098460 KS hold Yahoo's closes", feb)
        self.assertIn("repairs only the histories that vendor owns", feb)
        may = next(m for level, m in msgs if level == "error" and "on KS in 2025-05" in m)
        self.assertIn("only the exchange's closes can tell", may)

    def test_the_listed_episodes_clear_all_seven_months(self):
        failed, msgs = self.run_check(self.registry())
        self.assertEqual(failed, [])
        info = [m for level, m in msgs if level is None]
        self.assertTrue(any("inside MarketStack's listed episode marketstack-asia-2025-05" in m for m in info))
        self.assertTrue(any("inside Yahoo's listed episode yahoo-kosdaq-2022-01" in m for m in info))
        self.assertTrue(any("inside Yahoo's listed episode yahoo-kosdaq-2023-01" in m for m in info))

    def test_the_listed_episodes_name_the_histories_due_for_repair(self):
        _f, msgs = self.run_check(self.registry())
        info = [m for level, m in msgs if level is None]
        self.assertTrue(any("090360 KS, 098460 KS) fall inside Yahoo's listed episode yahoo-kosdaq-2022-01, and "
                            "Yahoo owns these histories" in m for m in info))
        self.assertTrue(any("108490 KS, 277810 KS) fall inside MarketStack's listed episode marketstack-asia-2025-05, "
                            "and MarketStack owns these histories" in m for m in info))

    def test_once_repaired_nothing_differs(self):
        failed, msgs = self.run_check(self.registry(), repaired=True)
        self.assertEqual(failed, [])
        self.assertFalse(any("isolated members" in m or "owns these histories" in m for _l, m in msgs))

    def test_a_stored_series_the_other_vendor_is_wrong_on_is_never_asked_to_repair(self):
        # 2025: every flagged history MarketStack is wrong on but Yahoo owns is left out, so no
        # message asks for a correct stored series to be repaired
        failed, msgs = self.run_check(self.registry())
        for _l, m in msgs:
            if "2025" in m and "H3" in m:
                self.fail(m)

    def test_thin_side(self):
        self.assertEqual(chi.thin_side({"volume": 0}, {"volume": 5000}), "primary")
        self.assertEqual(chi.thin_side({"volume": 9000}, {"volume": 800}), "second")
        self.assertIsNone(chi.thin_side({"volume": 9000}, {"volume": 4000}))
        self.assertIsNone(chi.thin_side({"volume": 0}, {"volume": 0}))
        self.assertIsNone(chi.thin_side({}, {"volume": 10}))


if __name__ == "__main__":
    unittest.main(verbosity=1 if "-v" not in sys.argv else 2)
