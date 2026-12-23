#!/usr/bin/env python3
"""
Unit tests for sessions that have not closed (history_gaps.unfinished_dates and its callers):
the census, the writers' drop_unfinished, the rebuild and the index's snapshot guard. Real
exchange calendars (exchange_calendars), synthetic bars only (no vendor data).

The shapes are the run of 23 December 2026 at 12:14 UTC, which stored Yahoo's bars of the Paris,
Stockholm and Helsinki sessions then in progress; the 24 December half-days; a nightly run
started late, during the Asian sessions; and a run during the US session.

Run:  python3 scripts/unfinished_sessions_test.py      (verbose: add -v)
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import history_gaps as hg  # noqa: E402
import index_dates  # noqa: E402


def utc(s):
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


MIDDAY = utc("2026-12-23 12:14")         # the dispatch of 23 December 2026
NIGHTLY = utc("2026-12-23 22:00")        # the scheduled data run, after the US close
LATE_NIGHTLY = utc("2026-12-24 01:48")   # the same run started late, as GitHub often does
US_SESSION = utc("2026-12-22 16:43")     # a dispatch during the US session


class UnfinishedDatesTest(unittest.TestCase):
    def test_a_midday_run_in_europe(self):
        for code in ("XPAR", "XSTO", "XHEL", "XLON", "XETR", "XNYS"):
            self.assertEqual(hg.unfinished_dates(code, ["2026-12-22", "2026-12-23"], MIDDAY),
                             {"2026-12-23"}, code)
        for code in ("XTKS", "XKRX", "XTAI", "XHKG", "XSHG", "XASX"):
            self.assertEqual(hg.unfinished_dates(code, ["2026-12-22", "2026-12-23"], MIDDAY), set(), code)

    def test_the_nightly_run_is_unchanged(self):
        self.assertEqual(hg.unfinished_dates("XNYS", ["2026-12-23"], NIGHTLY), set())
        self.assertEqual(hg.unfinished_dates("XPAR", ["2026-12-23"], NIGHTLY), set())

    def test_the_24_december_half_days(self):
        # New York closes at 18:00 UTC, London at 12:30 and Paris at 13:05; the margin is 45 minutes.
        self.assertEqual(hg.unfinished_dates("XNYS", ["2026-12-24"], utc("2026-12-24 18:30")), {"2026-12-24"})
        self.assertEqual(hg.unfinished_dates("XNYS", ["2026-12-24"], utc("2026-12-24 18:50")), set())
        self.assertEqual(hg.unfinished_dates("XLON", ["2026-12-24"], utc("2026-12-24 13:00")), {"2026-12-24"})
        self.assertEqual(hg.unfinished_dates("XLON", ["2026-12-24"], utc("2026-12-24 13:20")), set())
        self.assertEqual(hg.unfinished_dates("XPAR", ["2026-12-24"], utc("2026-12-24 13:55")), set())
        # Stockholm holds no session on 24 December: a bar dated then is a closed-day bar, not this rule's.
        self.assertEqual(hg.unfinished_dates("XSTO", ["2026-12-24"], utc("2026-12-24 12:00")), set())

    def test_a_nightly_run_started_during_the_asian_sessions(self):
        self.assertEqual(hg.unfinished_dates("XTKS", ["2026-12-23", "2026-12-24"], LATE_NIGHTLY), {"2026-12-24"})
        self.assertEqual(hg.unfinished_dates("XKRX", ["2026-12-24"], LATE_NIGHTLY), {"2026-12-24"})
        self.assertEqual(hg.unfinished_dates("XASX", ["2026-12-24"], LATE_NIGHTLY), {"2026-12-24"})
        # Wellington's session of 24 December closed at 23:45 UTC on the 23rd.
        self.assertEqual(hg.unfinished_dates("XNZE", ["2026-12-24"], LATE_NIGHTLY), set())
        self.assertEqual(hg.unfinished_dates("XNYS", ["2026-12-23"], LATE_NIGHTLY), set())

    def test_a_us_session_in_progress(self):
        self.assertEqual(hg.unfinished_dates("XNYS", ["2026-12-21", "2026-12-22"], US_SESSION), {"2026-12-22"})

    def test_without_a_calendar_only_a_later_date(self):
        self.assertEqual(hg.unfinished_dates(None, ["2026-12-23", "2026-12-24"], MIDDAY), {"2026-12-24"})
        self.assertEqual(hg.unfinished_dates("NOPE", ["2026-12-23", "2026-12-24"], MIDDAY), {"2026-12-24"})

    def test_old_dates_are_never_looked_up(self):
        self.assertEqual(hg.unfinished_dates("XNYS", ["2021-05-07", "2025-02-03"], MIDDAY), set())


class DropUnfinishedTest(unittest.TestCase):
    def bars(self, dates):
        return [{"date": d, "close": 1.0, "native_close": 1.0} for d in dates]

    def test_the_writers_drop_the_bar_of_a_session_in_progress(self):
        ds = ["2026-12-21", "2026-12-22", "2026-12-23"]
        for ticker, doc in (("ETL FP", {"yahoo_symbol": "ETL.PA"}), ("HEXAB SS", {"yahoo_symbol": "HEXA-B.ST"}),
                            ("KALMAR FH", {"marketstack_symbol": "KALMAR.XHEL"}), ("KLAC", {"yahoo_symbol": "KLAC"})):
            series, dropped = hg.drop_unfinished(ticker, doc, self.bars(ds), MIDDAY)
            self.assertEqual(dropped, ["2026-12-23"], ticker)
            self.assertEqual([r["date"] for r in series], ds[:2], ticker)

    def test_a_closed_asian_session_is_kept_whatever_the_id(self):
        ds = ["2026-12-22", "2026-12-23"]
        for ticker, doc in (("2049", {"yahoo_symbol": "2049.TW"}), ("6594", {"marketstack_symbol": "6594.XTKS"}),
                            ("4062 JP", {"yahoo_symbol": "4062.T"})):
            self.assertEqual(hg.calendar_code(ticker, doc) in ("XTAI", "XTKS"), True, ticker)
            series, dropped = hg.drop_unfinished(ticker, doc, self.bars(ds), MIDDAY)
            self.assertEqual(dropped, [], ticker)
            self.assertEqual(len(series), 2, ticker)

    def test_a_listing_traded_elsewhere_takes_that_calendar(self):
        self.assertEqual(hg.calendar_code("CSTM FP", {"marketstack_symbol": "CSTM"}), "XNYS")
        series, dropped = hg.drop_unfinished("CSTM FP", {}, self.bars(["2026-12-22"]), US_SESSION)
        self.assertEqual(dropped, ["2026-12-22"])


class CensusTest(unittest.TestCase):
    """The census of 23 December 2026 at 12:14 UTC: Paris histories Yahoo owns held Yahoo's bar of
    the session in progress, the others didn't, and the census counted the others as missing it."""

    DAYS = ["2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21", "2026-12-22"]

    def store(self):
        with_bar = self.DAYS + ["2026-12-23"]
        return {"AAA FP": with_bar, "BBB FP": with_bar, "CCC FP": with_bar,
                "DDD FP": list(self.DAYS), "EEE FP": list(self.DAYS)}

    def test_a_session_in_progress_is_no_session_yet(self):
        c = hg.census(self.store(), now=MIDDAY)
        self.assertEqual(c["gaps"], {})
        self.assertEqual(c["ends"]["FP"], "2026-12-22")
        self.assertEqual(c["off_session"], {})

    def test_once_closed_the_session_counts(self):
        c = hg.census(self.store(), now=utc("2026-12-23 17:30"))
        self.assertEqual(c["ends"]["FP"], "2026-12-23")
        self.assertEqual(c["gaps"], {"DDD FP": ["2026-12-23"], "EEE FP": ["2026-12-23"]})

    def test_given_today_alone_the_census_is_as_before(self):
        from datetime import date
        c = hg.census(self.store(), date(2026, 12, 23))
        self.assertEqual(c["ends"]["FP"], "2026-12-23")


class RebuildTest(unittest.TestCase):
    """A rebuild run during the session neither writes the source's bar of the day nor keeps a
    stored one."""

    def test_the_rebuild_leaves_the_session_in_progress_out(self):
        import check_history_integrity as chi
        import exchange_calendars as xc
        ds = [d.date().isoformat() for d in xc.get_calendar("XNYS").sessions_in_range("2026-10-01", "2026-12-22")]
        bar = lambda d: {"date": d, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1}
        prim = {d: bar(d) for d in ds}
        stored = [dict(bar(d), native_close=10.0) for d in ds]
        tmp = tempfile.mkdtemp()
        path = Path(tmp) / "SPIR.json"
        path.write_text(json.dumps({"ticker": "SPIR", "native_currency": "USD", "marketstack_symbol": "SPIR",
                                    "country": "US", "series": stored}))
        msgs = []
        orig = (chi.hist_path, chi.sources, chi.time.sleep, chi.say, chi.run_clock)
        chi.hist_path = lambda t: path
        chi.sources = lambda h: ("MarketStack", prim, "Yahoo", prim)
        chi.time.sleep = lambda s: None
        chi.say = lambda m, level=None: msgs.append(m)
        chi.run_clock = lambda: US_SESSION
        try:
            ok = chi.rebuild(["SPIR"], apply=True)
        finally:
            chi.hist_path, chi.sources, chi.time.sleep, chi.say, chi.run_clock = orig
        self.assertTrue(ok, msgs[-1])
        self.assertIn("the bars of 1 session(s) not yet closed left out: 2026-12-22", msgs[-1])
        self.assertEqual([r["date"] for r in json.loads(path.read_text())["series"]], ds[:-1])


class SnapshotTest(unittest.TestCase):
    """The index's live snapshot: a price dated on a session not yet closed sets no snapshot date
    and is not injected."""

    def test_the_snapshot_of_a_run_during_the_us_session(self):
        rows = [{"ticker": "NVDA", "date": "2026-12-22"}, {"ticker": "KLAC", "date": "2026-12-22"},
                {"ticker": "4062 JP", "date": "2026-12-22"}, {"ticker": "ETL FP", "date": "2026-12-22"},
                {"ticker": "TER", "date": "2026-12-21"}]
        codes = {"NVDA": "XNYS", "KLAC": "XNYS", "4062 JP": "XTKS", "ETL FP": "XPAR", "TER": "XNYS"}
        # At 16:43 UTC Paris has closed (16:30) but not yet by the margin; Tokyo closed at 06:30.
        self.assertEqual(index_dates.unfinished_snapshot(rows, codes, US_SESSION), {"NVDA", "KLAC", "ETL FP"})
        self.assertEqual(index_dates.unfinished_snapshot(rows, codes, utc("2026-12-22 17:20")), {"NVDA", "KLAC"})

    def test_the_snapshot_of_a_midday_run(self):
        rows = [{"ticker": "4062 JP", "date": "2026-12-23"}, {"ticker": "ETL FP", "date": "2026-12-23"},
                {"ticker": "NVDA", "date": "2026-12-22"}, {"ticker": "X"}]
        codes = {"4062 JP": "XTKS", "ETL FP": "XPAR", "NVDA": "XNYS"}
        self.assertEqual(index_dates.unfinished_snapshot(rows, codes, MIDDAY), {"ETL FP"})

    def test_the_nightly_snapshot_is_whole(self):
        rows = [{"ticker": "NVDA", "date": "2026-12-23"}, {"ticker": "ETL FP", "date": "2026-12-23"}]
        self.assertEqual(index_dates.unfinished_snapshot(rows, {"NVDA": "XNYS", "ETL FP": "XPAR"}, NIGHTLY), set())


if __name__ == "__main__":
    unittest.main()
