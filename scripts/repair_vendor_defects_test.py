#!/usr/bin/env python3
"""
Unit tests for scripts/repair_vendor_defects.py. Synthetic fixtures only (no vendor data), in
the shapes the pipeline uses: stored bars {date, open, high, low, close (USD), volume,
native_close}, and the replacement's rows from refill_history_gaps.Sources.yahoo (the same keys,
USD at the reference rate). The trading calendar is the real exchange_calendars XTAI calendar.

Run:  python3 scripts/repair_vendor_defects_test.py      (verbose: add -v)
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import repair_vendor_defects as rv  # noqa: E402
import history_gaps as hg  # noqa: E402

DEFECT = {"id": "ms-test", "vendor": "MarketStack", "exchanges": ["TT"], "from": "2025-05-01", "to": "2025-08-31"}
RATE = 0.033   # USD per TWD in these fixtures


def sessions(a, b):
    return sorted(hg.calendar_sessions("XTAI", date.fromisoformat(a), date.fromisoformat(b)))


def price(i):
    return 800.0 + (i % 17) * 3.0


def yahoo_rows(days, scale=1.0, step_on=None, step=1.0):
    out = []
    for i, d in enumerate(days):
        n = price(i) * scale * (step if step_on and d >= step_on else 1.0)
        out.append({"date": d, "open": n * RATE, "high": n * RATE, "low": n * RATE, "close": n * RATE,
                    "volume": 1000 + i, "native_close": n})
    return out


def stored_rows(days, wrong=(), missing=()):
    out = []
    for i, d in enumerate(days):
        if d in missing:
            continue
        n = price(i) * (1.02 if d in wrong else 1.0)    # the vendor's wrong closes in the span
        out.append({"date": d, "open": n * RATE, "high": n * RATE, "low": n * RATE, "close": n * RATE,
                    "volume": 1000 + i, "native_close": n})
    return out


class FakeSources:
    def __init__(self, rows):
        self.rows, self.yahoo_calls = rows, 0

    def yahoo_symbol(self, ticker, country):
        return "1590.TW"

    def yahoo(self, ysym, a, today):
        self.yahoo_calls += 1
        return self.rows


class RepairTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.days = sessions("2025-01-02", "2025-12-30")
        span = [d for d in self.days if "2025-05-01" <= d <= "2025-08-31"]
        self.missing = set(span[10:20])       # sessions it never delivered
        self.wrong = set(span[3::7]) - self.missing   # scattered wrong closes, as the vendor delivered
        self.write(stored_rows(self.days, self.wrong, self.missing))

    def write(self, series):
        with open(os.path.join(self.dir, "1590_TT.json"), "w") as f:
            json.dump({"ticker": "1590 TT", "marketstack_symbol": "1590.TW", "series": series}, f)

    def doc(self):
        with open(os.path.join(self.dir, "1590_TT.json")) as f:
            return json.load(f)

    def go(self, rows, apply=True, owner="MarketStack"):
        src = FakeSources(rows)
        out = rv.run(self.dir, [DEFECT], src, ["1590 TT"], {"1590 TT": "Taiwan"}, lambda t: owner, apply, {"1590 TT"})
        return out["ms-test"], src

    def test_replaces_the_wrong_closes_and_adds_the_missing_sessions(self):
        r, _ = self.go(yahoo_rows(self.days))
        self.assertEqual(len(r["repaired"]), 1)
        self.assertEqual((r["changed"], r["added"], r["kept"], r["members"]), (len(self.wrong), len(self.missing), 0, 1))
        doc = self.doc()
        span = {x["date"]: x for x in doc["series"] if "2025-05-01" <= x["date"] <= "2025-08-31"}
        self.assertEqual(len(span), len([d for d in self.days if "2025-05-01" <= d <= "2025-08-31"]))
        for i, d in enumerate(self.days):
            if d in span:
                self.assertAlmostEqual(span[d]["native_close"], price(i))
                self.assertEqual(span[d]["_source"], "repair:ms-test")
        outside = [x for x in doc["series"] if not ("2025-05-01" <= x["date"] <= "2025-08-31")]
        self.assertTrue(all("_source" not in x for x in outside))      # nothing outside the span moves
        self.assertEqual(doc["vendor_defect_repairs"]["ms-test"]["bars"], len(span))

    def test_scales_to_the_stored_basis(self):
        r, _ = self.go(yahoo_rows(self.days, scale=0.5))              # a split the vendors adjust differently
        self.assertEqual(len(r["repaired"]), 1)
        span = [(i, x) for i, x in enumerate(self.doc()["series"]) if x.get("_source")]
        self.assertTrue(span)
        for x in self.doc()["series"]:
            if x.get("_source"):
                i = self.days.index(x["date"])
                self.assertAlmostEqual(x["native_close"], price(i))

    def test_is_idempotent_and_spends_no_call_once_repaired(self):
        self.go(yahoo_rows(self.days))
        before = self.doc()
        r, src = self.go(yahoo_rows(self.days))
        self.assertEqual((r["already"], len(r["repaired"]), src.yahoo_calls), (1, 0, 0))
        self.assertEqual(self.doc(), before)

    def test_due_again_after_a_rebuild_brings_the_vendor_bars_back(self):
        self.go(yahoo_rows(self.days))
        doc = self.doc()
        doc["series"] = stored_rows(self.days, self.wrong, self.missing)   # as a rebuild from the vendor
        with open(os.path.join(self.dir, "1590_TT.json"), "w") as f:
            json.dump(doc, f)
        r, _ = self.go(yahoo_rows(self.days))
        self.assertEqual(len(r["repaired"]), 1)

    def test_refuses_a_step_across_the_span(self):
        r, _ = self.go(yahoo_rows(self.days, step_on="2025-07-01", step=0.9))   # a split inside the span
        self.assertEqual((len(r["repaired"]), len(r["refused"])), (0, 1))
        self.assertIn("step across the span", r["refused"][0][1])
        self.assertNotIn("vendor_defect_repairs", self.doc())

    def test_refuses_when_the_replacement_disagrees_outside_the_span(self):
        rows = yahoo_rows(self.days)
        for x in rows:
            if x["date"] < "2025-05-01" and int(x["date"][-2:]) % 4 == 0:
                x["native_close"] *= 1.03
        r, _ = self.go(rows)
        self.assertEqual(len(r["refused"]), 1)
        self.assertIn("agree within", r["refused"][0][1])

    def test_leaves_a_history_another_vendor_owns(self):
        r, src = self.go(yahoo_rows(self.days), owner="Yahoo")
        self.assertEqual((len(r["repaired"]), len(r["refused"]), src.yahoo_calls), (0, 0, 0))

    def test_an_episode_naming_tickers_leaves_the_others(self):
        named = dict(DEFECT, id="ms-named", tickers=["2330 TT"])
        src = FakeSources(yahoo_rows(self.days))
        out = rv.run(self.dir, [named], src, ["1590 TT"], {"1590 TT": "Taiwan"}, lambda t: "MarketStack", True, {"1590 TT"})
        self.assertEqual((len(out["ms-named"]["repaired"]), src.yahoo_calls), (0, 0))
        mine = dict(DEFECT, id="ms-mine", tickers=["1590 TT"])
        out = rv.run(self.dir, [mine], FakeSources(yahoo_rows(self.days)), ["1590 TT"], {"1590 TT": "Taiwan"},
                     lambda t: "MarketStack", True, {"1590 TT"})
        self.assertEqual(len(out["ms-mine"]["repaired"]), 1)

    def test_dry_run_writes_nothing(self):
        before = self.doc()
        r, _ = self.go(yahoo_rows(self.days), apply=False)
        self.assertEqual(len(r["repaired"]), 1)
        self.assertEqual(self.doc(), before)

    def test_no_session_added_on_a_closed_day(self):
        rows = yahoo_rows(self.days) + [{"date": "2025-06-01", "open": 1, "high": 1, "low": 1, "close": 1,
                                         "volume": 1, "native_close": 30.0}]      # a Sunday
        rows.sort(key=lambda x: x["date"])
        self.go(rows)
        self.assertNotIn("2025-06-01", {x["date"] for x in self.doc()["series"]})

    def test_registry_parses_and_names_known_suffixes(self):
        ds = rv.load_defects()
        self.assertTrue(ds)
        for d in ds:
            self.assertTrue(set(d["exchanges"]) <= set(hg.CALENDAR_BY_SUFFIX))
            self.assertLessEqual(d["from"], d["to"])
            self.assertIn(d["vendor"], ("MarketStack", "Yahoo"))
            self.assertIn(d.get("replacement", "Yahoo"), ("Yahoo", "MarketStack", "FSC"))
            if d.get("replacement") == "FSC":    # the Korea Exchange's closes: Seoul listings only
                self.assertEqual(d["exchanges"], ["KS"])
                self.assertTrue(d.get("tickers"))
            self.assertTrue(isinstance(d.get("tickers", []), list))
            self.assertTrue(d.get("reason") and d.get("evidence") and d.get("decided"))


STALE = {"id": "ms-stale", "kind": "stale_repeats", "vendor": "MarketStack", "exchanges": ["TT"],
         "from": "2025-01-01", "to": "2025-12-31"}


class StaleTest(unittest.TestCase):
    """Placeholder bars: the previous close repeated with no volume on a traded session."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.days = sessions("2025-01-02", "2025-12-30")
        rows = stored_rows(self.days)
        self.stale = [self.days[i] for i in (40, 41, 90, 150)]
        by = {r["date"]: r for r in rows}
        for d in self.stale:
            prev = by[self.days[self.days.index(d) - 1]]
            by[d] = dict(prev, date=d, volume=0)
        self.series = [by[d] for d in self.days]
        self.write(self.series)

    def write(self, series):
        with open(os.path.join(self.dir, "1590_TT.json"), "w") as f:
            json.dump({"ticker": "1590 TT", "marketstack_symbol": "1590.TW", "series": series}, f)

    def doc(self):
        with open(os.path.join(self.dir, "1590_TT.json")) as f:
            return json.load(f)

    def go(self, rows, owner="MarketStack"):
        src = FakeSources(rows)
        out = rv.run(self.dir, [STALE], src, ["1590 TT"], {"1590 TT": "Taiwan"}, lambda t: owner, True, {"1590 TT"})
        return out["ms-stale"], src

    def test_finds_the_placeholders_without_a_call(self):
        self.assertEqual(rv.stale_candidates(self.series, "2025-01-01", "2025-12-31"), self.stale)

    def test_replaces_placeholders_where_the_replacement_traded_and_differs(self):
        r, src = self.go(yahoo_rows(self.days))
        self.assertEqual((len(r["repaired"]), r["replaced"], r["kept"]), (1, len(self.stale), 0))
        got = {x["date"]: x for x in self.doc()["series"]}
        for d in self.stale:
            self.assertAlmostEqual(got[d]["native_close"], price(self.days.index(d)))
            self.assertEqual(got[d]["_source"], "repair:ms-stale")
        self.assertEqual(sum(1 for x in got.values() if x.get("_source")), len(self.stale))   # nothing else moves
        self.assertEqual(self.doc()["vendor_defect_repairs"]["ms-stale"]["checked"], self.stale)

    def test_keeps_a_placeholder_where_the_replacement_did_not_trade(self):
        rows = yahoo_rows(self.days)
        for x in rows:
            if x["date"] == self.stale[3]:
                x["volume"] = 0                  # a halted day: genuine
        r, _ = self.go(rows)
        self.assertEqual((r["replaced"], r["kept"]), (3, 1))
        got = {x["date"]: x for x in self.doc()["series"]}
        self.assertNotIn("_source", got[self.stale[3]])

    def test_checks_each_placeholder_once(self):
        self.go(yahoo_rows(self.days))
        r, src = self.go(yahoo_rows(self.days))
        self.assertEqual((r["already"], src.yahoo_calls), (1, 0))

    def test_refuses_on_a_different_basis(self):
        rows = yahoo_rows(self.days)
        for x in rows:
            if int(x["date"][-2:]) % 3 == 0:
                x["native_close"] *= 1.04
        r, _ = self.go(rows)
        self.assertEqual((len(r["refused"]), r["replaced"]), (1, 0))
        self.assertNotIn("vendor_defect_repairs", self.doc())

    def test_leaves_histories_another_vendor_owns(self):
        r, src = self.go(yahoo_rows(self.days), owner="Yahoo")
        self.assertEqual((len(r["repaired"]), src.yahoo_calls), (0, 0))


US_DEFECT = {"id": "ms-qcom", "vendor": "MarketStack", "exchanges": ["US"], "tickers": ["QCOM"],
             "from": "2025-03-05", "to": "2025-03-05"}


def us_sessions(a, b):
    return sorted(hg.calendar_sessions("XNYS", date.fromisoformat(a), date.fromisoformat(b)))


class UsListingTest(unittest.TestCase):
    """A listing quoted in US dollars: the stored bars carry no native close (convert_history_fx.py
    rewrites only non-US histories), and the replacement's native close is its close."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.days = us_sessions("2024-10-01", "2025-07-31")
        self.bad = "2025-03-05"
        rows = []
        for i, d in enumerate(self.days):
            c = price(i) / 5 * (0.9946 if d == self.bad else 1.0)    # the vendor's close, 54 bp low that day
            rows.append({"date": d, "open": c, "high": c, "low": c, "close": c, "volume": 7000000 + i})
        self.series = rows

    def write(self, doc):
        with open(os.path.join(self.dir, "QCOM.json"), "w") as f:
            json.dump(doc, f)

    def doc(self):
        with open(os.path.join(self.dir, "QCOM.json")) as f:
            return json.load(f)

    def yahoo(self):
        return [{"date": d, "open": price(i) / 5, "high": price(i) / 5, "low": price(i) / 5,
                 "close": price(i) / 5, "volume": 7000000 + i, "native_close": price(i) / 5}
                for i, d in enumerate(self.days)]

    def go(self, defect=US_DEFECT):
        src = FakeSources(self.yahoo())
        return rv.run(self.dir, [defect], src, ["QCOM"], {"QCOM": "United States"}, lambda t: "MarketStack",
                      True, {"QCOM"})[defect["id"]]

    def test_repairs_a_us_listing_whose_bars_carry_no_native_close(self):
        self.write({"ticker": "QCOM", "native_currency": "USD", "marketstack_symbol": "QCOM", "series": self.series})
        r = self.go()
        self.assertEqual((len(r["repaired"]), r["refused"], r["replaced"], r["changed"]), (1, [], 1, 1))
        got = {x["date"]: x for x in self.doc()["series"]}
        i = self.days.index(self.bad)
        self.assertAlmostEqual(got[self.bad]["close"], price(i) / 5)
        self.assertNotIn("native_close", got[self.bad])           # the US history keeps its shape
        self.assertEqual(got[self.bad]["_source"], "repair:ms-qcom")
        self.assertEqual(sum(1 for x in got.values() if x.get("_source")), 1)

    def test_a_history_recording_no_currency_is_us_dollars_on_a_us_listing(self):
        self.write({"ticker": "QCOM", "marketstack_symbol": "QCOM", "series": self.series})
        r = self.go()
        self.assertEqual((len(r["repaired"]), r["refused"]), (1, []))

    def test_a_non_us_history_without_native_closes_is_still_refused(self):
        self.write({"ticker": "QCOM", "native_currency": "EUR", "marketstack_symbol": "QCOM", "series": self.series})
        r = self.go()
        self.assertEqual(len(r["repaired"]), 0)
        self.assertIn("common days with native closes", r["refused"][0][1])

    def test_placeholders_on_a_us_listing(self):
        rows = [dict(x) for x in self.series]
        by = {x["date"]: x for x in rows}
        d = self.days[60]
        by[d] = dict(by[self.days[59]], date=d, volume=0)        # the previous close repeated, no volume
        self.write({"ticker": "QCOM", "native_currency": "USD", "marketstack_symbol": "QCOM",
                    "series": [by[x] for x in self.days]})
        stale = {"id": "ms-us-stale", "kind": "stale_repeats", "vendor": "MarketStack", "exchanges": ["US"],
                 "from": "2024-10-01", "to": "2025-07-31"}
        r = self.go(stale)
        self.assertEqual((len(r["repaired"]), r["replaced"]), (1, 1))
        got = {x["date"]: x for x in self.doc()["series"]}
        self.assertAlmostEqual(got[d]["close"], price(60) / 5)
        self.assertNotIn("native_close", got[d])


class ListedReplacementDefectTest(unittest.TestCase):
    """Days the replacement vendor is itself listed as wrong on (Yahoo's Robotis bars of late
    September 2025) neither set the basis nor are written."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.days = sessions("2025-01-02", "2025-12-30")
        span = [d for d in self.days if "2025-05-01" <= d <= "2025-08-31"]
        self.wrong = set(span[3::7])
        after = [d for d in self.days if "2025-09-01" <= d <= "2025-11-29"]
        self.ybad = set(after[12:19])        # seven wrong replacement bars after the span
        self.ybad_in = span[5]               # and one inside it
        with open(os.path.join(self.dir, "1590_TT.json"), "w") as f:
            json.dump({"ticker": "1590 TT", "series": stored_rows(self.days, self.wrong)}, f)
        rows = yahoo_rows(self.days)
        for r in rows:
            if r["date"] in self.ybad or r["date"] == self.ybad_in:
                r["native_close"] *= 0.973
                r["close"] *= 0.973
        self.rows = rows

    def go(self, defects):
        return rv.run(self.dir, defects, FakeSources(self.rows), ["1590 TT"], {"1590 TT": "Taiwan"},
                      lambda t: "MarketStack", True, {"1590 TT"})["ms-test"]

    def test_unlisted_the_wrong_replacement_bars_refuse_the_repair(self):
        r = self.go([DEFECT])
        self.assertEqual(len(r["repaired"]), 0)
        self.assertIn("after the span", r["refused"][0][1])

    def test_listed_they_are_left_out_of_the_basis_and_not_written(self):
        ydef = {"id": "yahoo-test", "vendor": "Yahoo", "exchanges": ["TT"], "tickers": ["1590 TT"],
                "from": min(self.ybad), "to": max(self.ybad), "replacement": "MarketStack"}
        yday = dict(ydef, id="yahoo-day", **{"from": self.ybad_in, "to": self.ybad_in})
        r = self.go([DEFECT, ydef, yday])
        self.assertEqual((len(r["repaired"]), len(r["refused"]), r["changed"], r["kept"]),
                         (1, 0, len(self.wrong - {self.ybad_in}), 1))
        with open(os.path.join(self.dir, "1590_TT.json")) as f:
            got = {x["date"]: x for x in json.load(f)["series"]}
        self.assertNotIn("_source", got[self.ybad_in])                  # the stored bar is kept
        self.assertAlmostEqual(got[self.ybad_in]["native_close"], price(self.days.index(self.ybad_in)))

    def test_an_episode_naming_other_tickers_does_not_count(self):
        ydef = {"id": "yahoo-test", "vendor": "Yahoo", "exchanges": ["TT"], "tickers": ["2330 TT"],
                "from": min(self.ybad), "to": max(self.ybad), "replacement": "MarketStack"}
        self.assertEqual(rv.listed_days([ydef], "Yahoo", "TT", "1590 TT", "2025-01-01", "2025-12-31"), set())
        self.assertEqual(len(rv.listed_days([ydef], "Yahoo", "TT", "2330 TT", "2025-01-01", "2025-12-31")),
                         (date.fromisoformat(max(self.ybad)) - date.fromisoformat(min(self.ybad))).days + 1)


class MarketStackReplacementTest(unittest.TestCase):
    """An episode of Yahoo's (its KOSDAQ closes of February and March 2022 and February 2023)
    is repaired from MarketStack, at the histories Yahoo owns only."""
    DEFECT = {"id": "yahoo-test", "vendor": "Yahoo", "exchanges": ["TT"], "from": "2025-05-01",
              "to": "2025-08-31", "replacement": "MarketStack"}

    class Src:
        def __init__(self, rows, route=("1590.TW", "v2")):
            self.rows, self.route, self.yahoo_calls, self.ms_asked = rows, route, 0, []

        def yahoo_symbol(self, ticker, country):
            raise AssertionError("an episode replaced from MarketStack must not ask Yahoo")

        def yahoo(self, ysym, a, today):
            raise AssertionError("an episode replaced from MarketStack must not ask Yahoo")

        def verified_marketstack(self, ticker, country):
            return self.route

        def marketstack(self, ticker, country, route, a, b):
            self.ms_asked.append((a.isoformat(), b.isoformat()))
            return [r for r in self.rows if a.isoformat() <= r["date"] <= b.isoformat()]

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.days = sessions("2025-01-02", "2025-12-30")
        span = [d for d in self.days if "2025-05-01" <= d <= "2025-08-31"]
        self.wrong = set(span[3::7])
        with open(os.path.join(self.dir, "1590_TT.json"), "w") as f:
            json.dump({"ticker": "1590 TT", "series": stored_rows(self.days, self.wrong)}, f)

    def doc(self):
        with open(os.path.join(self.dir, "1590_TT.json")) as f:
            return json.load(f)

    def go(self, src, owner):
        return rv.run(self.dir, [self.DEFECT], src, ["1590 TT"], {"1590 TT": "Taiwan"}, lambda t: owner,
                      True, {"1590 TT"})["yahoo-test"]

    def test_repairs_a_yahoo_owned_history_from_marketstack(self):
        src = self.Src(yahoo_rows(self.days))
        r = self.go(src, "Yahoo")
        self.assertEqual((len(r["repaired"]), r["changed"], len(r["refused"])), (1, len(self.wrong), 0))
        self.assertEqual(src.ms_asked, [("2025-01-31", "2025-11-29")])   # the span and the basis windows
        doc = self.doc()
        self.assertEqual(doc["vendor_defect_repairs"]["yahoo-test"]["source"], "MarketStack")
        for x in doc["series"]:
            if "2025-05-01" <= x["date"] <= "2025-08-31":
                self.assertAlmostEqual(x["native_close"], price(self.days.index(x["date"])))

    def test_leaves_the_histories_the_other_vendor_owns_alone(self):
        src = self.Src(yahoo_rows(self.days))
        r = self.go(src, "MarketStack")             # its stored closes are MarketStack's, and right
        self.assertEqual((len(r["repaired"]), src.ms_asked), (0, []))
        self.assertNotIn("vendor_defect_repairs", self.doc())

    def test_refuses_without_a_marketstack_route(self):
        r = self.go(self.Src(yahoo_rows(self.days), route=None), "Yahoo")
        self.assertEqual(r["refused"], [("1590 TT", "no MarketStack route")])
        self.assertNotIn("vendor_defect_repairs", self.doc())

    def test_repairs_on_the_stored_basis_where_marketstack_misses_an_adjustment(self):
        # Intellian: MarketStack's closes are on a basis 3.32% from the stored (Yahoo's), for a
        # corporate action outside the span; the repair writes them on the stored basis.
        src = self.Src(yahoo_rows(self.days, scale=1.0332))
        r = self.go(src, "Yahoo")
        self.assertEqual((len(r["repaired"]), r["changed"], len(r["refused"])), (1, len(self.wrong), 0))
        for x in self.doc()["series"]:
            if "2025-05-01" <= x["date"] <= "2025-08-31":
                self.assertAlmostEqual(x["native_close"], price(self.days.index(x["date"])))

    def test_refuses_an_unknown_replacement(self):
        d = dict(self.DEFECT, replacement="EODHD")
        r = rv.run(self.dir, [d], self.Src(yahoo_rows(self.days)), ["1590 TT"], {"1590 TT": "Taiwan"},
                   lambda t: "Yahoo", True)["yahoo-test"]
        self.assertEqual(r["refused"], [("1590 TT", "unknown replacement 'EODHD'")])



def kprice(i):
    return 700.0 + (i % 9) * 15.0        # session-to-session moves of 2% and more


class FSCReplacementTest(unittest.TestCase):
    """The KOSPI placeholders of early 2022 and early 2023, which Yahoo and MarketStack carry
    alike, are repaired from the Korea Exchange's own closes (fsc_stock_prices.py), and only
    once the key is set."""
    DEFECT = {"id": "yahoo-kospi-test", "vendor": "Yahoo", "exchanges": ["KS"], "tickers": ["005930 KS"],
              "from": "2022-01-01", "to": "2022-03-31", "replacement": "FSC"}
    BASIS = 0.98      # the stored (vendor-adjusted) native closes against the exchange's unadjusted ones

    class Src:
        def __init__(self, rows):
            self.rows, self.asked, self.yahoo_calls = rows, [], 0

        def yahoo_symbol(self, ticker, country):
            raise AssertionError("an episode replaced from FSC must not ask Yahoo")

        def yahoo(self, ysym, a, today):
            raise AssertionError("an episode replaced from FSC must not ask Yahoo")

        def fsc(self, code, a, b):
            self.asked.append((code, a.isoformat(), b.isoformat()))
            return [r for r in self.rows if a.isoformat() <= r["date"] <= b.isoformat()]

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.days = sorted(hg.calendar_sessions("XKRX", date(2021, 9, 1), date(2022, 7, 29)))
        span = [d for d in self.days if "2022-01-01" <= d <= "2022-03-31"]
        self.placeholders = set(span[5::4])
        series, prev = [], None
        for i, d in enumerate(self.days):
            n = kprice(i) * self.BASIS
            if d in self.placeholders and prev:
                bar = dict(prev, date=d, volume=0)         # the previous close repeated, no volume
            else:
                bar = {"date": d, "open": n * RATE, "high": n * RATE, "low": n * RATE, "close": n * RATE,
                       "volume": 1000 + i, "native_close": n}
            series.append(bar)
            prev = bar
        with open(os.path.join(self.dir, "005930_KS.json"), "w") as f:
            json.dump({"ticker": "005930 KS", "yahoo_symbol": "005930.KS", "native_currency": "KRW",
                       "series": series}, f)
        self.exchange = [{"date": d, "open": None, "high": kprice(i) * RATE, "low": kprice(i) * RATE,
                          "close": kprice(i) * RATE, "volume": 5000 + i, "native_close": kprice(i)}
                         for i, d in enumerate(self.days)]
        self.env = os.environ.get("DATA_GO_KR_SERVICE_KEY")

    def tearDown(self):
        if self.env is None:
            os.environ.pop("DATA_GO_KR_SERVICE_KEY", None)
        else:
            os.environ["DATA_GO_KR_SERVICE_KEY"] = self.env

    def doc(self):
        with open(os.path.join(self.dir, "005930_KS.json")) as f:
            return json.load(f)

    def go(self, src, owner="Yahoo", defect=None):
        d = defect or self.DEFECT
        return rv.run(self.dir, [d], src, ["005930 KS"], {"005930 KS": "South Korea"}, lambda t: owner,
                      True, {"005930 KS"})[d["id"]]

    def test_refused_with_the_reason_and_no_call_until_the_key_is_set(self):
        os.environ.pop("DATA_GO_KR_SERVICE_KEY", None)
        src = self.Src(self.exchange)
        r = self.go(src)
        self.assertEqual(r["refused"], [("005930 KS", rv_fsc().NO_KEY)])
        self.assertEqual(src.asked, [])
        self.assertNotIn("vendor_defect_repairs", self.doc())

    def test_an_empty_secret_counts_as_unset(self):
        os.environ["DATA_GO_KR_SERVICE_KEY"] = ""
        r = self.go(self.Src(self.exchange))
        self.assertEqual(len(r["refused"]), 1)

    def test_repairs_the_placeholders_on_the_stored_basis(self):
        os.environ["DATA_GO_KR_SERVICE_KEY"] = "fixture-key"
        src = self.Src(self.exchange)
        r = self.go(src)
        self.assertEqual((len(r["repaired"]), len(r["refused"]), r["changed"]), (1, 0, len(self.placeholders)))
        self.assertEqual(src.asked, [("005930", "2021-10-03", "2022-06-29")])   # the span and its basis windows
        doc = self.doc()
        self.assertEqual(doc["vendor_defect_repairs"]["yahoo-kospi-test"]["source"], "FSC")
        for i, x in enumerate(doc["series"]):
            if "2022-01-01" <= x["date"] <= "2022-03-31":
                self.assertAlmostEqual(x["native_close"], kprice(i) * self.BASIS)
                self.assertEqual(x["_source"], "repair:yahoo-kospi-test")
            else:
                self.assertNotIn("_source", x)
        again = self.go(src)
        self.assertEqual((again["already"], len(src.asked)), (1, 1))          # no call once repaired

    def test_the_marketstack_twin_repairs_nothing(self):
        os.environ["DATA_GO_KR_SERVICE_KEY"] = "fixture-key"
        src = self.Src(self.exchange)
        twin = dict(self.DEFECT, id="marketstack-kospi-test", vendor="MarketStack")
        r = self.go(src, owner="Yahoo", defect=twin)
        self.assertEqual((len(r["repaired"]), src.asked), (0, []))

    def test_refuses_a_basis_that_moves_across_the_span(self):
        os.environ["DATA_GO_KR_SERVICE_KEY"] = "fixture-key"
        moved = [dict(x, native_close=x["native_close"] * (0.5 if x["date"] > "2022-03-31" else 1.0))
                 for x in self.exchange]                 # an unrepaired corporate action after the span
        r = self.go(self.Src(moved))
        self.assertEqual(len(r["refused"]), 1)
        self.assertNotIn("vendor_defect_repairs", self.doc())


def rv_fsc():
    import fsc_stock_prices
    return fsc_stock_prices


if __name__ == "__main__":
    unittest.main()
