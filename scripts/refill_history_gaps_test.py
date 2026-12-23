#!/usr/bin/env python3
"""
Unit tests for scripts/refill_history_gaps.py. Synthetic fixtures and a fake source only
(no vendor calls, no vendor data).

Run:  python3 scripts/refill_history_gaps_test.py      (verbose: add -v)
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import history_gaps as hg  # noqa: E402
import refill_history_gaps as rf  # noqa: E402

TODAY = date(2026, 10, 30)


def days(start, n):
    out, d = [], date.fromisoformat(start)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def bars(ds, level=100.0, step=1.0, scale=1.0):
    return [{"date": d, "open": (level + i * step) * scale, "high": (level + i * step) * scale,
             "low": (level + i * step) * scale, "close": (level + i * step) * scale, "volume": 10,
             "native_close": (level + i * step) * scale * 7} for i, d in enumerate(ds)]


class FakeSources:
    """MarketStack and Yahoo answer from dicts of rows; counts calls like the real one."""

    def __init__(self, ms=None, yahoo=None, routed_ms=True):
        self.ms_rows, self.y_rows, self.routed_ms = ms or {}, yahoo or {}, routed_ms
        self._ms, self.yahoo_calls, self._yahoo = 0, 0, {}

    def ms_calls(self):
        return self._ms

    def own_marketstack(self, ticker, country):
        return ("SYM", "v2") if self.routed_ms else None

    def verified_marketstack(self, ticker, country):
        return ("SYM", "v2")

    def marketstack(self, ticker, country, route, a, b):
        self._ms += 1
        return [r for r in self.ms_rows.get(ticker, []) if a.isoformat() <= r["date"] <= b.isoformat()]

    def yahoo_symbol(self, ticker, country):
        return ticker + ".Y"

    def yahoo(self, ysym, a, today):
        if ysym not in self._yahoo:
            self.yahoo_calls += 1
            self._yahoo[ysym] = self.y_rows.get(ysym[:-2], [])
        return self._yahoo[ysym]

    def is_auth_error(self, e):
        return False


class WindowsTest(unittest.TestCase):
    def test_windows_cluster_within_ten_days_and_31_at_most(self):
        w = rf.windows(["2026-09-01", "2026-09-08", "2026-09-30", "2026-10-02", "2026-10-03"])
        self.assertEqual([(s, e) for s, e, _ in w], [("2026-09-01", "2026-09-08"), ("2026-09-30", "2026-10-03")])
        long = days("2026-01-05", 40)
        for s, e, _ in rf.windows(long):
            self.assertLessEqual((date.fromisoformat(e) - date.fromisoformat(s)).days + 1, 31)

    def test_plan_order_and_due(self):
        gaps = {"OUT": ["2026-10-20"], "IDX": ["2026-03-02", "2026-10-01"], "WAIT": ["2026-10-28"]}
        reg = {"gaps": {"WAIT": {"2026-10-28": {"last_tried": "2026-10-27"}}}}
        rows = rf.plan(gaps, reg, {"IDX", "WAIT"}, TODAY)
        self.assertEqual([(t, s) for t, s, _e, _w in rows],
                         [("IDX", "2026-10-01"), ("IDX", "2026-03-02"), ("OUT", "2026-10-20")])
        # the manual override takes holes inside its ranges whatever their last try
        rows = rf.plan(gaps, reg, set(), TODAY, [(date(2026, 10, 25), date(2026, 10, 29))])
        self.assertEqual([(t, s) for t, s, _e, _w in rows], [("WAIT", "2026-10-28")])

    def test_parse_ranges(self):
        self.assertEqual(rf.parse_ranges("2026-06-08:2026-06-12", TODAY), [(date(2026, 6, 8), date(2026, 6, 12))])
        for bad in ("2026-06-12:2026-06-08", "2026-01-01:2026-03-01", "x", "2026-12-01:2026-12-02"):
            with self.assertRaises(ValueError):
                rf.parse_ranges(bad, TODAY)


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.ds = days("2026-09-01", 30)
        self.hole = self.ds[12]

    def test_basis_scaled_added_once_never_overwrites(self):
        stored = [r for r in bars(self.ds) if r["date"] != self.hole]
        fetched = bars(self.ds, scale=0.5)                      # same moves, another basis
        fetched[3]["close"] *= 1.004                            # a small disagreement, within 0.5%
        new, added, status = rf.merge(stored, fetched, [self.hole], "Yahoo")
        self.assertEqual((status, added), ("ok", [self.hole]))
        row = {r["date"]: r for r in new}[self.hole]
        self.assertAlmostEqual(row["close"], 112.0)
        self.assertAlmostEqual(row["native_close"], 112.0 * 7)
        self.assertEqual(row["_source"], "refill:Yahoo")
        before = {r["date"]: r["close"] for r in stored}
        after = {r["date"]: r["close"] for r in new}
        self.assertTrue(all(after[d] == v for d, v in before.items()))

    def test_basis_disagreement_skips(self):
        stored = [r for r in bars(self.ds) if r["date"] != self.hole]
        fetched = bars(self.ds)
        for r in fetched[13:]:
            r["close"] *= 1.2                                   # a level shift (a missed split)
            r["native_close"] *= 1.2
        new, added, status = rf.merge(stored, fetched, [self.hole], "MarketStack")
        self.assertEqual(added, [])
        self.assertIn("native closes step by more than 0.5%", status)
        self.assertIn(self.ds[13], status)                      # the date of the step
        self.assertEqual(rf.skip_kind(status), "step inside the window")

    def test_the_sources_listed_wrong_days_neither_block_nor_fill(self):
        # Robotis, September 2025: Yahoo's bars of the 18th and 22nd to 26th are wrong (listed
        # as yahoo-robotis-2025-09); the hole of the 16th beside them is filled from the rest.
        stored = [r for r in bars(self.ds) if r["date"] != self.hole]
        fetched = bars(self.ds)
        wrong = self.ds[14:19]
        for r in fetched:
            if r["date"] in wrong:
                r["close"] *= 0.973
                r["native_close"] *= 0.973
        self.assertEqual(rf.merge(stored, fetched, [self.hole], "Yahoo")[1], [])
        new, added, status = rf.merge(stored, fetched, [self.hole], "Yahoo", skip=set(wrong))
        self.assertEqual((status, added), ("ok", [self.hole]))
        hole2 = [r for r in stored if r["date"] != wrong[0]]
        self.assertEqual(rf.merge(hole2, fetched, [wrong[0]], "Yahoo", skip=set(wrong))[2], "nothing")

    def test_scattered_disagreement_skips(self):
        stored = [r for r in bars(self.ds) if r["date"] != self.hole]
        fetched = bars(self.ds)
        for i, r in enumerate(fetched):
            if i % 5 == 2:                                      # another venue's closes, now and then
                r["close"] *= 1.012
                r["native_close"] *= 1.012
        new, added, status = rf.merge(stored, fetched, [self.hole], "Yahoo")
        self.assertEqual(added, [])
        self.assertIn("disagree by more than 0.5%", status)
        self.assertEqual(rf.skip_kind(status), "native closes disagree")

    def test_a_source_dated_a_session_off_is_named_not_filled(self):
        """The fetched series carries each session's close a session late: every ratio is a day's
        move, so the window fails, and matching a session earlier names the dating fault."""
        ds = days("2026-09-01", 30)
        level = [100.0]
        for i in range(1, len(ds)):
            level.append(level[-1] * (1.02 if i % 2 else 0.985))
        stored = [{"date": d, "open": v, "high": v, "low": v, "close": v, "volume": 1,
                   "native_close": v * 7} for d, v in zip(ds, level) if d != ds[12]]
        late = [{"date": d, "open": v, "high": v, "low": v, "close": v, "volume": 1,
                 "native_close": v * 7} for d, v in zip(ds[1:], level[:-1])]
        new, added, status = rf.merge(stored, late, [ds[12]], "Yahoo")
        self.assertEqual(added, [])
        self.assertIn("match the stored ones only a session", status)
        self.assertEqual(rf.skip_kind(status), "dated a session off")

    def test_native_closes_decide_when_some_stored_bars_lack_one(self):
        """A stored bar without a native close (a bar refilled before the store was converted)
        and at another day's rate no longer forces the comparison into US dollars."""
        stored = [r for r in bars(self.ds) if r["date"] != self.hole]
        for r in stored[3:6]:
            r.pop("native_close")
            r["close"] *= 1.009                                 # converted at another day's rate
        fetched = bars(self.ds, scale=0.5)
        new, added, status = rf.merge(stored, fetched, [self.hole], "Yahoo")
        self.assertEqual((status, added), ("ok", [self.hole]))
        row = {r["date"]: r for r in new}[self.hole]
        self.assertAlmostEqual(row["close"], 112.0)             # fetched US dollars x the native factor
        self.assertAlmostEqual(row["native_close"], 112.0 * 7)
        for r in stored:                                        # too few native closes: US dollars decide
            r.pop("native_close", None)
        self.assertIn("US dollar closes", rf.merge(stored, fetched, [self.hole], "Yahoo")[2])

    def test_a_stored_conversion_at_another_days_rate_does_not_block(self):
        """The prices agree in the listing's currency; only the stored US dollar bars were
        converted at a rate a day off (Yahoo's rates keyed by UTC date in British summer)."""
        stored = [r for r in bars(self.ds) if r["date"] != self.hole]
        for i, r in enumerate(stored):
            r["close"] *= 1.0 + (0.008 if i % 2 else -0.008)
        fetched = bars(self.ds)
        new, added, status = rf.merge(stored, fetched, [self.hole], "Yahoo")
        self.assertEqual((status, added), ("ok", [self.hole]))
        for r in stored:
            r.pop("native_close")                           # no native closes: US dollars decide
        new, added, status = rf.merge(stored, fetched, [self.hole], "Yahoo")
        self.assertEqual(added, [])
        self.assertIn("US dollar closes", status)

    def test_nothing_when_the_source_lacks_the_day(self):
        stored = [r for r in bars(self.ds) if r["date"] != self.hole]
        fetched = [r for r in bars(self.ds) if r["date"] != self.hole]
        self.assertEqual(rf.merge(stored, fetched, [self.hole], "Yahoo")[2], "nothing")


class RunTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.ds = days("2026-09-01", 40)
        self.holes = [self.ds[30], self.ds[31]]

    def write(self, ticker, rows):
        with open(hg.history_path(self.dir, ticker), "w") as f:
            json.dump({"ticker": ticker, "series": rows}, f)

    def read(self, ticker):
        with open(hg.history_path(self.dir, ticker)) as f:
            return {r["date"] for r in json.load(f)["series"]}

    def test_marketstack_then_yahoo_and_the_register(self):
        self.write("AAA", [r for r in bars(self.ds) if r["date"] not in self.holes])
        self.write("BBB", [r for r in bars(self.ds) if r["date"] not in self.holes])
        src = FakeSources(ms={"AAA": bars(self.ds), "BBB": [r for r in bars(self.ds) if r["date"] not in self.holes]},
                          yahoo={"BBB": [r for r in bars(self.ds) if r["date"] != self.holes[1]]})
        reg = {"gaps": {}}
        plan = rf.plan({"AAA": self.holes, "BBB": self.holes}, reg, {"AAA", "BBB"}, TODAY)
        res = rf.run(self.dir, plan, {}, src, reg, TODAY)
        self.assertEqual(res["filled"], 3)
        self.assertEqual(res["by_source"], {"MarketStack": 2, "Yahoo": 1})
        self.assertTrue(set(self.holes) <= self.read("AAA"))
        self.assertIn(self.holes[0], self.read("BBB"))
        self.assertNotIn("AAA", reg["gaps"])
        ent = reg["gaps"]["BBB"][self.holes[1]]
        self.assertEqual((ent["tries"], ent["last_tried"]), (1, "2026-10-30"))
        self.assertTrue(ent["outcome"].startswith("no source has a bar"))

    def test_a_yahoo_owned_history_asks_yahoo_first(self):
        # Both vendors hold the holes; Yahoo owns the history (history_owner.py), so the fill
        # comes from Yahoo and MarketStack is not asked.
        self.write("OWN", [r for r in bars(self.ds) if r["date"] not in self.holes])
        src = FakeSources(ms={"OWN": bars(self.ds)}, yahoo={"OWN": bars(self.ds)})
        src.owned_by_yahoo = lambda t: t == "OWN"
        reg = {"gaps": {}}
        plan = rf.plan({"OWN": self.holes}, reg, {"OWN"}, TODAY)
        res = rf.run(self.dir, plan, {}, src, reg, TODAY)
        self.assertEqual(res["by_source"], {"Yahoo": 2})
        self.assertEqual(src.ms_calls(), 0)
        self.assertTrue(set(self.holes) <= self.read("OWN"))

    def test_a_yahoo_owned_history_falls_back_to_marketstack(self):
        self.write("OWN", [r for r in bars(self.ds) if r["date"] not in self.holes])
        src = FakeSources(ms={"OWN": bars(self.ds)}, yahoo={"OWN": [r for r in bars(self.ds) if r["date"] not in self.holes]})
        src.owned_by_yahoo = lambda t: t == "OWN"
        reg = {"gaps": {}}
        plan = rf.plan({"OWN": self.holes}, reg, {"OWN"}, TODAY)
        res = rf.run(self.dir, plan, {}, src, reg, TODAY)
        self.assertEqual(res["by_source"], {"MarketStack": 2})

    def test_a_route_names_latest_session_comes_from_marketstack_provisionally(self):
        # KLAC, 22 December 2026: Yahoo owns the history (the corporate-action route, so the
        # refill's own MarketStack route is None) and its last daily bar was still null at the
        # nightly fetch; MarketStack held the session. It is filled from MarketStack on the
        # stored basis and marked provisional, for Yahoo's refresh to replace.
        last = self.ds[-1]
        self.write("KLAC", [r for r in bars(self.ds) if r["date"] != last])
        src = FakeSources(ms={"KLAC": bars(self.ds, scale=1.0004)},
                          yahoo={"KLAC": [r for r in bars(self.ds) if r["date"] != last]}, routed_ms=False)
        src.owned_by_yahoo = lambda t: t == "KLAC"
        reg = {"gaps": {}}
        plan = rf.plan({"KLAC": [last]}, reg, {"KLAC"}, TODAY)
        res = rf.run(self.dir, plan, {}, src, reg, TODAY)
        self.assertEqual(res["by_source"], {"MarketStack": 1})
        self.assertEqual(res["provisional"], 1)
        with open(hg.history_path(self.dir, "KLAC")) as f:
            row = {r["date"]: r for r in json.load(f)["series"]}[last]
        self.assertEqual((row["_source"], row.get("_provisional")), ("refill:MarketStack", True))
        self.assertAlmostEqual(row["close"], bars(self.ds)[-1]["close"], places=6)  # on the stored basis
        self.assertNotIn("KLAC", reg["gaps"])

    def test_an_older_hole_at_a_route_name_is_not_taken_from_marketstack(self):
        # Outside the refresh window MarketStack stays out of a corporate-action-route name.
        old = date(2026, 12, 31)
        self.write("KLAC", [r for r in bars(self.ds) if r["date"] not in self.holes])
        src = FakeSources(ms={"KLAC": bars(self.ds)},
                          yahoo={"KLAC": [r for r in bars(self.ds) if r["date"] not in self.holes]}, routed_ms=False)
        src.owned_by_yahoo = lambda t: t == "KLAC"
        reg = {"gaps": {}}
        plan = rf.plan({"KLAC": self.holes}, reg, {"KLAC"}, old)
        res = rf.run(self.dir, plan, {}, src, reg, old)
        self.assertEqual((res["filled"], src.ms_calls()), (0, 0))
        self.assertTrue(reg["gaps"]["KLAC"][self.holes[0]]["outcome"].startswith("no source has a bar"))

    def test_a_route_names_marketstack_step_inside_the_window_is_refused(self):
        # MarketStack missing the corporate action: its bars before a date inside the padded
        # window stand at ten times the stored ones (KLAC's June 2026 split, old_ratio 10.0).
        last = self.ds[-1]
        ms = [dict(r) for r in bars(self.ds)]
        for r in ms:
            if r["date"] < self.ds[-4]:
                for f in ("open", "high", "low", "close", "native_close"):
                    r[f] *= 10
        self.write("KLAC", [r for r in bars(self.ds) if r["date"] != last])
        src = FakeSources(ms={"KLAC": ms}, yahoo={"KLAC": [r for r in bars(self.ds) if r["date"] != last]},
                          routed_ms=False)
        src.owned_by_yahoo = lambda t: t == "KLAC"
        reg = {"gaps": {}}
        res = rf.run(self.dir, rf.plan({"KLAC": [last]}, reg, {"KLAC"}, TODAY), {}, src, reg, TODAY)
        self.assertEqual(res["filled"], 0)
        self.assertEqual([k for k, _ in res["skipped"]], ["step inside the window"])
        self.assertNotIn(last, self.read("KLAC"))

    def test_the_owners_vendor_fills_are_not_provisional_and_the_others_are_within_the_window(self):
        # A MarketStack-owned history: MarketStack's own fill is final; Yahoo's is provisional
        # within MarketStack's 45-day refresh window and final before it.
        recent, older = self.ds[-1], self.ds[2]
        for t in ("AAA", "BBB"):
            self.write(t, [r for r in bars(self.ds) if r["date"] not in (recent, older)])
        src = FakeSources(ms={"AAA": bars(self.ds)}, yahoo={"BBB": bars(self.ds)})
        reg = {"gaps": {}}
        plan = rf.plan({"AAA": [older, recent], "BBB": [older, recent]}, reg, {"AAA", "BBB"}, TODAY)
        rf.run(self.dir, plan, {}, src, reg, TODAY)
        for t, want in (("AAA", {recent: None, older: None}), ("BBB", {recent: True, older: None})):
            with open(hg.history_path(self.dir, t)) as f:
                rows = {r["date"]: r for r in json.load(f)["series"]}
            self.assertEqual({d: rows[d].get("_provisional") for d in want}, want, t)

    def test_the_owners_refresh_replaces_a_provisional_bar(self):
        import fetch_price_history_marketstack as fpm
        import fetch_yahoo_overrides as fyo
        ds = self.ds[-12:]
        stored = bars(ds)
        stored[-1] = dict(stored[-1], close=stored[-1]["close"] * 1.0004, _source="refill:MarketStack",
                          _provisional=True)
        # Yahoo still lacks the session: the provisional bar stays.
        merged, factor = fyo.merge_refresh(stored, bars(ds[:-1]))
        self.assertTrue(merged[-1].get("_provisional"))
        self.assertIsNone(factor)
        # Yahoo delivers it: Yahoo's own bar replaces it, and the mark goes with it.
        merged, _ = fyo.merge_refresh(stored, bars(ds))
        self.assertEqual(merged[-1], bars(ds)[-1])
        # MarketStack's refresh does the same for a Yahoo bar in a MarketStack-owned history.
        rows = fpm.merge_series({"series": stored}, [dict(r) for r in bars(ds)])
        self.assertNotIn("_provisional", rows[-1])
        self.assertEqual(rows[-1]["close"], bars(ds)[-1]["close"])

    def test_budgets_leave_windows_for_later(self):
        for t in ("AAA", "BBB", "CCC"):
            self.write(t, [r for r in bars(self.ds) if r["date"] not in self.holes])
        src = FakeSources(ms={}, yahoo={}, routed_ms=True)
        reg = {"gaps": {}}
        plan = rf.plan({t: self.holes for t in ("AAA", "BBB", "CCC")}, reg, set(), TODAY)
        res = rf.run(self.dir, plan, {}, src, reg, TODAY, ms_budget=1, yahoo_budget=1)
        self.assertEqual((res["tried"], res["left"]), (1, 2))
        self.assertEqual(src.ms_calls(), 1)

    def test_a_source_failure_is_recorded_not_raised(self):
        self.write("AAA", [r for r in bars(self.ds) if r["date"] not in self.holes])

        class Broken(FakeSources):
            def marketstack(self, *a):
                raise RuntimeError("boom")
        src = Broken(yahoo={"AAA": bars(self.ds)})
        reg = {"gaps": {}}
        res = rf.run(self.dir, rf.plan({"AAA": self.holes}, reg, set(), TODAY), {}, src, reg, TODAY)
        self.assertEqual(res["by_source"], {"Yahoo": 2})


class KeyingTest(RunTest):
    def test_a_window_with_stored_bars_on_closed_days_is_not_refilled(self):
        rows = [r for r in bars(self.ds) if r["date"] not in self.holes]
        # two stored bars on a Sunday-keyed basis, as Australia's in its summer
        rows += [{"date": "2026-10-04", "close": 1.0}, {"date": "2026-10-11", "close": 1.0}]
        self.write("AAA", rows)
        src = FakeSources(ms={"AAA": bars(self.ds)})
        reg = {"gaps": {}}
        res = rf.run(self.dir, rf.plan({"AAA": self.holes}, reg, set(), TODAY), {}, src, reg, TODAY,
                     sessions={"US": self.ds})
        self.assertEqual(res["filled"], 0)
        self.assertEqual(src.ms_calls(), 0)
        self.assertIn("date-keying", reg["gaps"]["AAA"][self.holes[0]]["outcome"])


class YahooSizingTest(unittest.TestCase):
    """Sources.yahoo with a stubbed fetcher: sized by the oldest window, a failure not retried."""

    def make(self, fail=False):
        class FY:
            def __init__(self):
                self.calls = []

            def fetch_yahoo_daily(self, sym, output_size="full", local_dates=True):
                self.calls.append(output_size)
                if fail:
                    raise RuntimeError("HTTP 404")
                first = "2026-07-01" if output_size == "compact" else "2021-12-20"
                return {"currency": "USD", "series": {first: {"close": 1.0}, "2026-10-29": {"close": 2.0}}}

        class CC:
            @staticmethod
            def to_usd(v, ccy, d):
                return v

        s = object.__new__(rf.Sources)
        s.fy, s.cc, s.yahoo_calls, s._yahoo, s._yahoo_err = FY(), CC(), 0, {}, {}
        return s

    def test_an_older_window_after_a_recent_one_fetches_five_years_once(self):
        s = self.make()
        s.yahoo("X", TODAY - timedelta(days=20), TODAY)          # newest window first: compact
        self.assertFalse(s.yahoo_cached("X", date(2025, 6, 1), TODAY))
        rows = s.yahoo("X", date(2025, 6, 1), TODAY)             # an older one: five years
        self.assertEqual(s.fy.calls, ["compact", "5y"])
        self.assertEqual(rows[0]["date"], "2021-12-20")
        s.yahoo("X", date(2025, 1, 1), TODAY)
        s.yahoo("X", TODAY - timedelta(days=5), TODAY)
        self.assertEqual((s.fy.calls, s.yahoo_calls), (["compact", "5y"], 2))

    def test_a_failed_fetch_is_not_retried_in_the_run(self):
        s = self.make(fail=True)
        for _ in range(3):
            with self.assertRaises(RuntimeError):
                s.yahoo("X", date(2025, 6, 1), TODAY)
        self.assertEqual(s.fy.calls, ["5y"])
        self.assertTrue(s.yahoo_cached("X", date(2025, 6, 1), TODAY))


class MainTest(unittest.TestCase):
    def test_policy_off_runs_the_census_only(self):
        d = tempfile.mkdtemp()
        pol = os.path.join(d, "policy.json")
        with open(pol, "w") as f:
            json.dump({"public_refill": False}, f)
        hist = os.path.join(d, "history")
        os.makedirs(hist)
        rc = rf.main(["--history", hist, "--policy", pol])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.isfile(os.path.join(hist, "_register", "gaps.json")))


class PriceSymbolTest(unittest.TestCase):
    """A stored history is priced from its own listing, never from the other listing the
    market-cap map reads a company's capitalisation from (STMPA's NYSE line, in US dollars)."""

    def test_stmicro_is_priced_from_paris(self):
        import fetch_market_caps as fmc
        self.assertEqual(fmc.ticker_to_yahoo("STMPA", "France"), "STM")             # capitalisation
        self.assertEqual(fmc.ticker_to_yahoo_price("STMPA", "France"), "STMPA.PA")  # prices

    def test_every_override_to_a_us_line_of_a_non_us_company_has_a_price_symbol(self):
        import json
        import fetch_market_caps as fmc
        reg = json.loads(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "registries", "entity_registry.json")).read())
        reg = reg.get("entities", reg) if isinstance(reg, dict) else reg
        import history_gaps as hg
        for k, v in fmc.YF_OVERRIDES.items():
            country = (reg.get(k) or {}).get("country") if isinstance(reg, dict) else None
            if "." not in v and country and country != "United States":
                self.assertIn(k, fmc.YF_PRICE_OVERRIDES, k)
                if hg.LISTED_ELSEWHERE.get(k) == "US":
                    # Its own listing is the US line (Constellium, NYSE only since 2021).
                    self.assertNotIn(".", fmc.YF_PRICE_OVERRIDES[k], k)
                else:
                    self.assertIn(".", fmc.YF_PRICE_OVERRIDES[k], k)


if __name__ == "__main__":
    unittest.main()
