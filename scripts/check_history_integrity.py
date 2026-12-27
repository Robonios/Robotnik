#!/usr/bin/env python3
"""
Weekly check of every index member's stored price history against its sources.
==============================================================================
The daily refresh only ever rewrites the last 45 days, so anything wrong further back
stays wrong: a split or bonus issue merged in a short window (KLA, Air Liquide), closes
from another venue (Siemens, Jenoptik, Wacker Chemie), a conversion at a stale rate. The
daily checks see none of it: E12 looks back 200 days and only for split-like steps.

For each index member this fetches the full native history from the member's own source
(MarketStack, or Yahoo for override and corporate-action names) and, where there is one,
from the other vendor, and compares the stored history with it:

  H1 seam          the stored history shifts against the source by more than 2% on one
                   day and stays shifted for at least five bars on both sides, and does
                   not agree with the second vendor across the shift (if it does, the
                   primary source moved, and the shift is reported as a vendor anomaly).
  H2 disagreement  more than 10% of stored bars sit more than 50 bp from the source while
                   the two vendors agree with each other on at least 80% of those days.

  H3 vendor episode  in one calendar month, the stored closes of at least EPISODE_MEMBERS
                   members on one exchange sit more than 50 bp from the second vendor on
                   EPISODE_DAYS or more days in all, each on a day the two agree around (the
                   median of the ten bars either side within 50 bp). A vendor that delivered
                   wrong closes, not only missing ones, shows here and nowhere else: the
                   stored history agrees with the source that delivered it. MarketStack's
                   Tokyo, Taipei, Hong Kong, Shanghai and Shenzhen closes of May to August
                   2025 were such an episode (data/registries/vendor_defects.json, repaired by
                   repair_vendor_defects.py). Days inside a listed episode, when the second
                   vendor is the one listed, are left out and reported against that vendor: it
                   is known to be wrong there, and the stored closes are right.
                   The stored closes of one exchange can come from either vendor (Yahoo owns
                   its override and corporate-action names), so an episode is a disagreement
                   between the two vendors, not a finding against the stored series: the
                   message names the histories each vendor owns and which vendor's bars are
                   thin (volume under a tenth of the other's: a stale or lagged print), and
                   asks for the wrong vendor's episode to be listed, which repairs only the
                   histories that vendor owns and leaves the rest alone.

  H4 unlisted action  the two vendors' closes shift against each other at one date and keep
                   the new ratio: a corporate action one adjusts and the other does not (a
                   rights issue, bonus issue, scrip dividend, reverse split or split-off), at a
                   date data/registries/rights_issues.json does not list (as a rights issue, or
                   under its reviewed other actions) and history_seam_repairs.json lists no
                   split on. Acknowledged under "H4 <ticker> <YYYY-MM-DD>". A whole-number split
                   is E12's and H1's. A shift on or before the history's first stored bar is
                   left out: nothing stored precedes it (from 27 December 2026, when three such
                   shifts of 2020 and early 2021 failed the check).

The stored history carries rights_adjustments.py's adjustments for the listed rights issues;
every comparison here undoes them first (rights_adjustments.raw_series), so the store is
compared with the vendors on their own basis.

One-day blips (a bad bar in either series) are counted, not failed, and so is a scatter at one
or two members, which is usually the second vendor's own error or an adjustment it applies.
A member listed in data/registries/history_integrity_acks.json is reported, not failed, until
its date; an episode is acknowledged under the key "H3 <suffix> <YYYY-MM>".

The comparison uses the stored native close where a bar has one, so no exchange rate
enters it; otherwise the stored USD close at the reference rate.

Exit 1 on an unacknowledged H1, H2, H3 or H4, which fails the workflow and opens its alert.
Public-log safe: tickers, dates, percentages and shares only, never a price.

  python scripts/check_history_integrity.py                    # all index members
  python scripts/check_history_integrity.py --tickers "KLAC,AI FP"
  python scripts/check_history_integrity.py --rebuild "SIE GR" [--apply]

--rebuild re-fetches a member's full history from its own source, converts it at the
reference rates with native closes, and replaces the stored series, provided the rebuilt
series has no split-like one-day step and, where a second vendor exists, agrees with it
on at least 90% of days. Without --apply it reports what would change and writes nothing.
"""
import argparse
import json
import math
import os
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import currency_convert as cc            # noqa: E402
import rights_adjustments as ra          # noqa: E402
from fetch_fx import fetch_fx_daily      # noqa: E402
from history_gaps import (calendar_code, exchange_from_doc, off_session_dates,  # noqa: E402
                          run_clock, unfinished_dates)

HIST = ROOT / "data" / "prices" / "history"
ACKS = ROOT / "data" / "registries" / "history_integrity_acks.json"
SHIFT_PCT, HOLD = 2.0, 5
FAR_BP, FAR_SHARE, VENDOR_AGREE = 50.0, 0.10, 0.80
REBUILD_AGREE = 0.90
EPISODE_MEMBERS, EPISODE_DAYS, EPISODE_NEIGHBOURS = 3, 10, 10
THIN_SHARE = 0.10     # a bar whose volume is under this share of the other vendor's is thin
DEFECTS = ROOT / "data" / "registries" / "vendor_defects.json"
SPLITLIKE = (0.55, 1.8)
MOVE_CONFIRM = 0.02   # a split-like one-day move the second vendor shows within 2% is a market move
YAHOO_SHORT = {"DE", "F", "PA", "AS", "MI", "SW", "TW", "TWO", "T", "KS", "KQ", "HK", "SS",
               "SZ", "AX", "TO", "ST", "OL", "HE", "VI", "L", "TA", "BR", "KL", "NS", "BO"}


def say(msg, level=None):
    print("  " + msg, flush=True)
    if level and os.environ.get("GITHUB_ACTIONS") == "true":
        print("::{}::{}".format(level, " ".join(msg.split())), flush=True)


def members():
    w = json.loads((ROOT / "data" / "index" / "weights.json").read_text())
    rows = w.get("constituents") or w.get("weights") or w
    return [r.get("ticker") for r in rows] if isinstance(rows, list) else list(rows)


def hist_path(t):
    return HIST / (t.replace(" ", "_").replace("/", "_") + ".json")


def _ms(h):
    from marketstack_client import route_for_ticker
    sym, ver = h.get("marketstack_symbol"), h.get("marketstack_version")
    if not sym:
        sym, ver, ok = route_for_ticker(h.get("ticker"), h.get("country"))
        if not ok:
            return None, None
    return sym, ver


def _override(h):
    """The member's Yahoo override in data_source_overrides.json, or None."""
    try:
        ov = json.loads((ROOT / "data" / "registries" / "data_source_overrides.json").read_text())
    except (OSError, ValueError):
        return None
    e = ov.get(h.get("ticker") or "")
    return e if isinstance(e, dict) and e.get("provider") == "yahoo" and e.get("yahoo_symbol") else None


def _yahoo_symbol(h):
    if h.get("yahoo_symbol"):
        return h["yahoo_symbol"]
    if _override(h):
        return _override(h)["yahoo_symbol"]
    ms = h.get("marketstack_symbol") or ""
    if "." in ms and ms.rsplit(".", 1)[1] in YAHOO_SHORT:
        return ms
    if ms and "." not in ms:
        return ms                                   # a US listing
    return None


def fetch_ms(h):
    from marketstack_client import fetch_eod_historical, apply_split_adjustment
    sym, ver = _ms(h)
    if not sym:
        return None
    rows = fetch_eod_historical(sym, "2020-01-01", date.today().isoformat(), throttle=False, version=ver)
    rows = [r for r in rows if r.get("close") is not None and float(r["close"]) > 0]
    return {str(r["date"]).split("T", 1)[0]: r for r in apply_split_adjustment(rows, sym) if r.get("close")}


def fetch_yahoo(h):
    from fetch_yahoo import fetch_yahoo_daily
    ys = _yahoo_symbol(h)
    if not ys:
        return None
    return {d: b for d, b in fetch_yahoo_daily(ys, output_size="full")["series"].items() if b.get("close")}


def sources(h):
    """(primary name, primary bars, secondary name, secondary bars): the member's own
    route first, the other vendor second."""
    from history_owner import owner
    own_yahoo = owner(h.get("ticker") or "", str(ROOT)) == "Yahoo" or bool(h.get("yahoo_symbol")) \
        or "Yahoo" in (h.get("source") or "") or bool(_override(h))
    order = [("Yahoo", fetch_yahoo), ("MarketStack", fetch_ms)] if own_yahoo else \
            [("MarketStack", fetch_ms), ("Yahoo", fetch_yahoo)]
    got = []
    for name, fn in order:
        try:
            got.append((name, fn(h)))
        except Exception:
            got.append((name, None))
    (pn, pb), (sn, sb) = got
    return pn, pb, sn, sb


def native_of_stored(bar, ccy):
    """The stored bar's native close: its own, or the USD close at the reference rate."""
    if bar.get("native_close") is not None:
        return float(bar["native_close"])
    u = bar.get("close")
    if not u:
        return None
    if ccy == "USD":
        return float(u)
    major, div = cc.MINOR_UNIT.get(ccy, (ccy, 1.0))
    try:
        return u / cc.fx_rate(major, bar["date"]) * div
    except cc.CurrencyError:
        return None


def compare(h, prim, sec):
    ccy = h.get("native_currency") or "USD"
    q, q2, far, far_agree, blips = {}, {}, 0, 0, 0
    for bar in h.get("series", []):
        d = bar.get("date")
        s = native_of_stored(bar, ccy)
        p = prim.get(d) if prim else None
        if not (s and p):
            continue
        q[d] = math.log(s / float(p["close"]))
        o = sec.get(d) if sec else None
        if o:
            q2[d] = math.log(s / float(o["close"]))
    ds = sorted(q)
    for d in ds:
        if abs(q[d]) * 1e4 > FAR_BP:
            far += 1
            o = sec.get(d) if sec else None
            if o and abs(math.log(float(o["close"]) / float(prim[d]["close"]))) * 1e4 <= FAR_BP:
                far_agree += 1
    shifts = []
    for i in range(HOLD, len(ds) - HOLD + 1):
        jump = (q[ds[i]] - q[ds[i - 1]]) * 100
        if abs(jump) <= SHIFT_PCT:
            continue
        before = sorted(q[x] for x in ds[i - HOLD:i])[HOLD // 2]
        after = sorted(q[x] for x in ds[i:i + HOLD])[HOLD // 2]
        if abs((after - before) * 100) > SHIFT_PCT and \
                all(abs(q[x] - after) * 100 <= 1.0 for x in ds[i:i + HOLD]) and \
                all(abs(q[x] - before) * 100 <= 1.0 for x in ds[i - HOLD:i]):
            # The stored history agreeing with the second vendor across the shift means
            # the primary source moved, not the stored history.
            window = [x for x in ds[i - HOLD:i + HOLD] if x in q2]
            vendor = len(window) >= HOLD and \
                sum(abs(q2[x]) * 1e4 <= FAR_BP for x in window) >= 0.8 * len(window)
            shifts.append((ds[i], (after - before) * 100, vendor))
        else:
            blips += 1
    return {"n": len(ds), "far": far, "far_agree": far_agree, "shifts": shifts, "blips": blips,
            "off_second": off_second(q2)}


def off_second(q2):
    """The dates on which the stored close sits more than FAR_BP from the second vendor's while
    the two agree around it: the median of the EPISODE_NEIGHBOURS log differences either side is
    within FAR_BP of zero. A basis difference between the two (an adjustment one applies) moves
    the neighbours too, so it never counts."""
    ds = sorted(q2)
    out = []
    for i, d in enumerate(ds):
        if abs(q2[d]) * 1e4 <= FAR_BP:
            continue
        nb = [q2[x] for x in ds[max(0, i - EPISODE_NEIGHBOURS):i] + ds[i + 1:i + 1 + EPISODE_NEIGHBOURS]]
        if len(nb) >= EPISODE_NEIGHBOURS and abs(sorted(nb)[len(nb) // 2]) * 1e4 <= FAR_BP:
            out.append(d)
    return out


def load_defects():
    try:
        return [d for d in json.loads(DEFECTS.read_text()).get("defects", []) if isinstance(d, dict)]
    except (OSError, ValueError):
        return []


def listed_defect(defects, vendor, suffix, d, ticker=None):
    """The id of the listed episode of `vendor` on the exchange `suffix` that day d falls inside
    (for an episode confined to named tickers, only at those), or None. A stale_repeats episode
    doesn't count: it covers placeholder bars only, repaired bar by bar, so any other wrong close
    on that exchange must still raise the alarm."""
    for x in defects:
        if x.get("vendor") == vendor and suffix in (x.get("exchanges") or []) \
                and x.get("kind") != "stale_repeats" \
                and (not x.get("tickers") or ticker in x["tickers"]) \
                and x.get("from", "") <= d <= x.get("to", ""):
            return x.get("id") or "(unnamed)"
    return None


def known_defect(defects, vendor, suffix, d, ticker=None):
    """Whether day d falls inside a listed episode of `vendor` on the exchange `suffix`."""
    return listed_defect(defects, vendor, suffix, d, ticker) is not None


def _volume(bar):
    try:
        v = float((bar or {}).get("volume"))
    except (TypeError, ValueError):
        return None
    return v if v >= 0 else None


def thin_side(pbar, sbar):
    """"primary" or "second": the vendor whose bar on the day is thin, its volume under
    THIN_SHARE of the other's (a stale or lagged print); None when neither is, or a volume is
    missing."""
    pv, sv = _volume(pbar), _volume(sbar)
    if pv is None or sv is None:
        return None
    if sv > 0 and pv < THIN_SHARE * sv:
        return "primary"
    if pv > 0 and sv < THIN_SHARE * pv:
        return "second"
    return None


def episodes(off, members_min=EPISODE_MEMBERS, days_min=EPISODE_DAYS):
    """off: {(suffix, YYYY-MM): {ticker: days}} -> [(suffix, month, members, days)] for the
    exchange-months that reach both thresholds."""
    out = []
    for (sfx, month), per in sorted(off.items()):
        n = sum(per.values())
        if len(per) >= members_min and n >= days_min:
            out.append((sfx, month, len(per), n))
    return out


def episode_message(n, m, per, owners, thin):
    """The body of an H3 message: per {ticker: days}, owners {ticker: vendor whose closes the
    stored history holds}, thin {vendor: days its bar was thin}. It names the histories each
    vendor owns, so a listing repairs only the wrong vendor's and leaves the right ones alone."""
    by_owner = {}
    for t in sorted(per):
        by_owner.setdefault(owners.get(t, "?"), []).append(t)
    held = "; ".join("{} hold{} {}'s closes".format(", ".join(ts), "" if len(ts) > 1 else "s", v)
                     for v, ts in sorted(by_owner.items()))
    lead = max(thin.items(), key=lambda kv: kv[1]) if thin else None
    if lead and lead[1] * 2 >= n:
        hint = ("{}'s bars are thin (volume under {:.0%} of the other vendor's) on {} of the {} days, which "
                "points to {}".format(lead[0], THIN_SHARE, lead[1], n, lead[0]))
    else:
        hint = "Neither vendor's bars are thin on most of the days, so only the exchange's closes can tell"
    return ("{} stored closes at {} members sit more than {:.0f} bp from the other vendor on days the two agree "
            "around ({}). {}. Confirm against the exchange which vendor is wrong and list that vendor's episode "
            "in vendor_defects.json with its evidence and the other as replacement: repair_vendor_defects.py then "
            "repairs only the histories that vendor owns, and the others, which hold the right closes, are left "
            "alone; or acknowledge it".format(n, m, FAR_BP, held, hint))


# ── H4: corporate actions one vendor adjusts and no register lists ─────────
H4_SHIFT = 0.008    # a lasting shift of the two vendors' closes against each other, from 0.8%
H4_WIN = 15         # bars either side of the shift that must each hold one level
H4_MAD = 0.003      # the most a level may scatter (median absolute deviation of the log ratio)
H4_HOLD = 40        # bars the new level must hold, unless the history ends first
H4_NEAR = 7         # calendar days from a listed date within which a shift is that event


def _split_like(f):
    """A whole-number split or consolidation, within 2%."""
    k = 1 / f if f < 1 else f
    return k >= 1.9 and abs(k / round(k) - 1) <= 0.02


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def known_actions():
    """{ticker: [(date, price factor or None, label)]} of every listed corporate action: the
    rights issues of data/registries/rights_issues.json and the other actions reviewed there
    (bonus issues, scrip dividends, spin-offs), and the splits of history_seam_repairs.json."""
    out = {}
    for e in ra.load_register():
        out.setdefault(e["ticker"], []).append((e["ex_date"], float(e["factor"]), e["id"]))
    try:
        reg = json.loads(Path(ra.REGISTRY).read_text())
    except (OSError, ValueError):
        reg = {}
    for o in reg.get("other_actions") or []:
        out.setdefault(o["ticker"], []).append((o["date"], None, o.get("id") or o.get("kind")))
    try:
        seams = json.loads((ROOT / "data" / "registries" / "history_seam_repairs.json").read_text())
    except (OSError, ValueError):
        seams = {}
    for sp in seams.get("splits") or []:
        out.setdefault(sp["ticker"], []).append((sp["ex_date"], 1.0 / float(sp["factor"]), "split"))
    return out


def _near(listed, d):
    dd = date.fromisoformat(d)
    for ld, f, label in listed:
        if abs((date.fromisoformat(ld) - dd).days) <= H4_NEAR:
            return ld, f, label
    return None


def vendor_shifts(prim, sec, skip=()):
    """[(date, price factor, "primary" or "second")]: each date from which the two vendors'
    closes hold a new ratio to each other, and keep it, the factor by which one vendor's bars
    before that date sit below the other's, and which vendor that is (the one that adjusted
    them). A shift that a later one undoes (a stretch of wrong closes) is left out: H3 and H1
    see those."""
    days = sorted(d for d in set(prim) & set(sec) if d not in skip
                  and (prim[d] or {}).get("close") and (sec[d] or {}).get("close"))
    q = [math.log(float(prim[d]["close"]) / float(sec[d]["close"])) for d in days]
    def levels(i):
        lo, hi = q[max(0, i - H4_WIN):i], q[i:i + H4_WIN]
        return _median(lo), _median(hi), lo, hi

    cands = []
    for i in range(H4_WIN, len(q) - H4_WIN + 1):
        lv, rv, lo, hi = levels(i)
        if abs(rv - lv) < H4_SHIFT:
            continue
        if _median([abs(x - lv) for x in lo]) > H4_MAD or _median([abs(x - rv) for x in hi]) > H4_MAD:
            continue
        cands.append(i)
    # Each run of neighbouring candidates is one shift; its date is the bar that splits the
    # run's surroundings best between the two levels (medians alone place it within a week).
    runs = []
    for i in cands:
        if runs and i - runs[-1][-1] <= 2:
            runs[-1].append(i)
        else:
            runs.append([i])
    picked = []
    for run in runs:
        lv, rv, _lo, _hi = levels(run[len(run) // 2])
        a, b = max(1, run[0] - H4_WIN), min(len(q) - 1, run[-1] + H4_WIN)

        def cost(j):
            return sum(abs(x - lv) for x in q[a:j]) + sum(abs(x - rv) for x in q[j:b + 1])
        j = min(range(max(1, run[0] - H4_WIN // 2), min(len(q), run[-1] + H4_WIN // 2 + 1)), key=cost)
        lv, rv, lo, hi = levels(j)
        if abs(rv - lv) < H4_SHIFT or _median([abs(x - lv) for x in lo]) > H4_MAD \
                or _median([abs(x - rv) for x in hi]) > H4_MAD:
            continue                        # no clean step at the best split: a scatter
        # Each level holds beyond the window: up to H4_HOLD bars either side (or the ends).
        far_lo, far_hi = q[max(0, j - H4_HOLD):j], q[j:j + H4_HOLD]
        if abs(_median(far_lo) - lv) > H4_MAD or abs(_median(far_hi) - rv) > H4_MAD:
            continue
        if picked and j - picked[-1][0] <= 10:
            continue
        picked.append((j, lv, rv))
    out = []
    for k, (i, lv, rv) in enumerate(picked):
        nxt = picked[k + 1] if k + 1 < len(picked) else None
        prv = picked[k - 1] if k else None
        if nxt and nxt[0] - i < H4_HOLD:
            continue                        # the new level does not hold
        if nxt and abs(nxt[2] - lv) <= 2 * H4_MAD:
            continue                        # the next shift brings the ratio back: an episode
        if prv and abs(rv - prv[1]) <= 2 * H4_MAD and i - prv[0] < 400:
            continue                        # this shift undoes the previous one
        out.append((days[i], math.exp(-abs(rv - lv)), "primary" if rv > lv else "second"))
    return out


def unlisted_actions(t, h, pn, pb, sn, sb, actions, defects):
    """[(ack key, message)]: H4 findings at one member. A corporate action one vendor adjusts
    into its split-adjusted closes and the other does not shows as a lasting shift between
    the two (a rights issue, a bonus issue, a scrip dividend or a spin-off). Each must be
    listed: a rights issue in
    data/registries/rights_issues.json, which adjusts every history for it alike, any other
    under its reviewed other actions. Splits are E12's and H1's. Yahoo's split events are
    not read: on 19 December 2026 they carried none of the members' rights issues, only
    splits, consolidations and bonus issues."""
    from history_gaps import exchange_from_doc
    listed = actions.get(t, [])
    sfx = exchange_from_doc(t, h)
    # A shift on or before the first stored bar has no stored bar before it to adjust: it
    # affects neither the store, the index nor anything shown. The vendors' series reach back
    # ten years, further than any stored history (from 7 May 2021), so such shifts are left out.
    first = min((b.get("date") for b in (h or {}).get("series") or [] if b.get("date")), default=None)
    out = []
    if pb and sb:
        skip = {d for d in set(pb) & set(sb)
                if listed_defect(defects, pn, sfx, d, t) or listed_defect(defects, sn, sfx, d, t)}
        for d, f, who in vendor_shifts(pb, sb, skip):
            if _split_like(f) or (first and d <= first):
                continue
            hit = _near(listed, d)
            if hit:
                if hit[1] is not None and abs(f / hit[1] - 1) > 0.01:
                    say("{}: the vendors' closes shift by {:.4f} at {}, where {} is listed with a factor of "
                        "{:.4f}".format(t, f, d, hit[2], hit[1]), "warning")
                continue
            adj, other = (pn, sn) if who == "primary" else (sn, pn)
            out.append(("H4 {} {}".format(t, d),
                        "H4 corporate action on {} that no register lists: {} adjusts the bars before it by "
                        "{:.4f} and {} does not (a rights issue goes in data/registries/rights_issues.json, "
                        "any other under its reviewed other actions)".format(d, adj, f, other)))
    return out


def load_acks():
    try:
        a = json.loads(ACKS.read_text())
        today = date.today().isoformat()
        return {k: v for k, v in a.items() if not k.startswith("_")
                and isinstance(v, dict) and v.get("until", "9999") >= today}
    except Exception:
        return {}


def check(tickers):
    acks = load_acks()
    failed = []
    defects = load_defects()
    from history_gaps import exchange_from_doc
    off, owners, thin, left_out, due = {}, {}, {}, {}, {}
    actions = known_actions()
    for t in tickers:
        p = hist_path(t)
        if not p.exists():
            say("{}: no stored history".format(t))
            continue
        h = json.loads(p.read_text())
        # The vendors' basis: the store carries rights_adjustments.py's adjustments, and
        # the vendors' bars do not (or carry their own), so the comparison undoes them.
        h = dict(h, series=ra.raw_series(h))
        pn, pb, sn, sb = sources(h)
        if not pb:
            say("{}: {} returned nothing; not checked".format(t, pn), "warning")
            continue
        r = compare(h, pb, sb)
        sfx = exchange_from_doc(t, h)
        owners[t] = pn
        for d in r["off_second"]:
            did = listed_defect(defects, sn, sfx, d, t)
            if did:
                lo = left_out.setdefault((did, sn), {})
                lo[t] = lo.get(t, 0) + 1
                continue
            per = off.setdefault((sfx, d[:7]), {})
            per[t] = per.get(t, 0) + 1
            own = listed_defect(defects, pn, sfx, d, t)
            if own:                     # the history's own vendor is listed: wrong until repaired
                du = due.setdefault((own, pn), {})
                du[t] = du.get(t, 0) + 1
            side = thin_side(pb.get(d), (sb or {}).get(d))
            if side:
                th = thin.setdefault((sfx, d[:7]), {})
                v = pn if side == "primary" else sn
                th[v] = th.get(v, 0) + 1
        findings = []
        for key, msg in unlisted_actions(t, h, pn, pb, sn, sb, actions, defects):
            if key in acks:
                say("{}: {}: acknowledged until {} ({})".format(t, msg, acks[key].get("until"),
                                                                acks[key].get("reason", "")))
            else:
                findings.append(msg)
        for d, pct, vendor in r["shifts"]:
            if vendor:
                say("{}: {} shifts by {:+.1f}% on {} where the stored history agrees with {}; "
                    "a vendor anomaly, not failed".format(t, pn, pct, d, sn), "warning")
            else:
                findings.append("H1 seam on {} ({:+.1f}%)".format(d, pct))
        share = r["far"] / r["n"] if r["n"] else 0
        corro = (r["far_agree"] / r["far"]) if r["far"] else 0
        if share > FAR_SHARE and sb and corro >= VENDOR_AGREE:
            findings.append("H2 {:.0%} of {} bars more than {:.0f} bp from {}, which {} confirms on {:.0%} "
                            "of them".format(share, r["n"], FAR_BP, pn, sn, corro))
        elif share > FAR_SHARE:
            say("{}: {:.0%} of bars more than {:.0f} bp from {}, not confirmed by a second vendor "
                "(vendors disagree or one is missing)".format(t, share, FAR_BP, pn), "warning")
        if findings:
            if t in acks:
                say("{}: acknowledged until {} ({}): {}".format(
                    t, acks[t].get("until"), acks[t].get("reason", ""), "; ".join(findings)))
            else:
                say("{}: {}".format(t, "; ".join(findings)), "error")
                failed.append(t)
        elif r["blips"]:
            say("{}: {} one-day differences against {} (not failed)".format(t, r["blips"], pn))
        time.sleep(0.4)
    for (did, vendor), per in sorted(left_out.items()):
        say("{} closes at {} member{} ({}) fall inside {}'s listed episode {}: left out, as that vendor is "
            "the one at fault there and the stored closes are right".format(
                sum(per.values()), len(per), "s" if len(per) > 1 else "", ", ".join(sorted(per)), vendor, did))
    for (did, vendor), per in sorted(due.items()):
        say("{} stored closes at {} member{} ({}) fall inside {}'s listed episode {}, and {} owns these histories: "
            "repair_vendor_defects.py replaces them, or its log says why it refused".format(
                sum(per.values()), len(per), "s" if len(per) > 1 else "", ", ".join(sorted(per)), vendor, did, vendor))
    for sfx, month, m, n in episodes(off):
        key = "H3 {} {}".format(sfx, month)
        msg = "H3 vendor episode on {} in {}: {}".format(sfx, month, episode_message(
            n, m, off[(sfx, month)], owners, thin.get((sfx, month), {})))
        if key in acks:
            say("{}: acknowledged until {} ({})".format(msg, acks[key].get("until"), acks[key].get("reason", "")))
        else:
            say(msg, "error")
            failed.append(key)
    scatter = sum(sum(per.values()) for k, per in off.items()
                  if k not in {(s, mth) for s, mth, _m, _n in episodes(off)})
    if scatter:
        say("{} stored closes at isolated members differ from the second vendor on days the two agree "
            "around (not an episode; not failed)".format(scatter))
    return failed


def on_corporate_action_route(t):
    """Whether the ticker is on data/registries/corporate_action_route.json: MarketStack misses one
    of its corporate actions (a bonus or scrip issue, a rights issue), so MarketStack's closes sit on
    another basis before it, by a constant factor."""
    try:
        route = json.loads((ROOT / "data" / "registries" / "corporate_action_route.json").read_text())
    except (OSError, ValueError):
        return False
    return t in (route.get("tickers") or {})


def aligned_agreement(prim, sec, skip=(), scaled=False):
    """Share of the primary's bars within FAR_BP of the second vendor's, month by month at the
    best of three alignments: the same date, or the second vendor's bar one calendar day
    earlier or later. A vendor that keys a market's bars a day off its sessions for part of
    the year (MarketStack's ASX bars in Australian daylight time) then still confirms the
    rebuild. skip: days inside a listed episode of the second vendor at this history
    (vendor_defects.json), whose bars are shown to be wrong and can neither confirm nor refute
    the source. scaled: each month's comparison is taken after the month's median ratio of the two
    closes, for a history on the corporate-action route, whose second vendor sits on another basis
    before a corporate action it misses (Advantech, 19 December 2026: 60% at the same level, the
    ratio stepping once). Within the month a wrong close still counts against the source; only a
    constant factor is set aside, and never across the whole history or for any other history (the
    half-price MarketStack bars of Ibiden, 2025, are a defect, not a basis).
    Returns (share or None, {month: lag in days} for the months that needed one)."""
    from datetime import timedelta
    by_month = {}
    for d in prim:
        if d in skip:
            continue
        by_month.setdefault(d[:7], []).append(d)
    hit = tot = 0
    lagged = {}
    for m, ds in sorted(by_month.items()):
        best = None
        for lag in (0, -1, 1):
            logs = []
            for d in ds:
                s = (date.fromisoformat(d) + timedelta(days=lag)).isoformat()
                if s in sec and sec[s].get("close") and prim[d].get("close"):
                    logs.append(math.log(float(sec[s]["close"]) / float(prim[d]["close"])))
            mid = sorted(logs)[len(logs) // 2] if scaled and logs else 0.0
            n = len(logs)
            k = sum(abs(x - mid) * 1e4 <= FAR_BP for x in logs)
            if n and (best is None or k / n > best[0] + 1e-9):
                best = (k / n, k, n, lag)
        if best:
            hit += best[1]
            tot += best[2]
            if best[3]:
                lagged[m] = best[3]
    return (hit / tot if tot else None), lagged


def lag_note(sn, lagged):
    """' (MarketStack matches only a day off in N months: ...)' for the months that needed it."""
    if not lagged:
        return ""
    parts = []
    for lag in (-1, 1):
        ms = sorted(m for m, v in lagged.items() if v == lag)
        if ms:
            parts.append("{} months with its bar dated a day {} ({} to {})".format(
                len(ms), "earlier" if lag < 0 else "later", ms[0], ms[-1]))
    return " ({} matches only {})".format(sn, "; ".join(parts))


def rebuild(tickers, apply):
    """Replace a member's stored series with its source's full history at reference rates."""
    ok_all = True
    now = run_clock()
    for t in tickers:
        p = hist_path(t)
        if not p.exists():
            say("{}: no stored history".format(t), "error")
            ok_all = False
            continue
        h = json.loads(p.read_text())
        ccy = h.get("native_currency") or "USD"
        pn, pb, sn, sb = sources(h)
        if not pb:
            say("{}: {} returned nothing; not rebuilt".format(t, pn), "error")
            ok_all = False
            continue
        old = {b["date"]: b for b in h.get("series", [])}
        new = []
        for d in sorted(pb):
            b = pb[d]
            row = {"date": d, "volume": b.get("volume")}
            for f in ("open", "high", "low", "close"):
                v = b.get(f)
                row[f] = cc.to_usd(float(v), ccy, d) if v else None
            row["native_close"] = float(b["close"])
            new.append(row)
        new = [r for r in new if r["date"] >= min(old)] if old else new
        # A bar the source dates on a day the exchange was closed (a holiday bar) is left out.
        doc = dict(h, yahoo_symbol=_yahoo_symbol(h)) if pn == "Yahoo" else h
        closed = off_session_dates(t, doc, [r["date"] for r in new])
        # A bar of a session the exchange hadn't closed by the run's clock is the price of the
        # moment, not the close: neither the source's nor a stored one is kept, and the next
        # run's refresh fetches the close (history_gaps.unfinished_dates).
        unfinished = unfinished_dates(calendar_code(t, doc), [r["date"] for r in new] + list(old), now)
        new = [r for r in new if r["date"] not in closed and r["date"] not in unfinished]
        # A stored bar on a session the source lacks (one the refill or a listed repair added
        # from the other vendor) is kept where the second vendor's close that day agrees with its
        # native close within FAR_BP: dropping it would open a hole no later step may refill
        # (19 December 2026, in the preview: MarketStack rebuilds of 2308 TT and 2317 TT dropped
        # 115 sessions MarketStack lacks). A bar the second vendor doesn't confirm is dropped.
        off_old = sorted(off_session_dates(t, h, old))
        have = {r["date"] for r in new}
        kept = []
        for d in sorted(set(old) - have - set(off_old) - unfinished):
            b = old[d]
            nat = b.get("native_close")
            if nat is None and ccy == "USD":
                nat = b.get("close")
            s = (sb or {}).get(d)
            if nat and s and s.get("close") and \
                    abs(math.log(float(s["close"]) / float(nat))) * 1e4 <= FAR_BP:
                kept.append(dict(b, native_close=float(nat)))
        new = sorted(new + kept, key=lambda r: r["date"])
        steps =[(new[i - 1]["date"], new[i]["date"], new[i]["native_close"] / new[i - 1]["native_close"])
                 for i in range(1, len(new))]
        # A one-day move outside SPLITLIKE that the second vendor shows too, within 2%, is a
        # market move (a crash or a jump on news), not an unadjusted split: it is reported, not
        # failed. Unconfirmed, or with no second vendor, it fails the rebuild as before.
        splitlike, moves = [], []
        for a, d, s in steps:
            if SPLITLIKE[0] <= s <= SPLITLIKE[1]:
                continue
            pa, pd = (sb or {}).get(a), (sb or {}).get(d)
            if pa and pd and pa.get("close") and pd.get("close") and \
                    abs(math.log((float(pd["close"]) / float(pa["close"])) / s)) <= MOVE_CONFIRM:
                moves.append(d)
            else:
                splitlike.append(d)
        agree, lagged = None, {}
        listed, scaled = set(), False
        if sb:
            defects = load_defects()
            sfx = exchange_from_doc(t, h)
            listed = {r["date"] for r in new if listed_defect(defects, sn, sfx, r["date"], t)}
            scaled = on_corporate_action_route(t)
            agree, lagged = aligned_agreement({r["date"]: pb[r["date"]] for r in new if r["date"] in pb}, sb,
                                              listed, scaled)
        changed = sum(1 for r in new if r["date"] in old and old[r["date"]].get("close")
                      and abs(math.log(r["close"] / old[r["date"]]["close"])) * 1e4 > FAR_BP)
        dropped = len(set(old) - {r["date"] for r in new})
        good = not splitlike and (agree is None or agree >= REBUILD_AGREE) and len(new) >= 0.95 * len(old)
        say("{}: rebuilt from {}: {} bars ({} stored), {} change by more than {:.0f} bp, {} stored dates "
            "not in the source ({} on days the exchange was closed; {} kept, {} confirming them); {} source "
            "bars on closed days left out; split-like steps {}; agreement with {} {}{}; {}".format(
                t, pn, len(new), len(old), changed, FAR_BP, dropped + len(kept), len(off_old), len(kept), sn,
                len(closed),
                (splitlike[:5] or "none") if not moves else "{} (market moves both vendors show: {})".format(
                    splitlike[:5] or "none", moves[:5]),
                sn, "{:.0%}".format(agree) if agree is not None else "n/a",
                lag_note(sn, lagged) + (" ({} days of {}'s listed defects left out)".format(len(listed), sn)
                                        if listed else "")
                + (" (month by month at its median ratio: corporate-action route)" if scaled else "")
                + (" (the bars of {} session(s) not yet closed left out: {})".format(
                    len(unfinished), ", ".join(sorted(unfinished))) if unfinished else ""),
                ("written" if apply else "dry run") if good else "NOT written"),
            None if good else "error")
        if good and apply:
            h["series"] = new
            h["rebuilt"] = {"date": date.today().isoformat(), "source": pn}
            if pn == "Yahoo" and _yahoo_symbol(h):
                h["yahoo_symbol"] = _yahoo_symbol(h)
                h["source"] = "Yahoo (override, USD via daily FX)"
            p.write_text(json.dumps(h, indent=2))
        ok_all = ok_all and good
        time.sleep(0.4)
    return ok_all


def two_owners(tickers):
    """Members whose history both history fetchers write: the MarketStack refresh writes it
    (fetch_price_history_marketstack.writes_history) and Yahoo owns it (history_owner.py), so
    fetch_yahoo_overrides --history-overrides rewrites it after. Such a file mixes the two
    vendors' bars on every run. Since 18 December 2026 the MarketStack writer skips every
    Yahoo-owned name, so this is empty unless a writer's routing drifts from the owner rule."""
    try:
        from fetch_price_history_marketstack import writes_history
        from history_owner import yahoo_owned
        from fetch_prices import EQUITIES
    except Exception:
        return []
    owned = yahoo_owned(str(ROOT))
    country = {t: c for t, _n, _s, c in EQUITIES}
    return sorted(t for t in tickers if t in owned and writes_history(t, country.get(t, ""), owned))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", default="")
    ap.add_argument("--rebuild", default="")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    cc.refresh_all(fetcher=fetch_fx_daily)
    if a.rebuild:
        ok = rebuild([t.strip() for t in a.rebuild.split(",") if t.strip()], a.apply)
        sys.exit(0 if ok else 1)
    tickers = [t.strip() for t in a.tickers.split(",") if t.strip()] or members()
    print("History integrity: {} members".format(len(tickers)))
    both = two_owners(tickers)
    if both:
        say("{} members' histories are written by both history fetchers (the MarketStack refresh "
            "writes a history Yahoo owns), so each run mixes the two vendors' bars: {}".format(
                len(both), ", ".join(both)), "error")
    failed = sorted(set(check(tickers)) | set(both))
    print("History integrity: {} of {} members failed{}".format(
        len(failed), len(tickers), (": " + ", ".join(failed)) if failed else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
