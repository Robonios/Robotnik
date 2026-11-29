#!/usr/bin/env python3
"""
Temporary audit (branch claude/fx-audit-20261129, never merged): how were the stored
non-US price histories converted to US dollars, and what does a consistent
reference-rate conversion do to the index?

Public-log safe: prints counts, dates, weekday and hour histograms, and deviations in
basis points only. It never prints a price, an exchange-rate level, a market cap or a
return of a company.

Parts
  1. FX sources. Yahoo `<CCY>USD=X` bar timestamps (UTC hour, weekday), and which date
     alignment of the pipeline's Yahoo keying best matches an independent reference
     (ECB for JPY/EUR/KRW, Federal Reserve H.10 via FRED for TWD), split by UK summer
     and winter time.
  2. Stored history. For each non-USD history file, re-fetch the native closes from the
     file's own source, and classify each stored USD close by the rate it implies:
     ECB same day, ECB previous or next day, Yahoo as keyed, a split-basis mismatch,
     or other.
  3. With --reconvert DIR: write a copy of the history converted at reference rates
     (ECB same day, prior-day fill; TWD from H.10) for the index comparison.
"""
import argparse
import bisect
import csv
import io
import json
import math
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_fx                                    # noqa: E402
from fetch_yahoo import YAHOO_CHART_URL, _http_get_json, fetch_yahoo_daily  # noqa: E402

HIST = ROOT / "data" / "prices" / "history"
LONDON = ZoneInfo("Europe/London")
MINOR = {"GBp": ("GBP", 100.0), "GBX": ("GBP", 100.0), "ILA": ("ILS", 100.0)}
FRED = {"TWD": ("DEXTAUS", True), "JPY": ("DEXJPUS", True), "KRW": ("DEXKOUS", True),
        "EUR": ("DEXUSEU", False)}          # True: series is units per USD
TOL_BP = 5.0
# Only closes whose native basis agrees with today's fetch but whose rate is off are
# rewritten, so the index comparison isolates the exchange-rate effect.
FX_FIX_CLASSES = ("ecb_prev_day", "ecb_next_day", "yahoo_keyed")


def bp(a, b):
    return abs(math.log(a / b)) * 1e4


def is_bst(d):
    dt = datetime.strptime(d, "%Y-%m-%d").replace(hour=12, tzinfo=LONDON)
    return bool(dt.dst())


def fred_series(ccy):
    sid, inverted = FRED[ccy]
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=" + sid
    raw = urllib.request.urlopen(url, timeout=60).read().decode()
    out = {}
    for row in csv.DictReader(io.StringIO(raw)):
        d = row.get("observation_date") or row.get("DATE")
        v = row.get(sid)
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        if v > 0:
            out[d] = 1.0 / v if inverted else v
    return out


class Ref:
    """A dated reference series with exact, previous and next lookups."""
    def __init__(self, series):
        self.s = dict(series)
        self.d = sorted(self.s)

    def at(self, d, offset=0, fill=False):
        i = bisect.bisect_left(self.d, d)
        exact = i < len(self.d) and self.d[i] == d
        if offset == 0:
            if exact:
                return self.s[d]
            if fill and i > 0:
                return self.s[self.d[i - 1]]
            return None
        j = (i - 1) if offset < 0 else (i + 1 if exact else i)
        if 0 <= j < len(self.d):
            return self.s[self.d[j]]
        return None


def yahoo_raw(ccy):
    url = YAHOO_CHART_URL.format(symbol="{}USD=X".format(ccy)) + "?interval=1d&range=5y"
    p = _http_get_json(url)
    r0 = p["chart"]["result"][0]
    ts = r0.get("timestamp") or []
    cl = ((r0.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    tz = (r0.get("meta") or {}).get("exchangeTimezoneName")
    return ts, cl, tz


def part1(refs):
    print("\n## Part 1: FX sources\n")
    yahoo_keyed = {}
    for ccy in ("TWD", "JPY", "EUR", "KRW"):
        try:
            ts, cl, tz = yahoo_raw(ccy)
        except Exception as e:
            print("{}: Yahoo unavailable ({})".format(ccy, str(e)[:80]))
            continue
        hours = Counter(datetime.fromtimestamp(t, tz=timezone.utc).hour for t in ts)
        keyed = {}
        wd = Counter()
        for t, c in zip(ts, cl):
            if c is None:
                continue
            d = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d")
            keyed[d] = c
            wd[datetime.strptime(d, "%Y-%m-%d").strftime("%a")] += 1
        yahoo_keyed[ccy] = keyed
        print("{}USD=X: {} bars, exchange timezone {}".format(ccy, len(keyed), tz))
        print("  bar time, UTC hour: {}".format(dict(sorted(hours.items()))))
        print("  key weekday (pipeline keys by UTC date): {}".format(
            {k: wd[k] for k in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun") if wd[k]}))
        ref = refs.get(ccy)
        if not ref:
            continue
        for season in ("summer", "winter"):
            rows = {-1: [], 0: [], 1: []}
            for d, y in keyed.items():
                if (season == "summer") != is_bst(d):
                    continue
                for off in (-1, 0, 1):
                    r = ref.at(d, off)
                    if r:
                        rows[off].append(bp(y, r))
            med = {off: (sorted(v)[len(v) // 2] if v else None) for off, v in rows.items()}
            print("  {} time, median |Yahoo(key d) vs reference| bp: d-1 {}, d {}, d+1 {}  (n={})".format(
                season, *(("%.1f" % med[o]) if med[o] is not None else "-" for o in (-1, 0, 1)),
                len(rows[0])))
        # TWD Monday check against the reference, by weekday, same-day alignment
        byw = defaultdict(list)
        for d, y in keyed.items():
            r = ref.at(d, 0)
            if r:
                byw[datetime.strptime(d, "%Y-%m-%d").strftime("%a")].append(bp(y, r))
        print("  by weekday, share of keys more than 50 bp from the same-day reference: {}".format(
            {k: "%.0f%%" % (100 * sum(x > 50 for x in v) / len(v)) for k, v in byw.items() if v}))
    # The two references against each other (fixing-time noise, ECB 14:15 CET vs H.10 noon NY)
    for ccy in ("JPY", "EUR", "KRW"):
        if ccy in refs and ccy + "_FRED" in refs:
            e, f = refs[ccy], refs[ccy + "_FRED"]
            v = sorted(bp(e.s[d], f.s[d]) for d in e.d if d in f.s and d >= "2021-01-01")
            if v:
                print("{}: ECB vs H.10 same day, median {:.1f} bp, 95th percentile {:.1f} bp (n={})".format(
                    ccy, v[len(v) // 2], v[int(len(v) * 0.95)], len(v)))
    return yahoo_keyed


def native_series(h):
    """Native split-adjusted closes {date: close} from the file's own source."""
    if h.get("marketstack_symbol"):
        from marketstack_client import fetch_eod_historical, apply_split_adjustment
        sym, ver = h["marketstack_symbol"], h.get("marketstack_version")
        rows = fetch_eod_historical(sym, "2021-01-01", date.today().isoformat(),
                                    throttle=False, version=ver)
        rows = [r for r in rows if r.get("close") is not None and float(r["close"]) > 0]
        out = {}
        for r in apply_split_adjustment(rows, sym):
            d = str(r.get("date", "")).split("T", 1)[0]
            if d and r.get("close"):
                out[d] = float(r["close"])
        return out, "MarketStack"
    if h.get("yahoo_symbol"):
        data = fetch_yahoo_daily(h["yahoo_symbol"], output_size="5y")
        return {d: float(b["close"]) for d, b in data["series"].items() if b.get("close")}, "Yahoo"
    return {}, "none"


YAHOO_SUFFIX = {"XETR": ".DE", "XETRA": ".DE", "XFRA": ".F", "XPAR": ".PA", "XAMS": ".AS",
                "XMIL": ".MI", "XSWX": ".SW", "XTAI": ".TW", "XTKS": ".T", "T": ".T",
                "XKRX": ".KS", "XKOS": ".KQ", "XHKG": ".HK", "XSHG": ".SS", "XSHE": ".SZ",
                "XASX": ".AX", "XTSE": ".TO", "XSTO": ".ST", "XOSL": ".OL", "XHEL": ".HE",
                "XWBO": ".VI", "XLON": ".L", "XTAE": ".TA", "XBRU": ".BR", "XNAS": "", "XNYS": ""}


YAHOO_SHORT = {"DE", "F", "PA", "AS", "MI", "SW", "TW", "TWO", "T", "KS", "KQ", "HK", "SS",
               "SZ", "AX", "TO", "ST", "OL", "HE", "VI", "L", "TA", "BR", "KL", "NS", "BO"}


def yahoo_symbol(h):
    if h.get("yahoo_symbol"):
        return h["yahoo_symbol"]
    ms = h.get("marketstack_symbol") or ""
    if "." in ms:
        base, suf = ms.rsplit(".", 1)
        if suf in YAHOO_SHORT:
            return ms
        return base + YAHOO_SUFFIX[suf] if suf in YAHOO_SUFFIX else None
    return ms or None


def ms_route(h):
    from marketstack_client import route_for_ticker
    sym, ver, ok = route_for_ticker(h.get("ticker"), h.get("country"))
    return (sym, ver) if ok else (None, None)


def yahoo_events(sym):
    url = YAHOO_CHART_URL.format(symbol=sym) + "?interval=1d&range=10y&events=div%2Csplit"
    r0 = _http_get_json(url)["chart"]["result"][0]
    ev = r0.get("events") or {}
    divs = sorted(datetime.fromtimestamp(int(v.get("date", k)), tz=timezone.utc).strftime("%Y-%m-%d")
                  for k, v in (ev.get("dividends") or {}).items())
    spl = sorted((datetime.fromtimestamp(int(v.get("date", k)), tz=timezone.utc).strftime("%Y-%m-%d"),
                  "{}:{}".format(v.get("numerator"), v.get("denominator")))
                 for k, v in (ev.get("splits") or {}).items())
    return divs, spl


def near(d, dates, days=3):
    t = datetime.strptime(d, "%Y-%m-%d")
    return any(abs((datetime.strptime(x, "%Y-%m-%d") - t).days) <= days for x in dates)


def steps_of(q, threshold):
    ds = sorted(q)
    return [(b, math.log(q[b] / q[a]) * 100) for a, b in zip(ds, ds[1:])
            if abs(math.log(q[b] / q[a]) * 100) > threshold]


def members():
    try:
        w = json.loads((ROOT / "data" / "index" / "weights.json").read_text())
        rows = w.get("constituents") or w.get("weights") or w
        return {r.get("ticker") for r in rows} if isinstance(rows, list) else set(rows)
    except Exception:
        return set()


REBUILD = set()
REBUILD_DIR = None


def part2(refs, yahoo_fx, reconvert_dir):
    print("\n## Part 2: stored history\n")
    classes = ("ecb_same_day", "ecb_prev_day", "ecb_next_day", "yahoo_keyed",
               "basis_mismatch", "other", "no_native")
    by_ccy_year = defaultdict(Counter)
    per_ticker = []
    twd_week = defaultdict(Counter)
    files = sorted(HIST.glob("*.json"))
    diag, big = [], []
    mem = members()
    n_rewritten = 0
    for f in files:
        try:
            h = json.loads(f.read_text())
        except Exception:
            continue
        tk = h.get("ticker") or f.stem
        ccy = h.get("native_currency") or "USD"
        major, div = MINOR.get(ccy, (ccy, 1.0))
        ref = refs.get(major) if major != "USD" else Ref({})
        try:
            native, src = native_series(h)
        except Exception as e:
            native, src = {}, "error: " + str(e)[:60]
        yk = yahoo_fx.get(major) or {}
        cnt = Counter()
        q = {}
        new_series = []
        for bar in h.get("series", []):
            d, u = bar.get("date"), bar.get("close")
            n = native.get(d)
            y = d[:4] if d else "?"
            if major == "USD":
                if u and n:
                    q[d] = u / n
                new_series.append(bar)
                continue
            if not (u and n and ref):
                cnt["no_native"] += 1
                by_ccy_year[(major, y)]["no_native"] += 1
                new_series.append(bar)
                continue
            implied = u / (n / div)
            r0 = ref.at(d, 0, fill=True)
            if r0:
                q[d] = implied / r0
            cls = "other"
            if r0 and bp(implied, r0) <= TOL_BP:
                cls = "ecb_same_day"
            elif ref.at(d, -1) and bp(implied, ref.at(d, -1)) <= TOL_BP:
                cls = "ecb_prev_day"
            elif ref.at(d, 1) and bp(implied, ref.at(d, 1)) <= TOL_BP:
                cls = "ecb_next_day"
            elif d in yk and bp(implied, yk[d]) <= TOL_BP:
                cls = "yahoo_keyed"
            elif r0 and bp(implied, r0) > 4000:          # a factor of about 1.5 or more
                cls = "basis_mismatch"
            cnt[cls] += 1
            by_ccy_year[(major, y)][cls] += 1
            if major == "TWD" and r0:
                twd_week[datetime.strptime(d, "%Y-%m-%d").strftime("%a")][
                    "over_50bp" if bp(implied, r0) > 50 else "within_50bp"] += 1
            if reconvert_dir and r0 and cls in FX_FIX_CLASSES:
                k = (n / div) * r0 / u
                nb = dict(bar)
                for fld in ("open", "high", "low", "close"):
                    if nb.get(fld):
                        nb[fld] = round(nb[fld] * k, 6)
                new_series.append(nb)
            else:
                new_series.append(bar)
        if reconvert_dir:
            (reconvert_dir / f.name).write_text(json.dumps(dict(h, series=new_series)))
            n_rewritten += 1
        if REBUILD_DIR:
            rb = new_series
            if tk in REBUILD:
                rb = []
                for bar in h.get("series", []):
                    d, u, n = bar.get("date"), bar.get("close"), native.get(bar.get("date"))
                    r0 = 1.0 if major == "USD" else (ref.at(d, 0, fill=True) if ref else None)
                    if u and n and r0:
                        k = (n / div) * r0 / u
                        bar = dict(bar, **{fld: round(bar[fld] * k, 6) for fld in ("open", "high", "low", "close") if bar.get(fld)})
                    rb.append(bar)
                print("  rebuilt {} from today's {} fetch".format(tk, src))
            (REBUILD_DIR / f.name).write_text(json.dumps(dict(h, series=rb)))
        st = steps_of(q, 2.0)
        if st:
            big.append((tk, major, src, tk in mem, st, h))
        if major != "USD":
            tot = sum(cnt.values())
            if tot and (cnt["other"] + cnt["basis_mismatch"]) > 0.10 * tot:
                diag.append((tk, major, div, src, q, h, tk in mem))
            per_ticker.append((tk, major, src, tot, {c: cnt[c] for c in classes if cnt[c]}))
        time.sleep(0.6)
    print("Per currency and year, stored closes by the rate they imply (TWD reference: H.10):")
    print("  {:5} {:4} ".format("ccy", "year") + " ".join("{:>14}".format(c) for c in classes))
    for (c, y) in sorted(by_ccy_year):
        row = by_ccy_year[(c, y)]
        print("  {:5} {:4} ".format(c, y) + " ".join("{:>14}".format(row[k]) for k in classes))
    print("\nTWD closes more than 50 bp from the same-day reference, by weekday:")
    for wday in ("Mon", "Tue", "Wed", "Thu", "Fri"):
        c = twd_week[wday]
        t = c["over_50bp"] + c["within_50bp"]
        if t:
            print("  {}: {} of {} ({:.0f}%)".format(wday, c["over_50bp"], t, 100 * c["over_50bp"] / t))
    print("\nPer ticker (counts of stored closes by class):")
    for tk, c, src, tot, cl in per_ticker:
        print("  {:14} {:4} {:12} n={:5} {}".format(tk, c, src[:12], tot, cl))

    print("\n## Part 2b: steps of more than 2% between the stored history and today's native fetch\n")
    print("All currencies. A step means one of the two series jumps where the other does not:")
    print("a corporate-action seam, a venue change, or a one-day bad bar. Tagged with Yahoo events.")
    for tk, major, src, is_mem, st, h in big:
        ys = yahoo_symbol(h)
        try:
            divs, spl = yahoo_events(ys) if ys else ([], [])
        except Exception:
            divs, spl = [], []
        print("  {} {} ({}, Yahoo {}, {}): {} steps".format(
            tk, major, src, ys, "index member" if is_mem else "not a member", len(st)))
        for d, ch in st[:10]:
            tag = ("split " + ",".join(r for x, r in spl if near(d, [x]))) if near(d, [x for x, _ in spl]) \
                else ("dividend" if near(d, divs) else "")
            print("      {} {:+.2f}% {}".format(d, ch, tag))

    print("\n## Part 2c: index members with seams or disagreements: which source does the stored")
    print("history agree with? Share of days within 50 bp, in US dollars at the reference rate.\n")
    targets = {tk: (major, div, src, h) for tk, major, div, src, q, h, m in diag if m}
    for tk, major, src, m, st, h in big:
        if m:
            targets.setdefault(tk, (major, MINOR.get(h.get("native_currency"), (major, 1.0))[1], src, h))
    from marketstack_client import fetch_eod_historical, apply_split_adjustment
    for tk, (major, div, src, h) in sorted(targets.items()):
        ref = refs.get(major) if major != "USD" else Ref({})
        series = {}
        ys = yahoo_symbol(h)
        try:
            if ys:
                series["Yahoo"] = {d: float(b["close"]) for d, b in fetch_yahoo_daily(ys, "5y")["series"].items()
                                   if b.get("close")}
        except Exception:
            pass
        try:
            sym, ver = ms_route(h)
            if sym:
                rows = fetch_eod_historical(sym, "2021-01-01", date.today().isoformat(),
                                            throttle=False, version=ver)
                rows = [r for r in rows if r.get("close") is not None and float(r["close"]) > 0]
                series["MarketStack"] = {str(r["date"]).split("T", 1)[0]: float(r["close"])
                                         for r in apply_split_adjustment(rows, sym) if r.get("close")}
        except Exception:
            pass
        out = []
        for name, nat in series.items():
            k = n = 0
            for bar in h.get("series", []):
                d, u = bar.get("date"), bar.get("close")
                r0 = 1.0 if major == "USD" else (ref.at(d, 0, fill=True) if ref else None)
                if not (u and nat.get(d) and r0):
                    continue
                n += 1
                k += bp(u, nat[d] / div * r0) <= 50
            out.append("{} {}% of {}".format(name, round(100 * k / n) if n else "-", n))
        if len(series) == 2:
            y, m_ = series["Yahoo"], series["MarketStack"]
            common = [d for d in y if d in m_]
            agree = sum(bp(y[d], m_[d]) <= 50 for d in common)
            out.append("Yahoo vs MarketStack native {}% of {}".format(
                round(100 * agree / len(common)) if common else "-", len(common)))
        print("  {:12} {:4} stored from {:11}: {}".format(tk, major, src, "; ".join(out)))
        time.sleep(0.6)
    if reconvert_dir:
        print("\nReconverted copy written: {} files into {}".format(n_rewritten, reconvert_dir))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reconvert", help="write a reference-rate copy of the history here")
    ap.add_argument("--rebuild-dir", help="also write a copy with --rebuild names rebuilt from source")
    ap.add_argument("--rebuild", default="", help="comma-separated tickers")
    a = ap.parse_args()
    refs = {}
    ecb = fetch_fx._fetch_ecb_table("hist")
    for ccy, s in ecb.items():
        refs[ccy] = Ref(s)
    for ccy in FRED:
        try:
            s = fred_series(ccy)
            refs[ccy + "_FRED"] = Ref(s)
            if ccy not in refs:
                refs[ccy] = Ref(s)                  # TWD: H.10 is the reference
            print("FRED {}: {} observations, {} to {}".format(FRED[ccy][0], len(s), min(s), max(s)))
        except Exception as e:
            print("FRED {} unavailable: {}".format(ccy, str(e)[:100]))
    print("ECB currencies: {}".format(" ".join(sorted(ecb))))
    yahoo_fx = part1(refs)
    for ccy in ("GBP", "HKD", "CNY", "CHF", "SEK", "NOK", "AUD", "CAD", "ILS", "MYR", "INR"):
        try:
            ts, cl, _tz = yahoo_raw(ccy)
            yahoo_fx[ccy] = {datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d"): c
                             for t, c in zip(ts, cl) if c is not None}
        except Exception:
            pass
    global REBUILD, REBUILD_DIR
    REBUILD = {t.strip() for t in a.rebuild.split(",") if t.strip()}
    if a.rebuild_dir:
        REBUILD_DIR = Path(a.rebuild_dir); REBUILD_DIR.mkdir(parents=True, exist_ok=True)
    rd = Path(a.reconvert) if a.reconvert else None
    if rd:
        rd.mkdir(parents=True, exist_ok=True)
    part2(refs, yahoo_fx, rd)


if __name__ == "__main__":
    main()
