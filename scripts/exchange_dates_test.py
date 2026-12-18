#!/usr/bin/env python3
"""
Unit tests for keying price bars by their exchange's own trading date.

Yahoo's chart API stamps each daily bar with the regular session's open (currency bars
with London midnight) and gives the exchange's time zone in meta.exchangeTimezoneName.
Keyed by the UTC date, a session that opens before midnight UTC lands on the previous day:
the ASX in Australian daylight time and the NZX all year. These tests build chart payloads
of Yahoo's own shape, with each bar stamped at the session open that exchange_calendars
gives, and check fetch_yahoo_daily keys every bar by its session; then the MarketStack
routing, the census's closed-day bars, the refresh's clean-up and the rebuild's check.
Synthetic prices only: no vendor data.

Run:  python3 scripts/exchange_dates_test.py      (verbose: add -v)
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import exchange_calendars as xc
except ImportError:                              # the census tests below need it
    xc = None

import fetch_yahoo                               # noqa: E402
import history_gaps as hg                        # noqa: E402

# (Yahoo symbol, exchange_calendars code, Yahoo exchangeTimezoneName, currency)
LISTINGS = [
    ("LYC.AX", "XASX", "Australia/Sydney", "AUD"),
    ("6594.T", "XTKS", "Asia/Tokyo", "JPY"),
    ("000660.KS", "XKRX", "Asia/Seoul", "KRW"),
    ("2330.TW", "XTAI", "Asia/Taipei", "TWD"),
    ("0700.HK", "XHKG", "Asia/Hong_Kong", "HKD"),
    ("600519.SS", "XSHG", "Asia/Shanghai", "CNY"),
    ("5357.KL", "XKLS", "Asia/Kuala_Lumpur", "MYR"),
    ("IDEAFORGE.NS", "XBOM", "Asia/Kolkata", "INR"),
    ("SCC.TA", "XTAE", "Asia/Jerusalem", "ILS"),
    ("SIE.DE", "XETR", "Europe/Berlin", "EUR"),
    ("RSW.L", "XLON", "Europe/London", "GBp"),
    ("AAPL", "XNYS", "America/New_York", "USD"),
    ("AIR.NZ", "XNZE", "Pacific/Auckland", "NZD"),
]


def chart_payload(stamps, tzname, currency, closes=None):
    """A Yahoo chart response, as /v8/finance/chart returns it, for these bar timestamps."""
    n = len(stamps)
    closes = closes or [100.0 + i for i in range(n)]
    return {"chart": {"result": [{
        "meta": {"currency": currency, "exchangeName": "X", "exchangeTimezoneName": tzname,
                 "gmtoffset": 0, "dataGranularity": "1d"},
        "timestamp": stamps,
        "indicators": {"quote": [{"open": closes, "high": closes, "low": closes,
                                  "close": closes, "volume": [1000] * n}]},
    }], "error": None}}


def session_opens(code, start, end):
    """{session ISO date: UTC epoch of its open}, as Yahoo stamps daily bars."""
    cal = xc.get_calendar(code)
    out = {}
    for s in cal.sessions_in_range(start, end):
        out[s.date().isoformat()] = int(cal.session_open(s).timestamp())
    return out


@unittest.skipIf(xc is None, "exchange_calendars not installed")
class YahooKeyingTest(unittest.TestCase):
    def fetch(self, stamps, tzname, currency, **kw):
        orig = fetch_yahoo._http_get_json
        fetch_yahoo._http_get_json = lambda url, **_: chart_payload(stamps, tzname, currency)
        try:
            return fetch_yahoo.fetch_yahoo_daily("SYM", output_size="5y", **kw)["series"]
        finally:
            fetch_yahoo._http_get_json = orig

    def test_every_bar_takes_its_session_date_on_every_exchange(self):
        # A summer and a winter month on both hemispheres' daylight-saving changes.
        for sym, code, tzname, ccy in LISTINGS:
            for lo, hi in (("2024-12-02", "2024-12-31"), ("2025-06-02", "2025-06-30"),
                           ("2025-10-01", "2025-10-31"), ("2026-03-02", "2026-04-10")):
                opens = session_opens(code, lo, hi)
                got = self.fetch(list(opens.values()), tzname, ccy)
                self.assertEqual(sorted(got), sorted(opens), "{} {}..{}".format(sym, lo, hi))

    def test_utc_keying_moved_only_the_asx_in_its_summer_and_the_nzx(self):
        """What the old default did: the ASX's Monday bar keyed Sunday from October to April."""
        moved = set()
        for sym, code, tzname, ccy in LISTINGS:
            opens = session_opens(code, "2024-01-02", "2026-12-17")
            got = self.fetch(list(opens.values()), tzname, ccy, local_dates=False)
            if sorted(got) != sorted(opens):
                moved.add(code)
        self.assertEqual(moved, {"XASX", "XNZE"})
        opens = session_opens("XASX", "2024-12-02", "2024-12-06")
        utc = self.fetch(list(opens.values()), "Australia/Sydney", "AUD", local_dates=False)
        self.assertEqual(sorted(utc), ["2024-12-01", "2024-12-02", "2024-12-03", "2024-12-04", "2024-12-05"])
        local = self.fetch(list(opens.values()), "Australia/Sydney", "AUD")
        self.assertEqual(sorted(local), ["2024-12-02", "2024-12-03", "2024-12-04", "2024-12-05", "2024-12-06"])
        winter = session_opens("XASX", "2025-06-02", "2025-06-06")
        self.assertEqual(sorted(self.fetch(list(winter.values()), "Australia/Sydney", "AUD", local_dates=False)),
                         sorted(winter))

    def test_currency_bars_at_london_midnight(self):
        stamps = [int(datetime(2026, 6, d, 23, 0, tzinfo=timezone.utc).timestamp()) for d in (14, 15, 16)]
        got = self.fetch(stamps, "Europe/London", "USD")
        self.assertEqual(sorted(got), ["2026-06-15", "2026-06-16", "2026-06-17"])


class MarketStackRoutingTest(unittest.TestCase):
    def test_previous_utc_day_listings_route_to_yahoo(self):
        import marketstack_client as ms
        self.assertFalse(ms.date_safe_symbol("LYC.AX"))
        self.assertFalse(ms.date_safe_symbol("AIR.NZ"))
        for s in ("6594.T", "000660.KS", "2330.TW", "0700.HK", "SIE.DE", "AAPL", ""):
            self.assertTrue(ms.date_safe_symbol(s), s)
        orig = ms._RESOLVED_CACHE
        ms._RESOLVED_CACHE = {"LYC AU": {"symbol": "LYC.AX", "version": "v2", "status": "fresh"},
                              "6594": {"symbol": "6594.T", "version": "v2", "status": "fresh"}}
        try:
            self.assertEqual(ms.route_for_ticker("LYC AU", "Australia"), ("UNAVAILABLE", "v2", False))
            self.assertEqual(ms.route_for_ticker("6594", "Japan"), ("6594.T", "v2", True))
        finally:
            ms._RESOLVED_CACHE = orig

    def test_every_rerouted_index_member_has_a_yahoo_override(self):
        """The fetchers' completeness gate: a name MarketStack doesn't serve needs an override."""
        import marketstack_client as ms
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        symbols = json.load(open(os.path.join(root, "data", "registries", "marketstack_symbols.json")))["symbols"]
        overrides = json.load(open(os.path.join(root, "data", "registries", "data_source_overrides.json")))
        weights = json.load(open(os.path.join(root, "data", "index", "weights.json")))
        rows = weights.get("weights", weights) if isinstance(weights, dict) else weights
        members = {r["ticker"] for r in rows if isinstance(r, dict)}
        for t, info in symbols.items():
            if t in members and info.get("status") == "fresh" and not ms.date_safe_symbol(info.get("symbol")):
                self.assertEqual((overrides.get(t) or {}).get("provider"), "yahoo", t)


def store_doc(ticker, dates, symbol=None):
    doc = {"ticker": ticker, "series": [{"date": d, "close": 10.0 + i} for i, d in enumerate(dates)]}
    if symbol:
        doc["yahoo_symbol"] = symbol
    return doc


@unittest.skipIf(xc is None, "exchange_calendars not installed")
class ClosedDayTest(unittest.TestCase):
    def test_census_lists_bars_on_closed_days(self):
        # LYC keyed a day early for one AEDT week: Sunday to Thursday.
        early = ["2024-12-01", "2024-12-02", "2024-12-03", "2024-12-04", "2024-12-05", "2024-12-09"]
        good = ["2024-11-25", "2024-11-26", "2024-11-27", "2024-11-28", "2024-11-29"]
        tase = ["2025-05-25", "2025-05-26", "2026-02-06"]          # Sunday sessions to 2025, Fridays from 2026
        us = ["2023-11-22", "2023-11-23", "2023-11-24"]             # a bar on Thanksgiving
        store = {"LYC AU": good + early, "ARU AU": good + early, "SCC IT": tase, "GSAT": us}
        c = hg.census(store, today=date(2026, 12, 17))
        off = c["off_session"]
        self.assertEqual(off["LYC AU"], ["2024-12-01"])
        self.assertIn("2024-12-06", c["gaps"]["LYC AU"])           # Friday's session has no bar
        self.assertNotIn("SCC IT", off)
        self.assertEqual(off["GSAT"], ["2023-11-23"])
        lines, _t, _i = hg.summary_lines(c, {"LYC AU"})
        self.assertTrue(any(ln.startswith("bars dated on closed days: 3 at 3 companies (1 at index members)")
                            for ln in lines), lines)

    def test_weekly_check_fails_on_an_index_member_and_respects_acks(self):
        c = hg.census({"LYC AU": ["2024-11-29", "2024-12-01", "2024-12-02"], "ILU AU": ["2024-12-01", "2024-12-02"]},
                      today=date(2026, 12, 17))
        reg = {"gaps": {}, "census_log": []}
        alerts = hg.check(c, reg, {}, {"LYC AU": 0.14}, date(2026, 12, 17))
        self.assertEqual([k for k, _ in alerts if k == "off_session"], ["off_session"])
        self.assertIn("rebuild_histories", [t for k, t in alerts if k == "off_session"][0])
        self.assertFalse([a for a in hg.check(c, reg, {"LYC AU": {"until": "2099-01-01"}}, {"LYC AU": 0.14},
                                             date(2026, 12, 17)) if a[0] == "off_session"])
        self.assertFalse([a for a in hg.check(c, reg, {"AU 2024-12-01": {"until": "2099-01-01"}}, {"LYC AU": 0.14},
                                             date(2026, 12, 17)) if a[0] == "off_session"])

    def test_index_shift_impact(self):
        c = hg.census({"LYC AU": ["2024-11-29", "2024-12-01", "2024-12-02"]}, today=date(2026, 12, 17))
        rows = hg.index_shift_impact(c, {"LYC AU": 0.1361}, {"2024-11-29", "2024-12-02", "2024-12-04", "2024-12-09"})
        self.assertEqual(rows, [("2024-11-29", 0.1361, 1)])        # ISO week of Sunday 1 December
        rows = hg.index_shift_impact(c, {}, {"2024-11-29"})
        self.assertEqual(rows, [])

    def test_off_session_dates_and_drop_closed_days(self):
        doc = {"yahoo_symbol": "LYC.AX"}
        self.assertEqual(hg.off_session_dates("LYC", doc, ["2024-12-01", "2024-12-02"]), {"2024-12-01"})
        self.assertEqual(hg.off_session_dates("X", {}, ["2023-11-23"]), {"2023-11-23"})     # US
        self.assertEqual(hg.off_session_dates("X ZZ", {}, ["2024-12-01"]), set())           # no calendar
        series = [{"date": d, "close": 1.0} for d in ("2024-08-04", "2024-12-01", "2024-12-02", "2024-12-06")]
        kept, dropped = hg.drop_closed_days("LYC AU", {}, series, ("2024-11-01", "2024-12-31"))
        self.assertEqual([r["date"] for r in kept], ["2024-08-04", "2024-12-02", "2024-12-06"])  # outside: kept
        self.assertEqual(dropped, ["2024-12-01"])


@unittest.skipIf(xc is None, "exchange_calendars not installed")
class RebuildTest(unittest.TestCase):
    def test_aligned_agreement_finds_the_vendor_a_day_early_in_summer(self):
        import check_history_integrity as chi
        opens = sorted(session_opens("XASX", "2024-11-01", "2025-06-30"))
        prim = {d: {"close": 100.0 * (1.03 if i % 2 else 0.97) ** i} for i, d in enumerate(opens)}
        sec = {}
        for d, b in prim.items():
            dd = date.fromisoformat(d)
            summer = dd.month in (11, 12, 1, 2, 3) or (dd.month == 4 and dd.day <= 5)
            sec[(dd - timedelta(days=1)).isoformat() if summer else d] = dict(b)
        share, lagged = chi.aligned_agreement(prim, sec)
        self.assertGreater(share, 0.95)        # April mixes both: daylight time ends on the 6th
        self.assertEqual(sorted(lagged), ["2024-11", "2024-12", "2025-01", "2025-02", "2025-03"])
        self.assertTrue(all(v == -1 for v in lagged.values()))
        self.assertIn("5 months with its bar dated a day earlier (2024-11 to 2025-03)", chi.lag_note("MarketStack", lagged))
        noisy = {d: {"close": b["close"] * (1.2 if i % 2 else 0.8)} for i, (d, b) in enumerate(prim.items())}
        share, _ = chi.aligned_agreement(prim, noisy)
        self.assertLess(share, 0.5)

    def test_a_yahoo_override_makes_yahoo_the_primary(self):
        import check_history_integrity as chi
        h = {"ticker": "LYC AU", "marketstack_symbol": "LYC.AX", "source": "MarketStack (USD via daily FX)"}
        self.assertEqual(chi._yahoo_symbol(h), "LYC.AX")
        calls = []
        orig = (chi.fetch_yahoo, chi.fetch_ms)
        chi.fetch_yahoo = lambda h: calls.append("Yahoo") or {}
        chi.fetch_ms = lambda h: calls.append("MarketStack") or {}
        try:
            pn, _pb, sn, _sb = chi.sources(h)
        finally:
            chi.fetch_yahoo, chi.fetch_ms = orig
        self.assertEqual((pn, sn), ("Yahoo", "MarketStack"))


if __name__ == "__main__":
    unittest.main()
