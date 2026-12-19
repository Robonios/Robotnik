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
vendor, the exchanges (suffixes as in history_gaps.py), the span and the replacement source.
For every stored history the listed vendor owns (history_owner.py) on a listed exchange, this:

1. fetches the replacement source's bars (Yahoo, under the pipeline's own symbol mapping and
   conversion at the reference rates, as the refill does);
2. sets the basis on native closes over the BASIS_DAYS before and after the span, and refuses
   the history unless each side holds MIN_SIDE common days, AGREE of them within BASIS_TOL of
   the basis, and each side's median within BASIS_TOL of it (so no split, bonus issue or venue
   difference across the span can be papered over);
3. replaces every stored bar in the span with the replacement's bar on that basis, and adds the
   replacement's bars on the exchange's sessions the store lacks; a stored bar on a day the
   replacement has none is kept and counted. Each written bar carries
   `_source: "repair:<defect id>"` and its native close, so the reference-rate conversion
   (convert_history_fx.py) covers it.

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
PRICE_FIELDS = ("open", "high", "low", "close")


def load_defects(path=REGISTRY):
    try:
        return [d for d in json.loads(Path(path).read_text()).get("defects", []) if isinstance(d, dict)]
    except (OSError, ValueError):
        return []


def _num(v):
    return isinstance(v, (int, float)) and v > 0


def basis(stored, got, a, b):
    """(factor, None) or (None, why): the native basis of the replacement against the stored bars
    on the BASIS_DAYS either side of the span [a, b] (ISO dates)."""
    lo = (date.fromisoformat(a) - timedelta(days=BASIS_DAYS)).isoformat()
    hi = (date.fromisoformat(b) + timedelta(days=BASIS_DAYS)).isoformat()
    sides = {"before": [], "after": []}
    for d, r in stored.items():
        g = got.get(d)
        if not g or not (_num(r.get("native_close")) and _num(g.get("native_close"))):
            continue
        if lo <= d < a:
            sides["before"].append(r["native_close"] / g["native_close"])
        elif b < d <= hi:
            sides["after"].append(r["native_close"] / g["native_close"])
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


def repair_series(series, got, a, b, sessions, k, tag):
    """(new series, replaced, changed, added, kept): every stored bar in [a, b] replaced by the
    replacement's on basis k, the replacement's bars added on sessions (a set of ISO dates, or None
    for no calendar) the store lacks."""
    stored = {str(r.get("date"))[:10]: r for r in series if r.get("date")}
    replaced = changed = added = kept = 0
    for d in sorted(got):
        if not (a <= d <= b):
            continue
        g = got[d]
        if not _num(g.get("close")) or not _num(g.get("native_close")):
            continue
        old = stored.get(d)
        if old is None and sessions is not None and d not in sessions:
            continue
        row = {"date": d}
        for f in PRICE_FIELDS:
            v = g.get(f)
            row[f] = v * k if isinstance(v, (int, float)) else None
        row["volume"] = g.get("volume")
        row["native_close"] = g["native_close"] * k
        row["_source"] = tag
        if old is None:
            added += 1
        else:
            replaced += 1
            on = old.get("native_close")
            if _num(on) and abs(on / row["native_close"] - 1) > BASIS_TOL:
                changed += 1
        stored[d] = row
    kept = sum(1 for d, r in stored.items() if a <= d <= b and r.get("_source") != tag)
    return [stored[d] for d in sorted(stored)], replaced, changed, added, kept


def due(doc, defect):
    """Whether the history still needs this defect's repair: never repaired, or the bars it wrote
    are no longer all in place (a rebuild brought the vendor's back)."""
    rec = (doc.get("vendor_defect_repairs") or {}).get(defect["id"])
    if not rec:
        return True
    tag = "repair:" + defect["id"]
    have = sum(1 for r in doc.get("series") or [] if r.get("_source") == tag)
    return have < int(rec.get("bars") or 0)


def run(history_dir, defects, src, tickers, countries, owner, apply, members=()):
    """Repair every due history. src: refill_history_gaps.Sources (yahoo_symbol, yahoo); owner:
    ticker -> vendor name. Returns {defect id: counts}."""
    out = {}
    today = date.today()
    for defect in defects:
        did, vendor, a, b = defect["id"], defect["vendor"], defect["from"], defect["to"]
        exchanges = set(defect.get("exchanges") or [])
        tag = "repair:" + did
        res = out.setdefault(did, {"repaired": [], "refused": [], "already": 0, "replaced": 0, "changed": 0,
                                   "added": 0, "kept": 0, "members": 0})
        for t in tickers:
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
            ysym = src.yahoo_symbol(t, countries.get(t, ""))
            if not ysym:
                res["refused"].append((t, "no replacement symbol"))
                continue
            try:
                got = {r["date"]: r for r in src.yahoo(ysym, date.fromisoformat(a) - timedelta(days=BASIS_DAYS), today)}
            except Exception as ex:  # one member's failure must not stop the rest
                res["refused"].append((t, "the replacement failed ({})".format(type(ex).__name__)))
                continue
            stored = {str(r.get("date"))[:10]: r for r in series if r.get("date")}
            k, why = basis(stored, got, a, b)
            if k is None:
                res["refused"].append((t, why))
                continue
            code = hg.CALENDAR_BY_SUFFIX.get(hg.exchange_from_doc(t, doc))
            sessions = hg.calendar_sessions(code, date.fromisoformat(a), date.fromisoformat(b)) if code else None
            new, replaced, changed, added, kept = repair_series(series, got, a, b, sessions, k, tag)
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
                    "date": today.isoformat(), "bars": replaced + added, "source": "Yahoo"}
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
    print("Yahoo calls used: {}".format(src.yahoo_calls))
    return 0


if __name__ == "__main__":
    sys.exit(main())
