#!/usr/bin/env python3
"""
Unit tests for the anchored record of scripts/convert_history_fx.py (anchor_natives).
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


if __name__ == "__main__":
    unittest.main(verbosity=1 if "-v" not in sys.argv else 2)
