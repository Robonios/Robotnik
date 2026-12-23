"""Tests for sweep_v2_vs_yahoo.py: the stored history is compared on the vendors' basis.

Run: python3 -m pytest scripts/sweep_v2_vs_yahoo_test.py
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import rights_adjustments as ra  # noqa: E402
import sweep_v2_vs_yahoo as sw  # noqa: E402
from rights_adjustments_test import series  # noqa: E402

AVIO = {"id": "avio-2025-11", "ticker": "AVIO IM", "ex_date": "2025-11-03", "new_per_old": 0.5,
        "subscription_to_cum": 0.4, "factor": 0.803919, "source": "test",
        "vendors": {"MarketStack": {"treatment": "does not adjust"}, "Yahoo": {"treatment": "does not adjust"}}}


class VendorBasisTest(unittest.TestCase):
    """Avio on 22 December 2026: the register had adjusted MarketStack's stored bars before
    3 November 2025 by 0.803919; Yahoo doesn't adjust that rights issue. The sweep read the
    adjusted store, found its old bars at 0.8039 of Yahoo's and routed the history to Yahoo."""

    def setUp(self):
        self.raw = series("2025-06-02", 200, AVIO["ex_date"], AVIO["factor"], 0.02, 3)
        doc, res = ra.apply_doc({"ticker": "AVIO IM", "series": self.raw}, [AVIO], "MarketStack", "2026-12-22")
        self.assertEqual(res[0][1], "applied")
        self.path = Path(tempfile.mkdtemp()) / "AVIO_IM.json"
        self.path.write_text(json.dumps(doc))

    def test_the_sweep_reads_the_vendor_s_bars(self):
        got = sw.load_series(self.path)
        self.assertEqual(sorted(got), [r["date"] for r in self.raw])
        for r in self.raw:
            self.assertAlmostEqual(got[r["date"]] / r["close"], 1.0, places=9)

    def test_against_an_unadjusting_yahoo_the_old_ratio_is_one(self):
        got = sw.load_series(self.path)
        ratios = [got[r["date"]] / r["close"] for r in self.raw]   # Yahoo's bars: the same raw closes
        self.assertLess(abs(sw.med(ratios[:30]) - 1.0), sw.CONVERGE_TOL)

    def test_a_history_with_no_record_is_read_as_stored(self):
        p = Path(tempfile.mkdtemp()) / "X.json"
        p.write_text(json.dumps({"ticker": "X", "series": self.raw}))
        got = sw.load_series(p)
        self.assertEqual(len(got), len(self.raw))
        self.assertAlmostEqual(got[self.raw[0]["date"]], self.raw[0]["close"], places=9)


if __name__ == "__main__":
    unittest.main()
