#!/usr/bin/env python3
"""
Missing sessions in the stored price history: the census, its register and the weekly check.

The daily refresh re-pulls a rolling 45-day window, so a bar the vendor lacks within those
45 days is never asked for again. Before December 2026 nothing looked for such holes: the
staleness monitor checks the latest day, the weekly integrity check looks for seams and
vendor disagreement, and the Sunday gap-fill surface counts only holes longer than seven
calendar days. This module lists every missing session, keeps a register of what the refill
(scripts/refill_history_gaps.py) has tried, and fails the weekly check when a recent hole
stays open.

A missing session: a trading day of the member's exchange, by its calendar in
exchange_calendars (holidays and weekends are not sessions; half-days are), from the
member's first stored bar to the exchange's latest data date, on which the member's stored
history has no bar with a positive close. The exchange's latest data date is the latest
session on which at least half of its members hold a bar, so a day the vendors haven't
delivered yet is the refresh's business, not a hole. A listing whose exchange has no known
calendar falls back to the weekdays on which at least half of the other members of its
exchange hold a bar.

A session that has not closed is no session yet. A vendor's daily bar for it, fetched while the
exchange trades, is the price at the time of the fetch, not the close (23 December 2026: a
dispatch at 12:14 UTC stored Yahoo's bars of the Paris, Stockholm and Helsinki sessions then
in progress, the census took 23 December as those exchanges' latest session, and the refill
filled the other members from Yahoo's bars of the same moment). unfinished_dates() says which
dates are such sessions by the run's clock: the session's close in exchange_calendars, half-days
included, plus CLOSE_MARGIN_MINUTES for the closing auction and the vendors' final daily bar.
The census leaves them out, every writer of the store (the MarketStack and Yahoo refreshes, the
rebuild, the repairs) drops a bar dated on one (drop_unfinished), and the index leaves a
snapshot price dated on one out of its snapshot date (index_dates.finished_prices).

The register lives in the history store (data/prices/history/_register/gaps.json), a
subdirectory every reader of the store skips (they list *.json in the store itself), so it
travels with the cache and is never a tracked file. It holds, for each open hole, when it was
first seen, how often the refill has tried it, when last and with what outcome; and a short
log of the census totals.

Output: counts, tickers, dates and index weights only. Never a price.

Usage:
    python scripts/history_gaps.py                      # census, counts by exchange and year
    python scripts/history_gaps.py --update-register    # census, then bring the register up to date
    python scripts/history_gaps.py --check              # the weekly check: exit 1 on an alert
    python scripts/history_gaps.py --index-impact       # index weight without a bar, per index day
"""
import argparse
import json
import math
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HISTORY = ROOT / "data" / "prices" / "history"
REGISTER_REL = Path("_register") / "gaps.json"
ACKS = ROOT / "data" / "registries" / "history_integrity_acks.json"
CLOSURES = ROOT / "data" / "registries" / "exchange_closures.json"
WEIGHTS = ROOT / "data" / "index" / "weights.json"
INDEX_SERIES = ROOT / "data" / "index" / "robotnik_index.json"

# Exchange suffix (the registry's Bloomberg-style code) -> exchange_calendars code.
# US listings carry no suffix. Shenzhen (C2) keeps the Shanghai calendar: the two share
# their holidays. German listings price on Xetra.
CALENDAR_BY_SUFFIX = {
    "US": "XNYS", "AU": "XASX", "AV": "XWBO", "C1": "XSHG", "C2": "XSHG", "CN": "XTSE",
    "FH": "XHEL", "FP": "XPAR", "GR": "XETR", "HK": "XHKG", "IM": "XMIL", "IN": "XBOM",
    "IT": "XTAE", "JP": "XTKS", "KS": "XKRX", "KQ": "XKRX", "LN": "XLON", "MK": "XKLS",
    "NA": "XAMS", "NO": "XOSL", "SS": "XSTO", "SW": "XSWX", "TT": "XTAI", "DC": "XCSE",
    "SM": "XMAD", "BB": "XBRU", "ID": "XDUB", "PL": "XLIS", "SP": "XSES", "NZ": "XNZE",
}

RECENT_SESSIONS = 30          # a hole this close to the exchange's latest data date is recent
ALERT_TRIES = 2               # ... and alerts once the refill has tried it this many times
ALERT_AGE_DAYS = 14           # ... or, when no refill runs, once it has been open this long
CENSUS_GROWTH_LIMIT = 20      # index company-days added in a week before the check fails
RETRY_DAYS = 7                # the refill retries a hole no source had after this many days
CENSUS_LOG_KEEP = 120         # census log entries kept


# The dotted suffix of the symbol a bare ticker's history was fetched under (MarketStack's or
# Yahoo's) -> the exchange suffix above. A symbol with no dot is a US listing.
SUFFIX_BY_SYMBOL = {
    "T": "JP", "TW": "TT", "TWO": "TT", "SS": "C1", "SZ": "C2", "HK": "HK", "PA": "FP",
    "DE": "GR", "F": "GR", "XETRA": "GR", "AX": "AU", "KS": "KS", "KQ": "KS", "L": "LN",
    "AS": "NA", "MI": "IM", "SW": "SW", "ST": "SS", "HE": "FH", "VI": "AV", "OL": "NO",
    "TO": "CN", "TA": "IT", "NS": "IN", "BO": "IN", "KL": "MK", "CO": "DC", "MC": "SM",
    "BR": "BB", "IR": "ID", "LS": "PL", "SI": "SP", "NZ": "NZ",
}

# Registry ids whose suffix names a listing the company has left: the history is that of the
# listing given here, which sets its calendar. Constellium (CSTM FP) left Euronext Paris in 2021
# and trades on the NYSE alone; MarketStack routes it to the bare US symbol (US_ADR_OVERRIDES in
# marketstack_client.py) and Yahoo to CSTM (fetch_market_caps.py), so its bars are NYSE sessions.
# The id is kept because the registry, the preview's model baseline and the history store key
# on it. history_gaps_test.py keeps this table and the routing tables in step.
LISTED_ELSEWHERE = {"CSTM FP": "US"}

_EXCHANGE = {}


def suffix_of(ticker):
    """The exchange suffix of a ticker: its own ("6857 JP"), unless the company has left that
    listing (LISTED_ELSEWHERE), else the one its history's symbol shows (load_store records it:
    "6594" fetched as 6594.T is JP), else US."""
    if ticker in LISTED_ELSEWHERE:
        return LISTED_ELSEWHERE[ticker]
    if " " in ticker:
        return ticker.split(" ", 1)[1]
    return _EXCHANGE.get(ticker, "US")


def exchange_from_doc(ticker, doc):
    if ticker in LISTED_ELSEWHERE:
        return LISTED_ELSEWHERE[ticker]
    if " " in ticker:
        return ticker.split(" ", 1)[1]
    for k in ("marketstack_symbol", "yahoo_symbol"):
        sym = str(doc.get(k) or "")
        if sym and sym != "UNAVAILABLE":
            return SUFFIX_BY_SYMBOL.get(sym.rsplit(".", 1)[1].upper(), "." + sym.rsplit(".", 1)[1].upper()) if "." in sym else "US"
    return "US"


def history_path(history_dir, ticker):
    return Path(history_dir) / "{}.json".format(ticker.replace(" ", "_").replace("/", "_"))


def register_path(history_dir):
    return Path(history_dir) / REGISTER_REL


def load_store(history_dir, tickers):
    """{ticker: sorted list of ISO dates with a positive close}, for the tickers with a history."""
    out = {}
    for t in tickers:
        p = history_path(history_dir, t)
        if not p.is_file():
            continue
        try:
            doc = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        ds = sorted({str(r.get("date", ""))[:10] for r in doc.get("series") or []
                     if r.get("date") and isinstance(r.get("close"), (int, float)) and r["close"] > 0})
        if ds:
            out[t] = ds
            _EXCHANGE[t] = exchange_from_doc(t, doc)
    return out


_SESSIONS = {}
_BOUNDS = {}
_CLOSURES = {}


def load_closures(path=None):
    """{calendar code: set of ISO dates}: the days data/registries/exchange_closures.json lists
    as closures its exchange's trading calendar lacks (a typhoon day, a newly declared holiday).
    calendar_sessions() leaves them out, so the census never counts them as missing prices and a
    bar dated on one is a closed-day bar."""
    path = Path(path) if path else CLOSURES
    key = str(path)
    if key not in _CLOSURES:
        out = {}
        try:
            rows = json.loads(path.read_text()).get("closures", [])
        except (OSError, ValueError, AttributeError):
            rows = []
        for r in rows if isinstance(rows, list) else []:
            if not isinstance(r, dict):
                continue
            code = CALENDAR_BY_SUFFIX.get(str(r.get("suffix", "")))
            d = str(r.get("date", ""))[:10]
            if code and len(d) == 10:
                out.setdefault(code, set()).add(d)
        _CLOSURES[key] = out
    return _CLOSURES[key]


def calendar_bounds(code):
    """(first, last) ISO session of calendar `code`, or None when it is unknown."""
    if code not in _BOUNDS:
        try:
            import exchange_calendars as xc
            cal = xc.get_calendar(code)
            _BOUNDS[code] = (cal.first_session.date().isoformat(), cal.last_session.date().isoformat())
        except Exception:
            _BOUNDS[code] = None
    return _BOUNDS[code]


def off_session_dates(ticker, doc, dates):
    """The dates among `dates` on which the ticker's exchange held no session, by its trading
    calendar: a bar keyed on such a day belongs to a neighbouring session (a date-keying
    fault, such as an ASX bar stamped at the open in UTC during Australian daylight time).
    Empty when the exchange has no calendar or the dates fall outside it."""
    code = CALENDAR_BY_SUFFIX.get(exchange_from_doc(ticker, doc or {}))
    bounds = calendar_bounds(code) if code else None
    ds = sorted({str(d)[:10] for d in dates if d})
    if not bounds or not ds:
        return set()
    inside = [d for d in ds if bounds[0] <= d <= bounds[1]]
    if not inside:
        return set()
    ses = calendar_sessions(code, date.fromisoformat(inside[0]), date.fromisoformat(inside[-1]))
    if ses is None:
        return set()
    return {d for d in inside if d not in ses}


def drop_closed_days(ticker, doc, series, window):
    """`series` (bar dicts) without the bars dated on days the ticker's exchange was closed
    inside `window` (first, last ISO date): the refreshed span, whose bars the fetch has just
    replaced. A fetcher's merge calls it so a vendor's bar on a holiday, or a bar keyed a day
    off its session, can't enter or outlive a refresh. Returns (series, dropped dates).
    Without a calendar (or exchange_calendars) the series comes back unchanged."""
    lo, hi = window
    inside = [str(r.get("date"))[:10] for r in series if lo <= str(r.get("date"))[:10] <= hi]
    try:
        closed = off_session_dates(ticker, doc, inside)
    except Exception:
        closed = set()
    if not closed:
        return series, []
    return [r for r in series if str(r.get("date"))[:10] not in closed], sorted(closed)


def calendar_sessions(code, start, end):
    """Set of ISO session dates of calendar `code` from start to end (dates), or None when the
    calendar is unknown or doesn't cover the span."""
    key = (code, start, end)
    if key in _SESSIONS:
        return _SESSIONS[key]
    try:
        import exchange_calendars as xc
        cal = xc.get_calendar(code)
        lo = max(start, cal.first_session.date())
        hi = min(end, cal.last_session.date())
        s = set() if lo > hi else {d.date().isoformat() for d in cal.sessions_in_range(lo.isoformat(), hi.isoformat())}
    except Exception:
        s = None
    if s:
        s = s - load_closures().get(code, set())
    _SESSIONS[key] = s
    return s


# ── sessions that have not closed ───────────────────────────────────────────

CLOSE_MARGIN_MINUTES = 45   # after the close: the closing auction and the vendors' final daily bar
_CALS = {}
_CODES = set(CALENDAR_BY_SUFFIX.values())


def run_clock():
    """The run's clock, in UTC. Whether a session has closed is judged against it."""
    return datetime.now(timezone.utc)


def _calendar(code):
    if code not in _CALS:
        try:
            import exchange_calendars as xc
            _CALS[code] = xc.get_calendar(code)
        except Exception:
            _CALS[code] = None
    return _CALS[code]


def calendar_code(ticker, doc=None):
    """The exchange_calendars code of the ticker's listing, or None when it is unknown. A
    suffixless id takes the one its history's symbol shows (exchange_from_doc), a MarketStack
    MIC suffix ("6594.XTKS") included."""
    sfx = exchange_from_doc(ticker, doc or {})
    code = CALENDAR_BY_SUFFIX.get(sfx)
    if code is None and sfx.startswith(".") and sfx[1:] in _CODES:
        code = sfx[1:]
    return code


def unfinished_dates(code, dates, now=None, margin_minutes=CLOSE_MARGIN_MINUTES):
    """The ISO dates among `dates` whose session on calendar `code` had not closed, plus the
    margin, by `now` (the run's clock, UTC): a vendor's bar for such a date is the price at the
    time of the fetch, not the close. A date the calendar doesn't count as a session is
    unfinished only when it lies after now's date. Without a calendar (code None, or
    exchange_calendars missing), only a date after now's date is unfinished. Every session
    dated before yesterday (UTC) has closed, so only the last two days are looked up."""
    now = now or run_clock()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    cutoff = now - timedelta(minutes=margin_minutes)
    floor = (now.date() - timedelta(days=1)).isoformat()
    recent = {str(x)[:10] for x in dates if x and str(x)[:10] >= floor}
    if not recent:
        return set()
    cal = _calendar(code) if code else None
    out = set()
    for d in recent:
        try:
            dd = date.fromisoformat(d)
        except ValueError:
            continue
        close = None
        if cal is not None:
            try:
                if cal.first_session.date() <= dd <= cal.last_session.date() and cal.is_session(d):
                    close = cal.session_close(d).to_pydatetime()
            except Exception:
                close = None
        if close is None:
            if dd > now.date():
                out.add(d)
        elif close > cutoff:
            out.add(d)
    return out


def drop_unfinished(ticker, doc, series, now=None):
    """`series` (bar dicts) without the bars dated on a session of the ticker's exchange that
    had not closed by the run's clock (unfinished_dates). Every writer of the store calls it
    before it writes, so a bar fetched while the exchange trades never enters the history; the
    next run's refresh fetches the session's close. Returns (series, dropped dates)."""
    try:
        bad = unfinished_dates(calendar_code(ticker, doc), [r.get("date") for r in series], now)
    except Exception:
        bad = set()
    if not bad:
        return series, []
    return [r for r in series if str(r.get("date"))[:10] not in bad], sorted(bad)


def census(store, today=None, now=None):
    """The gap census. `now`: the run's clock (UTC); a session that had not closed by it, plus
    the margin, is left out (unfinished_dates). Given `today` alone, `now` is the end of that
    day, so every session dated on it or before counts.

    Returns {"gaps": {ticker: [ISO dates]}, "ends": {suffix: ISO latest data date},
             "sessions": {suffix: sorted ISO sessions up to its end}, "fallback": [suffixes],
             "no_member": {(suffix, date)}: sessions on which no live member of the exchange holds a bar,
             "off_session": {ticker: [ISO dates]}: bars dated on days the exchange held no session}.
    """
    if now is None:
        now = datetime.combine(today, datetime.max.time(), timezone.utc) if today else run_clock()
    today = today or now.date()
    by_sfx = defaultdict(list)
    for t in store:
        by_sfx[suffix_of(t)].append(t)
    gaps, ends, sess_out, fallback, no_member, off_session = {}, {}, {}, [], set(), {}
    for sfx, members in sorted(by_sfx.items()):
        have = {t: set(store[t]) for t in members}
        first = min(store[t][0] for t in members)
        last = max(store[t][-1] for t in members)
        lo, hi = date.fromisoformat(first), min(date.fromisoformat(last), today)
        code = CALENDAR_BY_SUFFIX.get(sfx)
        sessions = calendar_sessions(code, lo, hi) if code else None
        if sessions is not None:
            # Bars on days the exchange was closed, inside the calendar's span: date-keying faults.
            bounds = calendar_bounds(code) or ("", "")
            for t in members:
                odd = [d for d in store[t] if lo.isoformat() <= d <= hi.isoformat()
                       and bounds[0] <= d <= bounds[1] and d not in sessions]
                if odd:
                    off_session[t] = odd
            # A session that hasn't closed by the run's clock is no session yet: a vendor's
            # bar for it is the price of the moment, and the other members aren't missing it.
            sessions = sessions - unfinished_dates(code, sessions, now)
        counts = defaultdict(int)
        for t in members:
            for d in store[t]:
                counts[d] += 1
        need = math.ceil(len(members) / 2)
        if sessions is None:
            # No calendar: the weekdays on which at least half of the other members hold a bar.
            fallback.append(sfx)
            sessions = set()
            d = lo
            while d <= hi:
                iso = d.isoformat()
                if d.weekday() < 5:
                    others = len(members) - 1
                    if others > 0 and counts[iso] >= math.ceil(others / 2):
                        sessions.add(iso)
                d += timedelta(days=1)
            # every member's own bars are sessions too
            for t in members:
                sessions |= have[t]
            sessions -= unfinished_dates(None, sessions, now)
        ordered = sorted(sessions)
        end = None
        for iso in reversed(ordered):
            if counts[iso] >= need:
                end = iso
                break
        if end is None:
            continue
        ends[sfx] = end
        ordered = [d for d in ordered if d <= end]
        sess_out[sfx] = ordered
        live_by_day = defaultdict(int)
        for t in members:
            f = store[t][0]
            miss = [d for d in ordered if d >= f and d not in have[t]]
            if miss:
                gaps[t] = miss
            for d in ordered:
                if d >= f:
                    live_by_day[d] += 1
        for d in ordered:
            if live_by_day[d] >= 1 and counts[d] == 0:
                no_member.add((sfx, d))
    return {"gaps": gaps, "ends": ends, "sessions": sess_out, "fallback": fallback,
            "no_member": no_member, "off_session": off_session}


def summary_lines(c, index_members=None):
    """Counts by exchange and by year, company-days and exchange-days."""
    by_ex, by_year, ex_days = defaultdict(int), defaultdict(int), set()
    idx = 0
    for t, ds in c["gaps"].items():
        sfx = suffix_of(t)
        for d in ds:
            by_ex[sfx] += 1
            by_year[d[:4]] += 1
            ex_days.add((sfx, d))
        if index_members is not None and t in index_members:
            idx += len(ds)
    total = sum(by_ex.values())
    lines = ["history gaps: {} company-days missing ({} at index members) on {} exchange-days, {} companies".format(
        total, idx if index_members is not None else "n/a", len(ex_days), len(c["gaps"]))]
    if by_ex:
        lines.append("  by exchange: " + ", ".join("{} {}".format(k, v) for k, v in sorted(by_ex.items())))
        lines.append("  by year: " + ", ".join("{} {}".format(k, v) for k, v in sorted(by_year.items())))
    if c["fallback"]:
        lines.append("  no calendar, fell back to the other members' days: " + ", ".join(sorted(c["fallback"])))
    off = c.get("off_session") or {}
    n_off = sum(len(v) for v in off.values())
    off_idx = sum(len(v) for t, v in off.items() if index_members is not None and t in index_members)
    if off:
        by = defaultdict(int)
        for t, ds in off.items():
            by[suffix_of(t)] += len(ds)
        lines.append("bars dated on closed days: {} at {} companies ({} at index members); by exchange: {}".format(
            n_off, len(off), off_idx if index_members is not None else "n/a",
            ", ".join("{} {}".format(k, v) for k, v in sorted(by.items()))))
    else:
        lines.append("bars dated on closed days: none")
    return lines, total, idx


# ── register ────────────────────────────────────────────────────────────────

def load_register(history_dir):
    p = register_path(history_dir)
    try:
        r = json.loads(p.read_text())
    except (OSError, ValueError):
        r = {}
    r.setdefault("gaps", {})
    r.setdefault("census_log", [])
    return r


def save_register(history_dir, reg):
    p = register_path(history_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    reg["_meta"] = {
        "purpose": "Open holes in the stored price history and what the refill has tried "
                   "(scripts/history_gaps.py, scripts/refill_history_gaps.py). Lives in the "
                   "store's cache, never in git. Dates, counts and outcomes only.",
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    p.write_text(json.dumps(reg, indent=1, sort_keys=True))


def update_register(reg, c, today, index_members=None):
    """Add new holes, drop the ones now filled, keep the tries of the rest; log the census."""
    t_iso = today.isoformat()
    old = reg.get("gaps", {})
    new = {}
    for t, ds in c["gaps"].items():
        prev = old.get(t, {})
        new[t] = {d: prev.get(d) or {"first_seen": t_iso, "tries": 0, "last_tried": None, "outcome": None}
                  for d in ds}
    reg["gaps"] = new
    total = sum(len(v) for v in new.values())
    idx = sum(len(v) for t, v in new.items() if index_members is None or t in index_members)
    log = [e for e in reg.get("census_log", []) if e.get("date") != t_iso]
    log.append({"date": t_iso, "company_days": total, "index_company_days": idx})
    reg["census_log"] = log[-CENSUS_LOG_KEEP:]
    return reg


def due(entry, today):
    """Whether the refill should try this hole today: never tried, or last tried RETRY_DAYS ago."""
    lt = entry.get("last_tried")
    return not lt or (today - date.fromisoformat(lt)).days >= RETRY_DAYS


# ── acknowledgements and the weekly check ───────────────────────────────────

def load_acks(path=ACKS, today=None):
    """Live acknowledgements: {key: {...}}, keys a ticker or "<suffix> <YYYY-MM-DD>"."""
    today = (today or date.today()).isoformat()
    try:
        a = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in a.items()
            if not k.startswith("_") and isinstance(v, dict) and str(v.get("until", "")) >= today}


def index_members(path=WEIGHTS):
    try:
        d = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    rows = d.get("weights", d) if isinstance(d, dict) else d
    out = {}
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and r.get("ticker"):
            out[r["ticker"]] = float(r.get("weight_pct") or 0)
    return out


def check(c, reg, acks, members, today):
    """Alerts for the weekly check: [(kind, text)]. Kinds: recent (a recent hole at an index
    member still open after the refill's tries, or open ALERT_AGE_DAYS when no refill ran),
    off_session (an index member holds bars dated on days its exchange was closed),
    growth (index company-days up by more than CENSUS_GROWTH_LIMIT in a week)."""
    alerts = []
    recent = {sfx: set(s[-RECENT_SESSIONS:]) for sfx, s in c["sessions"].items()}
    # A day no member of the exchange holds, on which the refill found no source with a bar for
    # any of them: a closure the calendar lacks (a typhoon day, an unscheduled holiday).
    closed = set()
    for t, entries in reg.get("gaps", {}).items():
        for d, e in entries.items():
            if (suffix_of(t), d) in c["no_member"] and (e.get("tries") or 0) >= 1 and \
                    (e.get("outcome") or "").startswith("no source"):
                closed.add((suffix_of(t), d))
    for t, ds in sorted(c["gaps"].items()):
        if t not in members or t in acks:
            continue
        sfx = suffix_of(t)
        entries = reg.get("gaps", {}).get(t, {})
        for d in ds:
            if d not in recent.get(sfx, ()) or "{} {}".format(sfx, d) in acks:
                continue
            if (sfx, d) in closed:
                continue
            e = entries.get(d) or {}
            tries = e.get("tries") or 0
            first = e.get("first_seen") or today.isoformat()
            age = (today - date.fromisoformat(first)).days
            if tries >= ALERT_TRIES or (tries == 0 and age >= ALERT_AGE_DAYS):
                alerts.append(("recent", "{} {}: open since {}, tried {} times{}".format(
                    t, d, first, tries, " ({})".format(e["outcome"]) if e.get("outcome") else "")))
    # A bar dated on a day its exchange was closed holds a neighbouring session's price, so the
    # member's moves sit on the wrong days. Any at an index member fails the check.
    for t, ds in sorted((c.get("off_session") or {}).items()):
        if t not in members or t in acks:
            continue
        ds = [d for d in ds if "{} {}".format(suffix_of(t), d) not in acks]
        if ds:
            alerts.append(("off_session", "{}: {} bars dated on days {} was closed, {} to {}; rebuild it "
                           "from source (fetch-data.yml input rebuild_histories)".format(
                               t, len(ds), suffix_of(t), ds[0], ds[-1])))
    log = sorted(reg.get("census_log", []), key=lambda e: e.get("date", ""))
    week_ago = (today - timedelta(days=7)).isoformat()
    base = [e for e in log if e.get("date", "") <= week_ago]
    if base:
        now = sum(len(v) for t, v in c["gaps"].items() if t in members)
        grew = now - (base[-1].get("index_company_days") or 0)
        if grew > CENSUS_GROWTH_LIMIT:
            alerts.append(("growth", "index company-days missing rose by {} since {} ({} to {}), limit {}".format(
                grew, base[-1]["date"], base[-1].get("index_company_days"), now, CENSUS_GROWTH_LIMIT)))
    return alerts


# ── index impact (read-only report) ─────────────────────────────────────────

def index_impact(c, members, index_dates):
    """[(date, weight_pct missing, n members)] for each published index day on which index
    members held no bar, by today's weights. Read-only: nothing is recomputed."""
    by_day = defaultdict(lambda: [0.0, 0])
    for t, ds in c["gaps"].items():
        w = members.get(t)
        if w is None:
            continue
        for d in ds:
            if d in index_dates:
                by_day[d][0] += w
                by_day[d][1] += 1
    return sorted(((d, round(v[0], 3), v[1]) for d, v in by_day.items()), key=lambda x: x[0])


def index_shift_impact(c, members, index_dates):
    """[(date, weight_pct, n members)] for each published index day in an ISO week in which an
    index member held a bar dated on a closed day: that week's bars for the member may hold a
    neighbouring session's price. By today's weights; read-only, nothing is recomputed."""
    by_day = defaultdict(lambda: [0.0, 0])
    for t, ds in (c.get("off_session") or {}).items():
        w = members.get(t)
        if w is None:
            continue
        weeks = {date.fromisoformat(d).isocalendar()[:2] for d in ds}
        for d in index_dates:
            if date.fromisoformat(d).isocalendar()[:2] in weeks:
                by_day[d][0] += w
                by_day[d][1] += 1
    return sorted(((d, round(v[0], 4), v[1]) for d, v in by_day.items()), key=lambda x: x[0])


def load_index_dates(path=INDEX_SERIES):
    try:
        d = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return set()
    return {str(p.get("date"))[:10] for p in d.get("series") or [] if p.get("date")}


def universe():
    sys.path.insert(0, str(ROOT / "scripts"))
    from fetch_prices import EQUITIES
    return [t for t, *_ in EQUITIES]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--history", default=str(DEFAULT_HISTORY))
    ap.add_argument("--update-register", action="store_true", help="bring the register up to date")
    ap.add_argument("--check", action="store_true", help="the weekly check: exit 1 on an alert")
    ap.add_argument("--index-impact", action="store_true", help="index weight without a bar, per index day")
    ap.add_argument("--acks", default=str(ACKS))
    ap.add_argument("--weights", default=str(WEIGHTS))
    args = ap.parse_args(argv)
    now = run_clock()
    today = now.date()
    store = load_store(args.history, universe())
    c = census(store, today, now=now)
    members = index_members(args.weights)
    lines, total, idx = summary_lines(c, set(members))
    for ln in lines:
        print(ln)
    reg = load_register(args.history)
    if args.update_register:
        update_register(reg, c, today, set(members))
        save_register(args.history, reg)
        print("register: {} holes at {} companies".format(sum(len(v) for v in reg["gaps"].values()), len(reg["gaps"])))
    if args.index_impact:
        rows = index_impact(c, members, load_index_dates())
        if rows:
            worst = sorted(rows, key=lambda r: -r[1])[:25]
            print("index impact: {} published index days had members without a bar; largest weight missing {}% on {}; "
                  "mean {}%".format(len(rows), worst[0][1], worst[0][0], round(sum(r[1] for r in rows) / len(rows), 3)))
            for d, w, n in worst:
                print("  {}: {}% of index weight, {} members".format(d, w, n))
        else:
            print("index impact: every published index day has a bar for every member")
        shifted = index_shift_impact(c, members, load_index_dates())
        if shifted:
            years = defaultdict(int)
            for d, _w, _n in shifted:
                years[d[:4]] += 1
            print("index impact, bars on closed days: {} published index days fall in weeks in which a member's "
                  "bars are dated on a closed day ({}); largest weight {}% ({} members)".format(
                      len(shifted), ", ".join("{} {}".format(k, v) for k, v in sorted(years.items())),
                      max(r[1] for r in shifted), max(r[2] for r in shifted)))
        else:
            print("index impact, bars on closed days: none")
    if args.check:
        alerts = check(c, reg, load_acks(args.acks, today), members, today)
        for kind, text in alerts:
            print("::error::history gap ({}): {}".format(kind, text))
        if alerts:
            print("{} alert(s). Refill runs daily in the data workflow; acknowledge a hole no source "
                  "will ever have in data/registries/history_integrity_acks.json (key the ticker, or "
                  "'<suffix> <date>' for an exchange closure the calendar lacks).".format(len(alerts)))
            return 1
        print("history gaps: no alert")
    return 0


if __name__ == "__main__":
    sys.exit(main())
