#!/usr/bin/env python3
"""
Placeholder or hole: does it matter to the index? Synthetic fixtures through the index's own code.
=================================================================================================
A placeholder bar repeats the previous session's close (with no or a token volume) on a session
the exchange traded. The alternative is to remove it, leaving a missing session that the index
carries forward (calculate_index.backfill_index_chained: a missing day yields a ratio of 1.0 and
the next session takes the whole move). These tests run both through the index's chain-link and
its trading-day quorum (index_dates.trading_days) and pin down the difference:

1. A US-dollar listing: the placeholder's US dollar close is the previous close exactly, so the
   chain is identical with the bar kept or removed, to the last digit.
2. A listing in another currency: the stored US dollar close is the repeated native close at
   that day's reference rate, so the placeholder carries the day's exchange-rate move and the
   hole carries none. The index differs on the placeholder day by about weight x rate move, and
   the next session takes it back: from then on the two chains differ only by the second-order
   term of chain-linking a weighted mean (under a millionth here).
3. The quorum counts a bar, so removing one lowers a day's coverage. Real sessions sit at 79% or
   more of eligible constituents and holidays at 35% or less against the 50% line, so removing
   three bars neither drops a session nor adds a day.

Neither form is the exchange's close; the repair (repair_vendor_defects.py, replacement FSC)
replaces the placeholders with it. Removing them would also not hold: the refill
(refill_history_gaps.py) would find the missing sessions and fill them again from the vendors,
which carry the same placeholders.

Run:  python3 scripts/index_placeholder_test.py      (verbose: add -v)
"""
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import calculate_index as ci  # noqa: E402
from index_dates import trading_days, TRADING_COVERAGE  # noqa: E402

DAYS = ["2022-02-{:02d}".format(d) for d in (3, 4, 7, 8, 9, 10, 11, 14, 15, 16, 17, 18, 21, 22, 23, 24, 25)]
WEIGHTS = {"AAA": 0.45, "BBB": 0.30, "CCC": 0.20, "KKK": 0.05}    # KKK: a KOSPI listing at 5%
PLACEHOLDERS = ("2022-02-09", "2022-02-16")


def native(t, i):
    """Deterministic native closes with session moves of about 1%."""
    base = {"AAA": 150.0, "BBB": 40.0, "CCC": 300.0, "KKK": 70000.0}[t]
    return base * math.exp(0.01 * math.sin(1.3 * i + len(t) * (ord(t[0]) % 7)) + 0.002 * i)


def krw_rate(i):
    """US dollars per won with daily moves of about 0.4%."""
    return 0.00083 * math.exp(0.004 * math.sin(2.1 * i + 0.5) + 0.0005 * i)


def matrix(placeholder_ticker, keep):
    """price_matrix {date: {ticker: USD close}}: the placeholder kept (the previous native close
    at the day's rate) or removed (no bar)."""
    m = {d: {} for d in DAYS}
    prev_native = {}
    for i, d in enumerate(DAYS):
        for t in WEIGHTS:
            n = native(t, i)
            if t == placeholder_ticker and d in PLACEHOLDERS:
                if not keep:
                    continue
                n = prev_native[t]
            prev_native[t] = n
            m[d][t] = n * (krw_rate(i) if t == "KKK" else 1.0)
    return m


def chain(m):
    ents = [{"ticker": t} for t in WEIGHTS]
    return [p["value"] for p in ci.backfill_index_chained(ents, WEIGHTS, m, DAYS)]


class PlaceholderOrHoleTest(unittest.TestCase):
    def test_a_us_dollar_placeholder_and_a_hole_give_the_same_index(self):
        kept, hole = chain(matrix("BBB", True)), chain(matrix("BBB", False))
        self.assertEqual(kept, hole)

    def test_a_non_us_placeholder_differs_by_the_day_s_rate_move_and_is_taken_back(self):
        kept, hole = chain(matrix("KKK", True)), chain(matrix("KKK", False))
        for d in PLACEHOLDERS:
            i = DAYS.index(d)
            fx_move = krw_rate(i) / krw_rate(i - 1) - 1
            gap = kept[i] / hole[i] - 1
            # on the day: the placeholder's weight times the day's rate move (to within a few percent of it)
            self.assertAlmostEqual(gap / (WEIGHTS["KKK"] * fx_move), 1.0, delta=0.05)
            self.assertGreater(abs(gap), 1e-5)                        # a visible difference: over 0.1 bp
            # the next session takes it back: second order only
            self.assertLess(abs(kept[i + 1] / hole[i + 1] - 1), 1e-6)
        self.assertLess(abs(kept[-1] / hole[-1] - 1), 1e-6)
        # away from the placeholder days the two chains move together
        for i in range(1, len(DAYS)):
            if DAYS[i] not in PLACEHOLDERS and DAYS[i - 1] not in PLACEHOLDERS:
                self.assertAlmostEqual(kept[i] / kept[i - 1], hole[i] / hole[i - 1], places=9)

    def test_removing_three_bars_moves_no_day_across_the_quorum(self):
        eligible = ["T{:03d}".format(i) for i in range(227)]
        need = int(len(eligible) * TRADING_COVERAGE)
        session = set(eligible[:180])                 # 79%: the thinnest real session
        holiday = set(eligible[:80])                  # 35%: the fullest holiday (international only)
        days = ["2022-02-09", "2022-02-21"]

        def traded(removed):
            def f(t, d):
                pool = session if d == "2022-02-09" else holiday
                return t in pool and t not in removed
            return f
        removed = set(eligible[:3])
        self.assertEqual(trading_days(days, eligible, traded(set())), ["2022-02-09"])
        self.assertEqual(trading_days(days, eligible, traded(removed)), ["2022-02-09"])
        self.assertGreater(len(session) - 3, need)
        self.assertLess(len(holiday), need)


if __name__ == "__main__":
    unittest.main()
