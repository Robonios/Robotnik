"""Tests for rights_adjustments.py and the weekly check's H4 guard.

The shapes are the real events' (data/registries/rights_issues.json): Eutelsat's 8-for-11
rights issue of November 2025 (a factor near 0.77, which the step at the ex-date decides),
Robotis's of September 2025 (a factor near 0.97, lost in its daily moves, where the recorded
treatment decides) and Hanwha Aerospace's of May 2025 (near 0.98). The prices are synthetic:
a level of 100 with seeded noise, never a vendor's.
"""
import json
import math
import os
import random
import sys
import tempfile
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rights_adjustments as ra  # noqa: E402
import check_history_integrity as chi  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def sessions(start, n):
    d, out = date.fromisoformat(start), []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def series(start, n, ex_date, factor, vol, seed, carried=False, fx=1.0):
    """Bars around an ex-date: a random walk at daily volatility vol whose bars before the
    ex-date sit 1/factor above the ex-rights path (no vendor adjusted it), or on it (carried)."""
    rnd = random.Random(seed)
    lvl, out = 100.0, []
    for d in sessions(start, n):
        lvl *= math.exp(rnd.gauss(0, vol))
        c = lvl if (carried or d >= ex_date) else lvl / factor
        out.append({"date": d, "open": c * 0.99 * fx, "high": c * 1.01 * fx, "low": c * 0.98 * fx,
                    "close": c * fx, "native_close": c, "volume": 1000})
    return out


EUTELSAT = {"id": "eutelsat-2025-11", "ticker": "ETL FP", "ex_date": "2025-11-26", "new_per_old": 8 / 11,
            "subscription_to_cum": 0.45, "factor": (1 + 8 / 11 * 0.45) / (1 + 8 / 11), "source": "test",
            "vendors": {"Yahoo": {"treatment": "adjusts"}, "MarketStack": {"treatment": "does not adjust"}}}
ROBOTIS = {"id": "robotis-2025-09", "ticker": "108490 KS", "ex_date": "2025-09-29", "new_per_old": 0.13,
           "subscription_to_cum": 0.7115, "factor": (1 + 0.13 * 0.7115) / 1.13, "source": "test",
           "vendors": {"Yahoo": {"treatment": "does not adjust"}, "MarketStack": {"treatment": "does not adjust"}}}


class FactorTest(unittest.TestCase):
    def test_formula(self):
        self.assertAlmostEqual(ra.formula_factor(EUTELSAT), (11 + 8 * 0.45) / 19, places=12)

    def test_register_is_sound(self):
        events = ra.load_register()
        self.assertTrue(events, "the register lists no rights issue")
        self.assertEqual(ra.register_problems(events), [])
        for e in events:
            self.assertRegex(e["source"], r"https?://")

    def test_register_carries_no_price(self):
        doc = json.load(open(ra.REGISTRY))
        allowed = {"new_per_old", "subscription_to_cum", "factor"}
        for e in doc["rights_issues"]:
            for k, v in e.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    self.assertIn(k, allowed, "{}: numeric field {} (only ratios are allowed)".format(e["id"], k))
            self.assertLess(e["subscription_to_cum"], 1.5)

    def test_problems_found(self):
        bad = dict(EUTELSAT, factor=0.9)
        self.assertTrue(any("differs" in p for p in ra.register_problems([bad])))
        self.assertTrue(any("id missing or repeated" in p for p in ra.register_problems([EUTELSAT, EUTELSAT])))
        self.assertTrue(any("treatment" in p for p in ra.register_problems(
            [dict(EUTELSAT, vendors={"Yahoo": {"treatment": "maybe"}})])))


class DecideTest(unittest.TestCase):
    def test_large_factor_unadjusted_step_decides(self):
        s = series("2025-08-01", 120, EUTELSAT["ex_date"], EUTELSAT["factor"], 0.025, 1)
        carried, how, _ = ra.decide(s, dict(EUTELSAT, vendors={}), "MarketStack")
        self.assertEqual((carried, how), (False, "step"))

    def test_large_factor_carried_step_decides(self):
        s = series("2025-08-01", 120, EUTELSAT["ex_date"], EUTELSAT["factor"], 0.025, 2, carried=True)
        carried, how, _ = ra.decide(s, dict(EUTELSAT, vendors={}), "Yahoo")
        self.assertEqual((carried, how), (True, "step"))

    def test_step_contradicting_record_refuses(self):
        s = series("2025-08-01", 120, EUTELSAT["ex_date"], EUTELSAT["factor"], 0.025, 3)
        carried, how, note = ra.decide(s, EUTELSAT, "Yahoo")   # recorded as adjusting, step says not
        self.assertIsNone(carried)
        self.assertIn("register says", note)

    def test_small_factor_record_decides(self):
        # Robotis moved several per cent a day in September 2025; a 3% factor can't be read off it.
        s = series("2025-07-01", 120, ROBOTIS["ex_date"], ROBOTIS["factor"], 0.05, 4)
        carried, how, _ = ra.decide(s, ROBOTIS, "MarketStack")
        self.assertEqual((carried, how), (False, "record"))

    def test_small_factor_no_record_refuses(self):
        s = series("2025-07-01", 120, ROBOTIS["ex_date"], ROBOTIS["factor"], 0.05, 5)
        carried, _how, note = ra.decide(s, dict(ROBOTIS, vendors={}), "MarketStack")
        self.assertIsNone(carried)
        self.assertIn("can't decide", note)

    def test_no_bars_around(self):
        s = series("2024-01-01", 60, ROBOTIS["ex_date"], ROBOTIS["factor"], 0.02, 6)
        self.assertEqual(ra.decide(s, ROBOTIS, "MarketStack")[0], None)


class ApplyRevertTest(unittest.TestCase):
    def doc(self, carried=False, fx=1.0, seed=7):
        return {"ticker": "ETL FP", "native_currency": "EUR",
                "series": series("2025-08-01", 120, EUTELSAT["ex_date"], EUTELSAT["factor"], 0.025, seed,
                                 carried=carried, fx=fx)}

    def test_apply_removes_the_step_and_keeps_the_day_move(self):
        d = self.doc(fx=1.17)
        new, res = ra.apply_doc(d, [dict(EUTELSAT, vendors={})], "MarketStack", "2026-12-19")
        self.assertEqual(res[0][1], "applied")
        raw = ra.ex_step(d["series"], EUTELSAT["ex_date"])[2]
        adj = ra.ex_step(new["series"], EUTELSAT["ex_date"])[2]
        self.assertAlmostEqual(adj, raw - math.log(EUTELSAT["factor"]), places=12)
        for a, b in zip(d["series"], new["series"]):
            k = EUTELSAT["factor"] if a["date"] < EUTELSAT["ex_date"] else 1.0
            for f in ("open", "high", "low", "close", "native_close"):
                self.assertAlmostEqual(b[f], a[f] * k, places=9)
            self.assertEqual(b["volume"], round(a["volume"] / k))
        self.assertTrue(new[ra.KEY]["eutelsat-2025-11"]["applied"])

    def test_vendor_adjusted_history_left_alone(self):
        d = self.doc(carried=True)
        new, res = ra.apply_doc(d, [dict(EUTELSAT, vendors={})], "Yahoo", "2026-12-19")
        self.assertEqual(res[0][1], "carried by the vendor")
        self.assertEqual(new["series"], d["series"])
        self.assertFalse(new[ra.KEY]["eutelsat-2025-11"]["applied"])

    def test_idempotent(self):
        d = self.doc()
        once, _ = ra.apply_doc(d, [dict(EUTELSAT, vendors={})], "MarketStack", "2026-12-19")
        twice, res = ra.apply_doc(once, [dict(EUTELSAT, vendors={})], "MarketStack", "2026-12-20")
        self.assertEqual(res[0][1], "already")
        self.assertEqual(once, twice)

    def test_revert_restores_the_vendors_basis(self):
        d = self.doc()
        new, _ = ra.apply_doc(d, [dict(EUTELSAT, vendors={})], "MarketStack", "2026-12-19")
        back, n = ra.revert_doc(new)
        self.assertEqual(n, 1)
        self.assertNotIn(ra.KEY, back)
        for a, b in zip(d["series"], back["series"]):
            self.assertAlmostEqual(a["close"], b["close"], places=9)
            self.assertEqual(a["volume"], b["volume"])
        self.assertEqual([r["close"] for r in ra.raw_series(new)], [r["close"] for r in back["series"]])

    def test_daily_cycle_is_stable(self):
        """Revert, a refresh merging the vendor's raw window, apply: the store ends where it began."""
        d = self.doc()
        events = [dict(EUTELSAT, vendors={})]
        stored, _ = ra.apply_doc(d, events, "MarketStack", "2026-12-19")
        for day in range(3):
            raw, _ = ra.revert_doc(stored)
            fresh = {r["date"]: dict(r) for r in d["series"][-45:]}   # the vendor's own bars
            raw = dict(raw, series=[fresh.get(r["date"], r) for r in raw["series"]])
            stored2, _ = ra.apply_doc(raw, events, "MarketStack", "2026-12-2{}".format(day))
            for a, b in zip(stored["series"], stored2["series"]):
                self.assertAlmostEqual(a["close"], b["close"], places=9)
            stored = stored2

    def test_pending_before_the_ex_date(self):
        d = {"ticker": "X", "series": series("2025-06-01", 60, "2030-01-01", 0.9, 0.02, 8)}
        ev = dict(EUTELSAT, ex_date="2030-01-01", vendors={})
        new, res = ra.apply_doc(d, [ev], "MarketStack", "2026-12-19")
        self.assertEqual(res[0][1], "pending")
        self.assertEqual(new, d)

    def test_two_events_on_one_listing(self):
        first = dict(EUTELSAT, id="a", ex_date="2025-09-15", vendors={})
        second = dict(EUTELSAT, id="b", vendors={})
        s = series("2025-06-01", 160, second["ex_date"], second["factor"], 0.02, 9)
        s = [dict(r, **{f: r[f] / first["factor"] for f in ("open", "high", "low", "close", "native_close")})
             if r["date"] < first["ex_date"] else r for r in s]
        new, res = ra.apply_doc({"ticker": "ETL FP", "series": s}, [first, second], "MarketStack", "2026-12-19")
        self.assertEqual([x[1] for x in res], ["applied", "applied"])
        for ev in (first, second):
            raw = ra.ex_step(s, ev["ex_date"])[2]
            self.assertAlmostEqual(ra.ex_step(new["series"], ev["ex_date"])[2], raw - math.log(ev["factor"]), places=9)
        back, n = ra.revert_doc(new)
        self.assertEqual(n, 2)
        self.assertAlmostEqual(back["series"][0]["close"], s[0]["close"], places=9)


class PartialTest(unittest.TestCase):
    """Yahoo's Hanwha Aerospace bars of 15 to 21 May 2025 carry its own factor, the rest none."""
    EV = {"id": "hanwha-2025-05", "ticker": "012450 KS", "ex_date": "2025-05-22", "new_per_old": 0.0843,
          "subscription_to_cum": 0.8047, "factor": (1 + 0.0843 * 0.8047) / 1.0843, "source": "test",
          "vendors": {"Yahoo": {"treatment": "does not adjust",
                                "partial": {"from": "2025-05-15", "to": "2025-05-21", "factor": 0.986823}},
                      "MarketStack": {"treatment": "does not adjust"}}}

    def setUp(self):
        self.raw = series("2025-02-03", 120, self.EV["ex_date"], self.EV["factor"], 0.034, 21)
        g = 0.986823
        self.stored = [dict(r, **{f: r[f] * g for f in ("open", "high", "low", "close", "native_close")})
                       if "2025-05-15" <= r["date"] <= "2025-05-21" else r for r in self.raw]

    def test_partial_neutralised_then_applied(self):
        new, res = ra.apply_doc({"ticker": "012450 KS", "series": self.stored}, [self.EV], "Yahoo", "2026-12-19")
        self.assertEqual(res[0][1], "applied")
        for a, b in zip(self.raw, new["series"]):
            k = self.EV["factor"] if a["date"] < self.EV["ex_date"] else 1.0
            self.assertAlmostEqual(b["close"], a["close"] * k, places=9)
        self.assertEqual(len(new[ra.KEY]["hanwha-2025-05"]["neutralised"]["days"]), 5)
        back, _ = ra.revert_doc(new)
        for a, b in zip(self.stored, back["series"]):
            self.assertAlmostEqual(a["close"], b["close"], places=9)

    def test_repaired_bars_not_neutralised(self):
        st = [dict(r, _source="repair:x") if r["date"] == "2025-05-21" else r for r in self.stored]
        new, _ = ra.apply_doc({"ticker": "012450 KS", "series": st}, [self.EV], "Yahoo", "2026-12-19")
        self.assertNotIn("2025-05-21", new[ra.KEY]["hanwha-2025-05"]["neutralised"]["days"])

    def test_other_owner_ignores_the_span(self):
        new, _ = ra.apply_doc({"ticker": "012450 KS", "series": self.raw}, [self.EV], "MarketStack", "2026-12-19")
        self.assertNotIn("neutralised", new[ra.KEY]["hanwha-2025-05"])
        for a, b in zip(self.raw, new["series"]):
            k = self.EV["factor"] if a["date"] < self.EV["ex_date"] else 1.0
            self.assertAlmostEqual(b["close"], a["close"] * k, places=9)

    def test_span_checked(self):
        bad = dict(self.EV, vendors={"Yahoo": {"treatment": "adjusts",
                                               "partial": {"from": "2025-05-15", "to": "2025-05-21", "factor": 0.98}}})
        self.assertTrue(any("partial span" in p for p in ra.register_problems([bad])))


class OwnerChangedTest(unittest.TestCase):
    """Eutelsat on 23 December 2026: the corporate-action sweep had made Yahoo the owner the
    day before, so the register's Yahoo record (its own factor on 18 to 25 November 2025) was
    read for a history whose November 2025 bars are still MarketStack's, unadjusted."""
    EV = {"id": "eutelsat-2025-11", "ticker": "ETL FP", "ex_date": "2025-11-26", "new_per_old": 8 / 11,
          "subscription_to_cum": 0.45, "factor": 0.779096, "source": "test",
          "vendors": {"MarketStack": {"treatment": "does not adjust"},
                      "Yahoo": {"treatment": "does not adjust",
                                "partial": {"from": "2025-11-18", "to": "2025-11-25", "factor": 0.779085}}}}

    def setUp(self):
        self.raw = series("2025-08-01", 120, self.EV["ex_date"], self.EV["factor"], 0.03, 5)
        g = 0.779085
        self.yahoo = [dict(r, **{f: r[f] * g for f in ("open", "high", "low", "close", "native_close")})
                      if "2025-11-18" <= r["date"] <= "2025-11-25" else r for r in self.raw]

    def check_adjusted(self, new):
        for a, b in zip(self.raw, new["series"]):
            k = self.EV["factor"] if a["date"] < self.EV["ex_date"] else 1.0
            self.assertAlmostEqual(b["close"] / (a["close"] * k), 1.0, places=4, msg=a["date"])

    def test_marketstack_bars_under_a_yahoo_owner_are_not_brought_back(self):
        new, res = ra.apply_doc({"ticker": "ETL FP", "series": self.raw}, [self.EV], "Yahoo", "2026-12-23")
        self.assertEqual(res[0][1], "applied")
        self.assertIn("carry no step at its start", res[0][2])
        self.assertNotIn("neutralised", new[ra.KEY]["eutelsat-2025-11"])
        self.check_adjusted(new)

    def test_yahoo_s_own_bars_are_still_brought_back(self):
        new, res = ra.apply_doc({"ticker": "ETL FP", "series": self.yahoo}, [self.EV], "Yahoo", "2026-12-23")
        self.assertEqual(len(new[ra.KEY]["eutelsat-2025-11"]["neutralised"]["days"]), 6)
        self.check_adjusted(new)

    def test_the_wrong_neutralisation_reverts_exactly(self):
        """What the 23 December run stored (the six MarketStack bars divided by Yahoo's partial
        factor after the factor) reverts to the vendor's bars, so the next run applies cleanly."""
        bad = ra.scale_days(ra.scale(self.raw, self.EV["ex_date"], self.EV["factor"]),
                            [r["date"] for r in self.raw if "2025-11-18" <= r["date"] <= "2025-11-25"],
                            1 / 0.779085)
        days = [r["date"] for r in self.raw if "2025-11-18" <= r["date"] <= "2025-11-25"]
        doc = {"ticker": "ETL FP", "series": bad, ra.KEY: {"eutelsat-2025-11": {
            "ex_date": self.EV["ex_date"], "factor": self.EV["factor"], "applied": True, "decided_by": "step",
            "owner": "Yahoo", "date": "2026-12-23", "neutralised": {"days": days, "factor": 0.779085}}}}
        back, n = ra.revert_doc(doc)
        self.assertEqual(n, 1)
        for a, b in zip(self.raw, back["series"]):
            self.assertAlmostEqual(a["close"], b["close"], places=9)
        new, _ = ra.apply_doc(back, [self.EV], "MarketStack", "2026-12-24")
        self.check_adjusted(new)

    def test_a_small_partial_factor_is_left_to_the_record(self):
        """Hanwha Aerospace's partial factor (0.9868) is below an ordinary day's move: the step
        can't tell, and the record decides as before."""
        self.assertIsNone(ra.partial_shown([], [], 0.98))
        t = PartialTest(); t.setUp()
        days = [r["date"] for r in t.raw if "2025-05-15" <= r["date"] <= "2025-05-21"]
        self.assertIsNone(ra.partial_shown(t.stored, days, 0.986823))
        self.assertIsNone(ra.partial_shown(t.raw, days, 0.986823))


class RunTest(unittest.TestCase):
    def test_run_writes_only_when_asked(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist = os.path.join(tmp, "history")
            os.makedirs(hist)
            reg = os.path.join(tmp, "rights.json")
            json.dump({"rights_issues": [dict(EUTELSAT, vendors={})]}, open(reg, "w"))
            doc = {"ticker": "ETL FP", "series": series("2025-08-01", 120, EUTELSAT["ex_date"],
                                                         EUTELSAT["factor"], 0.025, 10)}
            path = ra.history_path("ETL FP", hist)
            json.dump(doc, open(path, "w"))
            res = ra.run("dry", registry=reg, history_dir=hist, root=ROOT, today="2026-12-19")
            self.assertEqual(res[0][2], "applied")
            self.assertEqual(json.load(open(path)), doc)
            ra.run("apply", registry=reg, history_dir=hist, root=ROOT, today="2026-12-19")
            self.assertIn(ra.KEY, json.load(open(path)))
            res = ra.run("apply", registry=reg, history_dir=hist, root=ROOT, today="2026-12-20")
            self.assertEqual(res[0][2], "already")
            res = ra.run("revert", registry=reg, history_dir=hist, root=ROOT)
            self.assertEqual(res[0][2], "reverted")
            back = json.load(open(path))
            self.assertNotIn(ra.KEY, back)
            self.assertAlmostEqual(back["series"][0]["close"], doc["series"][0]["close"], places=9)


class H4Test(unittest.TestCase):
    def bars(self, s):
        return {r["date"]: {"close": r["native_close"]} for r in s}

    def test_one_vendor_adjusts(self):
        raw = series("2025-03-01", 260, EUTELSAT["ex_date"], EUTELSAT["factor"], 0.02, 11)
        adj = [dict(r, native_close=r["native_close"] * (EUTELSAT["factor"] if r["date"] < EUTELSAT["ex_date"] else 1))
               for r in raw]
        out = chi.vendor_shifts(self.bars(adj), self.bars(raw))
        self.assertEqual(len(out), 1)
        d, f, who = out[0]
        self.assertTrue(EUTELSAT["ex_date"] <= d <= "2025-11-28")
        self.assertAlmostEqual(f, EUTELSAT["factor"], places=3)
        self.assertEqual(who, "primary")

    def test_small_factor_found(self):
        raw = series("2025-03-01", 260, ROBOTIS["ex_date"], ROBOTIS["factor"], 0.05, 12)
        adj = [dict(r, native_close=r["native_close"] * (ROBOTIS["factor"] if r["date"] < ROBOTIS["ex_date"] else 1))
               for r in raw]
        out = chi.vendor_shifts(self.bars(raw), self.bars(adj))
        self.assertEqual([(x[0][:7], x[2]) for x in out], [("2025-09", "second")])

    def test_episode_is_not_an_action(self):
        a = series("2025-01-01", 300, "2030-01-01", 1.0, 0.02, 13)
        b = [dict(r, native_close=r["native_close"] * (1.03 if "2025-05-01" <= r["date"] < "2025-08-01" else 1))
             for r in a]
        self.assertEqual(chi.vendor_shifts(self.bars(a), self.bars(b)), [])

    def test_noise_and_blips_are_not_actions(self):
        rnd = random.Random(17)
        a = series("2024-01-01", 500, "2030-01-01", 1.0, 0.02, 18)
        b = []
        for i, r in enumerate(a):
            k = math.exp(rnd.gauss(0, 0.002)) * (1.05 if i % 97 == 0 else 1.0)
            b.append(dict(r, native_close=r["native_close"] * k))
        self.assertEqual(chi.vendor_shifts(self.bars(a), self.bars(b)), [])

    def test_agreeing_vendors(self):
        a = series("2025-01-01", 300, "2030-01-01", 1.0, 0.02, 14)
        self.assertEqual(chi.vendor_shifts(self.bars(a), self.bars(a)), [])

    def test_unlisted_and_listed(self):
        raw = series("2025-03-01", 260, EUTELSAT["ex_date"], EUTELSAT["factor"], 0.02, 15)
        adj = [dict(r, native_close=r["native_close"] * (EUTELSAT["factor"] if r["date"] < EUTELSAT["ex_date"] else 1))
               for r in raw]
        h = {"ticker": "ETL FP", "series": raw}
        found = chi.unlisted_actions("ETL FP", h, "Yahoo", self.bars(adj), "MarketStack", self.bars(raw), {}, [])
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0][0].startswith("H4 ETL FP 2025-11-2"))
        self.assertIn("Yahoo adjusts", found[0][1])
        listed = {"ETL FP": [(EUTELSAT["ex_date"], EUTELSAT["factor"], EUTELSAT["id"])]}
        self.assertEqual(chi.unlisted_actions("ETL FP", h, "Yahoo", self.bars(adj), "MarketStack",
                                              self.bars(raw), listed, []), [])

    def test_before_the_stored_history_is_not_an_action(self):
        # The vendors' series reach back further than the store: a shift on or before the
        # first stored bar has nothing stored to adjust (Siemens' spin-off of 28 September 2020
        # against a history from 7 May 2021).
        raw = series("2025-03-01", 260, EUTELSAT["ex_date"], EUTELSAT["factor"], 0.02, 15)
        adj = [dict(r, native_close=r["native_close"] * (EUTELSAT["factor"] if r["date"] < EUTELSAT["ex_date"] else 1))
               for r in raw]
        later = {"ticker": "ETL FP", "series": [r for r in raw if r["date"] >= "2025-12-01"]}
        self.assertEqual(chi.unlisted_actions("ETL FP", later, "Yahoo", self.bars(adj), "MarketStack",
                                              self.bars(raw), {}, []), [])
        earlier = {"ticker": "ETL FP", "series": [r for r in raw if r["date"] >= "2025-10-01"]}
        self.assertEqual(len(chi.unlisted_actions("ETL FP", earlier, "Yahoo", self.bars(adj), "MarketStack",
                                                  self.bars(raw), {}, [])), 1)


if __name__ == "__main__":
    unittest.main()
