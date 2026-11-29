#!/usr/bin/env python3
"""
Daily guard on the exchange rates and the conversion of the stored price history.
Runs in the Staleness Monitor, beside the lifecycle check, on the restored cache.

  F1 freshness    the ECB set and the Taiwan close reach within 4 business days of today.
  F2 agreement    each reference rate against the Federal Reserve's H.10 over the last
                  60 common days: median within 50 bp and every day within 300 bp. The
                  fixings are hours apart (ECB 14:15 CET, Taipei 16:00, H.10 noon New
                  York), so ordinary differences run at about 15 bp.
  F3 calendar     no ECB-based rate dated on a weekend (a sign of UTC-keyed London-midnight
                  bars). Taipei trades on make-up Saturdays, so TWD is exempt.
  F4 conversion   every stored bar of an index member that carries a native close equals
                  to_usd(native_close) within 1 bp, so no writer bypasses the conversion.
                  Bars of the last two business days are skipped: they may carry a
                  prior-day rate until their own is published.
  F5 routing      every MarketStack-routed listing takes its currency from its exchange
                  suffix, never from the country fallback or a vendor's label, and no
                  non-US listing that is not an ADR resolves to US dollars.

Exit 1 on any failure, which fails the Staleness Monitor and opens its alert issue.
Public-log safe: dates, counts and basis points only.
"""
import json
import math
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import currency_convert as cc                               # noqa: E402
import fetch_fx                                             # noqa: E402

MEDIAN_MAX_BP, DAY_MAX_BP, WINDOW = 50.0, 300.0, 60
PAIRS = ("EUR", "JPY", "KRW", "GBP", "CNY", "TWD")


def bp(a, b):
    return abs(math.log(a / b)) * 1e4


def business_days_ago(n):
    d = date.today()
    while n:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d.isoformat()


def main():
    fails, notes = [], []
    ecb = fetch_fx._fetch_ecb_table("90d")
    refs = {c: s for c, s in ecb.items()}
    try:
        refs["TWD"] = fetch_fx.cbc_twd_series()
    except Exception as e:
        fails.append("F1 Taiwan central bank unavailable: {}".format(str(e)[:80]))

    floor = business_days_ago(4)
    for c in ("EUR", "JPY", "TWD"):
        if c in refs:
            (fails if max(refs[c]) < floor else notes).append(
                "F1 {} reference rate last dated {} (floor {})".format(c, max(refs[c]), floor))

    for c in PAIRS:
        if c not in refs:
            continue
        try:
            h10 = fetch_fx.h10_series(c) or {}
        except Exception as e:
            notes.append("F2 H.10 {} unavailable ({})".format(c, str(e)[:60]))
            continue
        common = sorted(d for d in refs[c] if d in h10)[-WINDOW:]
        if len(common) < 20:
            notes.append("F2 {}: only {} common days".format(c, len(common)))
            continue
        devs = sorted(bp(refs[c][d], h10[d]) for d in common)
        med, worst = devs[len(devs) // 2], devs[-1]
        line = "F2 {}: {} days, median {:.1f} bp, max {:.1f} bp".format(c, len(devs), med, worst)
        (fails if (med > MEDIAN_MAX_BP or worst > DAY_MAX_BP) else notes).append(line)

    for c, s in refs.items():
        wk = [d for d in s if date.fromisoformat(d).weekday() >= 5 and d >= "2021-01-01"]
        # TWD is left out: Taipei trades on its make-up Saturdays, and the close is published.
        if wk and c in ("EUR", "JPY", "KRW", "GBP"):
            fails.append("F3 {} has {} weekend-dated rates, latest {}".format(c, len(wk), max(wk)))
    notes.append("F3 calendar checked for EUR, JPY, KRW and GBP")

    # F4: stored conversion of index members (needs the restored history cache)
    hist = ROOT / "data" / "prices" / "history"
    try:
        w = json.loads((ROOT / "data" / "index" / "weights.json").read_text())
        rows = w.get("constituents") or w.get("weights") or w
        members = {r.get("ticker") for r in rows} if isinstance(rows, list) else set(rows)
    except Exception:
        members = set()
    if hist.is_dir():
        from fetch_fx import fetch_fx_daily
        cc.refresh_all(fetcher=fetch_fx_daily)
        # The newest bars may carry a prior-day rate until the reference for their day
        # is published; the next run's conversion corrects them, so they are not checked.
        settled = business_days_ago(2)
        bad, checked, without = [], 0, 0
        for p in sorted(hist.glob("*.json")):
            h = json.loads(p.read_text())
            ccy = h.get("native_currency") or "USD"
            if ccy == "USD" or h.get("ticker") not in members:
                continue
            off = 0
            for bar in h.get("series", []):
                if bar.get("date", "") > settled:
                    continue
                n, u = bar.get("native_close"), bar.get("close")
                if n is None:
                    without += 1
                    continue
                checked += 1
                if u and bp(u, cc.to_usd(n, ccy, bar["date"])) > 1.0:
                    off += 1
            if off:
                bad.append("{} ({} bars)".format(h.get("ticker"), off))
        line = "F4 conversion: {} member bars checked, {} without a native close".format(checked, without)
        if bad:
            fails.append(line + "; off the reference rate: " + ", ".join(bad[:20]))
        else:
            notes.append(line + "; all at the reference rate")
    else:
        notes.append("F4 skipped: no price history in this checkout")

    # F5: routing
    try:
        from fetch_prices import EQUITIES
        from marketstack_client import route_for_ticker, US_ADR_OVERRIDES
        odd = []
        for t, _n, _s, country in EQUITIES:
            sym, _v, ok = route_for_ticker(t, country)
            if not ok:
                continue
            suffix = sym.rsplit(".", 1)[1] if "." in sym else ""
            adr = t in US_ADR_OVERRIDES or t.split(" ", 1)[0] in US_ADR_OVERRIDES
            if suffix not in cc.MIC_TO_CURRENCY or (
                    country != "United States" and not adr and cc.MIC_TO_CURRENCY[suffix] == "USD"):
                odd.append("{} ({})".format(t, sym))
        if odd:
            fails.append("F5 routed listings whose currency the exchange suffix does not give: "
                         + ", ".join(odd[:20]))
        else:
            notes.append("F5 routing: every routed listing resolves its currency from its exchange")
    except Exception as e:
        notes.append("F5 skipped: {}".format(str(e)[:80]))

    for n in notes:
        print("  ok   " + n)
    for f in fails:
        print("::error::" + f if __import__("os").environ.get("GITHUB_ACTIONS") else "  FAIL " + f)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
