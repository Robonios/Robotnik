#!/usr/bin/env python3
"""
Korea's exchange closes from the Financial Services Commission, through data.go.kr.
==================================================================================
The Financial Services Commission publishes the daily prices of every security listed on the
Korea Exchange (dataset 15094808, "금융위원회_주식시세정보", operation getStockPriceInfo_V3)
on Korea's public data portal: open, high, low, close and volume per listing per session, from
2020, updated after 13:00 KST on the next business day. The key is free and approved
automatically; the development allowance is 10,000 calls a day. The licence is the portal's
"저작권 표시, 동일조건 변경허락" (attribution, share-alike) for the third-party content and
Korea Open Government Licence type 1 (attribution) for the public work.

repair_vendor_defects.py uses it as the replacement source of an episode whose replacement is
"FSC": the KOSPI placeholders of early 2022 and early 2023 that Yahoo and MarketStack carry
alike. It needs the key in the environment variable DATA_GO_KR_SERVICE_KEY (the repository
secret of the same name); without one, the episode is refused with that reason and nothing is
fetched.

Response shape (JSON, resultType=json):
    {"response": {"header": {"resultCode": "00", "resultMsg": "NORMAL SERVICE."},
                  "body": {"numOfRows": 1000, "pageNo": 1, "totalCount": 41,
                           "items": {"item": [{"basDt": "20220103", "srtnCd": "005930",
                                               "isinCd": "KR7005930003", "itmsNm": "...",
                                               "clpr": "...", "mkp": "...", "hipr": "...",
                                               "lopr": "...", "trqu": "...", ...}, ...]}}}}
Every value is a string; `items` is a list, a single object when one row matches, or empty
(an empty string or no `item`) when none does. Prices are the exchange's own, in won,
unadjusted; the repair sets them on the stored basis.

Stdlib only. Never prints a price, and never the key.
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

KEY_ENV = "DATA_GO_KR_SERVICE_KEY"
URL_ENV = "DATA_GO_KR_STOCK_URL"      # optional override of the operation's address
ENDPOINTS = (
    "https://apis.data.go.kr/1160100/GetStockSecuritiesInfoService_V3/getStockPriceInfo_V3",
    "https://apis.data.go.kr/1160100/GetStockSecuritiesInfoService_V2/getStockPriceInfo_V2",
    "https://apis.data.go.kr/1160100/service/GetStockSecuritiesInfoService/getStockPriceInfo",
)
NO_KEY = ("no {} set: the Korea Exchange's closes (Financial Services Commission, data.go.kr) "
          "can't be fetched".format(KEY_ENV))
ROWS = 1000
MAX_PAGES = 10
TIMEOUT = 30
RETRIES = 3
CALLS = 0                 # requests made this process, for the run's summary
_ENDPOINT = None          # the address that last answered normally


class FSCError(Exception):
    """The portal answered with an error, or not at all. The message never holds the key."""


def service_key(env=None):
    """The key from the environment, decoded once if it was pasted URL-encoded (the portal
    shows both forms), or None."""
    v = ((env if env is not None else os.environ).get(KEY_ENV) or "").strip()
    if not v:
        return None
    return urllib.parse.unquote(v) if "%" in v else v


def short_code(ticker):
    """'005930 KS' -> '005930'; None for anything that isn't a Korean listing's code."""
    head, _, sfx = (ticker or "").partition(" ")
    if sfx not in ("KS", "KQ") or not re.fullmatch(r"[0-9A-Z]{6}", head):
        return None
    return head


def _ymd(d):
    return d.strftime("%Y%m%d")


def _num(v):
    """A field's value as a number, or None for an empty, zero or malformed one."""
    if v is None:
        return None
    try:
        x = float(str(v).replace(",", "").strip())
    except ValueError:
        return None
    return x if x > 0 else None


def parse_items(doc):
    """The rows of one answer, as a list (a single row comes as an object, none as '')."""
    body = ((doc or {}).get("response") or {}).get("body") or {}
    items = body.get("items")
    if not isinstance(items, dict):
        return []
    it = items.get("item")
    if not it:
        return []
    return it if isinstance(it, list) else [it]


def total_count(doc):
    body = ((doc or {}).get("response") or {}).get("body") or {}
    try:
        return int(body.get("totalCount") or 0)
    except (TypeError, ValueError):
        raise FSCError("totalCount is not a number")


def check_header(doc):
    """Raise unless the answer's header reports normal service ('00')."""
    head = ((doc or {}).get("response") or {}).get("header") or {}
    code = str(head.get("resultCode", "")).strip()
    if code not in ("00", "0"):
        raise FSCError("result code {!r} ({})".format(code, str(head.get("resultMsg", ""))[:60]))


def decode(raw):
    """The JSON answer, or FSCError naming the portal's reason (its gateway answers errors in
    XML or plain text whatever resultType asks for)."""
    text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    try:
        return json.loads(text)
    except ValueError:
        pass
    m = re.search(r"<returnAuthMsg>([^<]{1,80})</returnAuthMsg>", text) or \
        re.search(r"<returnReasonCode>([^<]{1,10})</returnReasonCode>", text) or \
        re.search(r"\b([A-Z][A-Z_]{8,60}_ERROR)\b", text)
    raise FSCError("not a JSON answer ({})".format(m.group(1) if m else "unrecognised"))


def _get(url, params, opener):
    global CALLS
    q = urllib.parse.urlencode(params)
    last = None
    for attempt in range(RETRIES):
        CALLS += 1
        try:
            with opener(url + "?" + q, TIMEOUT) as r:
                return decode(r.read())
        except urllib.error.HTTPError as e:
            last = FSCError("HTTP {}".format(e.code))
            if e.code not in (429, 500, 502, 503, 504):
                raise last
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last = FSCError("no answer ({})".format(type(e).__name__))
        time.sleep(2 ** attempt)
    raise last


def _open(url, timeout):
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": "Robotniks/1.0 (robotniks.com, data@robotniks.com)"})
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_items(code, a, b, key, opener=_open, endpoints=None):
    """Every row the portal holds for the listing `code` (exact short code) from date a to date
    b inclusive. Tries the operation's addresses in order until one answers normally."""
    global _ENDPOINT
    if not key:
        raise FSCError(NO_KEY)
    urls = [u for u in ([os.environ.get(URL_ENV)] + ([_ENDPOINT] if _ENDPOINT else []) +
                        list(endpoints or ENDPOINTS)) if u]
    seen, errors = [], []
    for url in urls:
        if url in seen:
            continue
        seen.append(url)
        try:
            rows, page = [], 1
            while True:
                doc = _get(url, {"serviceKey": key, "resultType": "json", "numOfRows": ROWS,
                                 "pageNo": page, "srtnCd": code, "beginBasDt": _ymd(a),
                                 # endBasDt is exclusive (basDt < endBasDt)
                                 "endBasDt": _ymd(b + timedelta(days=1))}, opener)
                check_header(doc)
                got = parse_items(doc)
                rows.extend(got)
                if not got or page * ROWS >= total_count(doc) or page >= MAX_PAGES:
                    break
                page += 1
            _ENDPOINT = url
            return [r for r in rows if str(r.get("srtnCd", "")).strip() == code]
        except FSCError as e:
            errors.append("{}: {}".format(url.rsplit("/", 1)[-1], e))
    raise FSCError("; ".join(errors))


def rows(code, a, b, key, to_usd, opener=_open, endpoints=None):
    """The listing's bars from a to b, in the shape of refill_history_gaps.Sources.yahoo:
    {date, open, high, low, close (US dollars at the reference rate), volume, native_close},
    one per session, oldest first. to_usd(value, 'KRW', iso_date) converts."""
    out = {}
    for r in fetch_items(code, a, b, key, opener, endpoints):
        d = str(r.get("basDt", "")).strip()
        if not re.fullmatch(r"\d{8}", d):
            continue
        iso = "{}-{}-{}".format(d[:4], d[4:6], d[6:])
        close = _num(r.get("clpr"))
        if not close or not (a.isoformat() <= iso <= b.isoformat()):
            continue
        bar = {"date": iso}
        for f, k in (("open", "mkp"), ("high", "hipr"), ("low", "lopr"), ("close", "clpr")):
            v = _num(r.get(k))
            bar[f] = to_usd(v, "KRW", iso) if v else None
        vol = _num(r.get("trqu"))
        bar["volume"] = int(vol) if vol else 0
        bar["native_close"] = close
        out[iso] = bar
    return [out[d] for d in sorted(out)]


if __name__ == "__main__":
    # Smoke test with the key in the environment: counts only, never a price.
    import sys
    k = service_key()
    if not k:
        print(NO_KEY)
        sys.exit(1)
    t = sys.argv[1] if len(sys.argv) > 1 else "005930 KS"
    got = fetch_items(short_code(t), date(2022, 1, 3), date(2022, 3, 31), k)
    print("{}: {} rows from {} ({} calls)".format(t, len(got), (_ENDPOINT or "").rsplit("/", 1)[-1], CALLS))
