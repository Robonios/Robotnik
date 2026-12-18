#!/usr/bin/env python3
"""
Weekly check of every index member's stored price history against its sources.
==============================================================================
The daily refresh only ever rewrites the last 45 days, so anything wrong further back
stays wrong: a split or bonus issue merged in a short window (KLA, Air Liquide), closes
from another venue (Siemens, Jenoptik, Wacker Chemie), a conversion at a stale rate. The
daily checks see none of it: E12 looks back 200 days and only for split-like steps.

For each index member this fetches the full native history from the member's own source
(MarketStack, or Yahoo for override and corporate-action names) and, where there is one,
from the other vendor, and compares the stored history with it:

  H1 seam          the stored history shifts against the source by more than 2% on one
                   day and stays shifted for at least five bars on both sides, and does
                   not agree with the second vendor across the shift (if it does, the
                   primary source moved, and the shift is reported as a vendor anomaly).
  H2 disagreement  more than 10% of stored bars sit more than 50 bp from the source while
                   the two vendors agree with each other on at least 80% of those days.

One-day blips (a bad bar in either series) are counted, not failed. A member listed in
data/registries/history_integrity_acks.json is reported, not failed, until its date.

The comparison uses the stored native close where a bar has one, so no exchange rate
enters it; otherwise the stored USD close at the reference rate.

Exit 1 on an unacknowledged H1 or H2, which fails the workflow and opens its alert.
Public-log safe: tickers, dates, percentages and shares only, never a price.

  python scripts/check_history_integrity.py                    # all index members
  python scripts/check_history_integrity.py --tickers "KLAC,AI FP"
  python scripts/check_history_integrity.py --rebuild "SIE GR" [--apply]

--rebuild re-fetches a member's full history from its own source, converts it at the
reference rates with native closes, and replaces the stored series, provided the rebuilt
series has no split-like one-day step and, where a second vendor exists, agrees with it
on at least 90% of days. Without --apply it reports what would change and writes nothing.
"""
import argparse
import json
import math
import os
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import currency_convert as cc            # noqa: E402
from fetch_fx import fetch_fx_daily      # noqa: E402
from history_gaps import off_session_dates  # noqa: E402

HIST = ROOT / "data" / "prices" / "history"
ACKS = ROOT / "data" / "registries" / "history_integrity_acks.json"
SHIFT_PCT, HOLD = 2.0, 5
FAR_BP, FAR_SHARE, VENDOR_AGREE = 50.0, 0.10, 0.80
REBUILD_AGREE = 0.90
SPLITLIKE = (0.55, 1.8)
MOVE_CONFIRM = 0.02   # a split-like one-day move the second vendor shows within 2% is a market move
YAHOO_SHORT = {"DE", "F", "PA", "AS", "MI", "SW", "TW", "TWO", "T", "KS", "KQ", "HK", "SS",
               "SZ", "AX", "TO", "ST", "OL", "HE", "VI", "L", "TA", "BR", "KL", "NS", "BO"}


def say(msg, level=None):
    print("  " + msg, flush=True)
    if level and os.environ.get("GITHUB_ACTIONS") == "true":
        print("::{}::{}".format(level, " ".join(msg.split())), flush=True)


def members():
    w = json.loads((ROOT / "data" / "index" / "weights.json").read_text())
    rows = w.get("constituents") or w.get("weights") or w
    return [r.get("ticker") for r in rows] if isinstance(rows, list) else list(rows)


def hist_path(t):
    return HIST / (t.replace(" ", "_").replace("/", "_") + ".json")


def _ms(h):
    from marketstack_client import route_for_ticker
    sym, ver = h.get("marketstack_symbol"), h.get("marketstack_version")
    if not sym:
        sym, ver, ok = route_for_ticker(h.get("ticker"), h.get("country"))
        if not ok:
            return None, None
    return sym, ver


def _override(h):
    """The member's Yahoo override in data_source_overrides.json, or None."""
    try:
        ov = json.loads((ROOT / "data" / "registries" / "data_source_overrides.json").read_text())
    except (OSError, ValueError):
        return None
    e = ov.get(h.get("ticker") or "")
    return e if isinstance(e, dict) and e.get("provider") == "yahoo" and e.get("yahoo_symbol") else None


def _yahoo_symbol(h):
    if h.get("yahoo_symbol"):
        return h["yahoo_symbol"]
    if _override(h):
        return _override(h)["yahoo_symbol"]
    ms = h.get("marketstack_symbol") or ""
    if "." in ms and ms.rsplit(".", 1)[1] in YAHOO_SHORT:
        return ms
    if ms and "." not in ms:
        return ms                                   # a US listing
    return None


def fetch_ms(h):
    from marketstack_client import fetch_eod_historical, apply_split_adjustment
    sym, ver = _ms(h)
    if not sym:
        return None
    rows = fetch_eod_historical(sym, "2020-01-01", date.today().isoformat(), throttle=False, version=ver)
    rows = [r for r in rows if r.get("close") is not None and float(r["close"]) > 0]
    return {str(r["date"]).split("T", 1)[0]: r for r in apply_split_adjustment(rows, sym) if r.get("close")}


def fetch_yahoo(h):
    from fetch_yahoo import fetch_yahoo_daily
    ys = _yahoo_symbol(h)
    if not ys:
        return None
    return {d: b for d, b in fetch_yahoo_daily(ys, output_size="full")["series"].items() if b.get("close")}


def sources(h):
    """(primary name, primary bars, secondary name, secondary bars): the member's own
    route first, the other vendor second."""
    own_yahoo = bool(h.get("yahoo_symbol")) or "Yahoo" in (h.get("source") or "") or bool(_override(h))
    order = [("Yahoo", fetch_yahoo), ("MarketStack", fetch_ms)] if own_yahoo else \
            [("MarketStack", fetch_ms), ("Yahoo", fetch_yahoo)]
    got = []
    for name, fn in order:
        try:
            got.append((name, fn(h)))
        except Exception:
            got.append((name, None))
    (pn, pb), (sn, sb) = got
    return pn, pb, sn, sb


def native_of_stored(bar, ccy):
    """The stored bar's native close: its own, or the USD close at the reference rate."""
    if bar.get("native_close") is not None:
        return float(bar["native_close"])
    u = bar.get("close")
    if not u:
        return None
    if ccy == "USD":
        return float(u)
    major, div = cc.MINOR_UNIT.get(ccy, (ccy, 1.0))
    try:
        return u / cc.fx_rate(major, bar["date"]) * div
    except cc.CurrencyError:
        return None


def compare(h, prim, sec):
    ccy = h.get("native_currency") or "USD"
    q, q2, far, far_agree, blips = {}, {}, 0, 0, 0
    for bar in h.get("series", []):
        d = bar.get("date")
        s = native_of_stored(bar, ccy)
        p = prim.get(d) if prim else None
        if not (s and p):
            continue
        q[d] = math.log(s / float(p["close"]))
        o = sec.get(d) if sec else None
        if o:
            q2[d] = math.log(s / float(o["close"]))
    ds = sorted(q)
    for d in ds:
        if abs(q[d]) * 1e4 > FAR_BP:
            far += 1
            o = sec.get(d) if sec else None
            if o and abs(math.log(float(o["close"]) / float(prim[d]["close"]))) * 1e4 <= FAR_BP:
                far_agree += 1
    shifts = []
    for i in range(HOLD, len(ds) - HOLD + 1):
        jump = (q[ds[i]] - q[ds[i - 1]]) * 100
        if abs(jump) <= SHIFT_PCT:
            continue
        before = sorted(q[x] for x in ds[i - HOLD:i])[HOLD // 2]
        after = sorted(q[x] for x in ds[i:i + HOLD])[HOLD // 2]
        if abs((after - before) * 100) > SHIFT_PCT and \
                all(abs(q[x] - after) * 100 <= 1.0 for x in ds[i:i + HOLD]) and \
                all(abs(q[x] - before) * 100 <= 1.0 for x in ds[i - HOLD:i]):
            # The stored history agreeing with the second vendor across the shift means
            # the primary source moved, not the stored history.
            window = [x for x in ds[i - HOLD:i + HOLD] if x in q2]
            vendor = len(window) >= HOLD and \
                sum(abs(q2[x]) * 1e4 <= FAR_BP for x in window) >= 0.8 * len(window)
            shifts.append((ds[i], (after - before) * 100, vendor))
        else:
            blips += 1
    return {"n": len(ds), "far": far, "far_agree": far_agree, "shifts": shifts, "blips": blips}


def load_acks():
    try:
        a = json.loads(ACKS.read_text())
        today = date.today().isoformat()
        return {k: v for k, v in a.items() if not k.startswith("_")
                and isinstance(v, dict) and v.get("until", "9999") >= today}
    except Exception:
        return {}


def check(tickers):
    acks = load_acks()
    failed = []
    for t in tickers:
        p = hist_path(t)
        if not p.exists():
            say("{}: no stored history".format(t))
            continue
        h = json.loads(p.read_text())
        pn, pb, sn, sb = sources(h)
        if not pb:
            say("{}: {} returned nothing; not checked".format(t, pn), "warning")
            continue
        r = compare(h, pb, sb)
        findings = []
        for d, pct, vendor in r["shifts"]:
            if vendor:
                say("{}: {} shifts by {:+.1f}% on {} where the stored history agrees with {}; "
                    "a vendor anomaly, not failed".format(t, pn, pct, d, sn), "warning")
            else:
                findings.append("H1 seam on {} ({:+.1f}%)".format(d, pct))
        share = r["far"] / r["n"] if r["n"] else 0
        corro = (r["far_agree"] / r["far"]) if r["far"] else 0
        if share > FAR_SHARE and sb and corro >= VENDOR_AGREE:
            findings.append("H2 {:.0%} of {} bars more than {:.0f} bp from {}, which {} confirms on {:.0%} "
                            "of them".format(share, r["n"], FAR_BP, pn, sn, corro))
        elif share > FAR_SHARE:
            say("{}: {:.0%} of bars more than {:.0f} bp from {}, not confirmed by a second vendor "
                "(vendors disagree or one is missing)".format(t, share, FAR_BP, pn), "warning")
        if findings:
            if t in acks:
                say("{}: acknowledged until {} ({}): {}".format(
                    t, acks[t].get("until"), acks[t].get("reason", ""), "; ".join(findings)))
            else:
                say("{}: {}".format(t, "; ".join(findings)), "error")
                failed.append(t)
        elif r["blips"]:
            say("{}: {} one-day differences against {} (not failed)".format(t, r["blips"], pn))
        time.sleep(0.4)
    return failed


def aligned_agreement(prim, sec):
    """Share of the primary's bars within FAR_BP of the second vendor's, month by month at the
    best of three alignments: the same date, or the second vendor's bar one calendar day
    earlier or later. A vendor that keys a market's bars a day off its sessions for part of
    the year (MarketStack's ASX bars in Australian daylight time) then still confirms the
    rebuild. Returns (share or None, {month: lag in days} for the months that needed one)."""
    from datetime import timedelta
    by_month = {}
    for d in prim:
        by_month.setdefault(d[:7], []).append(d)
    hit = tot = 0
    lagged = {}
    for m, ds in sorted(by_month.items()):
        best = None
        for lag in (0, -1, 1):
            k = n = 0
            for d in ds:
                s = (date.fromisoformat(d) + timedelta(days=lag)).isoformat()
                if s in sec and sec[s].get("close") and prim[d].get("close"):
                    n += 1
                    k += abs(math.log(float(sec[s]["close"]) / float(prim[d]["close"]))) * 1e4 <= FAR_BP
            if n and (best is None or k / n > best[0] + 1e-9):
                best = (k / n, k, n, lag)
        if best:
            hit += best[1]
            tot += best[2]
            if best[3]:
                lagged[m] = best[3]
    return (hit / tot if tot else None), lagged


def lag_note(sn, lagged):
    """' (MarketStack matches only a day off in N months: ...)' for the months that needed it."""
    if not lagged:
        return ""
    parts = []
    for lag in (-1, 1):
        ms = sorted(m for m, v in lagged.items() if v == lag)
        if ms:
            parts.append("{} months with its bar dated a day {} ({} to {})".format(
                len(ms), "earlier" if lag < 0 else "later", ms[0], ms[-1]))
    return " ({} matches only {})".format(sn, "; ".join(parts))


def rebuild(tickers, apply):
    """Replace a member's stored series with its source's full history at reference rates."""
    ok_all = True
    for t in tickers:
        p = hist_path(t)
        if not p.exists():
            say("{}: no stored history".format(t), "error")
            ok_all = False
            continue
        h = json.loads(p.read_text())
        ccy = h.get("native_currency") or "USD"
        pn, pb, sn, sb = sources(h)
        if not pb:
            say("{}: {} returned nothing; not rebuilt".format(t, pn), "error")
            ok_all = False
            continue
        old = {b["date"]: b for b in h.get("series", [])}
        new = []
        for d in sorted(pb):
            b = pb[d]
            row = {"date": d, "volume": b.get("volume")}
            for f in ("open", "high", "low", "close"):
                v = b.get(f)
                row[f] = cc.to_usd(float(v), ccy, d) if v else None
            row["native_close"] = float(b["close"])
            new.append(row)
        new = [r for r in new if r["date"] >= min(old)] if old else new
        # A bar the source dates on a day the exchange was closed (a holiday bar) is left out.
        doc = dict(h, yahoo_symbol=_yahoo_symbol(h)) if pn == "Yahoo" else h
        closed = off_session_dates(t, doc, [r["date"] for r in new])
        new = [r for r in new if r["date"] not in closed]
        steps = [(new[i - 1]["date"], new[i]["date"], new[i]["native_close"] / new[i - 1]["native_close"])
                 for i in range(1, len(new))]
        # A one-day move outside SPLITLIKE that the second vendor shows too, within 2%, is a
        # market move (a crash or a jump on news), not an unadjusted split: it is reported, not
        # failed. Unconfirmed, or with no second vendor, it fails the rebuild as before.
        splitlike, moves = [], []
        for a, d, s in steps:
            if SPLITLIKE[0] <= s <= SPLITLIKE[1]:
                continue
            pa, pd = (sb or {}).get(a), (sb or {}).get(d)
            if pa and pd and pa.get("close") and pd.get("close") and \
                    abs(math.log((float(pd["close"]) / float(pa["close"])) / s)) <= MOVE_CONFIRM:
                moves.append(d)
            else:
                splitlike.append(d)
        agree, lagged = None, {}
        if sb:
            agree, lagged = aligned_agreement({r["date"]: pb[r["date"]] for r in new}, sb)
        changed = sum(1 for r in new if r["date"] in old and old[r["date"]].get("close")
                      and abs(math.log(r["close"] / old[r["date"]]["close"])) * 1e4 > FAR_BP)
        dropped = len(set(old) - {r["date"] for r in new})
        good = not splitlike and (agree is None or agree >= REBUILD_AGREE) and len(new) >= 0.95 * len(old)
        off_old = sorted(off_session_dates(t, h, old))
        say("{}: rebuilt from {}: {} bars ({} stored), {} change by more than {:.0f} bp, {} stored dates "
            "not in the source ({} on days the exchange was closed); {} source bars on closed days left "
            "out; split-like steps {}; agreement with {} {}{}; {}".format(
                t, pn, len(new), len(old), changed, FAR_BP, dropped, len(off_old), len(closed),
                (splitlike[:5] or "none") if not moves else "{} (market moves both vendors show: {})".format(
                    splitlike[:5] or "none", moves[:5]),
                sn, "{:.0%}".format(agree) if agree is not None else "n/a",
                lag_note(sn, lagged), ("written" if apply else "dry run") if good else "NOT written"),
            None if good else "error")
        if good and apply:
            h["series"] = new
            h["rebuilt"] = {"date": date.today().isoformat(), "source": pn}
            if pn == "Yahoo" and _yahoo_symbol(h):
                h["yahoo_symbol"] = _yahoo_symbol(h)
                h["source"] = "Yahoo (override, USD via daily FX)"
            p.write_text(json.dumps(h, indent=2))
        ok_all = ok_all and good
        time.sleep(0.4)
    return ok_all


def two_owners(tickers):
    """Members whose history both history fetchers write: a fresh MarketStack symbol (so the
    MarketStack refresh writes the file) and an active Yahoo override that
    fetch_yahoo_overrides --history-overrides writes after it. Such a file mixes the two
    vendors' bars on every run and names whichever wrote last as its source."""
    try:
        from marketstack_client import route_for_ticker
        from guard_corporate_actions import load_route
        from fetch_prices import EQUITIES
        ov = json.loads((ROOT / "data" / "registries" / "data_source_overrides.json").read_text())
    except Exception:
        return []
    ca = set(load_route())
    country = {t: c for t, _n, _s, c in EQUITIES}
    out = []
    for t in tickers:
        e = ov.get(t)
        if not (isinstance(e, dict) and e.get("provider") != "skip" and e.get("yahoo_symbol")
                and {"marketstack", "eodhd"} & set(e.get("applies_to_vendors") or [])) or t in ca:
            continue
        if route_for_ticker(t, country.get(t, ""))[2]:
            out.append(t)
    return sorted(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", default="")
    ap.add_argument("--rebuild", default="")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    cc.refresh_all(fetcher=fetch_fx_daily)
    if a.rebuild:
        ok = rebuild([t.strip() for t in a.rebuild.split(",") if t.strip()], a.apply)
        sys.exit(0 if ok else 1)
    tickers = [t.strip() for t in a.tickers.split(",") if t.strip()] or members()
    print("History integrity: {} members".format(len(tickers)))
    both = two_owners(tickers)
    if both:
        say("{} members' histories are written by both history fetchers (a fresh MarketStack symbol "
            "and an active Yahoo override), so each run mixes the two vendors' bars: {}".format(
                len(both), ", ".join(both)), "warning")
    failed = check(tickers)
    print("History integrity: {} of {} members failed{}".format(
        len(failed), len(tickers), (": " + ", ".join(failed)) if failed else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
