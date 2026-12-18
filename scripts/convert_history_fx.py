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
PRICE_FIELDS = ("open", "high", "low", "close")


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
        # Keyed by UTC date, as the stored bars this one-off explains were keyed.
        data = fetch_yahoo_daily(h["yahoo_symbol"], output_size="5y", local_dates=False)
        return {d: float(b["close"]) for d, b in data["series"].items() if b.get("close")}
    return {}


_YAHOO_FX = {}


def _yahoo_fx_utc(ccy):
    """Yahoo's rates keyed by UTC date, as the pipeline keyed them before November 2026."""
    if ccy not in _YAHOO_FX:
        try:
            from fetch_yahoo import fetch_yahoo_daily
            s = fetch_yahoo_daily("{}USD=X".format(ccy), output_size="5y", local_dates=False)["series"]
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
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill-native", action="store_true")
    ap.add_argument("--check", action="store_true", help="report only, write nothing")
    a = ap.parse_args()

    cc.refresh_all(fetcher=fetch_fx_daily)
    per_ccy = Counter()
    totals = Counter()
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
            dirty = b["recorded"] > 0
            time.sleep(0.3)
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
        if (changed or dirty) and not a.check:
            path.write_text(json.dumps(h, indent=2))
    print("convert_history_fx: {} non-US histories; {} bars carry a native close, {} rewritten at "
          "reference rates, {} without a native close".format(
              totals["files"], totals["bars_with_native"], totals["bars_changed"],
              totals["bars_without_native"]))
    if a.backfill_native:
        print("  backfill: {} recorded, {} unexplained (left as stored), {} with no fetched "
              "native close, {} files whose fetch failed, {} files matched strictly".format(
                  totals["backfill_recorded"], totals["backfill_unexplained"],
                  totals["backfill_no_fetch"], totals["backfill_fetch_failed"],
                  totals["backfill_noisy_files"]))
    ccys = sorted({c for c, _ in per_ccy})
    print("  by currency, rewritten / without a native close: " + ", ".join(
        "{} {}/{}".format(c, per_ccy[(c, "changed")], per_ccy[(c, "without")]) for c in ccys))
    if totals["currency_error"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
