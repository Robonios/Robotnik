#!/usr/bin/env python3
"""
Reference-rate FX fetcher for the price pipeline.
=================================================
Every listing priced in another currency is converted to US dollars at a daily
REFERENCE rate, as the Public Equities methodology states. The sources, in order:

  1. European Central Bank euro reference rates (published about 16:00 CET for the
     14:15 CET concertation). Free, key-less, reachable from CI. Covers every
     currency the universe needs except TWD.
  2. TWD only: the New Taiwan dollar / US dollar interbank closing rate (Taipei
     Foreign Exchange Inc.), published by Taiwan's central bank each business day
     between 16:00 and 17:00 Taipei under Taiwan's Open Government Data Licence.
     It is the official close of the market the Taiwanese listings trade in.
  3. Backup for any currency the above miss: Federal Reserve H.10 noon buying rates
     in New York, via FRED's key-less CSV (published weekly, so they lag).
  4. Last resort: Yahoo `<CCY>USD=X`, keyed by the EXCHANGE-LOCAL date. Yahoo stamps
     currency bars at London midnight; keying them by the UTC date, as this pipeline
     did until November 2026, moved every summer-time rate to the previous day.

Mechanics: ECB publishes foreign units per 1 EUR; the pipeline wants USD per 1 unit:
    USD per 1 FOREIGN = (USD per EUR) / (FOREIGN per EUR)
The Taipei and H.10 rates are quoted as units per USD and inverted.

Interface (unchanged, so it swaps in at every FX injection site):
    fetch_fx_daily("JPYUSD=X", output_size="compact"|"1y"|"5y")
      -> {"currency": "JPY", "series": {"YYYY-MM-DD": {"close": <usd_per_unit>}},
          "source": "ECB" | "CBC" | "H.10" | "Yahoo"}

Stdlib only (urllib, csv, json, xml.etree), consistent with the rest of the price layer.
"""
import csv
import io
import json
import sys
import urllib.request
import xml.etree.ElementTree as ET

# ECB euro reference rates. 90d file = recent tail (daily refresh / "compact");
# the full hist file (since 1999) backs "1y"/"5y" backfills.
ECB_90D  = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml"
ECB_HIST = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.xml"
_NS = {"g": "http://www.gesmes.org/xml/2002-08-01",
       "e": "http://www.ecb.int/vocabulary/2002-08-01/eurofxref"}

# Taiwan's central bank: daily NTD/USD interbank closing rate, full history since 2008,
# as [{"日期": "YYYYMMDD", "NTD_USD": "32.935"}, ...].
CBC_TWD_DAY = "https://cpx.cbc.gov.tw/api/OpenData/FTDOpenData_Day"

# FRED's key-less CSV of the Federal Reserve H.10 series, quoted per USD unless noted.
FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={}"
H10_SERIES = {  # ccy -> (FRED id, quoted as units per USD)
    "TWD": ("DEXTAUS", True), "JPY": ("DEXJPUS", True), "KRW": ("DEXKOUS", True),
    "CNY": ("DEXCHUS", True), "HKD": ("DEXHKUS", True), "CHF": ("DEXSZUS", True),
    "SEK": ("DEXSDUS", True), "NOK": ("DEXNOUS", True), "CAD": ("DEXCAUS", True),
    "INR": ("DEXINUS", True), "MYR": ("DEXMAUS", True),
    "EUR": ("DEXUSEU", False), "GBP": ("DEXUSUK", False), "AUD": ("DEXUSAL", False),
}

_ECB_CACHE = {}   # size-key ("90d"|"hist") -> {ccy: {date: usd_per_unit}}
_CBC_CACHE = {}
_H10_CACHE = {}


def _get(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "Robotniks/1.0 (robotniks.com, data@robotniks.com)"})
    return urllib.request.urlopen(req, timeout=timeout).read()


def _ecb_url(output_size):
    return ECB_90D if output_size in ("compact", "90d", None) else ECB_HIST


def _fetch_ecb_table(output_size):
    """Parse an ECB reference-rate file into {ccy: {date: USD-per-1-unit}}.

    Memoised per file so a refresh downloads each file once. EUR is included with
    USD-per-EUR (the published USD line). Raises on network or parse failure.
    """
    key = "90d" if output_size in ("compact", "90d", None) else "hist"
    if key in _ECB_CACHE:
        return _ECB_CACHE[key]
    root = ET.fromstring(_get(_ecb_url(output_size), timeout=30))
    table = {}
    for daycube in root.findall(".//e:Cube/e:Cube[@time]", _NS):
        date = daycube.get("time")
        row = {}
        for c in daycube.findall("e:Cube", _NS):
            try:
                row[c.get("currency")] = float(c.get("rate"))
            except (TypeError, ValueError):
                continue
        usd_per_eur = row.get("USD")
        if not usd_per_eur:
            continue
        table.setdefault("EUR", {})[date] = usd_per_eur          # USD per 1 EUR
        for ccy, per_eur in row.items():
            if per_eur:
                table.setdefault(ccy, {})[date] = usd_per_eur / per_eur
    _ECB_CACHE[key] = table
    return table


def _ecb_series(ccy, output_size):
    """{date: USD per 1 unit} from the ECB, or None if the ECB does not publish `ccy`."""
    dates = _fetch_ecb_table(output_size).get(ccy)
    return dict(dates) if dates else None


def cbc_twd_series():
    """{date: USD per 1 TWD} from Taiwan's central bank (Taipei interbank close)."""
    if "TWD" in _CBC_CACHE:
        return _CBC_CACHE["TWD"]
    rows = json.loads(_get(CBC_TWD_DAY).decode("utf-8-sig"))
    out = {}
    for r in rows:
        d = str(r.get("日期") or "")
        try:
            v = float(r.get("NTD_USD"))
        except (TypeError, ValueError):
            continue
        if len(d) == 8 and v > 0:
            out["{}-{}-{}".format(d[:4], d[4:6], d[6:])] = 1.0 / v
    if not out:
        raise ValueError("Taiwan central bank series empty")
    _CBC_CACHE["TWD"] = out
    return out


def h10_series(ccy):
    """{date: USD per 1 unit} from the Federal Reserve H.10 via FRED, or None."""
    if ccy not in H10_SERIES:
        return None
    if ccy in _H10_CACHE:
        return _H10_CACHE[ccy]
    sid, per_usd = H10_SERIES[ccy]
    out = {}
    for row in csv.DictReader(io.StringIO(_get(FRED_CSV.format(sid)).decode())):
        d = row.get("observation_date") or row.get("DATE")
        try:
            v = float(row.get(sid))
        except (TypeError, ValueError):
            continue          # FRED writes "." for a holiday
        if d and v > 0:
            out[d] = (1.0 / v) if per_usd else v
    _H10_CACHE[ccy] = out
    return out


def _wrap(ccy, rates, source):
    return {"currency": ccy, "series": {d: {"close": r} for d, r in rates.items()},
            "source": source}


def fetch_fx_daily(symbol, output_size="compact"):
    """Reference-rate FX, USD per 1 unit, in the order the module docstring gives.

    `symbol` is the pipeline's `<CCY>USD=X` form. Each source failure is reported on
    stderr and the next source is tried, so behaviour never regresses below Yahoo.
    """
    ccy = symbol.split("USD=X", 1)[0] if "USD=X" in symbol else symbol
    if ccy and ccy != "USD":
        try:
            s = _ecb_series(ccy, output_size)
            if s:
                return _wrap(ccy, s, "ECB")
        except Exception as e:
            sys.stderr.write("[fetch_fx] ECB failed for {} ({})\n".format(ccy, str(e)[:80]))
        if ccy == "TWD":
            try:
                return _wrap(ccy, cbc_twd_series(), "CBC")
            except Exception as e:
                sys.stderr.write("[fetch_fx] Taiwan central bank failed ({})\n".format(str(e)[:80]))
        try:
            s = h10_series(ccy)
            if s:
                return _wrap(ccy, s, "H.10")
        except Exception as e:
            sys.stderr.write("[fetch_fx] H.10 failed for {} ({})\n".format(ccy, str(e)[:80]))
    # Last resort, keyed by the exchange-local date (London for currency bars).
    from fetch_yahoo import fetch_yahoo_daily
    sys.stderr.write("[fetch_fx] WARN: {} falls back to Yahoo, which is not a reference "
                     "rate\n".format(symbol))
    d = fetch_yahoo_daily(symbol, output_size=output_size, local_dates=True)
    d["source"] = "Yahoo"
    return d


if __name__ == "__main__":
    # Self-test: the source each currency resolves to, and its latest date.
    for sym in ["JPYUSD=X", "EURUSD=X", "GBPUSD=X", "KRWUSD=X", "ILSUSD=X", "TWDUSD=X"]:
        d = fetch_fx_daily(sym, output_size="compact")
        ser = d.get("series") or {}
        latest = max(ser) if ser else None
        print("{:10} source={:6} n={:>5}  latest {}".format(sym, d.get("source"), len(ser), latest))
