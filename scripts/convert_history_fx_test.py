#!/usr/bin/env python3
"""
Unit tests for the anchored record (anchor_natives) and the derived record (derive_natives) of
scripts/convert_history_fx.py.
Synthetic fixtures in the stored history's shape only (no vendor calls, no vendor data).

Run:  python3 scripts/convert_history_fx_test.py      (verbose: add -v)
"""
import os
import sys
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import convert_history_fx as cx  # noqa: E402


def sessions(start, n):
    out, d = [], date.fromisoformat(start)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


DS = sessions("2025-06-02", 30)
LEVEL = {d: 1000.0 + 7 * i for i, d in enumerate(DS)}       # native closes, the listing's currency


def store(missing=(), rate=0.007):
    """Bars as the store holds them: USD fields and a native close."""
    out = []
    for d in DS:
        n = LEVEL[d]
        bar = {"date": d, "open": n * rate, "high": n * rate, "low": n * rate, "close": n * rate,
               "volume": 1, "native_close": n}
        if d in missing:
            bar.pop("native_close")
            bar["close"] *= 1.011                           # refilled at another day's rate
        out.append(bar)
    return out


class AnchorTest(unittest.TestCase):
    def test_a_session_the_own_source_missed_takes_the_other_vendors_close(self):
        series = store(missing=(DS[12],))
        own = {d: v for d, v in LEVEL.items() if d != DS[12]}          # the own source missed it
        second = {d: v * 1.25 for d, v in LEVEL.items()}               # another basis (a bonus issue)
        c = cx.anchor_natives(series, own, second)
        self.assertEqual(c["anchored_second"], 1)
        bar = series[12]
        self.assertAlmostEqual(bar["native_close"], LEVEL[DS[12]])
        self.assertEqual(bar["native_from"], "anchored:second")

    def test_an_unexplained_bar_takes_its_own_sources_close_when_the_vendors_agree(self):
        series = store(missing=(DS[5],))
        c = cx.anchor_natives(series, dict(LEVEL), dict(LEVEL))
        self.assertEqual(c["anchored_own"], 1)
        self.assertAlmostEqual(series[5]["native_close"], LEVEL[DS[5]])

    def test_the_own_close_alone_is_not_enough_when_the_vendors_disagree(self):
        series = store(missing=(DS[5],))
        second = dict(LEVEL)
        second[DS[5]] *= 1.02                                           # 200 bp apart that day
        c = cx.anchor_natives(series, dict(LEVEL), second)
        self.assertEqual((c["anchored_own"], c["unanchored"]), (0, 1))
        self.assertNotIn("native_close", series[5])

    def test_neighbours_that_disagree_leave_the_bar_alone(self):
        series = store(missing=(DS[12],))
        own = {d: v for d, v in LEVEL.items() if d != DS[12]}
        second = {d: v * (1.02 if i % 3 == 0 else 1.0) for i, (d, v) in enumerate(LEVEL.items())}
        c = cx.anchor_natives(series, own, second)
        self.assertEqual((c["anchored_second"], c["unanchored"]), (0, 1))

    def test_a_bar_needs_neighbours_on_both_sides(self):
        series = store(missing=tuple(DS[:12]) + (DS[12],))             # nothing before it carries one
        own = {}
        second = dict(LEVEL)
        c = cx.anchor_natives(series, own, second)
        # The first bar (no left side) anchors on the right alone; the others before DS[12] lack
        # neighbours with native closes on their left.
        self.assertEqual(c["anchored_second"], 1)
        self.assertEqual(series[0]["native_from"], "anchored:second")
        self.assertNotIn("native_close", series[12])

    def test_a_history_matched_strictly_is_not_anchored(self):
        series = store(missing=(DS[12],))
        c = cx.anchor_natives(series, {}, dict(LEVEL), strict_files=True)
        self.assertEqual((c["anchored_second"], c["unanchored"]), (0, 1))

    def test_the_bar_is_then_converted_at_the_reference_rate(self):
        series = store(missing=(DS[12],))
        cx.anchor_natives(series, {}, dict(LEVEL))
        real = cx.cc.to_usd
        try:
            cx.cc.to_usd = lambda v, ccy, d: v * 0.007
            have, changed, missing = cx.convert_series(series, "JPY")
        finally:
            cx.cc.to_usd = real
        self.assertEqual((have, missing), (30, 0))
        self.assertAlmostEqual(series[12]["close"], LEVEL[DS[12]] * 0.007)



DD = sessions("2021-05-10", 60)
REF = {d: 0.0091 * (1 + 0.004 * ((i * 7) % 5 - 2)) for i, d in enumerate(DD)}      # USD per yen
YAHOO = {d: r * (1 + 0.0023 * ((i * 3) % 4 - 1.5)) for i, (d, r) in enumerate(sorted(REF.items()))}
YEN = {d: float(4000 + 37 * (i % 11) - 3 * i) for i, d in enumerate(DD)}            # whole yen


class DeriveTest(unittest.TestCase):
    """A bar without a native close carries the rate it was converted at; the exchange's price grid
    shows which rate that was."""

    def setUp(self):
        self.saved = dict(cx.cc._FX_CACHE)
        cx.cc._FX_CACHE["JPY"] = {"rates": dict(REF), "dates": sorted(REF), "source": "ECB"}

    def tearDown(self):
        cx.cc._FX_CACHE.clear()
        cx.cc._FX_CACHE.update(self.saved)

    def stored(self, rate, natives=YEN):
        """Bars as the June 2026 conversion left them: US dollars only, rounded to 6 decimals."""
        return [{"date": d, "open": round(natives[d] * rate[d], 6), "high": round(natives[d] * rate[d], 6),
                 "low": round(natives[d] * rate[d], 6), "close": round(natives[d] * rate[d], 6), "volume": 1}
                for d in DD]

    def ref(self):
        return [("reference", lambda d: cx.cc.fx_rate("JPY", d))]

    def test_on_grid(self):
        self.assertTrue(cx.on_grid(4123.0, 1.0))
        self.assertTrue(cx.on_grid(4123.0 / 3, 1.0))         # a 3-for-1 split the source adjusts for
        self.assertTrue(cx.on_grid(12.35, 0.01))
        self.assertFalse(cx.on_grid(4123.37, 1.0))
        self.assertFalse(cx.on_grid(12.3537, 0.01))

    def test_bars_converted_at_the_reference_rate_record_it_and_their_us_dollars_stay(self):
        series = self.stored(REF)
        before = [dict(b) for b in series]
        c = cx.derive_natives(series, "JPY", self.ref())
        self.assertEqual((c["derived_reference"], c["off_grid"], c["not_derived"]), (60, 0, 0))
        for b in series:
            self.assertAlmostEqual(b["native_close"], YEN[b["date"]], places=4)
            self.assertEqual(b["native_from"], "derived:reference")
        have, changed, missing = cx.convert_series(series, "JPY")
        self.assertEqual((have, changed, missing), (60, 0, 0))
        for b, o in zip(series, before):
            self.assertEqual([b[f] for f in cx.PRICE_FIELDS], [o[f] for f in cx.PRICE_FIELDS])

    def test_a_rate_a_day_off_is_not_taken(self):
        shifted = {DD[i]: REF[DD[i - 1]] for i in range(1, len(DD))}
        shifted[DD[0]] = REF[DD[0]] * 1.003
        series = self.stored(shifted)
        c = cx.derive_natives(series, "JPY", self.ref())
        self.assertEqual((c["derived_reference"], c["not_derived"]), (0, 60))
        self.assertTrue(all("native_close" not in b for b in series))

    def test_bars_converted_at_yahoo_s_rate_are_found_and_moved_to_the_reference_rate(self):
        series = self.stored(YAHOO)
        c = cx.derive_natives(series, "JPY", self.ref() + [("yahoo-utc", cx._prior(YAHOO))])
        self.assertEqual((c["derived_reference"], c["derived_yahoo-utc"]), (0, 60))
        have, changed, missing = cx.convert_series(series, "JPY")
        self.assertEqual((have, missing), (60, 0))
        self.assertGreater(changed, 50)
        for b in series:
            self.assertAlmostEqual(b["close"], YEN[b["date"]] * REF[b["date"]], places=5)
            self.assertEqual(b["native_from"], "derived:yahoo-utc")

    def test_an_adjusted_history_off_the_grid_is_left_alone(self):
        adjusted = {d: n * 0.9731 for d, n in YEN.items()}       # a dividend-adjusted series
        series = self.stored(REF, adjusted)
        c = cx.derive_natives(series, "JPY", self.ref())
        self.assertEqual(c["not_derived"], 60)
        self.assertTrue(all("native_close" not in b for b in series))

    def test_a_few_off_grid_bars_in_a_derived_history_are_left_and_counted(self):
        natives = dict(YEN)
        natives[DD[7]] += 0.41                                    # another source's bar, off the grid
        natives[DD[30]] += 0.27
        series = self.stored(REF, natives)
        c = cx.derive_natives(series, "JPY", self.ref())
        self.assertEqual((c["derived_reference"], c["off_grid"]), (58, 2))
        self.assertNotIn("native_close", series[7])

    def test_too_few_bars_to_judge(self):
        series = self.stored(REF)[:cx.DERIVE_MIN - 1]
        c = cx.derive_natives(series, "JPY", self.ref())
        self.assertEqual(c["not_derived"], cx.DERIVE_MIN - 1)
        self.assertTrue(all("native_close" not in b for b in series))

    def test_bars_with_a_native_close_are_not_touched(self):
        series = self.stored(REF)
        for b in series:
            b["native_close"] = YEN[b["date"]] * 1.5
        c = cx.derive_natives(series, "JPY", self.ref())
        self.assertEqual(sum(c.values()), 0)
        self.assertTrue(all(b["native_close"] == YEN[b["date"]] * 1.5 for b in series))


TW = sessions("2021-05-07", 200)                     # the Taiwanese histories' first stored bar
CUT = "2021-12-20"                                   # where a five-year Yahoo fetch began on 2026-12-19
TWREF = {d: 0.0357 * (1 + 0.003 * ((i * 5) % 7 - 3)) for i, d in enumerate(TW)}      # USD per TWD
TWYAHOO = {d: r * (1 + 0.004 * ((i * 3) % 5 - 2)) for i, (d, r) in enumerate(sorted(TWREF.items()))}
TWD_CLOSE = {d: 300.0 + 0.5 * ((i * 13) % 40) for i, d in enumerate(TW)}             # 0.5 steps


class FakeYahoo:
    """fetch_yahoo_daily as Yahoo answers it: a five-year range starts on CUT, the full range
    ten years back."""
    def __init__(self):
        self.sizes = []

    def fetch_yahoo_daily(self, symbol, output_size="full", local_dates=True):
        self.sizes.append(output_size)
        first = CUT if output_size == "5y" else "2016-12-19"
        src = TWYAHOO if symbol.endswith("USD=X") else TWD_CLOSE
        return {"series": {d: {"close": v} for d, v in src.items() if d >= first}}


class YahooRangeTest(unittest.TestCase):
    """19 December 2026: the one-off fetched five years of Yahoo, which began after the first stored
    bars, so the Taiwanese bars of 2021 converted at Yahoo's former rate had no candidate."""

    def setUp(self):
        self.saved = dict(cx.cc._FX_CACHE)
        cx.cc._FX_CACHE["TWD"] = {"rates": dict(TWREF), "dates": sorted(TWREF), "source": "CBC"}
        self.fake = FakeYahoo()
        self.real = sys.modules.get("fetch_yahoo")
        sys.modules["fetch_yahoo"] = self.fake
        cx._YAHOO_FX.clear()

    def tearDown(self):
        cx.cc._FX_CACHE.clear()
        cx.cc._FX_CACHE.update(self.saved)
        if self.real is not None:
            sys.modules["fetch_yahoo"] = self.real
        else:
            sys.modules.pop("fetch_yahoo", None)
        cx._YAHOO_FX.clear()

    def stored(self):
        out = []
        for d in TW:
            n = TWD_CLOSE[d]
            if d < CUT:
                u = round(n * TWYAHOO[d], 6)                 # converted at Yahoo's former rate
                out.append({"date": d, "open": u, "high": u, "low": u, "close": u, "volume": 1})
            else:
                u = round(n * TWREF[d], 6)
                out.append({"date": d, "open": u, "high": u, "low": u, "close": u, "volume": 1,
                            "native_close": n})
        return out

    def test_the_former_rate_reaches_the_first_stored_bar(self):
        yfx = cx._yahoo_fx_utc("TWD")
        self.assertLessEqual(min(yfx), TW[0])
        self.assertEqual(set(self.fake.sizes), {cx.YAHOO_RANGE})

    def test_the_2021_bars_are_derived_at_yahoo_s_rate_and_moved_to_the_reference_rate(self):
        series = self.stored()
        pre = sum(1 for d in TW if d < CUT)
        c = cx.derive_natives(series, "TWD", [("reference", lambda d: cx.cc.fx_rate("TWD", d)),
                                              ("yahoo-utc", cx._prior(cx._yahoo_fx_utc("TWD")))])
        self.assertEqual((c["derived_reference"], c["derived_yahoo-utc"], c["not_derived"]), (0, pre, 0))
        have, changed, missing = cx.convert_series(series, "TWD")
        self.assertEqual((have, missing), (len(TW), 0))
        self.assertEqual(changed, sum(1 for d in TW if d < CUT and abs(TWYAHOO[d] / TWREF[d] - 1) > 1e-9))
        for b in series:
            self.assertAlmostEqual(b["close"], TWD_CLOSE[b["date"]] * TWREF[b["date"]], places=5)

    def test_a_five_year_rate_would_have_left_them(self):
        series = self.stored()
        five = {d: v for d, v in TWYAHOO.items() if d >= CUT}
        c = cx.derive_natives(series, "TWD", [("reference", lambda d: cx.cc.fx_rate("TWD", d)),
                                              ("yahoo-utc", cx._prior(five))])
        self.assertEqual(c["derived_yahoo-utc"], 0)
        self.assertEqual(c["no_rate_yahoo-utc"], sum(1 for d in TW if d < CUT))   # reported, not silent

    def test_the_own_source_is_fetched_over_the_full_range(self):
        got = cx._native_closes({"yahoo_symbol": "2395.TW"})
        self.assertLessEqual(min(got), TW[0])
        self.assertEqual(self.fake.sizes, [cx.YAHOO_RANGE])


if __name__ == "__main__":
    unittest.main(verbosity=1 if "-v" not in sys.argv else 2)
