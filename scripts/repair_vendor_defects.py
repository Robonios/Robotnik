#!/usr/bin/env python3
"""
Replace a vendor's bars over a span in which that vendor is shown to have delivered wrong closes.
================================================================================================
A vendor can deliver wrong closes as well as missing ones. In May to August 2025 MarketStack's
feed for Tokyo, Taipei, Hong Kong, Shanghai and Shenzhen did both: besides the sessions it never
delivered, many of the closes it did deliver differ from the exchange's own (checked against the
Taiwan Stock Exchange, Tencent's Shanghai, Shenzhen and Hong Kong closes, and Yahoo Japan; Yahoo
matched the exchange on every sampled day). The refresh never asks again for bars older than its
window, and the refill (refill_history_gaps.py) rightly refuses to scale a fill on neighbours
that are themselves wrong, so neither repairs it.

data/registries/vendor_defects.json lists each such episode, reviewed with its evidence: the
vendor, the exchanges (suffixes as in history_gaps.py), the span and the replacement source, and,
for an episode confined to named listings, their tickers. For every stored history the listed
vendor owns (history_owner.py) on a listed exchange (and, where the episode names tickers, only
those), this:

1. fetches the replacement source's bars (Yahoo, under the pipeline's own symbol mapping and
   conversion at the reference rates, as the refill does; or, for an episode of Yahoo's whose
   replacement is MarketStack, MarketStack's under its verified route, such as Yahoo's KOSDAQ
   closes of February and March 2022 and February 2023; or, where both vendors carry the same
   wrong closes, the exchange's own: "FSC", the Korea Exchange's closes published by Korea's
   Financial Services Commission on data.go.kr (fsc_stock_prices.py), which needs the key in
   DATA_GO_KR_SERVICE_KEY and is refused, with that reason and no call, while none is set);
2. sets the basis on native closes over the BASIS_DAYS before and after the span, and refuses
   the history unless each side holds MIN_SIDE common days, AGREE of them within BASIS_TOL of
   the basis, and each side's median within BASIS_TOL of it (so no split, bonus issue or venue
   difference across the span can be papered over);
3. replaces every stored bar in the span with the replacement's bar on that basis, and adds the
   replacement's bars on the exchange's sessions the store lacks; a stored bar on a day the
   replacement has none is kept and counted. Each written bar carries
   `_source: "repair:<defect id>"` and its native close, so the reference-rate conversion
   (convert_history_fx.py) covers it.

An episode of kind "stale_repeats" covers a different fault: a vendor bar that repeats the
previous stored close with no volume, a placeholder for a session whose close it never
delivered (MarketStack's German listings carry hundreds from December 2021 to January 2026, its
Shanghai, Shenzhen and Taipei listings a few, on days the exchange traded). Inside the span,
for every history the vendor owns on a listed exchange, each such bar is checked against the
replacement source: where the replacement shows a traded bar (volume above zero) whose close
differs by more than STALE_TOL (0.1%) on the basis set by the history's other bars around it, the bar
is replaced; otherwise it is kept (a halted stock's flat day is genuine). Candidates are found
without a vendor call, and each one checked is recorded, so a history costs a call only when a
new placeholder appears.

A repaired history records the defect id and the number of bars written under
`vendor_defect_repairs`, and is left alone on later runs while those bars are in place, so the
script runs on every pipeline run at the cost of no vendor call. A rebuild that brings the
vendor's bars back makes it due again.

Prints tickers, dates, counts and percentages only, never a price.

Usage (from the repository root, or from a checkout of it with --history):
    python scripts/repair_vendor_defects.py            # report what would change
    python scripts/repair_vendor_defects.py --apply    # write the histories
"""
import argparse
import json
import statistics
import sys
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import history_gaps as hg  # noqa: E402

ROOT = HERE.parent
REGISTRY = ROOT / "data" / "registries" / "vendor_defects.json"
BASIS_DAYS = 90       # calendar days either side of the span that set the basis
MIN_SIDE = 10         # common days with a native close on each side
AGREE = 0.90          # share of each side's common days within BASIS_TOL of the basis
BASIS_TOL = 0.005
STALE_TOL = 0.001     # a placeholder is replaced when the traded close differs by more than this
PRICE_FIELDS = ("open", "high", "low", "close")


def load_defects(path=REGISTRY):
    try:
        return [d for d in json.loads(Path(path).read_text()).get("defects", []) if isinstance(d, dict)]
    except (OSError, ValueError):
        return []


def _num(v):
    return isinstance(v, (int, float)) and v > 0


def is_usd(doc, ticker):
    """Whether the history's listing is quoted in US dollars: its recorded currency, or, where a
    history records none, a US listing."""
    ccy = doc.get("native_currency")
    if ccy:
        return ccy == "USD"
    return hg.exchange_from_doc(ticker, doc) == "US"


def _native(r, usd):
    """A bar's close in the listing's own currency: its native close, or for a listing quoted
    in US dollars, whose stored bars carry none, its close."""
    v = r.get("native_close")
    if _num(v):
        return v
    return r.get("close") if usd and _num(r.get("close")) else None


def listed_days(defects, vendor, suffix, ticker, lo, hi):
    """The ISO dates in [lo, hi] inside a listed episode of `vendor` at this history (an episode
    on its exchange, and where the episode names tickers, naming it), stale_repeats episodes
    aside: the days that vendor's bars are shown to be wrong on."""
    out = set()
    for x in defects:
        if x.get("vendor") != vendor or x.get("kind") == "stale_repeats" \
                or suffix not in (x.get("exchanges") or []) \
                or (x.get("tickers") and ticker not in x["tickers"]):
            continue
        d, end = date.fromisoformat(max(lo, x.get("from", lo))), date.fromisoformat(min(hi, x.get("to", hi)))
        while d <= end:
            out.add(d.isoformat())
            d += timedelta(days=1)
    return out


def basis(stored, got, a, b, usd=False, skip=()):
    """(factor, None) or (None, why): the native basis of the replacement against the stored bars
    on the BASIS_DAYS either side of the span [a, b] (ISO dates). usd: the listing is quoted in US
    dollars, so a bar's close is its native close. skip: days the replacement is listed as wrong
    on (listed_days), which cannot set a basis."""
    lo = (date.fromisoformat(a) - timedelta(days=BASIS_DAYS)).isoformat()
    hi = (date.fromisoformat(b) + timedelta(days=BASIS_DAYS)).isoformat()
    sides = {"before": [], "after": []}
    for d, r in stored.items():
        if d in skip:
            continue
        g = got.get(d)
        rn, gn = _native(r, usd), (_native(g, usd) if g else None)
        if not (rn and gn):
            continue
        if lo <= d < a:
            sides["before"].append(rn / gn)
        elif b < d <= hi:
            sides["after"].append(rn / gn)
    for k, rs in sides.items():
        if len(rs) < MIN_SIDE:
            return None, "{} common days with native closes {} the span (at least {})".format(len(rs), k, MIN_SIDE)
    k = statistics.median(sides["before"] + sides["after"])
    for side, rs in sides.items():
        m = statistics.median(rs)
        if abs(m / k - 1) > BASIS_TOL:
            return None, "the basis {} the span differs from the other side by {:.1%} (a step across the span)".format(
                side, abs(m / k - 1))
        share = sum(1 for r in rs if abs(r / k - 1) <= BASIS_TOL) / len(rs)
        if share < AGREE:
            return None, "only {:.0%} of {} common days {} the span agree within {:.1%}".format(
                share, len(rs), side, BASIS_TOL)
    return k, None


def repair_series(series, got, a, b, sessions, k, tag, usd=False, skip=()):
    """(new series, replaced, changed, added, kept): every stored bar in [a, b] replaced by the
    replacement's on basis k, the replacement's bars added on sessions (a set of ISO dates, or None
    for no calendar) the store lacks. usd: a listing quoted in US dollars, whose bars carry no
    native close, so none is written. skip: days the replacement is listed as wrong on, where the
    stored bar is kept and none is added."""
    stored = {str(r.get("date"))[:10]: r for r in series if r.get("date")}
    replaced = changed = added = kept = 0
    for d in sorted(got):
        if not (a <= d <= b) or d in skip:
            continue
        g = got[d]
        gn = _native(g, usd)
        if not _num(g.get("close")) or not gn:
            continue
        old = stored.get(d)
        if old is None and sessions is not None and d not in sessions:
            continue
        row = {"date": d}
        for f in PRICE_FIELDS:
            v = g.get(f)
            row[f] = v * k if isinstance(v, (int, float)) else None
        row["volume"] = g.get("volume")
        if not usd:
            row["native_close"] = gn * k
        row["_source"] = tag
        if old is None:
            added += 1
        else:
            replaced += 1
            on = _native(old, usd)
            if _num(on) and abs(on / (gn * k) - 1) > BASIS_TOL:
                changed += 1
        stored[d] = row
    kept = sum(1 for d, r in stored.items() if a <= d <= b and r.get("_source") != tag)
    return [stored[d] for d in sorted(stored)], replaced, changed, added, kept


def _key_close(r):
    v = r.get("native_close")
    return v if _num(v) else (r.get("close") if _num(r.get("close")) else None)


def stale_candidates(series, a, b):
    """ISO dates in [a, b] of bars that repeat the previous stored bar's close (native where
    both carry one) with zero or missing volume."""
    out, prev = [], None
    for r in sorted((r for r in series if r.get("date")), key=lambda r: str(r["date"])[:10]):
        d = str(r["date"])[:10]
        if prev is not None and a <= d <= b and not r.get("volume"):
            c, pc = r.get("native_close"), prev.get("native_close")
            if not (_num(c) and _num(pc)):
                c, pc = r.get("close"), prev.get("close")
            if _num(c) and _num(pc) and c == pc:
                out.append(d)
        prev = r
    return out


def stale_basis(stored, got, cands, usd=False):
    """(factor, None) or (None, why): the native basis of the replacement against the stored bars
    that aren't candidates, from BASIS_DAYS before the first candidate to BASIS_DAYS after the
    last."""
    lo = (date.fromisoformat(cands[0]) - timedelta(days=BASIS_DAYS)).isoformat()
    hi = (date.fromisoformat(cands[-1]) + timedelta(days=BASIS_DAYS)).isoformat()
    skip = set(cands)
    rs = []
    for d, r in stored.items():
        g = got.get(d)
        if d in skip or not (lo <= d <= hi) or not g:
            continue
        rn, gn = _native(r, usd), _native(g, usd)
        if rn and gn:
            rs.append(rn / gn)
    if len(rs) < 2 * MIN_SIDE:
        return None, "{} common days with native closes around the placeholders (at least {})".format(len(rs), 2 * MIN_SIDE)
    k = statistics.median(rs)
    share = sum(1 for x in rs if abs(x / k - 1) <= BASIS_TOL) / len(rs)
    if share < AGREE:
        return None, "only {:.0%} of {} common days around the placeholders agree within {:.1%}".format(
            share, len(rs), BASIS_TOL)
    return k, None


def repair_stale(doc, got, cands, k, tag, usd=False):
    """(new series, replaced): each candidate replaced by the replacement's bar on basis k where
    the replacement traded that day and its close differs; the others kept."""
    stored = {str(r.get("date"))[:10]: r for r in doc.get("series") or [] if r.get("date")}
    replaced = 0
    for d in cands:
        g, old = got.get(d), stored.get(d)
        gn = _native(g, usd) if g else None
        if not g or not old or not g.get("volume") or not gn or not _num(g.get("close")):
            continue
        on = _native(old, usd)
        if not on:
            # compare in US dollars when the stored bar has no native close
            if not _num(old.get("close")) or abs(old["close"] / (g["close"] * k) - 1) <= STALE_TOL:
                continue
        elif abs(on / (gn * k) - 1) <= STALE_TOL:
            continue
        row = {"date": d}
        for f in PRICE_FIELDS:
            v = g.get(f)
            row[f] = v * k if isinstance(v, (int, float)) else None
        row["volume"] = g.get("volume")
        if not usd:
            row["native_close"] = gn * k
        row["_source"] = tag
        stored[d] = row
        replaced += 1
    return [stored[d] for d in sorted(stored)], replaced


def run_stale(history_dir, defect, src, tickers, countries, owner, apply, members, res):
    did, vendor, a, b = defect["id"], defect["vendor"], defect["from"], defect["to"]
    exchanges = set(defect.get("exchanges") or [])
    tag = "repair:" + did
    today = date.today()
    for t in tickers:
        p = hg.history_path(history_dir, t)
        if not p.is_file() or owner(t) != vendor:
            continue
        doc = json.loads(p.read_text())
        if hg.exchange_from_doc(t, doc) not in exchanges:
            continue
        rec = (doc.get("vendor_defect_repairs") or {}).get(did) or {}
        checked = set(rec.get("checked") or [])
        cands = [d for d in stale_candidates(doc.get("series") or [], a, b) if d not in checked]
        if not cands:
            res["already"] += 1
            continue
        ysym = src.yahoo_symbol(t, countries.get(t, ""))
        if not ysym:
            res["refused"].append((t, "no replacement symbol"))
            continue
        try:
            got = {r["date"]: r for r in src.yahoo(ysym, date.fromisoformat(cands[0]) - timedelta(days=BASIS_DAYS), today)}
        except Exception as ex:
            res["refused"].append((t, "the replacement failed ({})".format(type(ex).__name__)))
            continue
        stored = {str(r.get("date"))[:10]: r for r in doc.get("series") or [] if r.get("date")}
        usd = is_usd(doc, t)
        k, why = stale_basis(stored, got, cands, usd)
        if k is None:
            res["refused"].append((t, why))
            continue
        new, replaced = repair_stale(doc, got, cands, k, tag, usd)
        res["repaired"].append((t, replaced, replaced, 0, len(cands) - replaced))
        res["replaced"] += replaced
        res["changed"] += replaced
        res["kept"] += len(cands) - replaced
        res["members"] += t in members
        print("  {}: {} placeholder bars in {}..{}, {} replaced (the replacement traded and differs by more "
              "than {:.1%}), {} kept{}".format(t, len(cands), a, b, replaced, STALE_TOL, len(cands) - replaced,
                                              "" if apply else " [dry run]"), flush=True)
        if apply:
            doc["series"] = new
            r2 = doc.setdefault("vendor_defect_repairs", {}).setdefault(did, {})
            r2["date"] = today.isoformat()
            r2["bars"] = int(r2.get("bars") or 0) + replaced
            r2["source"] = "Yahoo"
            r2["checked"] = sorted(checked | set(cands))
            p.write_text(json.dumps(doc, indent=2))


def due(doc, defect):
    """Whether the history still needs this defect's repair: never repaired, or the bars it wrote
    are no longer all in place (a rebuild brought the vendor's back)."""
    rec = (doc.get("vendor_defect_repairs") or {}).get(defect["id"])
    if not rec:
        return True
    tag = "repair:" + defect["id"]
    have = sum(1 for r in doc.get("series") or [] if r.get("_source") == tag)
    return have < int(rec.get("bars") or 0)


def replacement_bars(src, repl, t, country, a, b, today):
    """({date: bar}, None) or (None, why): the replacement source's bars over the span [a, b] and
    the BASIS_DAYS either side of it, which set the basis. Yahoo (the default) is fetched under
    the pipeline's own symbol mapping; MarketStack, for an episode of Yahoo's, under its verified
    route (marketstack_symbols.json)."""
    lo = date.fromisoformat(a) - timedelta(days=BASIS_DAYS)
    if repl == "Yahoo":
        ysym = src.yahoo_symbol(t, country)
        if not ysym:
            return None, "no replacement symbol"
        return {r["date"]: r for r in src.yahoo(ysym, lo, today)}, None
    if repl == "MarketStack":
        # The verified route, also for a history on the corporate-action route (Intellian): the
        # route keeps MarketStack out of fetches that would mix its basis into the history, but
        # the repair fixes the basis on the bars around the span and refuses a step across it.
        route = src.verified_marketstack(t, country)
        if not route:
            return None, "no MarketStack route"
        hi = min(date.fromisoformat(b) + timedelta(days=BASIS_DAYS), today)
        return {r["date"]: r for r in src.marketstack(t, country, route, lo, hi)}, None
    if repl == "FSC":
        import fsc_stock_prices as fsc
        if not fsc.service_key():
            return None, fsc.NO_KEY
        code = fsc.short_code(t)
        if not code:
            return None, "no Korean short code"
        hi = min(date.fromisoformat(b) + timedelta(days=BASIS_DAYS), today)
        return {r["date"]: r for r in fsc_bars(src, code, lo, hi)}, None
    return None, "unknown replacement {!r}".format(repl)


def fsc_bars(src, code, a, b):
    """The Korea Exchange's bars for `code` from a to b (fsc_stock_prices.rows), converted at
    the reference rates the pipeline's sources use. A source object with its own fsc() (the
    tests') answers instead."""
    own = getattr(src, "fsc", None)
    if own is not None:
        return own(code, a, b)
    import fsc_stock_prices as fsc
    return fsc.rows(code, a, b, fsc.service_key(), to_usd=src.cc.to_usd)


def run(history_dir, defects, src, tickers, countries, owner, apply, members=()):
    """Repair every due history. src: refill_history_gaps.Sources (yahoo_symbol, yahoo, and for an
    episode whose replacement is MarketStack, verified_marketstack and marketstack); owner: ticker ->
    vendor name. Returns {defect id: counts}."""
    out = {}
    today = date.today()
    now = hg.run_clock()
    for defect in defects:
        did, vendor, a, b = defect["id"], defect["vendor"], defect["from"], defect["to"]
        exchanges = set(defect.get("exchanges") or [])
        only = set(defect.get("tickers") or [])
        tag = "repair:" + did
        res = out.setdefault(did, {"repaired": [], "refused": [], "already": 0, "replaced": 0, "changed": 0,
                                   "added": 0, "kept": 0, "members": 0})
        if defect.get("kind") == "stale_repeats":
            run_stale(history_dir, defect, src, tickers, countries, owner, apply, members, res)
            continue
        for t in tickers:
            if only and t not in only:
                continue          # an episode limited to named histories leaves the rest alone
            p = hg.history_path(history_dir, t)
            if not p.is_file() or owner(t) != vendor:
                continue
            doc = json.loads(p.read_text())
            if hg.exchange_from_doc(t, doc) not in exchanges:
                continue
            series = doc.get("series") or []
            ds = [str(r.get("date"))[:10] for r in series if r.get("date")]
            if not ds or min(ds) > b or max(ds) < a:
                continue      # no history over the span
            if not due(doc, defect):
                res["already"] += 1
                continue
            repl = defect.get("replacement") or "Yahoo"
            try:
                got, why = replacement_bars(src, repl, t, countries.get(t, ""), a, b, today)
            except Exception as ex:  # one member's failure must not stop the rest
                res["refused"].append((t, "the replacement failed ({})".format(type(ex).__name__)))
                continue
            if got is None:
                res["refused"].append((t, why))
                continue
            # A replacement bar of a session not yet closed by the run's clock is the price of
            # the moment, not the close: it neither sets the basis nor enters the history
            # (history_gaps.unfinished_dates).
            unf = hg.unfinished_dates(hg.calendar_code(t, doc), got, now)
            if unf:
                got = {d: g for d, g in got.items() if d not in unf}
            stored = {str(r.get("date"))[:10]: r for r in series if r.get("date")}
            usd = is_usd(doc, t)
            sfx = hg.exchange_from_doc(t, doc)
            skip = listed_days(defects, repl, sfx, t,
                               (date.fromisoformat(a) - timedelta(days=BASIS_DAYS)).isoformat(),
                               (date.fromisoformat(b) + timedelta(days=BASIS_DAYS)).isoformat())
            k, why = basis(stored, got, a, b, usd, skip)
            if k is None:
                res["refused"].append((t, why))
                continue
            code = hg.CALENDAR_BY_SUFFIX.get(sfx)
            sessions = hg.calendar_sessions(code, date.fromisoformat(a), date.fromisoformat(b)) if code else None
            new, replaced, changed, added, kept = repair_series(series, got, a, b, sessions, k, tag, usd, skip)
            res["repaired"].append((t, replaced, changed, added, kept))
            for key, v in (("replaced", replaced), ("changed", changed), ("added", added), ("kept", kept)):
                res[key] += v
            res["members"] += t in members
            print("  {}: {} bars replaced in {}..{} ({} changed by more than {:.1%}), {} sessions added, "
                  "{} kept (no replacement bar){}".format(t, replaced, a, b, changed, BASIS_TOL, added, kept,
                                                          "" if apply else " [dry run]"), flush=True)
            if apply:
                doc["series"] = new
                doc.setdefault("vendor_defect_repairs", {})[did] = {
                    "date": today.isoformat(), "bars": replaced + added, "source": repl}
                p.write_text(json.dumps(doc, indent=2))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--history", default=str(hg.DEFAULT_HISTORY))
    ap.add_argument("--root", default=str(ROOT), help="the public repository's checkout")
    ap.add_argument("--registry", default=str(REGISTRY))
    ap.add_argument("--tickers", default="", help="limit to these tickers, comma-separated")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    defects = load_defects(args.registry)
    if not defects:
        print("RESULT: no vendor defects listed")
        return 0
    sys.path.insert(0, str(Path(args.root) / "scripts"))
    from fetch_prices import EQUITIES
    from history_owner import owner as owner_of
    import refill_history_gaps as rf
    countries = {t: co for t, _n, _s, co in EQUITIES}
    tickers = [t.strip() for t in args.tickers.split(",") if t.strip()] or list(countries)
    members = set(hg.index_members(Path(args.root) / "data/index/weights.json"))
    src = rf.Sources(args.root)
    out = run(args.history, defects, src, tickers, countries, lambda t: owner_of(t, args.root), args.apply, members)
    for did, r in out.items():
        print("RESULT: {}{}: {} histories {} ({} index members): {} bars replaced, {} of them changed by more "
              "than {:.1%}, {} sessions added, {} kept without a replacement bar; {} already repaired; {} refused{}".format(
                  did, "" if args.apply else " (dry run)", len(r["repaired"]), "repaired" if args.apply else "to repair",
                  r["members"], r["replaced"], r["changed"], BASIS_TOL, r["added"], r["kept"], r["already"],
                  len(r["refused"]),
                  " ({})".format("; ".join("{}: {}".format(t, w) for t, w in r["refused"][:12])) if r["refused"] else ""))
    import fsc_stock_prices as fsc
    print("Yahoo calls used: {}; MarketStack calls used: {}; data.go.kr calls used: {}".format(
        src.yahoo_calls, src.ms_calls() if hasattr(src, "ms_calls") else 0, fsc.CALLS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
