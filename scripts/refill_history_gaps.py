#!/usr/bin/env python3
"""
Refill the missing sessions of the stored price history (scripts/history_gaps.py lists them).

For each hole that is due (never tried, or last tried 7 or more days ago), newest first and
index members before other names, the member's own route is asked again (MarketStack, or Yahoo
for the names the pipeline routes there), then Yahoo under the symbol the pipeline's own mapper
gives the name, as the parity guard does. Each hole is fetched with its neighbours: the member's
missing sessions within 10 days of one another form one window of 31 days at most, padded by 10
days either side, so one call covers them all. Yahoo is fetched once per member per run.

The fetched bars are put on the stored history's basis before anything is added: the median
ratio of stored to fetched close on the days both hold in the padded window scales them, and
the ratios must agree within 0.5% on at least two days, or the window is skipped and recorded.
The basis is set on native closes wherever both sides carry them on at least half the common
days, so a stored bar converted at another day's rate can't block a refill; a skipped window is
diagnosed (dated a session off, a step inside the window, or disagreement) and counted by kind.
Only missing sessions are added; no stored bar is ever replaced. Each added bar carries
`_source` ("refill:MarketStack" or "refill:Yahoo") and its native close, so the reference-rate
conversion (convert_history_fx.py) covers it.

A session the history's owner (history_owner.py) lacks within its refresh window is filled from
the other vendor the same run, on the basis above, and marked `_provisional`: the owner's own
refresh replaces the bar by date once it delivers the session (Yahoo's last daily bar is often
still null at the nightly fetch, so a Yahoo-owned history lacked its latest session for a day;
KLAC's 22 December 2026 in the SMH fund basket). For a corporate-action-route name MarketStack is
the other vendor only within that window: its adjustments are wrong across the corporate action,
and the basis check refuses a window with a step inside it.

Budgets per run: MS_BUDGET MarketStack calls and YAHOO_BUDGET Yahoo calls; holes left over
wait for the next run. The register (data/prices/history/_register/gaps.json) records each
hole's tries, last try and outcome; a hole no source has is retried weekly, so the same hole
doesn't spend calls every day.

The public pipeline applies the refill only when data/registries/history_refill.json says so:
a filled bar changes the history the Public Equities index is rebuilt from, so the published
series moves on the days filled. Until then this runs as the census alone (no vendor calls).
The preview, which publishes no index, passes --apply.

Output: counts, tickers and dates only. Never a price.

Usage (from the repository root, or from a checkout of it with --history):
    python scripts/refill_history_gaps.py --policy data/registries/history_refill.json
    python scripts/refill_history_gaps.py --apply [--history DIR]
    python scripts/refill_history_gaps.py --apply --ranges 2026-06-08:2026-06-12,...   # manual override
"""
import argparse
import json
import re
import statistics
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import history_gaps as hg  # noqa: E402

MS_BUDGET = 600
YAHOO_BUDGET = 1500
PAD_DAYS = 10
CLUSTER_DAYS = 10
MAX_WINDOW_DAYS = 31
MIN_OVERLAP = 2
BASIS_TOL = 0.005
MAX_RANGES = 10
PROVISIONAL_DAYS = 45   # the owner's refresh window: MarketStack's 45 days (Yahoo's compact range is 100)
STRAY_LIMIT = 2     # stored bars on closed days in a padded window: a date-keying fault, not refilled
PRICE_FIELDS = ("open", "high", "low", "close")


def parse_ranges(text, today):
    """[(start, end)] from "YYYY-MM-DD:YYYY-MM-DD[,...]"; raises ValueError on anything else."""
    out = []
    for part in [p.strip() for p in (text or "").split(",") if p.strip()]:
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2}):(\d{4}-\d{2}-\d{2})", part)
        if not m:
            raise ValueError("range {!r} is not YYYY-MM-DD:YYYY-MM-DD".format(part))
        a, b = date.fromisoformat(m.group(1)), date.fromisoformat(m.group(2))
        if a > b or b > today or (b - a).days + 1 > MAX_WINDOW_DAYS:
            raise ValueError("range {} must run forwards, end by today and span at most {} days".format(
                part, MAX_WINDOW_DAYS))
        out.append((a, b))
    if not out or len(out) > MAX_RANGES:
        raise ValueError("give 1 to {} ranges".format(MAX_RANGES))
    return out


def windows(dates):
    """Group a member's missing sessions (sorted ISO) into windows: a session joins the window
    when it lies within CLUSTER_DAYS of the previous one and keeps the window within
    MAX_WINDOW_DAYS. [(start ISO, end ISO, [dates])]."""
    out = []
    for d in sorted(dates):
        dd = date.fromisoformat(d)
        if out:
            s, e, ds = out[-1]
            if (dd - date.fromisoformat(e)).days <= CLUSTER_DAYS and \
                    (dd - date.fromisoformat(s)).days + 1 <= MAX_WINDOW_DAYS:
                out[-1] = (s, d, ds + [d])
                continue
        out.append((d, d, [d]))
    return out


def plan(gaps, reg, members, today, ranges=None):
    """The windows to try this run, in order: index members first, then newest first.
    gaps: {ticker: [ISO dates]}. With ranges (the manual override), every hole inside them is
    due whatever its last try. [(ticker, start, end, [dates])]."""
    out = []
    for t, ds in gaps.items():
        entries = reg.get("gaps", {}).get(t, {})
        if ranges:
            want = [d for d in ds if any(a.isoformat() <= d <= b.isoformat() for a, b in ranges)]
        else:
            want = [d for d in ds if hg.due(entries.get(d) or {}, today)]
        for s, e, w in windows(want):
            out.append((t, s, e, w))
    out.sort(key=lambda x: (x[0] not in members, -date.fromisoformat(x[2]).toordinal(), x[0]))
    return out


def _ratio(stored, fetched, field, days):
    rs = []
    for d in days:
        a, b = stored[d].get(field), fetched[d].get(field)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and a > 0 and b > 0:
            rs.append(a / b)
    return rs


def _num(v):
    return isinstance(v, (int, float)) and v > 0


def _worst(rs):
    k = statistics.median(rs)
    return k, max(abs(r / k - 1) for r in rs)


def _diagnose(stored, got, field, days):
    """Why a window's stored and fetched closes disagree (each test at BASIS_TOL, never looser):
    "offset" when the fetched bars match the stored ones a session earlier or later (a dating
    fault in one of the two series), "step" when the ratios hold two levels either side of one
    date (a corporate action, or a stored seam, inside the window), else "noise"."""
    gd = sorted(got)
    pos = {d: i for i, d in enumerate(gd)}
    for lag in (-1, 1):
        rs = []
        for d in days:
            j = pos[d] + lag
            if 0 <= j < len(gd):
                a, b = stored[d].get(field), got[gd[j]].get(field)
                if _num(a) and _num(b):
                    rs.append(a / b)
        if len(rs) >= max(MIN_OVERLAP, len(days) // 2) and _worst(rs)[1] <= BASIS_TOL:
            return "offset", lag
    rs = [(d, stored[d][field] / got[d][field]) for d in days
          if _num(stored[d].get(field)) and _num(got[d].get(field))]
    for i in range(MIN_OVERLAP, len(rs) - MIN_OVERLAP + 1):
        lo, hi = [r for _, r in rs[:i]], [r for _, r in rs[i:]]
        k1, w1 = _worst(lo)
        k2, w2 = _worst(hi)
        if w1 <= BASIS_TOL and w2 <= BASIS_TOL and abs(k2 / k1 - 1) > BASIS_TOL:
            return "step", rs[i][0]
    return "noise", None


def merge(series, fetched, want, source, skip=(), provisional_from=None):
    """(new series, dates added, status). series: the stored rows; fetched: the source's rows
    in USD with native_close over the padded window; want: the missing ISO dates. status is
    "ok", "nothing" (the source has none of them) or why the window is skipped. skip: days the
    source is listed as wrong on at this history (vendor_defects.json): its bars there neither
    set the basis nor fill a hole. provisional_from: an ISO date when the source isn't the
    history's owner; a bar added on or after it is marked `_provisional`, for the owner's refresh
    to replace once it delivers the session.

    The basis is set in the listing's own currency wherever it can be: on the common days whose
    stored and fetched bars both carry a native close, when they are at least half the common
    days (and MIN_OVERLAP). A stored bar converted at another day's rate (a store not yet
    re-derived at the reference rates), or one that lacks a native close, then can't block a
    refill the prices themselves agree on. Only when native closes are too few do US dollar
    closes decide. The tolerance is the same either way."""
    stored = {str(r["date"])[:10]: r for r in series if r.get("date")}
    got = {str(r["date"])[:10]: r for r in fetched
           if r.get("date") and isinstance(r.get("close"), (int, float)) and r["close"] > 0
           and str(r["date"])[:10] not in skip}
    add = [d for d in want if d in got and d not in stored]
    if not add:
        return series, [], "nothing"
    overlap = sorted(d for d in set(stored) & set(got) if _num(stored[d].get("close")))
    ratios = _ratio(stored, got, "close", overlap)
    if len(ratios) < MIN_OVERLAP:
        return series, [], "fewer than {} days in common to set the basis".format(MIN_OVERLAP)
    k = statistics.median(ratios)
    ndays = [d for d in overlap if _num(stored[d].get("native_close")) and _num(got[d].get("native_close"))]
    native = len(ndays) >= max(MIN_OVERLAP, (len(overlap) + 1) // 2)
    kn = statistics.median(_ratio(stored, got, "native_close", ndays)) if len(ndays) >= MIN_OVERLAP else None
    field, days = ("native_close", ndays) if native else ("close", overlap)
    kk, worst = _worst(_ratio(stored, got, field, days))
    if worst > BASIS_TOL:
        kind, at = _diagnose(stored, got, field, days)
        what = "native" if native else "US dollar"
        if kind == "offset":
            return series, [], ("{} closes match the stored ones only a session {} (a dating fault in one "
                                "of the two; not filled)").format(
                                    what, "earlier" if at < 0 else "later")
        if kind == "step":
            return series, [], ("{} closes step by more than {:.1%} against the stored ones on {} (a "
                                "corporate action or a stored seam inside the window; not filled)").format(
                                    what, BASIS_TOL, at)
        return series, [], ("stored and fetched bars disagree by more than {:.1%} around the hole "
                            "({} closes, up to {:.1%}{})").format(
            BASIS_TOL, what, worst,
            "" if native else "; native closes on {} of {} common days".format(len(ndays), len(overlap)))
    # On a native basis the fetched US dollar bars (at the reference rates) are scaled by the
    # native factor; on a US dollar basis by the US dollar factor, as before.
    scale = kn if native else k
    for d in add:
        src = got[d]
        row = {"date": d}
        for f in PRICE_FIELDS:
            v = src.get(f)
            row[f] = v * scale if isinstance(v, (int, float)) else None
        row["volume"] = src.get("volume")
        if kn is not None and _num(src.get("native_close")):
            row["native_close"] = src["native_close"] * kn
        row["_source"] = "refill:" + source
        if provisional_from and d >= provisional_from:
            row["_provisional"] = True
        stored[d] = row
    return [stored[d] for d in sorted(stored)], add, "ok"


def skip_kind(status):
    """The category of a skipped window's status, for the run's summary."""
    if "session" in status and "dating fault" in status:
        return "dated a session off"
    if "step by" in status:
        return "step inside the window"
    if "date-keying" in status or "date keying" in status:
        return "stored bars on closed days"
    if "native closes" in status:
        return "native closes disagree"
    if "US dollar closes" in status:
        return "US dollar closes disagree"
    return "other"


class Sources:
    """The public pipeline's own fetchers, loaded lazily (the tests replace this class)."""

    def __init__(self, root):
        sys.path.insert(0, str(Path(root) / "scripts"))
        import currency_convert as cc
        import marketstack_client as ms
        import fetch_yahoo as fy
        from fetch_fx import fetch_fx_daily
        from guard_corporate_actions import load_route
        self.cc, self.ms, self.fy = cc, ms, fy
        cc.refresh_all(backfill=False, fetcher=fetch_fx_daily)
        try:
            ov = json.loads((Path(root) / "data/registries/data_source_overrides.json").read_text())
        except (OSError, ValueError):
            ov = {}
        self.routed = {k: v["yahoo_symbol"] for k, v in ov.items()
                       if not k.startswith("_") and isinstance(v, dict) and v.get("provider") != "skip"
                       and v.get("yahoo_symbol")}
        route = load_route()
        for k, v in route.items():
            if v.get("yahoo_symbol"):
                self.routed[k] = v["yahoo_symbol"]
        self.ca_route = set(route)
        from history_owner import yahoo_owned
        self.yahoo_owned = set(yahoo_owned(root))   # histories Yahoo owns (history_owner.py)
        self.ms_start = ms.call_count()
        self.yahoo_calls = 0
        self._yahoo = {}
        self._yahoo_err = {}

    def ms_calls(self):
        return self.ms.call_count() - self.ms_start

    def yahoo_symbol(self, ticker, country):
        if self.routed.get(ticker):
            return self.routed[ticker]
        try:
            # The listing's own symbol: the market-cap map sends some tickers to another
            # listing (STMPA to the NYSE line), whose prices are in another currency.
            from fetch_market_caps import ticker_to_yahoo_price
            y = ticker_to_yahoo_price(ticker, country)
        except Exception:
            y = None
        if y and y != ticker:
            return y
        return ticker if " " not in ticker else None

    def owned_by_yahoo(self, ticker):
        return ticker in self.yahoo_owned or ticker in self.ca_route

    def own_marketstack(self, ticker, country):
        """MarketStack's route for the ticker, or None when MarketStack can't route it."""
        sym, ver, supported = self.ms.route_for_ticker(ticker, country)
        return (sym, ver) if supported and ticker not in self.ca_route else None

    def verified_marketstack(self, ticker, country):
        """MarketStack's verified route for the ticker (marketstack_symbols.json), or None, whether
        or not the corporate-action route keeps MarketStack out of the refill (own_marketstack):
        for repair_vendor_defects.py, which sets the replacement's basis on the bars around a span
        and refuses a step across it."""
        sym, ver, supported = self.ms.route_for_ticker(ticker, country)
        return (sym, ver) if supported else None

    def marketstack(self, ticker, country, route, a, b):
        sym, ver = route
        ms, cc = self.ms, self.cc
        rows = ms.fetch_eod_historical(sym, a.isoformat(), b.isoformat(), throttle=False, version=ver)
        time.sleep(ms.INTER_CALL_SLEEP)
        rows = [r for r in rows if r.get("close") is not None and float(r.get("close")) > 0]
        if not rows:
            return []
        is_adr = (ticker in ms.US_ADR_OVERRIDES) or (ticker.split(" ", 1)[0] in ms.US_ADR_OVERRIDES)
        ccy = cc.currency_for_marketstack(sym, ticker, country, is_adr)
        out = []
        for r in ms.apply_split_adjustment(rows, sym):
            d = str(r.get("date", ""))[:10]
            if d:
                out.append({"date": d, **{f: cc.to_usd(r.get(f), ccy, d) for f in PRICE_FIELDS},
                            "volume": r.get("volume"), "native_close": r.get("close")})
        return out

    def yahoo(self, ysym, a, today):
        """The member's Yahoo bars from a onwards. One call per member per run, sized by the
        oldest window asked for: a member first asked for a recent window and then an older
        one is fetched again at five years, once. A failed fetch is not retried this run."""
        err = self._yahoo_err.get(ysym)
        if err is not None:
            raise err
        size = "compact" if (today - a).days <= 90 else "5y"
        have = self._yahoo.get(ysym)
        if have is None or (have[0] == "compact" and size == "5y"):
            self.yahoo_calls += 1
            time.sleep(0.1)
            try:
                # Keyed by the exchange's own date, as every Yahoo fetch now is. A stored history
                # still keyed a day off its sessions (the ASX's before the fix of December 2026)
                # is caught by the stray-bar rule below and left for a rebuild.
                data = self.fy.fetch_yahoo_daily(ysym, output_size=size, local_dates=True)
            except Exception as ex:
                self._yahoo_err[ysym] = ex
                raise
            ccy = data.get("currency")
            rows = []
            for d in sorted(data.get("series") or {}):
                pt = data["series"][d]
                rows.append({"date": d, **{f: self.cc.to_usd(pt.get(f), ccy, d) for f in PRICE_FIELDS},
                             "volume": pt.get("volume"), "native_close": pt.get("close")})
            self._yahoo[ysym] = (size, rows)
        return self._yahoo[ysym][1]

    def yahoo_cached(self, ysym, a, today):
        """Whether yahoo() can answer for a without a new call."""
        if ysym in self._yahoo_err:
            return True
        have = self._yahoo.get(ysym)
        return have is not None and not (have[0] == "compact" and (today - a).days > 90)

    def is_auth_error(self, e):
        return isinstance(e, self.ms.AuthError)


def run(history_dir, plan_rows, countries, src, reg, today, ms_budget=MS_BUDGET, yahoo_budget=YAHOO_BUDGET,
        sessions=None, defects=None):
    """Try each planned window within the budgets. Updates the history files and the register's
    entries. sessions: {exchange suffix: ISO sessions} from the census; a window whose stored
    bars fall on STRAY_LIMIT or more closed days is a date-keying fault and is not refilled.
    Returns counts."""
    t_iso = today.isoformat()
    from repair_vendor_defects import listed_days, load_defects
    defects = load_defects() if defects is None else defects
    filled, by_source, tried, left = 0, {}, 0, 0
    skipped, names = [], set()
    provisional, prov_names = 0, []
    docs = {}
    for ticker, s, e, want in plan_rows:
        if src.ms_calls() >= ms_budget and src.yahoo_calls >= yahoo_budget:
            left += 1
            continue
        path = hg.history_path(history_dir, ticker)
        if ticker not in docs:
            try:
                docs[ticker] = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
        doc = docs[ticker]
        country = countries.get(ticker, "")
        a, b = date.fromisoformat(s), date.fromisoformat(e)
        wa, wb = a - timedelta(days=PAD_DAYS), min(b + timedelta(days=PAD_DAYS), today)
        ses = (sessions or {}).get(hg.suffix_of(ticker))
        if ses:
            ses_set, lo_s, hi_s = set(ses), ses[0], ses[-1]
            stray = [str(r.get("date"))[:10] for r in doc.get("series") or []
                     if wa.isoformat() <= str(r.get("date"))[:10] <= wb.isoformat()
                     and lo_s <= str(r.get("date"))[:10] <= hi_s
                     and str(r.get("date"))[:10] not in ses_set]
            if len(stray) >= STRAY_LIMIT:
                tried += 1
                text = "stored bars on {} closed days around the hole (a date-keying fault): not refilled".format(
                    len(stray))
                entries = reg.setdefault("gaps", {}).setdefault(ticker, {})
                for d in want:
                    ent = entries.setdefault(d, {"first_seen": t_iso, "tries": 0, "last_tried": None, "outcome": None})
                    ent["tries"] = (ent.get("tries") or 0) + 1
                    ent["last_tried"] = t_iso
                    ent["outcome"] = text
                skipped.append(("stored bars on closed days", "{} {}..{}".format(ticker, s, e)))
                continue
        # The history's owner first (history_owner.py: Yahoo for an active override or the
        # corporate-action route, MarketStack otherwise), the other vendor second.
        attempts = []
        yahoo_owns = bool(getattr(src, "owned_by_yahoo", None) and src.owned_by_yahoo(ticker))
        recent = (today - a).days <= PROVISIONAL_DAYS
        own_ms = route = src.own_marketstack(ticker, country)
        if route is None and yahoo_owns and recent and hasattr(src, "verified_marketstack"):
            # A corporate-action-route name: MarketStack is kept out for its adjustments across
            # the action, but a recent session Yahoo hasn't delivered is taken from it, on the
            # basis check, which refuses a window with a step inside it.
            route = src.verified_marketstack(ticker, country)
        if route and src.ms_calls() < ms_budget:
            attempts.append(("MarketStack", lambda: src.marketstack(ticker, country, route, wa, wb)))
        ysym = src.yahoo_symbol(ticker, country)
        cached = src.yahoo_cached(ysym, wa, today) if ysym and hasattr(src, "yahoo_cached") \
            else ysym in getattr(src, "_yahoo", {})
        if ysym and (src.yahoo_calls < yahoo_budget or cached):
            attempts.append(("Yahoo", lambda: [r for r in src.yahoo(ysym, wa, today)
                                              if wa.isoformat() <= r["date"] <= wb.isoformat()]))
        if yahoo_owns:
            attempts.sort(key=lambda a: a[0] != "Yahoo")
        # The vendor whose own refresh rewrites this history; None when neither does (a history
        # MarketStack can't route and Yahoo doesn't own), where no bar is provisional.
        owner = "Yahoo" if yahoo_owns else ("MarketStack" if own_ms else None)
        prov_from = (today - timedelta(days=PROVISIONAL_DAYS)).isoformat()
        if not attempts:
            left += 1
            continue
        tried += 1
        outcome, remaining = [], list(want)
        for name, get in attempts:
            try:
                rows = get()
            except Exception as ex:  # one member's failure must not stop the refill
                if src.is_auth_error(ex):
                    raise
                outcome.append("{} failed ({})".format(name, type(ex).__name__))
                continue
            skip = listed_days(defects, name, hg.exchange_from_doc(ticker, doc), ticker, wa.isoformat(), wb.isoformat())
            series, added, status = merge(doc.get("series") or [], rows, remaining, name, skip,
                                          provisional_from=prov_from if owner and name != owner else None)
            if status == "ok":
                doc["series"] = series
                filled += len(added)
                by_source[name] = by_source.get(name, 0) + len(added)
                prov = sum(1 for d in added if owner and name != owner and d >= prov_from)
                if prov:
                    provisional += prov
                    prov_names.append("{} {}".format(ticker, ",".join(d for d in added if d >= prov_from)))
                names.add(ticker)
                remaining = [d for d in remaining if d not in added]
                if not remaining:
                    break
            elif status == "nothing":
                outcome.append("{} has no bar".format(name))
            else:
                outcome.append("{}: {}".format(name, status))
                skipped.append((skip_kind(status), "{} {}..{} ({})".format(ticker, s, e, name)))
        text = "no source has a bar ({})".format("; ".join(outcome)) if all(
            o.endswith("has no bar") for o in outcome) and outcome else "; ".join(outcome) or None
        entries = reg.setdefault("gaps", {}).setdefault(ticker, {})
        for d in want:
            if d in remaining:
                ent = entries.setdefault(d, {"first_seen": t_iso, "tries": 0, "last_tried": None, "outcome": None})
                ent["tries"] = (ent.get("tries") or 0) + 1
                ent["last_tried"] = t_iso
                ent["outcome"] = text
            else:
                entries.pop(d, None)
        if not entries:
            reg["gaps"].pop(ticker, None)
    for ticker, doc in docs.items():
        if ticker in names:
            doc["last_refilled"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            hg.history_path(history_dir, ticker).write_text(json.dumps(doc, indent=2))
    return {"filled": filled, "by_source": by_source, "names": len(names), "tried": tried,
            "left": left, "skipped": skipped, "provisional": provisional, "provisional_names": prov_names}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--history", default=str(hg.DEFAULT_HISTORY))
    ap.add_argument("--root", default=str(hg.ROOT), help="the public repository's checkout")
    ap.add_argument("--apply", action="store_true", help="refill (the preview passes this)")
    ap.add_argument("--policy", default=None, help="refill only when this file's public_refill is true")
    ap.add_argument("--ranges", default="", help="manual override: refill every hole inside these ranges")
    args = ap.parse_args(argv)
    now = hg.run_clock()   # a session that hasn't closed by it is no hole (history_gaps.unfinished_dates)
    today = now.date()
    apply = args.apply
    if args.policy and not apply:
        try:
            apply = bool(json.loads(Path(args.policy).read_text()).get("public_refill"))
        except (OSError, ValueError):
            apply = False
    ranges = None
    if args.ranges:
        try:
            ranges = parse_ranges(args.ranges, today)
        except ValueError as e:
            sys.exit("refill ranges: {}".format(e))

    sys.path.insert(0, str(Path(args.root) / "scripts"))
    from fetch_prices import EQUITIES
    countries = {t: co for t, _n, _s, co in EQUITIES}
    members = set(hg.index_members(Path(args.root) / "data/index/weights.json"))
    store = hg.load_store(args.history, list(countries))
    c = hg.census(store, today, now=now)
    reg = hg.update_register(hg.load_register(args.history), c, today, members)
    lines, _total, _idx = hg.summary_lines(c, members)
    for ln in lines:
        print(ln)
    if not apply:
        hg.save_register(args.history, reg)
        print("RESULT: census only (refill off for this store: data/registries/history_refill.json); "
              "{} holes registered".format(sum(len(v) for v in reg["gaps"].values())))
        return 0
    rows = plan(c["gaps"], reg, members, today, ranges)
    src = Sources(args.root)
    res = run(args.history, rows, countries, src, reg, today, sessions=c["sessions"])
    hg.save_register(args.history, reg)
    open_ = sum(len(v) for v in reg["gaps"].values())
    kinds = {}
    for kind, label in res["skipped"]:
        kinds.setdefault(kind, []).append(label)
    print("RESULT: refilled {} names with {} bars{}; {} windows tried, {} left for a later run, {} skipped "
          "on the basis check{}; {} holes still open".format(
              res["names"], res["filled"],
              " ({})".format(", ".join("{} from {}".format(v, k) for k, v in sorted(res["by_source"].items())))
              if res["by_source"] else "",
              res["tried"], res["left"], len(res["skipped"]),
              " ({})".format("; ".join("{}: {}".format(k, len(v)) for k, v in sorted(kinds.items())))
              if kinds else "", open_))
    # Each category with its first examples, so a run's log says why windows were skipped.
    for k, v in sorted(kinds.items()):
        print("  skipped, {} ({}): {}{}".format(k, len(v), "; ".join(v[:8]), "; ..." if len(v) > 8 else ""))
    if res.get("provisional"):
        pn = res["provisional_names"]
        print("  provisional, from the vendor that doesn't own the history, until its owner delivers "
              "the session ({}): {}{}".format(res["provisional"], "; ".join(pn[:12]), "; ..." if len(pn) > 12 else ""))
    print("Yahoo calls used: {}".format(src.yahoo_calls))
    print("API calls used: {}".format(src.ms_calls()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
