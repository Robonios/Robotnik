#!/usr/bin/env python3
"""
Shared currency → USD conversion for the Robotnik price pipeline.

Converts native-currency prices to USD using DAILY FX (each bar at its own
date's rate), so the index sees true USD returns (local return + FX return),
not fixed-FX or raw-local. Used by ALL THREE production price sources:
  - fetch_prices_marketstack.py        (MarketStack live)
  - fetch_price_history_marketstack.py (MarketStack history)
  - fetch_yahoo_overrides.py           (Yahoo override live + history)

Design / guarantees:
  - MIC/exchange-suffix → currency map for MarketStack-routed symbols, with a
    country→currency fallback so a local listing can never silently resolve to
    USD.
  - GBp (London pence) handled per ACTUAL quote convention: only when the
    source currency is GBp/GBX is the price divided by 100 (then the GBP rate
    applied). Pounds-quoted London listings are NOT divided.
  - Daily FX history at REFERENCE rates (fetch_fx.py: ECB; for TWD, the Taipei
    interbank close published by Taiwan's central bank; Federal Reserve H.10 as a
    backup; Yahoo only as a last resort), USD per 1 local unit, cached to
    data/prices/fx/<CCY>.json with its source.
  - The history fetchers store each bar's split-adjusted native close as
    `native_close`, and convert_history_fx.py re-derives the USD bars from it on
    every run, so a corrected or late-published rate reaches the stored history.
  - fx_rate(): exact date → most-recent-prior (weekend/holiday fill) →, only if
    the target predates FX coverage, the earliest rate WITH a one-time
    staleness warning. It NEVER returns 1.0 for a non-USD currency, and raises
    CurrencyError for an unknown currency or total FX miss — silence here would
    reintroduce the very bug this module exists to kill.
"""

import bisect
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FX_DIR = ROOT / "data" / "prices" / "fx"
FX_DIR.mkdir(parents=True, exist_ok=True)

# Gap (in days) beyond which a prior-date FX fill is considered suspicious and
# warned. Weekends/holidays sit well inside this; anything larger is flagged.
PRIOR_FILL_WARN_DAYS = 7


class CurrencyError(Exception):
    """Raised when a currency cannot be resolved or has no FX rate."""


# ── MIC / exchange-suffix → currency (from the MarketStack-routed symbol) ──
# Keyed on the token after the final '.' in the routed symbol (e.g. "6857.T"
# → "T", "ASML.XAMS" → "XAMS"). GBp denotes London pence (÷100 handled below).
MIC_TO_CURRENCY = {
    # Japan
    "T": "JPY", "XTKS": "JPY", "XTKO": "JPY", "TSE": "JPY",
    # China A-shares
    "XSHE": "CNY", "XSHG": "CNY", "SS": "CNY", "SZ": "CNY", "SHE": "CNY", "SHG": "CNY",
    # Hong Kong
    "XHKG": "HKD", "HK": "HKD",
    # UK (pence)
    "L": "GBp", "XLON": "GBp", "LSE": "GBp",
    # Korea
    "XKRX": "KRW", "XKOS": "KRW", "KS": "KRW", "KQ": "KRW", "KO": "KRW",
    # Taiwan
    "XTAI": "TWD", "TW": "TWD", "TWO": "TWD",
    # Malaysia (Bursa) — Yahoo/v2 short suffix ".KL"
    "XKLS": "MYR", "KL": "MYR", "KLS": "MYR",
    # India (NSE ".NS" / BSE ".BO") — both ECB-covered
    "XNSE": "INR", "NS": "INR", "NSI": "INR", "XBOM": "INR", "BO": "INR", "BSE": "INR",
    # Eurozone exchanges
    "XFRA": "EUR", "XETR": "EUR", "XETRA": "EUR", "F": "EUR", "DE": "EUR",
    "XPAR": "EUR", "PA": "EUR", "XAMS": "EUR", "AS": "EUR",
    "XMIL": "EUR", "MI": "EUR", "XBRU": "EUR", "BR": "EUR",
    "XHEL": "EUR", "HE": "EUR", "XMAD": "EUR", "MC": "EUR",
    "XWBO": "EUR", "VI": "EUR", "XDUB": "EUR", "IR": "EUR", "XLIS": "EUR", "LS": "EUR",
    # Other Europe
    "XSWX": "CHF", "SW": "CHF", "SWX": "CHF",
    "XSTO": "SEK", "ST": "SEK",
    "XOSL": "NOK", "OL": "NOK",
    # Israel — TASE quotes in AGOROT (1/100 ILS). The v2-short suffix "TA" → "ILA"
    # so to_usd divides by 100 (verified vs Yahoo's ILA label). The old v1 "XTAE"→ILS
    # path lacked the ÷100 — a latent 100x overstatement (SCC), corrected at the v2 cutover.
    "XTAE": "ILS", "TA": "ILA",
    # APAC / NA
    "XASX": "AUD", "AX": "AUD", "ASX": "AUD",
    "XTSE": "CAD", "TO": "CAD", "TSX": "CAD", "XTSX": "CAD", "V": "CAD",
    # US (and bare symbols)
    "US": "USD", "": "USD",
}

# Country → currency fallback (used only if the suffix is unrecognised, so a
# local listing can never silently default to USD).
COUNTRY_TO_CURRENCY = {
    "United States": "USD", "Japan": "JPY", "China": "CNY", "Hong Kong": "HKD",
    "United Kingdom": "GBp", "South Korea": "KRW", "Taiwan": "TWD",
    "Germany": "EUR", "France": "EUR", "Netherlands": "EUR", "Italy": "EUR",
    "Belgium": "EUR", "Finland": "EUR", "Austria": "EUR", "Ireland": "EUR",
    "Spain": "EUR", "Portugal": "EUR", "Luxembourg": "EUR",
    "Switzerland": "CHF", "Sweden": "SEK", "Norway": "NOK",
    "Australia": "AUD", "Canada": "CAD", "Israel": "ILS",
    "Malaysia": "MYR", "India": "INR",
}

# Currencies we fetch FX for. GBp is NOT a Yahoo pair — it maps to GBP/100.
FX_CURRENCIES = ["JPY", "CNY", "EUR", "GBP", "HKD", "KRW", "TWD",
                 "CHF", "SEK", "NOK", "AUD", "CAD", "ILS", "MYR", "INR"]

# Minor units quoted in 1/100 of a major currency → divide by 100, then apply the
# MAJOR currency's FX. GBp (London pence) and ILA (Tel-Aviv agorot) verified against
# Yahoo's currency labels; a pence/agorot-as-major error is a silent 100x.
MINOR_UNIT = {"GBp": ("GBP", 100.0), "GBX": ("GBP", 100.0), "ILA": ("ILS", 100.0)}

_FX_CACHE = {}          # ccy -> {"dates": [...sorted...], "rates": {date: rate}}
_WARNED_STALE = set()   # (ccy) one-time staleness warnings


def currency_for_marketstack(routed_symbol, ticker, country, is_adr=False):
    """Resolve the native currency of a MarketStack-routed price.

    Precedence: ADR override → USD; routed-symbol suffix → MIC_TO_CURRENCY;
    country fallback; else raise (never silently default to USD for a non-US
    name).
    """
    if is_adr:
        return "USD"
    suffix = routed_symbol.rsplit(".", 1)[1] if "." in (routed_symbol or "") else ""
    if suffix in MIC_TO_CURRENCY:
        return MIC_TO_CURRENCY[suffix]
    # Bare symbol with a non-US country is a red flag — fall back on country.
    if country in COUNTRY_TO_CURRENCY:
        ccy = COUNTRY_TO_CURRENCY[country]
        if suffix not in ("", "US") or country != "United States":
            sys.stderr.write(
                "[currency_convert] WARN: unmapped suffix {!r} for {} ({}), "
                "country-fallback → {}\n".format(suffix, ticker, routed_symbol, ccy))
        return ccy
    raise CurrencyError("cannot resolve currency for {} (symbol={!r}, country={!r})"
                        .format(ticker, routed_symbol, country))


def _fx_path(ccy):
    return FX_DIR / "{}.json".format(ccy)


def ensure_fx(ccy, backfill=False, fetcher=None):
    """Load (and refresh) the daily FX series for `ccy` (USD per 1 local unit).

    Returns {date: rate}. GBp uses the GBP series. backfill=True pulls 5Y;
    otherwise a compact tail is merged into the on-disk cache.
    """
    if ccy in ("USD",):
        return {}
    if ccy in ("GBp", "GBX"):
        ccy = "GBP"
    if ccy in _FX_CACHE and not backfill:
        return _FX_CACHE[ccy]["rates"]

    rates = {}
    p = _fx_path(ccy)
    if p.exists():
        try:
            rates = json.loads(p.read_text()).get("rates", {})
        except Exception:
            rates = {}

    if fetcher is not None:
        # A cache filled from another source (the Yahoo era) is replaced, not merged,
        # so no Yahoo-dated rate survives beside the reference rates. Otherwise the
        # compact tail is merged in: until November 2026 an existing cache was never
        # refreshed at all, and every later date fell back to its last rate.
        cached_source = None
        if p.exists():
            try:
                cached_source = json.loads(p.read_text()).get("source")
            except Exception:
                cached_source = None
        try:
            size = "5y" if (backfill or not rates) else "compact"
            data = fetcher("{}USD=X".format(ccy), output_size=size)
            source = data.get("source", "Yahoo")
            if rates and source != cached_source:
                rates = {}
                if size == "compact":
                    data = fetcher("{}USD=X".format(ccy), output_size="5y")
                    source = data.get("source", "Yahoo")
            for d, bar in data.get("series", {}).items():
                c = bar.get("close")
                if c:
                    rates[d] = float(c)
            p.write_text(json.dumps({
                "currency": ccy, "quote": "{}USD=X".format(ccy),
                "meaning": "USD per 1 {}".format(ccy),
                "source": source,
                "rates": rates,
            }, indent=2))
        except Exception as e:
            sys.stderr.write("[currency_convert] WARN: FX fetch failed for {}: {}\n"
                             .format(ccy, str(e)[:100]))

    _FX_CACHE[ccy] = {"dates": sorted(rates.keys()), "rates": rates}
    return rates


def fx_rate(ccy, date):
    """USD per 1 unit of `ccy` on `date`. Exact → prior-date → earliest(+warn).

    Raises CurrencyError on total miss. Never returns 1.0 for a non-USD ccy.
    """
    if ccy == "USD":
        return 1.0
    if ccy in ("GBp", "GBX"):
        ccy = "GBP"
    if ccy not in _FX_CACHE:
        ensure_fx(ccy)
    entry = _FX_CACHE.get(ccy)
    if not entry or not entry["dates"]:
        raise CurrencyError("no FX series for {} (date {})".format(ccy, date))
    rates, dates = entry["rates"], entry["dates"]
    if date in rates:
        return rates[date]
    # most-recent-prior
    i = bisect.bisect_right(dates, date)
    if i > 0:
        prior = dates[i - 1]
        gap = (datetime.strptime(date, "%Y-%m-%d") - datetime.strptime(prior, "%Y-%m-%d")).days
        if gap > PRIOR_FILL_WARN_DAYS and ccy not in _WARNED_STALE:
            _WARNED_STALE.add(ccy)
            sys.stderr.write("[currency_convert] WARN: stale FX for {} on {} — "
                             "using {} ({}d old)\n".format(ccy, date, prior, gap))
        return rates[prior]
    # target predates FX coverage → surface, use earliest (do NOT drop the bar)
    if ccy not in _WARNED_STALE:
        _WARNED_STALE.add(ccy)
        sys.stderr.write("[currency_convert] WARN: {} FX history starts {} but a "
                         "price bar is dated {} — using earliest rate for earlier "
                         "bars (FX shorter than price history)\n"
                         .format(ccy, dates[0], date))
    return rates[dates[0]]


def to_usd(price, currency, date):
    """Convert a native price to USD using the daily FX rate for `date`.

    GBp/GBX prices are divided by 100 (pence→pounds) before the GBP rate.
    Returns None for a None price. Raises CurrencyError on unresolved currency.
    """
    if price is None:
        return None
    if currency == "USD":
        return float(price)
    if currency in MINOR_UNIT:
        major, div = MINOR_UNIT[currency]
        return round(float(price) / div * fx_rate(major, date), 6)
    return round(float(price) * fx_rate(currency, date), 6)


def fx_depth_report(price_start_date):
    """Report currencies whose FX history starts AFTER price_start_date."""
    short = []
    for ccy in FX_CURRENCIES:
        ensure_fx(ccy)
        dates = _FX_CACHE.get(ccy, {}).get("dates", [])
        if not dates:
            short.append((ccy, "NO FX DATA"))
        elif dates[0] > price_start_date:
            short.append((ccy, "FX starts {}".format(dates[0])))
    return short


def refresh_all(backfill=False, fetcher=None):
    """Fetch/refresh FX for every currency in FX_CURRENCIES."""
    out = {}
    for ccy in FX_CURRENCIES:
        r = ensure_fx(ccy, backfill=backfill, fetcher=fetcher)
        out[ccy] = len(r)
    return out


if __name__ == "__main__":
    from fetch_fx import fetch_fx_daily
    print("Backfilling 5Y FX for {} currencies (ECB-primary, Yahoo fallback for TWD)...".format(
        len(FX_CURRENCIES)))
    counts = refresh_all(backfill=True, fetcher=fetch_fx_daily)
    for ccy, n in counts.items():
        dates = _FX_CACHE[ccy]["dates"]
        span = "{} → {}".format(dates[0], dates[-1]) if dates else "EMPTY"
        print("  {:4} {:>5} bars  {}".format(ccy, n, span))
