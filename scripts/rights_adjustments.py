#!/usr/bin/env python3
"""
Adjust the stored price history for rights issues, by the standard rights factor.
================================================================================
A rights issue offers existing holders new shares below the market price. On the ex-date
the share price falls by about the value of the right, a fall no holder suffers: the right
they receive is worth what the share lost. The major index providers adjust prices for it,
so that a rights issue is not recorded as a loss. Every bar before the ex-date is
multiplied by the rights factor

    factor = TERP / C,    TERP = (C + r x S) / (1 + r)

where C is the last cum-rights close, S the subscription price and r the new shares offered
per existing share. data/registries/rights_issues.json lists each rights issue, checked
against the exchange's or the company's notice, with the factor and its inputs in relative
form only (r, S / C and the factor): never a price.

The vendors differ. Yahoo adjusts some rights issues into its split-adjusted closes and not
others, and MarketStack adjusts none, so the same kind of event was adjusted in one stored
history and not in another (Eutelsat's of November 2025 adjusted, Robotis's of September
2025 not). This script makes the treatment the same whichever vendor owns the history, and
leaves alone a history whose vendor already applied the factor.

Two modes, run by fetch-data.yml on either side of the history stage:

  --revert  right after the cache restore: undoes every adjustment this script recorded in
            a history (doc["rights_adjustments"]), so the refresh, the rebase, the repairs
            and the refill work on the vendors' own basis, as they did before this script.
  --apply   last, before the cache is saved: for each listed rights issue, decides whether
            the stored history of the listing already carries the factor; if not, multiplies
            every bar dated before the ex-date by it (prices, US dollar and native, and
            volume divided by it) and records it. Each history of the listing is adjusted
            once: an event already recorded in a history is left alone.

The saved store is therefore adjusted, and every reader of the cache (the index, its dry
run, the lifecycle checks) sees adjusted prices, while every writer sees the vendors' own.
raw_series() gives a reader that compares the store with a vendor (the weekly history
check) the vendors' basis without writing anything.

Whether a history already carries the factor is read from the step at the ex-date, against
the listing's own daily volatility around it: where the factor's fall is at least DECISIVE
times that volatility, the step decides (a step closer to the factor than to no move means
no vendor adjusted it). A smaller factor is lost in an ordinary day's move, and there the
treatment recorded in the register for the history's owner decides, as observed against
the exchange's own closes. A decisive step that contradicts the record, or neither, leaves
the history unadjusted with a warning. A vendor that applied the factor to a few sessions
before the ex-date only (Yahoo, at the 2025 rights issues of Hanwha Aerospace, Robotis
and Eutelsat) is recorded with that partial span: in a history it owns, those sessions are
brought back to its own basis first, so the factor is applied to every bar once. The same
test reads the step into the span's first session: where it decides that the bars carry no
partial factor (a history whose owner changed keeps the earlier owner's bars outside the new
owner's refresh window), none is brought back.

Stdlib only. Tickers, dates, factors and counts in the log; never a price.

Usage:
    python scripts/rights_adjustments.py                  # dry run: what --apply would do
    python scripts/rights_adjustments.py --apply
    python scripts/rights_adjustments.py --revert
    python scripts/rights_adjustments.py --check          # the register's own consistency
"""
import argparse
import json
import math
import os
import statistics
import sys
from datetime import date, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HISTORY_DIR = os.path.join(ROOT, "data", "prices", "history")
REGISTRY = os.path.join(ROOT, "data", "registries", "rights_issues.json")

KEY = "rights_adjustments"         # the per-history record of what this script did
PRICE_FIELDS = ("open", "high", "low", "close", "native_close")
DECISIVE = 6.0      # the factor's fall, in daily volatilities, from which the step decides
SIGMA_DAYS = 70     # calendar days either side of the ex-date for the volatility
MIN_RETURNS = 15    # fewer daily returns than this: no volatility, the record decides
NEAR_DAYS = 7       # the cum and ex sessions must lie within this of the ex-date
FORMULA_TOL = 0.002  # |factor / ((1 + r x) / (1 + r)) - 1| allowed (an exchange's rounding)
TREATMENTS = ("adjusts", "does not adjust")


def say(msg, level=None):
    print("  " + msg, flush=True)
    if level and os.environ.get("GITHUB_ACTIONS") == "true":
        print("::{}::{}".format(level, " ".join(msg.split())), flush=True)


def history_path(ticker, history_dir=HISTORY_DIR):
    return os.path.join(history_dir, ticker.replace(" ", "_").replace("/", "_") + ".json")


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0


def _day(row):
    return str(row.get("date") or "")[:10]


def load_register(path=REGISTRY):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        doc = json.load(f)
    return sorted(doc.get("rights_issues") or [], key=lambda e: (e["ticker"], e["ex_date"]))


def formula_factor(event):
    """(1 + r x) / (1 + r): the theoretical ex-rights price over the cum-rights close."""
    r, x = float(event["new_per_old"]), float(event["subscription_to_cum"])
    return (1 + r * x) / (1 + r)


def register_problems(events):
    """Problems with the register itself, as strings; none for a sound register."""
    out, seen = [], set()
    for e in events:
        eid = e.get("id")
        for k in ("id", "ticker", "ex_date", "new_per_old", "subscription_to_cum", "factor", "source"):
            if e.get(k) in (None, ""):
                out.append("{}: no {}".format(eid or e.get("ticker"), k))
        if not eid or eid in seen:
            out.append("{}: id missing or repeated".format(eid))
        seen.add(eid)
        try:
            date.fromisoformat(e["ex_date"])
            f, ff = float(e["factor"]), formula_factor(e)
        except (KeyError, TypeError, ValueError):
            out.append("{}: ex_date, ratio or factor unreadable".format(eid))
            continue
        if not 0 < f < 1:
            out.append("{}: factor {} is not below 1 (a rights issue below the market price)".format(eid, f))
        if abs(f / ff - 1) > FORMULA_TOL:
            out.append("{}: factor {:.6f} differs from (1 + r x S/C) / (1 + r) = {:.6f}".format(eid, f, ff))
        for vendor, t in (e.get("vendors") or {}).items():
            if (t or {}).get("treatment") not in TREATMENTS:
                out.append("{}: {}'s treatment must be one of {}".format(eid, vendor, TREATMENTS))
            part = (t or {}).get("partial")
            if part:
                try:
                    ok = (part["from"] <= part["to"] < e["ex_date"] and 0 < float(part["factor"]) < 1
                          and t.get("treatment") == "does not adjust")
                except (KeyError, TypeError, ValueError):
                    ok = False
                if not ok:
                    out.append("{}: {}'s partial span must lie before the ex-date, with a factor below 1, "
                               "on a vendor that does not otherwise adjust".format(eid, vendor))
    return out


def _closes(series):
    """[(date, native close)] in date order, the native close where the bar has one."""
    out = []
    for r in series:
        v = r.get("native_close") if _num(r.get("native_close")) else r.get("close")
        if _num(v):
            out.append((_day(r), float(v)))
    return sorted(out)


def ex_step(series, ex_date):
    """(cum date, ex date, log step) of the bars either side of the ex-date, or None."""
    rows = _closes(series)
    cum = [(d, v) for d, v in rows if d < ex_date]
    ex = [(d, v) for d, v in rows if d >= ex_date]
    if not cum or not ex:
        return None
    (dc, vc), (de, ve) = cum[-1], ex[0]
    ed = date.fromisoformat(ex_date)
    if (ed - date.fromisoformat(dc)).days > NEAR_DAYS or (date.fromisoformat(de) - ed).days > NEAR_DAYS:
        return None
    return dc, de, math.log(ve / vc)


def daily_sigma(series, ex_date):
    """A robust daily volatility of log returns within SIGMA_DAYS of the ex-date, the ex-day's
    own return left out (1.4826 x the median absolute deviation), or None."""
    rows = _closes(series)
    ed = date.fromisoformat(ex_date)
    rets = []
    for (d0, v0), (d1, v1) in zip(rows, rows[1:]):
        if d0 < ex_date <= d1:
            continue
        if abs((date.fromisoformat(d1) - ed).days) <= SIGMA_DAYS:
            rets.append(math.log(v1 / v0))
    if len(rets) < MIN_RETURNS:
        return None
    m = statistics.median(rets)
    return 1.4826 * statistics.median(abs(x - m) for x in rets)


def decide(series, event, owner):
    """(carried, how, note): whether the series already carries the factor (True, False,
    or None when it can't be decided), what decided it ("step", "record" or None), and why."""
    st = ex_step(series, event["ex_date"])
    if st is None:
        return None, None, "no bars either side of the ex-date"
    _dc, _de, x = st
    big = abs(math.log(float(event["factor"])))
    sig = daily_sigma(series, event["ex_date"])
    by_step = None
    if sig and big >= DECISIVE * sig:
        # Nearer the factor's fall than no move: the bars before carry no adjustment.
        by_step = not (x < math.log(float(event["factor"])) / 2)
    rec = ((event.get("vendors") or {}).get(owner) or {}).get("treatment")
    by_record = None if rec is None else (rec == "adjusts")
    if by_step is not None and by_record is not None and by_step != by_record:
        return None, None, ("the step at the ex-date says {} applied the factor, the register says it {}"
                            .format("the vendor" if by_step else "no vendor", rec))
    if by_step is not None:
        return by_step, "step", "the factor's fall is {:.1f} daily volatilities".format(big / sig)
    if by_record is not None:
        return by_record, "record", "{}'s recorded treatment ({}; the factor's fall is {} daily volatilities)".format(
            owner, rec, "{:.1f}".format(big / sig) if sig else "an unknown number of")
    return None, None, "the step at the ex-date can't decide and no treatment is recorded for {}".format(owner)


def scale(series, ex_date, k):
    """The series with every bar dated before ex_date multiplied by k (volume divided by it)."""
    out = []
    for r in series:
        if _day(r) < ex_date:
            r = dict(r)
            for f in PRICE_FIELDS:
                if _num(r.get(f)):
                    r[f] = r[f] * k
            if _num(r.get("volume")):
                r["volume"] = round(r["volume"] / k)
        out.append(r)
    return out


def scale_days(series, days, k):
    """The series with the bars dated on `days` multiplied by k (volume divided by it)."""
    days = set(days)
    out = []
    for r in series:
        if _day(r) in days:
            r = dict(r)
            for f in PRICE_FIELDS:
                if _num(r.get(f)):
                    r[f] = r[f] * k
            if _num(r.get("volume")):
                r["volume"] = round(r["volume"] / k)
        out.append(r)
    return out


def partial_days(series, event, part):
    """The dates of the vendor's own bars inside a recorded partial span: a vendor that
    applied the factor only to a few sessions before the ex-date (Yahoo at Hanwha Aerospace
    in May 2025). A bar another source wrote (a repair, tagged in _source) is not the
    vendor's and is left out."""
    a, b = part["from"], min(part["to"], event["ex_date"])
    return [_day(r) for r in series
            if a <= _day(r) <= b and _day(r) < event["ex_date"]
            and not str(r.get("_source") or "").startswith("repair:")]


def partial_shown(series, days, factor):
    """Whether the bars of a recorded partial span carry the vendor's partial factor: True or
    False where the step into the span's first day decides (the factor's fall at least
    DECISIVE daily volatilities, the ex-date's test), None where it is too small to tell.
    A span the owner's record names may hold another vendor's bars: a history whose owner
    changed keeps the earlier owner's bars beyond the new owner's refresh window (Eutelsat's
    of November 2025 on 23 December 2026, MarketStack's under a Yahoo owner)."""
    if not days:
        return None
    rows = _closes(series)
    before = [(d, v) for d, v in rows if d < days[0]]
    first = [(d, v) for d, v in rows if d == days[0]]
    if not before or not first:
        return None
    x = math.log(first[0][1] / before[-1][1])
    big = abs(math.log(float(factor)))
    sig = daily_sigma(series, days[0])
    if not sig or big < DECISIVE * sig:
        return None
    return x < math.log(float(factor)) / 2


def raw_series(doc):
    """The doc's series with every adjustment it records as applied undone: the vendors' own
    basis, for a comparison with a vendor. The doc itself is not changed."""
    series = list(doc.get("series") or [])
    for eid, rec in sorted((doc.get(KEY) or {}).items()):
        if rec.get("applied") and _num(rec.get("factor")) and rec.get("ex_date"):
            series = scale(series, rec["ex_date"], 1.0 / float(rec["factor"]))
            neut = rec.get("neutralised") or {}
            if neut.get("days") and _num(neut.get("factor")):
                series = scale_days(series, neut["days"], float(neut["factor"]))
    return series


def revert_doc(doc):
    """(doc on the vendors' basis with no record, number of adjustments undone)."""
    recs = doc.get(KEY) or {}
    n = sum(1 for r in recs.values() if r.get("applied"))
    if not recs:
        return doc, 0
    out = dict(doc, series=raw_series(doc))
    out.pop(KEY, None)
    return out, n


def apply_doc(doc, events, owner, today):
    """(doc, [(event id, outcome, note)]) with each listed event not yet recorded decided on
    the vendors' basis and applied where the history doesn't carry it."""
    recs = dict(doc.get(KEY) or {})
    if any(r.get("applied") for r in recs.values()):
        base = raw_series(doc)          # decide on the vendors' basis, never an adjusted one
    else:
        base = list(doc.get("series") or [])
    series = list(doc.get("series") or [])
    results = []
    for e in events:
        if e["id"] in recs:
            results.append((e["id"], "already", "recorded on {}".format(recs[e["id"]].get("date"))))
            continue
        days = [_day(r) for r in base if _day(r)]
        if not days or min(days) >= e["ex_date"]:
            results.append((e["id"], "none before", "the history starts on or after the ex-date"))
            continue
        if max(days) < e["ex_date"]:
            # Not traded ex-rights yet: the bars all lie before the ex-date, and scaling them
            # all would only move the stored level against the latest price.
            results.append((e["id"], "pending", "no bar on or after the ex-date yet"))
            continue
        # A vendor that applied the factor to a few sessions only (recorded as "partial"):
        # those bars are first brought back to the vendor's own basis, and the decision and
        # the adjustment then treat the history as unadjusted, which it otherwise is.
        part = ((e.get("vendors") or {}).get(owner) or {}).get("partial")
        pdays = partial_days(base, e, part) if part else []
        unshown = ""
        if pdays and partial_shown(base, pdays, part["factor"]) is False:
            # The span's bars carry no step at its start: they are not the owner's own
            # (another vendor's, kept from before an owner change), so none is brought back.
            unshown = "; the bars of {}'s recorded partial span carry no step at its start, so none is brought back".format(owner)
            pdays = []
        work = scale_days(base, pdays, 1.0 / float(part["factor"])) if pdays else base
        carried, how, note = decide(work, e, owner)
        if carried is None:
            results.append((e["id"], "refused", note))
            continue
        f = float(e["factor"])
        rec = {"ex_date": e["ex_date"], "factor": f, "applied": not carried,
               "decided_by": how, "owner": owner, "date": today}
        if not carried:
            series = scale(series, e["ex_date"], f)
            if pdays:
                series = scale_days(series, pdays, 1.0 / float(part["factor"]))
                rec["neutralised"] = {"days": pdays, "factor": float(part["factor"])}
                note += "; {} session(s) the vendor had adjusted alone brought back first".format(len(pdays))
        recs[e["id"]] = rec
        results.append((e["id"], "applied" if not carried else "carried by the vendor", note + unshown))
    out = dict(doc, series=series)
    if recs:
        out[KEY] = recs
    return out, results


def _owner(ticker, root):
    sys.path.insert(0, os.path.join(root, "scripts"))
    from history_owner import owner
    return owner(ticker, root)


def run(mode, registry=REGISTRY, history_dir=HISTORY_DIR, root=ROOT, today=None):
    """[(ticker, event id or "*", outcome, note)]; writes only in "apply" and "revert"."""
    today = today or date.today().isoformat()
    events = load_register(registry)
    results = []
    if mode == "revert":
        for name in sorted(os.listdir(history_dir)) if os.path.isdir(history_dir) else []:
            if not name.endswith(".json"):
                continue
            path = os.path.join(history_dir, name)
            try:
                with open(path) as f:
                    doc = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(doc, dict) or KEY not in doc:
                continue
            new, n = revert_doc(doc)
            with open(path, "w") as f:
                json.dump(new, f, indent=2)
            results.append((doc.get("ticker") or name[:-5], "*", "reverted", "{} adjustment(s) undone".format(n)))
        return results
    by_ticker = {}
    for e in events:
        by_ticker.setdefault(e["ticker"], []).append(e)
    for ticker, evs in sorted(by_ticker.items()):
        path = history_path(ticker, history_dir)
        if not os.path.exists(path):
            results.extend((ticker, e["id"], "no history", "") for e in evs)
            continue
        with open(path) as f:
            doc = json.load(f)
        new, res = apply_doc(doc, evs, _owner(ticker, root), today)
        if mode == "apply" and new != doc:
            with open(path, "w") as f:
                json.dump(new, f, indent=2)
        results.extend((ticker, eid, outcome, note) for eid, outcome, note in res)
    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true", help="adjust each listed rights issue not yet recorded")
    g.add_argument("--revert", action="store_true", help="undo every recorded adjustment")
    g.add_argument("--check", action="store_true", help="check the register's own consistency")
    args = ap.parse_args(argv)
    events = load_register()
    problems = register_problems(events)
    if args.check or problems:
        print("RIGHTS ISSUE REGISTER: {} entries, {} problem(s)".format(len(events), len(problems)))
        for p in problems:
            say(p, "error")
        if problems:
            return 1
        if args.check:
            return 0
    mode = "apply" if args.apply else "revert" if args.revert else "dry run"
    print("RIGHTS ADJUSTMENTS ({})".format(mode))
    results = run("apply" if args.apply else "revert" if args.revert else "dry")
    for ticker, eid, outcome, note in results:
        level = "warning" if outcome == "refused" else "notice" if outcome == "applied" and args.apply else None
        say("{:10} {:34} {}{}".format(ticker, eid, outcome, " ({})".format(note) if note else ""), level)
    applied = sum(1 for r in results if r[2] == "applied")
    print("RESULT: {} applied, {} carried by the vendor, {} already recorded, {} refused, {} reverted".format(
        applied, sum(1 for r in results if r[2] == "carried by the vendor"),
        sum(1 for r in results if r[2] == "already"), sum(1 for r in results if r[2] == "refused"),
        sum(1 for r in results if r[2] == "reverted")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
