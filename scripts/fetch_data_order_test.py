#!/usr/bin/env python3
"""
Unit test for the step order of .github/workflows/fetch-data.yml: the dispatch-only rebuild of
listed histories runs after the refresh and backfill and before every repair, the census and
refill, and the conversion at reference rates, so each of them applies to a rebuilt history in
the same run (19 December 2026: a rebuild run after the vendor-defect repair carried the
vendor's listed wrong closes into the saved store).

Run:  python3 scripts/fetch_data_order_test.py      (verbose: add -v)
"""
import os
import re
import unittest
from pathlib import Path

WORKFLOW = Path(os.path.dirname(os.path.abspath(__file__))).parent / ".github" / "workflows" / "fetch-data.yml"
REBUILD = "Rebuild listed histories from source"
BEFORE = ("Refresh price history (MarketStack + Yahoo overrides, merges)",
          "Backfill any newly-added tickers (no-op when universe stable)")
AFTER = ("Repair listed split seams in the price history",
         "Remove listed vendor bars on closed days",
         "Repair listed vendor episodes in the price history",
         "Census and refill of missing sessions in the price history",
         "Convert stored history at reference rates",
         "Save price-history cache")


class RebuildOrderTest(unittest.TestCase):
    def test_the_rebuild_runs_before_every_repair(self):
        # Step names in file order (stdlib only: the pipeline installs no YAML parser).
        names = [m.strip() for m in re.findall(r"(?m)^ {6}- name: (.+)$", WORKFLOW.read_text())]
        at = names.index(REBUILD)
        for n in BEFORE:
            self.assertLess(names.index(n), at, n)
        for n in AFTER:
            self.assertGreater(names.index(n), at, n)


if __name__ == "__main__":
    unittest.main()
