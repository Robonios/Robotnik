#!/usr/bin/env python3
"""
Robotnik Bottleneck-Weighted Composite (v1.0 — Preliminary)
============================================================
A market-cap × bottleneck-multiplier weighted composite of public equities.
Pattern A multiplicative tilt:

    raw_weight_i = market_cap_i × multiplier(bottleneck_i)
    weight_i     = raw_weight_i / Σ raw_weight  (then 5% cap, redistributed)

Multipliers (v1.0 — analytical choice, NOT empirically derived):
    CRITICAL  4.0   sole-source, no viable substitute
    HIGH      2.5   costly substitute, multi-quarter switch
    MEDIUM    1.5   imperfect substitute, viable workaround
    LOW       1.0   commoditised, fungible
    UNRATED   1.0   no amplification (conservative default — 246 of 304)

5% cap is retained for parity with the mcap-weighted Composite (otherwise the
largest amplified mega-cap, e.g. NVDA × 2.5, would dominate the series and
drown out the broader bottleneck signal). The dampening this introduces is
disclosed in the methodology doc — see metrics_methodology.md.

⚠ HONESTY CAVEAT — directional signal only, not headline-publishable:
   Only 58 of 304 equities (~19%) carry a bottleneck rating, so this index
   reads as the rated-subset's concentration, NOT the universe's. It graduates
   to a headline metric only once rating coverage exceeds 80%.

Inputs:
    data/index/market_caps.json          — USD market caps
    data/prices/all_prices.json          — current quotes
    data/prices/history/*.json           — 5Y daily history
    data/markets/enrichment_data.json    — bottleneck ratings (rated subset)
    data/registries/entity_registry.json — excluded-status tags
    data/index/robotnik_index.json       — mcap-weighted Composite (for divergence)

Outputs:
    data/index/bottleneck_weighted_composite.json
    data/index/bottleneck_composite_divergence.log
    data/index/bottleneck_weighted_methodology.md  — version log appended here

Usage:
    python scripts/calculate_bottleneck_composite.py
"""

import json
import math
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX_DIR    = ROOT / "data" / "index"
HISTORY_DIR  = ROOT / "data" / "prices" / "history"
PRICES_PATH  = ROOT / "data" / "prices" / "all_prices.json"
MCAP_PATH    = INDEX_DIR / "market_caps.json"
ENRICHMENT_PATH = ROOT / "data" / "markets" / "enrichment_data.json"
REGISTRY_PATH   = ROOT / "data" / "registries" / "entity_registry.json"
# The index family's outputs: data/index, or the dry-run folder ROBOTNIK_INDEX_OUT
# that calculate_index.py also writes to (a relative path is taken from the repository
# root). Inputs are always read from the live tree.
OUT_DIR         = (ROOT / os.environ["ROBOTNIK_INDEX_OUT"]
                   if os.environ.get("ROBOTNIK_INDEX_OUT") else INDEX_DIR)
COMPOSITE_PATH  = OUT_DIR / "robotnik_index.json"
WEIGHTS_PATH    = OUT_DIR / "weights.json"

OUT_PATH        = OUT_DIR / "bottleneck_weighted_composite.json"
OUT_DIVERGENCE  = OUT_DIR / "bottleneck_composite_divergence.log"

BASE_VALUE      = 1000.0
NORMALISE_DATE  = "2025-03-31"
CAP_LIMIT       = 0.05
MIN_MARKET_CAP  = 10_000_000
MAX_LOAD_USD    = 10_000  # discard implausible KRW/JPY leakage at load time

BOTTLENECK_MULTIPLIERS = {
    "CRITICAL": 4.0,
    "HIGH":     2.5,
    "MEDIUM":   1.5,
    "LOW":      1.0,
    None:       1.0,  # unrated default — conservative no-tilt
}

# Divergence flag threshold: monthly average gap (bw - mcap) / mcap × 100
# beyond this magnitude is surfaced in the log. The 5% threshold mirrors the
# existing Composite-vs-subindices divergence guardrail in calculate_index.py.
DIVERGENCE_FLAG_PCT = 5.0

SECTOR_MAP = {
    "Semiconductor":      "Semiconductor",
    "Semiconductors":     "Semiconductor",
    "Cross-stack":        "Semiconductor",
    "Cross-Stack":        "Semiconductor",
    "Robotics":           "Robotics",
    "Space":              "Space",
    "Materials":          "Materials",
    "Materials & Inputs": "Materials",
    "Token":              "Token",
    "Tokens":             "Token",
}

# Reuse the EXACT chain-link + reorg logic from the standard index so the two
# composites are methodologically identical — the divergence is then tilt-only.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from calculate_index import backfill_index_chained, weight_regimes, REORG_EVENTS  # noqa: E402
from index_dates import (SUB_INDEX_FLOOR, trading_days, snapshot_data_date,  # noqa: E402
                         extend_axis_for_snapshot, sub_index_base,
                         last_bar_dates, pending_entries, unfinished_snapshot)
from history_gaps import calendar_code  # noqa: E402


def _selfcheck_chain(entities, weights, price_matrix, all_dates, base_date_str, prod_series):
    """Independent dense-array chain-link recompute — must match the
    backfill_index_chained output to <0.01. Gives the bottleneck composite its
    own Δ=0 verification (not just 'it ran'), same discipline as the standard
    index's reconstruction."""
    tickers = [e["ticker"] for e in entities]
    # weights: one dict, or [(start, dict)] regimes (admissions), chosen per date here
    # independently of backfill_index_chained.
    table = sorted(weights, key=lambda r: r[0] or "") if isinstance(weights, list) else [(None, weights)]

    def weights_on(d):
        chosen = table[0][1]
        for start, w_r in table:
            if start is None or start <= d:
                chosen = w_r
        return chosen
    ff = {}
    for t in tickers:
        arr, last = [], None
        for d in all_dates:
            p = price_matrix.get(d, {}).get(t)
            if p is not None and p > 0:
                last = p
            arr.append(last)
        ff[t] = arr
    raw, idx = [], 1.0
    for k, d in enumerate(all_dates):
        if k == 0:
            raw.append(idx); continue
        num = den = 0.0
        w_d = weights_on(d)
        for t in tickers:
            w = w_d.get(t, 0.0)
            if w <= 0:
                continue
            pp, pc = ff[t][k - 1], ff[t][k]
            if pp is not None and pc is not None and pp > 0:
                r = pc / pp
                if REORG_EVENTS.get(t) == d:
                    r = 0.0
                elif r > 5.0 or r < 0.2:
                    r = 1.0
                num += w * r; den += w
        idx *= (num / den) if den > 0 else 1.0
        raw.append(idx)
    raw2 = [{"date": d, "value": v} for d, v in zip(all_dates, raw) if d >= base_date_str]
    norm, _, _ = normalise_series(raw2)
    nm = {pt["date"]: pt["value"] for pt in norm}
    pm = {pt["date"]: pt["value"] for pt in prod_series}
    common = set(nm) & set(pm)
    worst = max((abs(nm[d] - pm[d]) for d in common), default=0.0)
    return (worst < 0.01 and not (set(nm) ^ set(pm))), worst


def load_json(path):
    with open(path) as f:
        return json.load(f)


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


def compute_capped_weights(raw_weights, cap=CAP_LIMIT):
    """Iterative 5% cap with proportional excess redistribution.

    Pattern lifted verbatim from calculate_index.py so the cap behaviour is
    identical to the mcap-weighted Composite — divergence then reflects only
    the bottleneck tilt, not different cap algorithms.
    """
    total = sum(raw_weights.values())
    if total <= 0:
        return {t: 0.0 for t in raw_weights}
    weights = {t: w / total for t, w in raw_weights.items()}
    for _ in range(50):
        capped = {t: w for t, w in weights.items() if w > cap}
        if not capped:
            break
        excess = sum(w - cap for w in capped.values())
        uncapped = {t: w for t, w in weights.items() if w <= cap}
        uc_total = sum(uncapped.values())
        if uc_total == 0:
            break
        for t in capped:
            weights[t] = cap
        for t in uncapped:
            weights[t] += excess * (uncapped[t] / uc_total)
    return weights


def load_all_history():
    price_matrix = defaultdict(dict)
    ticker_meta = {}
    files = list(HISTORY_DIR.glob("*.json"))
    print("  Loading {} history files…".format(len(files)))
    for f in files:
        try:
            data = json.loads(f.read_text())
            ticker = data.get("ticker", f.stem)
            ticker_meta[ticker] = {
                "name": data.get("name", ticker),
                "sector": SECTOR_MAP.get(data.get("sector", ""), data.get("sector", "Other")),
                "code": calendar_code(ticker, data),
            }
            for pt in data.get("series", []):
                d = pt.get("date")
                c = pt.get("close")
                if not (d and c is not None and c > 0):
                    continue
                if c > MAX_LOAD_USD:
                    continue
                price_matrix[d][ticker] = c
        except Exception:
            continue
    all_dates = sorted(price_matrix.keys())
    if all_dates:
        print("    Date range: {} -> {} ({} days)".format(
            all_dates[0], all_dates[-1], len(all_dates)))
    return price_matrix, ticker_meta, all_dates


def backfill_index(weights, price_matrix, all_dates, base_date_str):
    base_prices = price_matrix.get(base_date_str, {})
    if not base_prices:
        for d in all_dates:
            if d >= base_date_str:
                base_prices = price_matrix[d]
                base_date_str = d
                break
    last_known = {}
    series = []
    for d in all_dates:
        for t, p in price_matrix.get(d, {}).items():
            last_known[t] = p
        if d < base_date_str:
            continue
        weighted_return = 0.0
        active_weight = 0.0
        for t, w in weights.items():
            p_now = last_known.get(t)
            p_base = base_prices.get(t)
            if p_now is not None and p_base is not None and p_base > 0:
                weighted_return += w * (p_now / p_base)
                active_weight += w
        if active_weight > 0:
            value = BASE_VALUE * (weighted_return / active_weight)
        else:
            value = series[-1]["value"] if series else BASE_VALUE
        series.append({"date": d, "value": round(value, 2)})
    return series, base_date_str, base_prices


def normalise_series(series, target_date=NORMALISE_DATE, target_value=BASE_VALUE):
    if not series:
        return series, target_date, 1.0
    raw = None
    actual = None
    for pt in series:
        if pt["date"] == target_date:
            raw = pt["value"]
            actual = target_date
            break
        if pt["date"] > target_date and raw is None:
            raw = pt["value"]
            actual = pt["date"]
            break
        raw = pt["value"]
        actual = pt["date"]
    if raw is None or raw == 0:
        return series, target_date, 1.0
    factor = target_value / raw
    return [{"date": pt["date"], "value": round(pt["value"] * factor, 2)} for pt in series], actual, factor


def compute_divergence(bw_series, mcap_series, flag_threshold=DIVERGENCE_FLAG_PCT):
    """Per-day divergence + monthly-rollup flag log.

    Returns (per_day_list, flag_log_lines).
    per_day = [{date, bw_value, mcap_value, divergence_pct}]
    Monthly rollup averages the per-day divergence and surfaces months where
    |avg| >= flag_threshold.
    """
    mcap_by_date = {pt["date"]: pt["value"] for pt in mcap_series}
    by_month = defaultdict(list)
    per_day = []
    for pt in bw_series:
        d = pt["date"]
        m_val = mcap_by_date.get(d)
        if m_val is None or m_val <= 0:
            continue
        diff_pct = (pt["value"] - m_val) / m_val * 100.0
        per_day.append({
            "date": d,
            "bw": pt["value"],
            "mcap": m_val,
            "divergence_pct": round(diff_pct, 3),
        })
        by_month[d[:7]].append(diff_pct)

    flag_lines = []
    flag_lines.append("# Bottleneck-Weighted vs Market-Cap Composite — Monthly Divergence")
    flag_lines.append("# Flagged: |monthly average divergence pct| >= {}%".format(flag_threshold))
    flag_lines.append("# Negative = bottleneck-weighted UNDERPERFORMS mcap composite")
    flag_lines.append("# Positive = bottleneck-weighted OUTPERFORMS mcap composite")
    flag_lines.append("")
    flag_lines.append("month     avg_div_pct  n_days  flagged")
    flag_lines.append("-" * 42)
    for m, vals in sorted(by_month.items()):
        avg = sum(vals) / len(vals)
        flagged = "Y" if abs(avg) >= flag_threshold else " "
        flag_lines.append("{:7s}   {:+10.3f}%   {:>4d}    {}".format(m, avg, len(vals), flagged))

    return per_day, flag_lines


def main():
    print("=" * 60)
    print("ROBOTNIK BOTTLENECK-WEIGHTED COMPOSITE (v1.0)")
    print("=" * 60)

    mcap_data = load_json(MCAP_PATH)
    prices_data = load_json(PRICES_PATH)
    enrichment = load_json(ENRICHMENT_PATH)
    registry = load_json(REGISTRY_PATH)
    composite = load_json(COMPOSITE_PATH)

    entities = mcap_data["market_caps"]
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    prices_by_ticker = {p["ticker"]: p["price"] for p in prices_data["prices"]
                        if p.get("price") is not None}

    for e in entities:
        e["sector"] = SECTOR_MAP.get(e.get("sector", ""), e.get("sector", "Other"))

    excluded = {k for k, v in registry.items()
                if isinstance(v, dict) and v.get("status") in ("excluded", "data_quarantine")}
    # Identity and lifecycle, as calculate_index.py resolves them: a market-cap ticker
    # maps to its registry entity through public_ticker (identity for native-public
    # names), and only lifecycle_status "public" is eligible. Without this gate a listed
    # company still held as pre-IPO (SpaceX, Unitree) would enter this index but not the
    # standard one.
    pubtkr2eid = {v.get("public_ticker"): k for k, v in registry.items()
                  if isinstance(v, dict) and v.get("public_ticker")}
    lifecycle = {k: v.get("lifecycle_status") for k, v in registry.items() if isinstance(v, dict)}

    def _eid(t):
        return pubtkr2eid.get(t, t)

    def rating_of(t):
        """The enrichment record for a market-cap ticker: keyed by ticker, or by the
        registry id for a company that kept its id through a listing."""
        for key in (t, _eid(t)):
            if isinstance(enrichment.get(key), dict):
                return enrichment[key]
        return {}

    # Token isolation: tokens are a legacy content/research watchlist and must
    # NEVER enter any equity aggregation. Primary isolation is type=="token"
    # (robust to sector mis-tagging); sector=="Token" kept as belt-and-suspenders.
    token_tickers = {k for k, v in registry.items()
                     if isinstance(v, dict)
                     and (v.get("type") == "token" or v.get("sector") in ("Token", "Tokens"))}

    # Eligible universe: same gate as mcap composite (mcap ≥ $10M, has price,
    # not excluded, not a token). That parity is essential — divergence
    # must reflect only the tilt, not differing universes.
    eligible = [e for e in entities
                if e["market_cap_usd"] >= MIN_MARKET_CAP
                and e["ticker"] in prices_by_ticker
                and _eid(e["ticker"]) not in excluded
                and e.get("status") not in ("excluded", "data_quarantine")
                and _eid(e["ticker"]) not in token_tickers
                and e.get("sector") != "Token"
                and lifecycle.get(_eid(e["ticker"])) == "public"]

    # History first: a company admitted ahead of its entry date, with no bar on or
    # after the date yet, stays out of this run (index_dates.pending_entries, ==
    # standard index), so the universe still matches weights.json below.
    price_matrix, ticker_meta, all_dates = load_all_history()
    entry = {}
    for e in eligible:
        rv = registry.get(_eid(e["ticker"]))
        start = rv.get("index_entry_date") if isinstance(rv, dict) else None
        if start:
            entry[e["ticker"]] = str(start)
    pending = pending_entries(entry, last_bar_dates(price_matrix))
    if pending:
        eligible = [e for e in eligible if e["ticker"] not in pending]
        print("  Admitted ahead of entry, not yet in the index: {}".format(", ".join(
            "{} from {}".format(t, d) for t, d in sorted(pending.items()))))

    # Parity guard (publish-blocking): this index holds exactly the standard index's
    # constituents, which calculate_index.py has just written to weights.json.
    try:
        standard = {w["ticker"] for w in load_json(WEIGHTS_PATH)["weights"]}
    except Exception as exc:
        print("  ERROR: cannot read {} for the parity check: {}".format(WEIGHTS_PATH, exc),
              file=sys.stderr)
        sys.exit(1)
    mine = {e["ticker"] for e in eligible}
    if mine != standard:
        print("  ERROR: universe parity violation: only here {}; only in the standard index {}".format(
            sorted(mine - standard)[:10], sorted(standard - mine)[:10]), file=sys.stderr)
        sys.exit(1)

    # Route sector by REGISTRY (== index, pure-registry): cosmetic here (the bottleneck
    # basket is a single chain, not sub-index-routed) but keeps the family labels aligned.
    for e in eligible:
        tk = e["ticker"]
        rv = registry.get(_eid(tk))
        rs = rv.get("sector") if isinstance(rv, dict) else None
        if rs:
            e["sector"] = SECTOR_MAP.get(rs, rs)

    print("  Eligible universe: {}".format(len(eligible)))

    # ── apply bottleneck multipliers ──
    raw_weights = {}
    bn_distribution = defaultdict(int)
    for e in eligible:
        ticker = e["ticker"]
        rated = rating_of(ticker)
        bn = rated.get("bottleneck_risk")
        m = BOTTLENECK_MULTIPLIERS.get(bn, 1.0)
        raw_weights[ticker] = e["market_cap_usd"] * m
        bn_distribution[bn or "UNRATED"] += 1

    print("  Bottleneck distribution in eligible universe:")
    for bn in ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNRATED"):
        n = bn_distribution.get(bn, 0)
        pct = n / len(eligible) * 100 if eligible else 0
        mult = BOTTLENECK_MULTIPLIERS.get(bn if bn != "UNRATED" else None, 1.0)
        print("    {:8s}  ×{:.1f}   {:>4d}  ({:5.1f}%)".format(bn, mult, n, pct))

    # ── capped weights: bottleneck tilt AND mcap baseline. SAME universe,
    #    SAME chain-linked methodology — the only difference is the weighting,
    #    so the divergence between them is TILT-ONLY (the old comparison to the
    #    Option-A composite conflated structure with tilt and is dropped). ──
    weights = compute_capped_weights(raw_weights)                       # bottleneck-tilted
    mcap_weights = compute_capped_weights({e["ticker"]: e["market_cap_usd"] for e in eligible})

    # ── shared date-axis (index_dates: == standard index); history loaded above ──
    # Admissions (registry index_entry_date, == standard index): an admitted company
    # counts from its entry date only, so it enters this chain at its first price on
    # or after that date.
    admitted = {}
    for e in eligible:
        rv = registry.get(_eid(e["ticker"]))
        start = rv.get("index_entry_date") if isinstance(rv, dict) else None
        if start:
            admitted[e["ticker"]] = str(start)
    for d, day in price_matrix.items():
        for t, start in admitted.items():
            if d < start:
                day.pop(t, None)
    elig_tk = {e["ticker"] for e in eligible}
    _traded = lambda t, d: t in price_matrix.get(d, {})
    all_dates = trading_days(all_dates, elig_tk, _traded)

    # ── injection gating (shared guard): a snapshot date joins the axis only if
    #    genuinely new — a quorum-filtered thin/partial session stays gated. This
    #    is exactly where the bottleneck used to diverge (its `data_date not in
    #    all_dates` re-admitted the thin 2026-06-08 session); it now inherits the
    #    index's correct `not in price_matrix` guard by sharing the module. ──
    # A snapshot price of a session not yet closed sets no snapshot date and is not injected
    # (index_dates.unfinished_snapshot), as in the standard index.
    late = unfinished_snapshot(
        prices_data["prices"],
        {tk: (ticker_meta.get(tk) or {}).get("code") or calendar_code(tk, {})
         for tk in {p.get("ticker") for p in prices_data["prices"] if p.get("ticker")}})
    data_date = snapshot_data_date(
        ((p.get("ticker"), str(p.get("date"))[:10]) for p in prices_data["prices"]
         if p.get("price") is not None and p.get("date") and p.get("ticker") not in late),
        elig_tk, today_str)
    inject_date = extend_axis_for_snapshot(all_dates, price_matrix, data_date)
    if inject_date:
        for t, p in prices_by_ticker.items():
            if t not in late and p is not None and 0 < p <= 5000 and not (
                    t in admitted and inject_date < admitted[t]):
                price_matrix[inject_date][t] = p

    # ── base date (shared fixed floor == standard) ──
    base_date_str = sub_index_base(all_dates, elig_tk, _traded)
    print("  Base date: {} | trading days: {}".format(base_date_str, len(all_dates)))

    # ── chain-linked backfill (== standard), emit from base, normalise ──
    def _chain(wts):
        raw = backfill_index_chained(eligible, wts, price_matrix, all_dates)
        raw = [pt for pt in raw if pt["date"] >= base_date_str]
        s, _, _ = normalise_series(raw)
        return s
    # Admissions: before an entry date the weights are computed as if the company
    # were absent, as in the standard index (weight_regimes).
    if admitted:
        chain_weights = weight_regimes(eligible, admitted, lambda ents: compute_capped_weights(
            {e["ticker"]: raw_weights[e["ticker"]] for e in ents}))
        chain_mcap_weights = weight_regimes(eligible, admitted, lambda ents: compute_capped_weights(
            {e["ticker"]: e["market_cap_usd"] for e in ents}))
    else:
        chain_weights, chain_mcap_weights = weights, mcap_weights
    series = _chain(chain_weights)            # bottleneck-tilted
    mcap_series = _chain(chain_mcap_weights)  # mcap baseline single-basket (tilt-only reference)
    if not series:
        print("  ERROR: empty series produced", file=sys.stderr); sys.exit(1)
    last_value = series[-1]["value"]
    print("  Last value (bottleneck): {} ({})".format(last_value, series[-1]["date"]))
    print("  Last value (mcap basis): {} ({})".format(mcap_series[-1]["value"], mcap_series[-1]["date"]))

    # ── self-check: independent dense-array recompute must match (Δ=0) ──
    ok, worst = _selfcheck_chain(eligible, chain_weights, price_matrix, all_dates, base_date_str, series)
    print("  Self-check (independent recompute): {} (max|Δ|={:.4f})".format("MATCH" if ok else "DRIFT", worst))
    if not ok:
        print("  ERROR: bottleneck self-check FAILED — aborting", file=sys.stderr); sys.exit(1)

    # ── divergence vs the mcap-weighted SINGLE BASKET (tilt-only) ──
    per_day_div, flag_lines = compute_divergence(series, mcap_series)
    flagged_months = [l for l in flag_lines if l.endswith("Y")]
    print("  Divergence vs mcap composite: {} months flagged (|avg| >= {}%)".format(
        len(flagged_months), DIVERGENCE_FLAG_PCT))

    # ── output ──
    # market_cap_usd omitted from published output (ToS: no raw vendor mcap on the
    # served tree); mcap is still used to compute the tilted weights above.
    weights_for_output = sorted(
        [{"ticker": t,
          "name": next((e["name"] for e in eligible if e["ticker"] == t), t),
          "sector": next((e["sector"] for e in eligible if e["ticker"] == t), None),
          "bottleneck_risk": rating_of(t).get("bottleneck_risk"),
          "multiplier": BOTTLENECK_MULTIPLIERS.get(rating_of(t).get("bottleneck_risk"), 1.0),
          "weight_pct": round(w * 100, 4)}
         for t, w in weights.items()],
        key=lambda x: x["weight_pct"], reverse=True
    )

    output = {
        "name": "Robotnik Bottleneck-Weighted Composite",
        "version": "1.0",
        "status": "preliminary — directional signal only, not headline-publishable",
        "base_date": NORMALISE_DATE,
        "base_value": BASE_VALUE,
        "current_value": last_value,
        "current_date": series[-1]["date"],
        "entity_count": len(eligible),
        "rated_entity_count": sum(1 for e in eligible if rating_of(e["ticker"]).get("bottleneck_risk")),
        "rating_coverage_pct": round(
            sum(1 for e in eligible if rating_of(e["ticker"]).get("bottleneck_risk"))
            / len(eligible) * 100, 1
        ),
        "headline_publishable_threshold_pct": 80,
        "bottleneck_multipliers": BOTTLENECK_MULTIPLIERS,
        "method": "Pattern A multiplicative tilt: weight_i = mcap_i × multiplier(bottleneck_i), then 5% cap with proportional excess redistribution",
        "weights": weights_for_output[:50],   # top 50 only — full set is large
        "weight_count_total": len(weights_for_output),
        "series": series,
        "divergence_vs_mcap_composite": {
            "monthly_flag_threshold_pct": DIVERGENCE_FLAG_PCT,
            "months_flagged": len(flagged_months),
            "per_day_sample": per_day_div[-30:] if len(per_day_div) >= 30 else per_day_div,
        },
        "calculated_at": datetime.now(timezone.utc).isoformat(),
    }
    save_json(OUT_PATH, output)

    with open(OUT_DIVERGENCE, "w") as f:
        f.write("\n".join(flag_lines) + "\n")

    for out in (OUT_PATH, OUT_DIVERGENCE):
        shown = out.relative_to(ROOT) if out.is_relative_to(ROOT) else out
        print("  Output: {}".format(shown))

    # ── top 5 weights, top 5 bottleneck winners ──
    print("\n  Top 5 weights overall:")
    for w in weights_for_output[:5]:
        print("    {:8s} {:6.2f}%   ×{:.1f}   {}".format(
            w["ticker"], w["weight_pct"], w["multiplier"], w["name"]))

    crit_high = [w for w in weights_for_output
                 if w["bottleneck_risk"] in ("CRITICAL", "HIGH")]
    if crit_high:
        crit_high.sort(key=lambda x: x["weight_pct"], reverse=True)
        print("\n  Top Critical/High weighted constituents:")
        for w in crit_high[:5]:
            print("    {:8s} {:6.2f}%   ×{:.1f}   {} ({})".format(
                w["ticker"], w["weight_pct"], w["multiplier"], w["name"], w["bottleneck_risk"]))

    print("=" * 60)


if __name__ == "__main__":
    main()
