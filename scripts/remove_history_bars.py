#!/usr/bin/env python3
"""
Remove listed vendor bars dated on days their exchange was closed.
===================================================================
A vendor sometimes records a bar on a day the exchange did not trade, such as a typhoon
closure in Taipei. The refresh drops such bars inside the span it has just fetched
(history_gaps.drop_closed_days), and a rebuild leaves them out, but a bar older than the
refresh window stays until removed. data/registries/history_bar_removals.json lists each
such bar, reviewed with the closure's source: ticker, date, reason, source. A day listed in
data/registries/exchange_closures.json (a closure the calendar lacks) needs no per-bar entry:
every stored bar dated on it, in any history on that exchange, is removed the same way.

For each entry this removes exactly that bar from the stored history, and nothing else. It
refuses an entry whose date the exchange's trading calendar (exchange_calendars, through
history_gaps.off_session_dates) counts as a session, or whose exchange has no calendar, so a
mistyped date can never delete a real session. A history without the bar is left alone, so
the script runs on every pipeline run, after the refresh and the seam repairs.

Prints tickers and dates only, never a price.

Usage:
    python scripts/remove_history_bars.py           # report what would change
    python scripts/remove_history_bars.py --apply   # write the histories
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from history_gaps import (CALENDAR_BY_SUFFIX, exchange_from_doc, history_path,  # noqa: E402
                          load_closures, off_session_dates)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HISTORY_DIR = os.path.join(ROOT, "data", "prices", "history")
REGISTRY = os.path.join(ROOT, "data", "registries", "history_bar_removals.json")


def say(msg, level=None):
    print("  " + msg, flush=True)
    if level and os.environ.get("GITHUB_ACTIONS") == "true":
        print("::{}::{}".format(level, msg), flush=True)


def load_entries(path=REGISTRY):
    with open(path) as f:
        return json.load(f).get("bars", [])


def closure_entries(history_dir=HISTORY_DIR, closures=None):
    """Entries for every stored bar dated on a day data/registries/exchange_closures.json lists
    as a closure of its exchange: the register is reviewed with each closure's source, so a bar
    on one of those days is a vendor's placeholder, whichever history holds it."""
    closures = load_closures() if closures is None else closures
    if not closures:
        return []
    out = []
    for name in sorted(os.listdir(history_dir)) if os.path.isdir(history_dir) else []:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(history_dir, name)) as f:
                doc = json.load(f)
        except (OSError, ValueError):
            continue
        ticker = doc.get("ticker") or name[:-5].replace("_", " ")
        code = CALENDAR_BY_SUFFIX.get(exchange_from_doc(ticker, doc))
        days = closures.get(code) if code else None
        if not days:
            continue
        for r in doc.get("series") or []:
            d = str(r.get("date", ""))[:10]
            if d in days:
                out.append({"ticker": ticker, "date": d, "reason": "exchange closure (exchange_closures.json)"})
    return out


def remove(entries, history_dir=HISTORY_DIR, apply=False):
    """Returns (removed, refused, already): lists of (ticker, date)."""
    removed, refused, already = [], [], []
    by_ticker = {}
    for e in entries:
        by_ticker.setdefault(e["ticker"], []).append(str(e["date"])[:10])
    for ticker, dates in sorted(by_ticker.items()):
        p = history_path(history_dir, ticker)
        if not p.exists():
            say("{}: no stored history; nothing to remove".format(ticker))
            already.extend((ticker, d) for d in dates)
            continue
        doc = json.loads(p.read_text())
        closed = off_session_dates(ticker, doc, dates)
        drop = []
        for d in dates:
            if d not in closed:
                say("{} {}: refused, the exchange's calendar counts the day as a session or has no "
                    "calendar for it".format(ticker, d), "warning")
                refused.append((ticker, d))
            else:
                drop.append(d)
        series = doc.get("series") or []
        present = {str(r.get("date"))[:10] for r in series}
        for d in drop:
            (removed if d in present else already).append((ticker, d))
        gone = [d for d in drop if d in present]
        if gone:
            say("{}: {} bar(s) on closed days {} ({})".format(
                ticker, len(gone), ", ".join(gone), "removed" if apply else "would remove"))
            if apply:
                doc["series"] = [r for r in series if str(r.get("date"))[:10] not in set(gone)]
                p.write_text(json.dumps(doc, indent=2))
    return removed, refused, already


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    removed, refused, already = remove(load_entries() + closure_entries(), apply=a.apply)
    print("RESULT: {} bar(s) {}, {} already absent, {} refused".format(
        len(removed), "removed" if a.apply else "to remove", len(already), len(refused)))


if __name__ == "__main__":
    main()
