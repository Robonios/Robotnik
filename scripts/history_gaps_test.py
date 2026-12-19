#!/usr/bin/env python3
"""
Unit tests for scripts/history_gaps.py. Synthetic fixtures only (no vendor data).

Run:  python3 scripts/history_gaps_test.py      (verbose: add -v)
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import history_gaps as hg  # noqa: E402

START = date(2026, 9, 1)            # a Tuesday
HOLIDAY = "2026-09-07"              # a Monday, closed in the fake calendar


def weekdays(n, start=START):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def fake_sessions(code, lo, hi):
    """Weekdays, less HOLIDAY; None for the code 'NONE' (no calendar)."""
    if code == "NONE":
        return None
    out, d = set(), lo
    while d <= hi:
        if d.weekday() < 5 and d.isoformat() != HOLIDAY:
            out.add(d.isoformat())
        d += timedelta(days=1)
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self._orig = hg.calendar_sessions
        hg.calendar_sessions = fake_sessions
        self._cal = dict(hg.CALENDAR_BY_SUFFIX)
        self.today = date(2026, 10, 30)
        self.days = [d for d in weekdays(44) if d != HOLIDAY]   # sessions to 2026-10-30

    def tearDown(self):
        hg.calendar_sessions = self._orig
        hg.CALENDAR_BY_SUFFIX.clear()
        hg.CALENDAR_BY_SUFFIX.update(self._cal)


class CensusTest(Base):
    def test_holiday_is_not_a_gap_and_a_missing_session_is(self):
        store = {"AAA": self.days, "BBB": [d for d in self.days if d != "2026-09-15"]}
        c = hg.census(store, self.today)
        self.assertEqual(c["gaps"], {"BBB": ["2026-09-15"]})
        self.assertEqual(c["ends"]["US"], self.days[-1])

    def test_gaps_start_at_the_members_first_bar(self):
        store = {"AAA": self.days, "BBB": self.days[10:]}
        self.assertEqual(hg.census(store, self.today)["gaps"], {})

    def test_the_latest_day_most_members_lack_is_not_a_gap(self):
        # The last session is held by one of three members: the exchange's data date is the day
        # before, so the two others aren't missing it (the refresh's business, not a hole).
        store = {"A JP": self.days, "B JP": self.days[:-1], "C JP": self.days[:-1]}
        c = hg.census(store, self.today)
        self.assertEqual(c["ends"]["JP"], self.days[-2])
        self.assertEqual(c["gaps"], {})

    def test_a_stale_tail_is_a_gap(self):
        store = {"A JP": self.days, "B JP": self.days, "C JP": self.days[:-3]}
        self.assertEqual(hg.census(store, self.today)["gaps"], {"C JP": self.days[-3:]})

    def test_a_day_no_member_holds_is_marked(self):
        d = "2026-09-22"
        store = {"A KS": [x for x in self.days if x != d], "B KS": [x for x in self.days if x != d]}
        c = hg.census(store, self.today)
        self.assertIn(("KS", d), c["no_member"])
        self.assertEqual(c["gaps"]["A KS"], [d])

    def test_unknown_calendar_falls_back_to_the_other_members_days(self):
        hg.CALENDAR_BY_SUFFIX["ZZ"] = "NONE"
        d = "2026-09-15"
        store = {"A ZZ": [x for x in self.days if x != d], "B ZZ": self.days, "C ZZ": self.days}
        c = hg.census(store, self.today)
        self.assertIn("ZZ", c["fallback"])
        self.assertEqual(c["gaps"], {"A ZZ": [d]})
        # the holiday, held by nobody, is not a session there either
        self.assertNotIn(HOLIDAY, c["sessions"]["ZZ"])

    def test_summary_counts(self):
        store = {"AAA": self.days, "BBB": [d for d in self.days if d != "2026-09-15"],
                 "C JP": [d for d in self.days if d not in ("2026-09-15", "2026-10-01")]}
        lines, total, idx = hg.summary_lines(hg.census(store, self.today), {"BBB"})
        self.assertEqual((total, idx), (3, 1))
        self.assertIn("by exchange: JP 2, US 1", lines[1])
        self.assertNotRegex("\n".join(lines), r"\d+\.\d{2,}")   # counts only, no prices


class ExchangeTest(unittest.TestCase):
    def test_bare_tickers_take_their_symbols_exchange(self):
        self.assertEqual(hg.exchange_from_doc("6857 JP", {}), "JP")
        self.assertEqual(hg.exchange_from_doc("6594", {"marketstack_symbol": "6594.T"}), "JP")
        self.assertEqual(hg.exchange_from_doc("603009", {"marketstack_symbol": "603009.SS"}), "C1")
        self.assertEqual(hg.exchange_from_doc("002979", {"marketstack_symbol": "002979.SZ"}), "C2")
        self.assertEqual(hg.exchange_from_doc("SHA", {"marketstack_symbol": "UNAVAILABLE",
                                                      "yahoo_symbol": "SHA0.DE"}), "GR")
        self.assertEqual(hg.exchange_from_doc("TSM", {"marketstack_symbol": "TSM"}), "US")
        self.assertEqual(hg.exchange_from_doc("X", {"marketstack_symbol": "X.QQ"}), ".QQ")

    def test_a_listing_the_company_has_left_takes_the_listing_it_trades_on(self):
        # Constellium left Euronext Paris in 2021; its "CSTM FP" history holds NYSE bars, so it
        # takes the NYSE calendar (no holes on US holidays, no stray bars on Paris holidays).
        self.assertEqual(hg.suffix_of("CSTM FP"), "US")
        self.assertEqual(hg.exchange_from_doc("CSTM FP", {"marketstack_symbol": "CSTM"}), "US")
        self.assertEqual(hg.off_session_dates("CSTM FP", {}, ["2025-05-01", "2025-07-04"]), {"2025-07-04"})

    def test_listed_elsewhere_agrees_with_the_routing_tables(self):
        # Every suffixed id MarketStack routes to a bare US symbol is a US listing here, and each
        # entry of LISTED_ELSEWHERE is routed to that listing by both vendors' symbol maps.
        import marketstack_client as ms
        from fetch_market_caps import ticker_to_yahoo_price
        suffixed_us = {t for t in ms.US_ADR_OVERRIDES if " " in t}
        self.assertEqual(suffixed_us, {t for t, v in hg.LISTED_ELSEWHERE.items() if v == "US"})
        for t, sfx in hg.LISTED_ELSEWHERE.items():
            sym = ms.route_for_ticker(t, "France")[0]
            ysym = ticker_to_yahoo_price(t, "France")
            if sfx == "US":
                self.assertNotIn(".", sym, t)
                self.assertNotIn(".", ysym, t)

    def test_load_store_records_the_exchange(self):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "6594.json"), "w") as f:
            json.dump({"marketstack_symbol": "6594.T", "series": [{"date": "2026-09-01", "close": 1.0},
                                                                   {"date": "2026-09-02", "close": 0}]}, f)
        store = hg.load_store(d, ["6594", "MISSING"])
        self.assertEqual(store, {"6594": ["2026-09-01"]})
        self.assertEqual(hg.suffix_of("6594"), "JP")


class RegisterTest(Base):
    def test_update_keeps_tries_and_drops_filled(self):
        reg = {"gaps": {"BBB": {"2026-09-15": {"first_seen": "2026-10-01", "tries": 2,
                                               "last_tried": "2026-10-20", "outcome": "no source has a bar"},
                                "2026-09-16": {"first_seen": "2026-10-01", "tries": 1,
                                               "last_tried": "2026-10-20", "outcome": None}}}}
        c = {"gaps": {"BBB": ["2026-09-15", "2026-10-29"]}}
        hg.update_register(reg, c, self.today, {"BBB"})
        self.assertEqual(reg["gaps"]["BBB"]["2026-09-15"]["tries"], 2)
        self.assertNotIn("2026-09-16", reg["gaps"]["BBB"])
        self.assertEqual(reg["gaps"]["BBB"]["2026-10-29"]["first_seen"], "2026-10-30")
        self.assertEqual(reg["census_log"][-1], {"date": "2026-10-30", "company_days": 2, "index_company_days": 2})

    def test_register_round_trip_lives_in_a_subdirectory(self):
        d = tempfile.mkdtemp()
        hg.save_register(d, {"gaps": {"X": {}}, "census_log": []})
        self.assertTrue(os.path.isfile(os.path.join(d, "_register", "gaps.json")))
        self.assertEqual([p for p in os.listdir(d) if p.endswith(".json")], [])
        self.assertIn("X", hg.load_register(d)["gaps"])

    def test_due(self):
        self.assertTrue(hg.due({}, self.today))
        self.assertFalse(hg.due({"last_tried": "2026-10-25"}, self.today))
        self.assertTrue(hg.due({"last_tried": "2026-10-23"}, self.today))


class CheckTest(Base):
    def census_with(self, ticker, missing):
        store = {"AAA": self.days, ticker: [d for d in self.days if d not in missing]}
        return hg.census(store, self.today)

    def test_recent_hole_alerts_after_two_tries(self):
        d = self.days[-5]
        c = self.census_with("BBB", [d])
        reg = {"gaps": {"BBB": {d: {"first_seen": "2026-10-28", "tries": 2, "outcome": "no source has a bar"}}}}
        alerts = hg.check(c, reg, {}, {"BBB": 1.0}, self.today)
        self.assertEqual([k for k, _ in alerts], ["recent"])
        reg["gaps"]["BBB"][d]["tries"] = 1
        self.assertEqual(hg.check(c, reg, {}, {"BBB": 1.0}, self.today), [])

    def test_untried_hole_alerts_after_two_weeks(self):
        d = self.days[-5]
        c = self.census_with("BBB", [d])
        reg = {"gaps": {"BBB": {d: {"first_seen": "2026-10-16", "tries": 0}}}}
        self.assertEqual(len(hg.check(c, reg, {}, {"BBB": 1.0}, self.today)), 1)
        reg["gaps"]["BBB"][d]["first_seen"] = "2026-10-17"
        self.assertEqual(hg.check(c, reg, {}, {"BBB": 1.0}, self.today), [])

    def test_old_holes_and_non_members_do_not_alert(self):
        old = self.days[2]
        c = self.census_with("BBB", [old])
        reg = {"gaps": {"BBB": {old: {"first_seen": "2026-09-01", "tries": 5}}}}
        self.assertEqual(hg.check(c, reg, {}, {"BBB": 1.0}, self.today), [])
        d = self.days[-5]
        c = self.census_with("BBB", [d])
        reg = {"gaps": {"BBB": {d: {"first_seen": "2026-09-01", "tries": 5}}}}
        self.assertEqual(hg.check(c, reg, {}, {"AAA": 1.0}, self.today), [])

    def test_acknowledgements(self):
        d = self.days[-5]
        c = self.census_with("BBB", [d])
        reg = {"gaps": {"BBB": {d: {"first_seen": "2026-09-01", "tries": 5}}}}
        self.assertEqual(hg.check(c, reg, {"BBB": {"until": "2027-01-01"}}, {"BBB": 1.0}, self.today), [])
        self.assertEqual(hg.check(c, reg, {"US " + d: {"until": "2027-01-01"}}, {"BBB": 1.0}, self.today), [])

    def test_live_acks_only(self):
        p = tempfile.mktemp()
        with open(p, "w") as f:
            json.dump({"_meta": {}, "A": {"until": "2026-10-29"}, "B": {"until": "2026-10-30"}}, f)
        self.assertEqual(set(hg.load_acks(p, self.today)), {"B"})

    def test_exchange_closure_after_a_try_does_not_alert(self):
        d = self.days[-5]
        store = {"A KS": [x for x in self.days if x != d], "B KS": [x for x in self.days if x != d]}
        c = hg.census(store, self.today)
        ent = {"first_seen": "2026-09-01", "tries": 2, "outcome": "no source has a bar (x)"}
        reg = {"gaps": {"A KS": {d: dict(ent)}, "B KS": {d: dict(ent)}}}
        self.assertEqual(hg.check(c, reg, {}, {"A KS": 1, "B KS": 1}, self.today), [])
        reg["gaps"]["A KS"][d]["tries"] = 0          # one member's try is enough to know
        self.assertEqual(hg.check(c, reg, {}, {"A KS": 1, "B KS": 1}, self.today), [])
        for k in ("A KS", "B KS"):                   # never tried: not yet known to be a closure
            reg["gaps"][k][d]["tries"] = 0
        self.assertEqual(len(hg.check(c, reg, {}, {"A KS": 1, "B KS": 1}, self.today)), 2)

    def test_growth(self):
        c = self.census_with("BBB", self.days[-25:])
        reg = {"gaps": {}, "census_log": [{"date": "2026-10-22", "index_company_days": 4}]}
        alerts = hg.check(c, reg, {}, {"BBB": 1.0}, self.today)
        self.assertIn("growth", [k for k, _ in alerts])
        reg["census_log"] = [{"date": "2026-10-22", "index_company_days": 5}]
        self.assertNotIn("growth", [k for k, _ in hg.check(c, reg, {}, {"BBB": 1.0}, self.today)])


class ImpactTest(Base):
    def test_index_impact(self):
        d = "2026-09-15"
        store = {"AAA": self.days, "BBB": [x for x in self.days if x != d],
                 "CCC": [x for x in self.days if x != d]}
        rows = hg.index_impact(hg.census(store, self.today), {"BBB": 2.5, "AAA": 5.0}, {d})
        self.assertEqual(rows, [(d, 2.5, 1)])


class CalendarTest(unittest.TestCase):
    """The real calendars: Japan's Labour Thanksgiving Day and a Korean holiday are not sessions."""

    def test_real_calendars(self):
        try:
            import exchange_calendars  # noqa: F401
        except ImportError:
            self.skipTest("exchange_calendars not installed")
        jp = hg.calendar_sessions("XTKS", date(2026, 11, 16), date(2026, 11, 27))
        self.assertNotIn("2026-11-23", jp)
        self.assertIn("2026-11-24", jp)
        us = hg.calendar_sessions("XNYS", date(2026, 11, 23), date(2026, 11, 27))
        self.assertNotIn("2026-11-26", us)         # Thanksgiving
        self.assertIn("2026-11-27", us)            # half-day: a session
        for sfx in ("JP", "KS", "TT", "FP", "GR", "HK", "C1", "C2", "SS", "SW", "IT", "IN", "MK"):
            self.assertIsNotNone(hg.calendar_sessions(hg.CALENDAR_BY_SUFFIX[sfx], date(2026, 1, 5),
                                                      date(2026, 1, 9)), sfx)


class ClosuresTest(unittest.TestCase):
    """data/registries/exchange_closures.json: days the calendar counts as sessions but the exchange
    didn't trade. Each is left out of the calendar's sessions, so the census never counts it."""

    def setUp(self):
        try:
            import exchange_calendars  # noqa: F401
        except ImportError:
            self.skipTest("exchange_calendars not installed")

    def test_every_listed_closure_is_left_out_of_the_sessions(self):
        rows = json.loads(hg.CLOSURES.read_text())["closures"]
        self.assertTrue(rows)
        import exchange_calendars as xc
        for r in rows:
            code = hg.CALENDAR_BY_SUFFIX[r["suffix"]]
            d = date.fromisoformat(r["date"])
            self.assertLess(d.weekday(), 5, r)
            self.assertIn("http", r.get("source", ""), r)
            raw = {x.date().isoformat() for x in xc.get_calendar(code).sessions_in_range(r["date"], r["date"])}
            self.assertIn(r["date"], raw, "already a non-session in the calendar; no entry needed: {}".format(r))
            self.assertNotIn(r["date"], hg.calendar_sessions(code, d - timedelta(days=3), d + timedelta(days=3)))

    def test_a_closure_is_not_a_gap_and_a_bar_on_it_is_off_session(self):
        # Taipei, around Typhoon Kong-rey (31 October 2024, listed): one member lacks the day,
        # another holds a vendor bar dated on it.
        days = sorted(hg.calendar_sessions("XTAI", date(2024, 10, 28), date(2024, 11, 5)))
        self.assertNotIn("2024-10-31", days)
        store = {"2330 TT": days, "2317 TT": sorted(days + ["2024-10-31"]), "2454 TT": days}
        c = hg.census(store, date(2024, 11, 5))
        self.assertNotIn("2330 TT", c["gaps"])
        self.assertEqual(c["off_session"].get("2317 TT"), ["2024-10-31"])


if __name__ == "__main__":
    unittest.main()
