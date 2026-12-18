#!/usr/bin/env python3
"""
Which vendor owns each stored price history.
============================================

A history file in data/prices/history/ has one owner, the vendor whose bars it holds:

- Yahoo, for every active Yahoo override in data/registries/data_source_overrides.json
  (provider "yahoo", applying to MarketStack or EODHD, with a Yahoo symbol) and for every
  corporate-action-route name in data/registries/corporate_action_route.json with a Yahoo
  symbol. `fetch_yahoo_overrides.py --history-overrides` writes exactly these.
- MarketStack, for every other name it can route.

Decided by Robert on 18 December 2026: an override owns its history whatever MarketStack's
own coverage, so the MarketStack refresh and backfill leave these names to the Yahoo pass,
and a file no longer mixes the two vendors' bars on every run. The refill and the rebuild
ask the owner first and the other vendor second, under their own checks.

The daily latest price is a separate path: fetch_yahoo_overrides.py --overrides writes the
override names' latest price after MarketStack's, so Yahoo's stands whenever Yahoo answers,
and MarketStack's serves only as that day's fallback in all_prices.json. Neither is written
into a history file by that path.

Reads two registry files and nothing else, so any writer can import it.
"""
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OVERRIDES = os.path.join(ROOT, "data", "registries", "data_source_overrides.json")
CA_ROUTE = os.path.join(ROOT, "data", "registries", "corporate_action_route.json")


def _load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def active_override(entry):
    """True for an override the Yahoo history pass writes (fetch_yahoo_overrides' own filter)."""
    if not isinstance(entry, dict) or entry.get("provider") == "skip":
        return False
    applies = entry.get("applies_to_vendors") or []
    return bool(entry.get("yahoo_symbol")) and ("marketstack" in applies or "eodhd" in applies)


def yahoo_owned(root=ROOT):
    """{ticker: yahoo_symbol} of every history Yahoo owns."""
    ov = _load(os.path.join(root, "data", "registries", "data_source_overrides.json"))
    route = _load(os.path.join(root, "data", "registries", "corporate_action_route.json")).get("tickers", {})
    out = {}
    for t, e in ov.items():
        if not t.startswith("_") and active_override(e):
            out[t] = e["yahoo_symbol"]
    for t, e in route.items():
        if t not in out and isinstance(e, dict) and e.get("yahoo_symbol"):
            out[t] = e["yahoo_symbol"]
    return out


def owner(ticker, root=ROOT):
    """"Yahoo" or "MarketStack": the vendor whose bars the ticker's history holds."""
    return "Yahoo" if ticker in yahoo_owned(root) else "MarketStack"
