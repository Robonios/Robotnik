#!/usr/bin/env python3
"""
Unit tests for scripts/fsc_stock_prices.py. Synthetic fixtures in the portal's documented answer
shape (dataset 15094808, getStockPriceInfo): every value a string, `items.item` a list, a single
object or absent, errors from the gateway in XML. No network, no key, no vendor data.

Run:  python3 scripts/fsc_stock_prices_test.py      (verbose: add -v)
"""
import io
import json
import os
import sys
import unittest
import urllib.error
import urllib.parse
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fsc_stock_prices as fsc  # noqa: E402

KEY = "abc+def/ghi=="           # the portal's keys hold '+', '/' and '='


def item(d, code="005930", close=70000, open_=69800, high=70500, low=69500, vol=12345678):
    return {"basDt": d, "srtnCd": code, "isinCd": "KR7" + code + "003", "itmsNm": "fixture",
            "mrktCtg": "KOSPI", "clpr": str(close), "vs": "100", "fltRt": "0.14", "mkp": str(open_),
            "hipr": str(high), "lopr": str(low), "trqu": str(vol), "trPrc": "1", "lstgStCnt": "1",
            "mrktTotAmt": "1"}


def answer(items, total=None, code="00", page=1, rows=1000):
    body = {"numOfRows": rows, "pageNo": page, "totalCount": len(items) if total is None else total,
            "items": ({"item": items[0] if len(items) == 1 else items} if items else "")}
    return json.dumps({"response": {"header": {"resultCode": code, "resultMsg": "NORMAL SERVICE."},
                                    "body": body}}).encode()


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Opener:
    """Answers each request from a function of the URL and its query; records the requests."""

    def __init__(self, fn):
        self.fn, self.asked = fn, []

    def __call__(self, url, timeout):
        base, q = url.split("?", 1)
        params = dict(urllib.parse.parse_qsl(q))
        self.asked.append((base, params))
        out = self.fn(base, params)
        if isinstance(out, Exception):
            raise out
        return Resp(out)


def usd(v, ccy, d):
    assert ccy == "KRW"
    return v / 1000.0


class ParseTest(unittest.TestCase):
    def test_items_as_list_single_object_or_empty(self):
        self.assertEqual(len(fsc.parse_items(json.loads(answer([item("20220103"), item("20220104")])))), 2)
        one = fsc.parse_items(json.loads(answer([item("20220103")])))
        self.assertEqual([r["basDt"] for r in one], ["20220103"])
        self.assertEqual(fsc.parse_items(json.loads(answer([]))), [])
        self.assertEqual(fsc.parse_items({"response": {"body": {}}}), [])
        self.assertEqual(fsc.parse_items(None), [])

    def test_header_must_report_normal_service(self):
        fsc.check_header(json.loads(answer([])))
        with self.assertRaises(fsc.FSCError):
            fsc.check_header(json.loads(answer([], code="03")))

    def test_gateway_errors_in_xml_name_the_reason(self):
        xml = (b"<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg>"
               b"<returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</returnAuthMsg>"
               b"<returnReasonCode>30</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>")
        with self.assertRaises(fsc.FSCError) as cm:
            fsc.decode(xml)
        self.assertIn("SERVICE_KEY_IS_NOT_REGISTERED_ERROR", str(cm.exception))

    def test_service_key_from_the_environment(self):
        self.assertIsNone(fsc.service_key({}))
        self.assertIsNone(fsc.service_key({fsc.KEY_ENV: "  "}))     # an unset secret arrives empty
        self.assertEqual(fsc.service_key({fsc.KEY_ENV: KEY}), KEY)
        self.assertEqual(fsc.service_key({fsc.KEY_ENV: urllib.parse.quote(KEY, safe="")}), KEY)

    def test_short_code(self):
        self.assertEqual(fsc.short_code("005930 KS"), "005930")
        self.assertEqual(fsc.short_code("0001A0 KS"), "0001A0")
        self.assertIsNone(fsc.short_code("2330 TT"))
        self.assertIsNone(fsc.short_code("AAPL"))


class FetchTest(unittest.TestCase):
    def setUp(self):
        fsc._ENDPOINT = None
        fsc.time.sleep = lambda s: None
        os.environ.pop(fsc.URL_ENV, None)

    def test_rows_in_the_sources_shape(self):
        op = Opener(lambda base, p: answer([item("20220104", close=71000, open_=0), item("20220103"),
                                            item("20220103", code="005935")]))   # another listing
        got = fsc.rows("005930", date(2022, 1, 3), date(2022, 1, 4), KEY, usd, opener=op)
        self.assertEqual([r["date"] for r in got], ["2022-01-03", "2022-01-04"])
        first, second = got
        self.assertEqual(first["native_close"], 70000.0)
        self.assertAlmostEqual(first["close"], 70.0)
        self.assertAlmostEqual(first["high"], 70.5)
        self.assertEqual(first["volume"], 12345678)
        self.assertIsNone(second["open"])           # no opening price reported: none written
        self.assertEqual(set(first), {"date", "open", "high", "low", "close", "volume", "native_close"})
        base, p = op.asked[0]
        self.assertEqual(base, fsc.ENDPOINTS[0])
        self.assertEqual((p["srtnCd"], p["beginBasDt"], p["endBasDt"], p["resultType"]),
                         ("005930", "20220103", "20220105", "json"))     # endBasDt is exclusive
        self.assertEqual(p["serviceKey"], KEY)      # sent decoded, encoded once by urlencode

    def test_pages_until_the_total_is_read(self):
        fsc_rows, fsc.ROWS = fsc.ROWS, 2
        try:
            pages = {"1": [item("20220103"), item("20220104")], "2": [item("20220105")]}
            op = Opener(lambda base, p: answer(pages[p["pageNo"]], total=3, page=int(p["pageNo"]), rows=2))
            got = fsc.rows("005930", date(2022, 1, 3), date(2022, 1, 5), KEY, usd, opener=op)
        finally:
            fsc.ROWS = fsc_rows
        self.assertEqual(len(got), 3)
        self.assertEqual([p["pageNo"] for _b, p in op.asked], ["1", "2"])

    def test_falls_back_to_the_next_address_and_keeps_the_one_that_answered(self):
        def fn(base, p):
            if base == fsc.ENDPOINTS[0]:
                return urllib.error.HTTPError(base, 404, "Not Found", {}, None)
            return answer([item("20220103")])
        op = Opener(fn)
        got = fsc.rows("005930", date(2022, 1, 3), date(2022, 1, 3), KEY, usd, opener=op)
        self.assertEqual(len(got), 1)
        self.assertEqual(fsc._ENDPOINT, fsc.ENDPOINTS[1])
        op2 = Opener(lambda base, p: answer([item("20220103")]))
        fsc.rows("005930", date(2022, 1, 3), date(2022, 1, 3), KEY, usd, opener=op2)
        self.assertEqual(op2.asked[0][0], fsc.ENDPOINTS[1])    # no second try of the dead address

    def test_every_address_failing_raises_without_the_key(self):
        def fn(base, p):
            if base == fsc.ENDPOINTS[0]:
                return b"<OpenAPI_ServiceResponse><returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</returnAuthMsg></OpenAPI_ServiceResponse>"
            return urllib.error.HTTPError(base + "?serviceKey=" + KEY, 500, "err", {}, None)
        with self.assertRaises(fsc.FSCError) as cm:
            fsc.fetch_items("005930", date(2022, 1, 3), date(2022, 1, 3), KEY, opener=Opener(fn))
        self.assertIn("SERVICE_KEY_IS_NOT_REGISTERED_ERROR", str(cm.exception))
        self.assertNotIn(KEY, str(cm.exception))
        self.assertNotIn(urllib.parse.quote(KEY, safe=""), str(cm.exception))

    def test_no_key_no_call(self):
        op = Opener(lambda base, p: answer([]))
        with self.assertRaises(fsc.FSCError):
            fsc.fetch_items("005930", date(2022, 1, 3), date(2022, 1, 3), None, opener=op)
        self.assertEqual(op.asked, [])

    def test_a_result_code_other_than_normal_is_an_error(self):
        op = Opener(lambda base, p: answer([], code="22"))
        with self.assertRaises(fsc.FSCError):
            fsc.fetch_items("005930", date(2022, 1, 3), date(2022, 1, 3), KEY, opener=op, endpoints=fsc.ENDPOINTS[:1])


if __name__ == "__main__":
    unittest.main()
