#!/usr/bin/env python3
"""
Unit tests for scripts/history_owner.py and the writers that follow it: one owner per
stored price history. Synthetic registries only (no vendor data).

Run:  python3 scripts/history_owner_test.py      (verbose: add -v)
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import history_owner as ho  # noqa: E402


def registries(overrides, route):
    root = tempfile.mkdtemp()
    reg = os.path.join(root, "data", "registries")
    os.makedirs(reg)
    with open(os.path.join(reg, "data_source_overrides.json"), "w") as f:
        json.dump(dict({"_meta": {}}, **overrides), f)
    with open(os.path.join(reg, "corporate_action_route.json"), "w") as f:
        json.dump({"tickers": route}, f)
    return root


class OwnerTest(unittest.TestCase):
    def test_active_override_and_route_are_yahoo_owned(self):
        root = registries(
            {"AAA KS": {"provider": "yahoo", "yahoo_symbol": "AAA.KS", "applies_to_vendors": ["marketstack"]},
             "OLD": {"provider": "yahoo", "yahoo_symbol": "OLD", "applies_to_vendors": ["eodhd", "marketstack"]},
             "DUP": {"provider": "skip", "applies_to_vendors": ["marketstack", "eodhd", "yahoo"]},
             "NOSYM": {"provider": "yahoo", "applies_to_vendors": ["marketstack"]},
             "OTHER": {"provider": "yahoo", "yahoo_symbol": "OTHER", "applies_to_vendors": ["coingecko"]}},
            {"2395 TT": {"yahoo_symbol": "2395.TW"}, "NOROUTE": {}})
        self.assertEqual(ho.yahoo_owned(root), {"AAA KS": "AAA.KS", "OLD": "OLD", "2395 TT": "2395.TW"})
        self.assertEqual(ho.owner("AAA KS", root), "Yahoo")
        self.assertEqual(ho.owner("DUP", root), "MarketStack")
        self.assertEqual(ho.owner("NVDA", root), "MarketStack")

    def test_missing_registries_own_nothing(self):
        self.assertEqual(ho.yahoo_owned(tempfile.mkdtemp()), {})


class WritersAgreeTest(unittest.TestCase):
    """The repository's own registries: the Yahoo history pass writes exactly the owned set,
    and the MarketStack history writer writes none of it."""

    def test_yahoo_history_pass_writes_the_owned_set(self):
        import fetch_yahoo_overrides as fy
        from guard_corporate_actions import load_route
        written = {t for t, _s, _e in fy.load_active_overrides()} | \
            {t for t, e in load_route().items() if e.get("yahoo_symbol")}
        self.assertEqual(written, set(ho.yahoo_owned()))

    def test_marketstack_writer_skips_every_owned_name(self):
        from fetch_price_history_marketstack import writes_history
        from fetch_prices import EQUITIES
        owned = ho.yahoo_owned()
        both = [t for t, _n, _s, c in EQUITIES if t in owned and writes_history(t, c, owned)]
        self.assertEqual(both, [])

    def test_weekly_check_finds_no_two_owner_history(self):
        import check_history_integrity as chi
        from fetch_prices import EQUITIES
        self.assertEqual(chi.two_owners([t for t, *_ in EQUITIES]), [])


if __name__ == "__main__":
    unittest.main()
