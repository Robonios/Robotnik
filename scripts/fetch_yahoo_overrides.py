#!/usr/bin/env python3
"""
Yahoo Override Fetcher — D2 of the EODHD → MarketStack cutover.

Reads data/registries/data_source_overrides.json and back-fills the listed
tickers via Yahoo Finance. These are the entries in MARKETSTACK_UNSUPPORTED
plus the Hanwha KRW field-cap edge case — MarketStack cannot serve them, so
the production pipeline relies on Yahoo for the override subset.

Modes:
  --overrides           Latest EOD for each override ticker; merges into
                        data/prices/equities.json (appended/replaced per ticker).
  --history-overrides   Daily history for each override ticker; writes one
                        data/prices/history/{ticker}.json per entry, merging
                        with on-disk history (same shape as the MarketStack
                        history fetcher). A ticker with no history file yet, such
                        as a new admission, gets the 5-year range on its first run;
                        the compact refresh (100 days) would start it short of its
                        listing day, and the missing bars would never be fetched.
                        A history that starts inside the 5-year window also gets
                        the full range, merged: a young listing gets the same bars
                        back, and a history cut short when it was added heals.

Usage:
    python scripts/fetch_yahoo_overrides.py --overrides
    python scripts/fetch_yahoo_overrides.py --history-overrides [--backfill]
"""

import argparse
import json
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from fetch_yahoo import fetch_yahoo_daily, fetch_latest_from_yahoo, YahooFetchError
from fetch_fx import fetch_fx_daily   # ECB-primary FX (CI-resilient); override PRICES stay on Yahoo
import currency_convert as cc
from history_rebase import note_rebase, rebase_stored
from history_gaps import drop_closed_days, drop_unfinished

OVERRIDES_PATH = ROOT / "data" / "registries" / "data_source_overrides.json"
EQUITIES_PATH  = ROOT / "data" / "prices" / "equities.json"
HISTORY_DIR    = ROOT / "data" / "prices" / "history"
INTER_CALL_SLEEP = 0.10  # 100ms between Yahoo calls — conservative


def load_active_overrides():
    """Return list of (robotnik_ticker, yahoo_symbol) pairs that need Yahoo backfill.

    Filters to entries whose `applies_to_vendors` includes "marketstack" — these
    are the tickers MarketStack cannot serve. Skips `_meta` and entries flagged
    `provider: skip` (e.g. registry duplicates like MOG/A).
    """
    from history_owner import active_override   # one definition for every history writer
    with open(OVERRIDES_PATH) as f:
        overrides = json.load(f)
    out = []
    for ticker, entry in overrides.items():
        if ticker.startswith("_") or not active_override(entry):
            continue
        out.append((ticker, entry["yahoo_symbol"], entry))
    return out


def ticker_to_filename(ticker):
    """Map Robotnik ticker to history-file basename (matches MS fetcher)."""
    return ticker.replace(" ", "_").replace("/", "_")


def cmd_overrides():
    """Fetch latest EOD for each override and merge into equities.json."""
    targets = load_active_overrides()
    print("=" * 60)
    print("YAHOO OVERRIDE FETCHER — latest EOD")
    print("  {} override tickers to fetch".format(len(targets)))
    print("=" * 60)
    cc.refresh_all(fetcher=fetch_fx_daily)

    # Load existing equities.json to merge into
    eq = {"equities": []}
    if EQUITIES_PATH.exists():
        with open(EQUITIES_PATH) as f:
            eq = json.load(f)
    by_ticker = {e["ticker"]: e for e in eq.get("equities", [])}

    ok = failed = 0
    for ticker, yahoo_sym, entry in targets:
        try:
            row = fetch_latest_from_yahoo(yahoo_sym)
            # Yahoo reports the true native currency (incl. GBp); convert to USD
            # via daily FX so overrides match the MarketStack USD convention.
            native_ccy = row["currency"]
            usd_price = cc.to_usd(row["price"], native_ccy, row["date"])
            by_ticker[ticker] = {
                "ticker": ticker,
                "yahoo_symbol": yahoo_sym,
                "name": (entry.get("reason") or "").split(" — ")[0][:60] or ticker,
                "price": usd_price,          # USD (daily-FX converted)
                "currency": "USD",
                "native_price": row["price"],
                "native_currency": native_ccy,
                "change_pct": row["change_pct"],
                "volume": row["volume"],
                "date": row["date"],
                "source": "Yahoo (override)",
            }
            ok += 1
            # No prices in the log: Actions logs of a public repo are public.
            print("  OK  {:14s} ({:14s}) {} @ {}".format(
                ticker, yahoo_sym, native_ccy, row["date"]))
        except YahooFetchError as e:
            failed += 1
            print("  FAIL {:14s} ({:14s}) {}".format(ticker, yahoo_sym, str(e)[:80]))
        time.sleep(INTER_CALL_SLEEP)

    # Reassemble + write
    eq["equities"] = list(by_ticker.values())
    eq["fetched_at"] = datetime.utcnow().isoformat() + "Z"
    eq["source"] = (eq.get("source") or "MarketStack") + " + Yahoo overrides"
    eq["count"] = len(eq["equities"])
    with open(EQUITIES_PATH, "w") as f:
        json.dump(eq, f, indent=2)

    print("\nRESULT: {} ok, {} failed".format(ok, failed))
    print("Output: {}".format(EQUITIES_PATH.relative_to(ROOT)))


def merge_refresh(stored_rows, fetched_rows):
    """(merged rows, rebase factor or None): a compact refresh merged into the stored history.
    A split inside the refreshed window first brings the older stored bars onto the window's
    basis, so the merge leaves no step. Each fetched bar replaces the stored bar of its date,
    so a bar the refill took from MarketStack while Yahoo hadn't delivered the session
    (`_provisional`, refill_history_gaps.py) gives way to Yahoo's own once Yahoo delivers it;
    a session Yahoo still lacks keeps the stored bar."""
    stored, factor = rebase_stored(stored_rows, fetched_rows)
    by_date = {r["date"]: r for r in stored}
    for r in fetched_rows:
        by_date[r["date"]] = r
    return [by_date[d] for d in sorted(by_date)], factor


def _first_bar(hpath):
    """The first bar's date in a history file, or None if it can't be read."""
    try:
        series = json.loads(hpath.read_text()).get("series") or []
        return str(series[0]["date"])[:10] if series else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def cmd_history_overrides(backfill=False):
    """Fetch history for each override ticker and write per-ticker JSON."""
    targets = load_active_overrides()
    # ALSO include corporate-action-route names (#55): MarketStack v2's split_factor
    # misses their bonus/scrip/rights, so their HISTORY must come from Yahoo (which
    # back-adjusts it). This is HISTORY-ONLY — cmd_overrides (daily latest price) does
    # NOT include them, because the latest price is post-all-events and v2 is correct.
    from guard_corporate_actions import load_route as _load_ca_route
    _existing = {t[0] for t in targets}
    for _tk, _info in _load_ca_route().items():
        if _tk not in _existing and _info.get("yahoo_symbol"):
            targets.append((_tk, _info["yahoo_symbol"],
                            {"reason": "corporate-action route — v2 misses bonus/scrip/rights"}))
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    print("=" * 60)
    print("YAHOO OVERRIDE FETCHER — history ({})".format(
        "5Y backfill" if backfill else "compact refresh"))
    print("  {} override tickers to fetch".format(len(targets)))
    print("=" * 60)
    cc.refresh_all(backfill=backfill, fetcher=fetch_fx_daily)

    ok = failed = first_runs = short_runs = 0
    # A history whose first bar falls after this date starts inside the 5-year window.
    window_start = (date.today() - timedelta(days=365 * 5 - 30)).isoformat()
    for ticker, yahoo_sym, entry in targets:
        fname = ticker_to_filename(ticker)
        hpath = HISTORY_DIR / "{}.json".format(fname)
        # No history yet (a new admission): take the full range, not the compact one.
        first = not hpath.exists()
        # A history starting inside the window is a young listing or one cut short when
        # it was added (Moore Threads, from 2026-03-27 against a 2025-12-05 listing):
        # take the full range and merge.
        start = None if first else _first_bar(hpath)
        short = bool(start) and start > window_start
        size = "5y" if (backfill or first or short) else "compact"
        first_runs += first and not backfill
        short_runs += short and not backfill
        try:
            data = fetch_yahoo_daily(yahoo_sym, output_size=size)
            native_ccy = data.get("currency")
            # data["series"] is a dict of date → {open, high, low, close, volume}.
            # Convert each bar to USD at its own date's FX rate.
            series_rows = []
            for d in sorted(data["series"]):
                pt = data["series"][d]
                series_rows.append({
                    "date": d,
                    "open":   cc.to_usd(pt.get("open"), native_ccy, d),
                    "high":   cc.to_usd(pt.get("high"), native_ccy, d),
                    "low":    cc.to_usd(pt.get("low"), native_ccy, d),
                    "close":  cc.to_usd(pt.get("close"), native_ccy, d),
                    "volume": pt.get("volume"),
                    "native_close": pt.get("close"),
                })
            # A bar of a session the exchange hadn't closed when it was fetched is the price
            # of the moment, not the close: it is left out, fetched and stored alike, and the
            # next run's refresh fetches the close (history_gaps.drop_unfinished).
            doc_y = {"yahoo_symbol": yahoo_sym}
            series_rows, _unf = drop_unfinished(ticker, doc_y, series_rows)
            # Merge with existing if compact refresh
            if not backfill and hpath.exists():
                try:
                    existing = json.loads(hpath.read_text())
                    series_rows, factor = merge_refresh(existing.get("series", []), series_rows)
                    if factor:
                        note_rebase(ticker, factor)
                except Exception:
                    pass
            # Bars keyed on days the exchange was closed, inside the span just fetched: a
            # vendor's holiday bar, or a stored bar keyed a day off its session before Yahoo
            # bars were keyed by the exchange's own date (history_gaps.drop_closed_days).
            if data["series"]:
                window = (min(data["series"]), max(data["series"]))
                series_rows, closed = drop_closed_days(
                    ticker, {"yahoo_symbol": yahoo_sym}, series_rows, window)
                if closed:
                    print("  {:14s} dropped {} bars dated on closed days, {} to {}".format(
                        ticker, len(closed), closed[0], closed[-1]))
            series_rows, unf = drop_unfinished(ticker, doc_y, series_rows)
            unf = sorted(set(unf) | set(_unf))
            if unf:
                print("  {:14s} left out the bar of {} session(s) not yet closed: {}".format(
                    ticker, len(unf), ", ".join(unf)))
            out = {
                "ticker": ticker,
                "yahoo_symbol": yahoo_sym,
                "currency": "USD",
                "native_currency": native_ccy,
                "series": series_rows,
                "last_fetched": datetime.utcnow().isoformat() + "Z",
                "source": "Yahoo (override, USD via daily FX)",
            }
            hpath.write_text(json.dumps(out, indent=2))
            ok += 1
            print("  OK  {:14s} ({:14s}) {} bars → {}".format(
                ticker, yahoo_sym, len(series_rows), hpath.name))
        except YahooFetchError as e:
            failed += 1
            print("  FAIL {:14s} ({:14s}) {}".format(ticker, yahoo_sym, str(e)[:80]))
        time.sleep(INTER_CALL_SLEEP)

    print("\nRESULT: {} ok, {} failed; {} new ticker(s) and {} history(ies) starting inside "
          "the window fetched over 5 years".format(ok, failed, first_runs, short_runs))


def main():
    p = argparse.ArgumentParser()
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--overrides", action="store_true",
                   help="Latest EOD for override tickers; merge into equities.json")
    g.add_argument("--history-overrides", action="store_true",
                   help="Daily history for override tickers; write to history/{ticker}.json")
    p.add_argument("--backfill", action="store_true",
                   help="With --history-overrides: pull 5Y instead of compact refresh")
    args = p.parse_args()

    if args.overrides:
        cmd_overrides()
    elif args.history_overrides:
        cmd_history_overrides(backfill=args.backfill)


if __name__ == "__main__":
    main()
