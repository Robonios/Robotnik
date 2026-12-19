#!/usr/bin/env python3
"""
Re-derive every stored non-US history bar in US dollars from its native close.
==============================================================================
The history fetchers store each bar's split-adjusted native close as `native_close`
beside its USD open, high, low and close. This step, run in the daily pipeline after
the history refresh and the seam repair, recomputes each USD bar as

    close = to_usd(native_close, native_currency, date)

at the reference rates of fetch_fx.py, and scales open, high and low by the same
factor. A rate corrected or published late therefore reaches the whole history, not
just the 45-day refresh window, and the conversion is a function of the native price
and the rate alone.

--backfill-native (one-off, workflow_dispatch input `backfill_native_closes`):
bars stored before native closes were kept have none. For each non-US history this
fetches the native closes once from the file's own source (MarketStack, or Yahoo for
override and corporate-action names) and records `native_close` on every stored bar
the fetch explains: the stored USD close equals the fetched native close at the
reference rate of that day, the day before or after, or at Yahoo's rate as the
pipeline used to key it, within 5 basis points (1 bp and same-day only in a history
where more than a tenth of the bars match nothing). A bar the fetch does not explain
(another venue, an unrepaired corporate action) keeps no native close and is left as
it is; the weekly history check reports those.

Anchored record (same one-off): a bar the own source has no close for (a session that
source missed, refilled from the other vendor), or one its own source's close doesn't
explain at any candidate rate while the two vendors agree on that day within 50 bp (a
bar refilled at another day's rate), takes a native close on its neighbours' basis: the
source's close times the median ratio of stored to source native closes over up to ten
bars either side that already carry one, provided at least three, on both sides where
there are bars on both sides, agree within 0.5%. Its US dollar bar is then re-derived at
the reference rate like every other. A history where more than a tenth of the bars match
nothing is left for a rebuild, unanchored.

Derived record (every run, and in the one-off with one more candidate rate): a bar still without
a native close carries the rate it was converted at inside its US dollar close. A history's bars
are divided by a candidate rate, the reference rate of each bar's own day (and, in the one-off,
Yahoo's rate as the pipeline keyed it before November 2026, the rate the Taiwanese bars of that
time were converted at), and the quotients are checked against the exchange's price grid: a
real close is a whole number of price steps (whole yen and won, cents elsewhere, or a fraction of
them after a split the source adjusts for). Where at least 95% of a history's bars, and at least
20, land on the grid at one candidate, while a wrong rate puts about 2% there by chance, each
bar on the grid records the quotient as its native close (`native_from: "derived:<rate>"`); the
rest stay as they are. At the reference rate the US dollar bar is then unchanged; at Yahoo's
rate it is re-derived at the reference rate like every other. On the last tracked copy of the
store (21 August 2026) the 2021 bars of every Japanese history, and most other histories, land
on the grid at the same day's reference rate and on no other.

Public-log safe: counts only, never a price or a rate.

Usage:
    python scripts/convert_history_fx.py                    # daily pass
    python scripts/convert_history_fx.py --backfill-native  # one-off, then the pass
    python scripts/convert_history_fx.py --check            # report, change nothing
"""
import argparse
import json
import math
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import currency_convert as cc          # noqa: E402
from fetch_fx import fetch_fx_daily    # noqa: E402

HISTORY_DIR = ROOT / "data" / "prices" / "history"
TOL_BP = 5.0
ANCHOR_SPAN = 10      # bars either side whose native closes set an anchored bar's basis
ANCHOR_MIN = 3
ANCHOR_TOL = 0.005    # the refill's basis tolerance
AGREE_BP = 50.0       # the two vendors agree on a day (the weekly check's FAR_BP)
PRICE_FIELDS = ("open", "high", "low", "close")
GRID_UNIT = {"JPY": 1.0, "KRW": 1.0}   # the smallest price step in the listing's currency (else 0.01)
GRID_MULT = (1, 2, 3, 4, 5, 10)        # a split or bonus issue the source adjusts for divides the steps
GRID_TOL = 0.002                       # in price steps
DERIVE_SHARE = 0.95
DERIVE_MIN = 20
YAHOO_RANGE = "full"                   # 10 years: every Yahoo fetch must reach the first stored bar


def _bp(a, b):
    return abs(math.log(a / b)) * 1e4


def _shift(d, days):
    return (datetime.strptime(d, "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d")


def convert_series(series, ccy):
    """Rewrite the USD fields of every bar that carries a native close.
    Returns (bars with a native close, bars changed, bars without one)."""
    have = changed = missing = 0
    for bar in series:
        n, c, d = bar.get("native_close"), bar.get("close"), bar.get("date")
        if n is None:
            missing += 1
            continue
        have += 1
        usd = cc.to_usd(n, ccy, d)
        if not (usd and c):
            continue
        k = usd / c
        if abs(k - 1.0) > 1e-9:
            for f in PRICE_FIELDS:
                if isinstance(bar.get(f), (int, float)):
                    bar[f] = round(bar[f] * k, 6)
            bar["close"] = round(usd, 6)
            changed += 1
    return have, changed, missing


def _native_closes(h):
    """Split-adjusted native closes {date: close} from the file's own source."""
    if h.get("marketstack_symbol"):
        from marketstack_client import fetch_eod_historical, apply_split_adjustment
        sym, ver = h["marketstack_symbol"], h.get("marketstack_version")
        rows = fetch_eod_historical(sym, "2020-01-01", date.today().isoformat(),
                                    throttle=False, version=ver)
        rows = [r for r in rows if r.get("close") is not None and float(r["close"]) > 0]
        return {str(r.get("date", "")).split("T", 1)[0]: float(r["close"])
                for r in apply_split_adjustment(rows, sym) if r.get("close")}
    if h.get("yahoo_symbol"):
        from fetch_yahoo import fetch_yahoo_daily
        # Keyed by UTC date, as the stored bars this one-off explains were keyed. The full range
        # (10 years): a five-year fetch starts after the first stored bars (2021-05-07), and on
        # 19 December 2026 left every bar before 20 December 2021 without a candidate.
        data = fetch_yahoo_daily(h["yahoo_symbol"], output_size=YAHOO_RANGE, local_dates=False)
        return {d: float(b["close"]) for d, b in data["series"].items() if b.get("close")}
    return {}


def _second_natives(h):
    """Native closes {date: close} from the other vendor: Yahoo for a MarketStack history
    (keyed by the exchange's own date), MarketStack for a Yahoo one. {} when there is none."""
    try:
        from check_history_integrity import _yahoo_symbol, _ms, fetch_ms
    except Exception:
        return {}
    if h.get("marketstack_symbol") and not h.get("yahoo_symbol"):
        ys = _yahoo_symbol(h)
        if not ys:
            return {}
        from fetch_yahoo import fetch_yahoo_daily
        data = fetch_yahoo_daily(ys, output_size=YAHOO_RANGE, local_dates=True)
        return {d: float(b["close"]) for d, b in data["series"].items() if b.get("close")}
    sym, _ver = _ms(h)
    if not sym:
        return {}
    return {d: float(r["close"]) for d, r in (fetch_ms(h) or {}).items() if r.get("close")}


def anchor_natives(series, own, second, strict_files=False):
    """Record native closes on the bars that still lack one, on their neighbours' basis
    (see the module docstring). own, second: {date: native close} from the two vendors.
    Returns a Counter of anchored_own, anchored_second and unanchored."""
    out = Counter()
    if strict_files:
        out["unanchored"] = sum(1 for b in series if b.get("native_close") is None)
        return out
    have = [b.get("native_close") is not None for b in series]      # before this pass
    for i, bar in enumerate(series):
        if have[i]:
            continue
        d = bar.get("date")
        if d in own and not (d in second and _bp(own[d], second[d]) <= AGREE_BP):
            src, name = None, None          # own source's close unconfirmed by the other vendor
        elif d in own:
            src, name = own, "own"
        elif d in second:
            src, name = second, "second"
        else:
            src, name = None, None
        if src is None:
            out["unanchored"] += 1
            continue
        sides = []
        for step in (-1, 1):
            rs, j = [], i + step
            while 0 <= j < len(series) and len(rs) < ANCHOR_SPAN:
                nb = series[j]
                if have[j] and nb.get("date") in src and src[nb["date"]] > 0 and nb["native_close"] > 0:
                    rs.append(nb["native_close"] / src[nb["date"]])
                j += step
            sides.append(rs)
        rs = sides[0] + sides[1]
        both = (i > 0 and i < len(series) - 1)
        if len(rs) < ANCHOR_MIN or (both and not (sides[0] and sides[1])):
            out["unanchored"] += 1
            continue
        k = sorted(rs)[len(rs) // 2]
        if max(abs(r / k - 1) for r in rs) > ANCHOR_TOL:
            out["unanchored"] += 1
            continue
        bar["native_close"] = src[d] * k
        bar["native_from"] = "anchored:" + name
        out["anchored_" + name] += 1
    return out


_YAHOO_FX = {}


def _yahoo_fx_utc(ccy):
    """Yahoo's rates keyed by UTC date, as the pipeline keyed them before November 2026."""
    if ccy not in _YAHOO_FX:
        try:
            from fetch_yahoo import fetch_yahoo_daily
            s = fetch_yahoo_daily("{}USD=X".format(ccy), output_size=YAHOO_RANGE, local_dates=False)["series"]
            _YAHOO_FX[ccy] = {d: b["close"] for d, b in s.items() if b.get("close")}
        except Exception:
            _YAHOO_FX[ccy] = {}
    return _YAHOO_FX[ccy]


def backfill_native(h, path):
    """Record native_close on the stored bars a fresh native fetch explains.

    A bar is explained when its stored USD close equals the fetched native close at a
    candidate rate: the reference rate of that day, the day before or after, or Yahoo's
    rate as the pipeline used to key it. In a history where more than a tenth of the
    bars match no candidate, the stored closes came from another venue or carry an
    unrepaired corporate action; there a loose match can be chance, so only an exact
    same-day reference match (1 bp) counts, and the rest is left for a rebuild."""
    ccy = h.get("native_currency")
    major, div = cc.MINOR_UNIT.get(ccy, (ccy, 1.0))
    try:
        native = _native_closes(h)
    except Exception:
        return Counter({"fetch_failed": 1})
    yfx = _yahoo_fx_utc(major)
    first = min(native) if native else ""

    def candidates(d):
        out = []
        for off in (0, -1, 1):
            try:
                out.append(cc.fx_rate(major, _shift(d, off)))
            except cc.CurrencyError:
                pass
            if yfx.get(_shift(d, off)):
                out.append(yfx[_shift(d, off)])
        return [r for r in out if r]

    todo = []
    out = Counter()
    for bar in h.get("series", []):
        if bar.get("native_close") is not None:
            out["already"] += 1
            continue
        d, u, n = bar.get("date"), bar.get("close"), native.get(bar.get("date"))
        if not (d and u and n):
            out["no_fetch"] += 1
            if d and native and d < first:
                out["before_fetch"] += 1            # older than the fetch reached
            continue
        todo.append((bar, d, u, n))
    loose = [any(_bp(u, (n / div) * r) <= TOL_BP for r in candidates(d)) for bar, d, u, n in todo]
    noisy = todo and (loose.count(False) > 0.10 * len(todo))
    for (bar, d, u, n), ok in zip(todo, loose):
        if noisy:
            try:
                ok = _bp(u, (n / div) * cc.fx_rate(major, d)) <= 1.0
            except cc.CurrencyError:
                ok = False
        if ok:
            bar["native_close"] = n
            out["recorded"] += 1
        else:
            out["unexplained"] += 1
    if noisy:
        out["noisy_files"] += 1
        print("  {}: stored closes disagree with today's fetch on more than 10% of days; "
              "only exact same-day matches recorded".format(h.get("ticker") or path.stem))
    # Bars still without a native close: the own source missed the session (no_fetch) or its
    # close doesn't explain the stored one (unexplained). Anchor them on their neighbours.
    if (out["no_fetch"] or out["unexplained"]) and not noisy:
        try:
            second = _second_natives(h)
        except Exception:
            second = {}
            out["second_fetch_failed"] += 1
        out.update(anchor_natives(h.get("series", []), native, second))
    return out


def on_grid(n, unit):
    """Whether the native price n is a whole number of price steps (or of a split's fraction of
    one): n x m / unit within GRID_TOL of an integer for some m in GRID_MULT."""
    for m in GRID_MULT:
        x = n * m / unit
        if abs(x - round(x)) <= GRID_TOL:
            return True
    return False


def _prior(series):
    """A rate function over {date: rate}: the date's rate, else the most recent before it, as
    currency_convert.fx_rate fills weekends and holidays."""
    import bisect
    keys = sorted(series)

    def rate(d):
        i = bisect.bisect_right(keys, d)
        return series[keys[i - 1]] if i else None
    return rate


def derive_natives(series, ccy, candidates):
    """Record the native close of the bars without one where a candidate rate puts the history on
    its exchange's price grid (see the module docstring). candidates: [(name, rate(date) -> USD
    per major unit, or None)], tried in order. Returns a Counter: derived_<name>, off_grid (bars
    of a derived history left as they were) and not_derived (bars of a history no candidate
    explains, or too few to judge)."""
    major, div = cc.MINOR_UNIT.get(ccy, (ccy, 1.0))
    unit = GRID_UNIT.get(major, 0.01)
    bars = [b for b in series if b.get("native_close") is None and b.get("date")
            and isinstance(b.get("close"), (int, float)) and b["close"] > 0]
    out = Counter()
    if not bars:
        return out
    if len(bars) < DERIVE_MIN:
        out["not_derived"] += len(bars)
        return out
    unrated = Counter()
    for name, rate in candidates:
        hits = []
        for b in bars:
            try:
                r = rate(b["date"])
            except cc.CurrencyError:
                r = None
            if not r:
                unrated[name] += 1
            if r:
                n = b["close"] * div / r
                if on_grid(n, unit):
                    hits.append((b, n))
        if len(hits) >= DERIVE_SHARE * len(bars):
            for b, n in hits:
                b["native_close"] = n
                b["native_from"] = "derived:" + name
            out["derived_" + name] += len(hits)
            out["off_grid"] += len(bars) - len(hits)
            return out
    out["not_derived"] += len(bars)
    # A bar a candidate has no rate for (a rate series that starts after it) is not judged at that
    # rate: on 19 December 2026 Yahoo's former rate, fetched over five years, began after the 2021
    # bars. Counted per candidate, so the summary shows it.
    for name, n in unrated.items():
        out["no_rate_" + name] += n
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill-native", action="store_true")
    ap.add_argument("--check", action="store_true", help="report only, write nothing")
    a = ap.parse_args()

    cc.refresh_all(fetcher=fetch_fx_daily)
    per_ccy = Counter()
    totals = Counter()
    by_year, by_file = Counter(), Counter()
    for path in sorted(HISTORY_DIR.glob("*.json")):
        try:
            h = json.loads(path.read_text())
        except Exception:
            continue
        ccy = h.get("native_currency") or "USD"
        if ccy == "USD":
            continue
        dirty = False
        if a.backfill_native and not a.check:
            b = backfill_native(h, path)
            totals.update({"backfill_" + k: v for k, v in b.items()})
            dirty = (b["recorded"] + b["anchored_own"] + b["anchored_second"]) > 0
            time.sleep(0.3)
        if not a.check:
            major = cc.MINOR_UNIT.get(ccy, (ccy,))[0]
            cands = [("reference", lambda d, m=major: cc.fx_rate(m, d))]
            if a.backfill_native:
                cands.append(("yahoo-utc", _prior(_yahoo_fx_utc(major))))
            g = derive_natives(h.get("series", []), ccy, cands)
            totals.update({"derive_" + k: v for k, v in g.items()})
            dirty = dirty or any(k.startswith("derived_") for k in g)
        try:
            have, changed, missing = convert_series(h.get("series", []), ccy)
        except cc.CurrencyError as e:
            print("  WARN: {} {}".format(h.get("ticker") or path.stem, str(e)[:80]))
            totals["currency_error"] += 1
            continue
        totals["files"] += 1
        totals["bars_with_native"] += have
        totals["bars_changed"] += changed
        totals["bars_without_native"] += missing
        per_ccy[(cc.MINOR_UNIT.get(ccy, (ccy,))[0], "changed")] += changed
        per_ccy[(cc.MINOR_UNIT.get(ccy, (ccy,))[0], "without")] += missing
        for bar in h.get("series", []):
            if bar.get("native_close") is None:
                by_year[(cc.MINOR_UNIT.get(ccy, (ccy,))[0], str(bar.get("date", ""))[:4])] += 1
                by_file[h.get("ticker") or path.stem] += 1
        if (changed or dirty) and not a.check:
            path.write_text(json.dumps(h, indent=2))
    print("convert_history_fx: {} non-US histories; {} bars carry a native close, {} rewritten at "
          "reference rates, {} without a native close".format(
              totals["files"], totals["bars_with_native"], totals["bars_changed"],
              totals["bars_without_native"]))
    if a.backfill_native:
        print("  backfill: {} recorded, {} unexplained (left as stored), {} with no fetched "
              "native close ({} older than the fetch reached), {} files whose fetch failed, {} files "
              "matched strictly".format(
                  totals["backfill_recorded"], totals["backfill_unexplained"],
                  totals["backfill_no_fetch"], totals["backfill_before_fetch"],
                  totals["backfill_fetch_failed"], totals["backfill_noisy_files"]))
        print("  backfill: anchored on their neighbours' basis, {} from the own source (the other vendor "
              "agreeing), {} from the other vendor; {} left without a native close; {} files whose "
              "second fetch failed".format(
                  totals["backfill_anchored_own"], totals["backfill_anchored_second"],
                  totals["backfill_unanchored"], totals["backfill_second_fetch_failed"]))
    print("  derived from the stored US dollar close on the exchange's price grid: {} at the reference "
          "rate, {} at Yahoo's former rate; {} off the grid in those histories and {} in histories no "
          "candidate explains, left as stored ({} of them before Yahoo's former rate begins)".format(
              totals["derive_derived_reference"], totals["derive_derived_yahoo-utc"],
              totals["derive_off_grid"], totals["derive_not_derived"], totals["derive_no_rate_yahoo-utc"]))
    ccys = sorted({c for c, _ in per_ccy})
    print("  by currency, rewritten / without a native close: " + ", ".join(
        "{} {}/{}".format(c, per_ccy[(c, "changed")], per_ccy[(c, "without")]) for c in ccys))
    if by_year:
        print("  without a native close, by currency and year: " + ", ".join(
            "{} {} {}".format(c, y, n) for (c, y), n in sorted(by_year.items())))
        print("  without a native close, the most by history: " + ", ".join(
            "{} {}".format(t, n) for t, n in by_file.most_common(15)))
    if totals["currency_error"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
