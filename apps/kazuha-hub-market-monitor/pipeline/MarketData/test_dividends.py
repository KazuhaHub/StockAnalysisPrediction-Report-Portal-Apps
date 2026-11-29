# -*- coding: utf-8 -*-
"""Dividend events next to the bars (dividends.py), offline.

Run: python3 test_dividends.py

The events come from Tencent's unadjusted daily kline, which carries a cash
dividend element on the ex-date row. The daily step fetches only the stocks
whose adjustment factor moved since they were last scanned; stocks never
scanned are filled from a start date, a capped number a night, and by the
backfill command. Coverage (scanned from, scanned through) is kept per code
so a reader can tell "pays nothing" from "not looked at".
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

TMP = tempfile.mkdtemp(prefix="md_div_test_")
os.environ["MARKET_DATA_HOME"] = TMP
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import market_data as md  # noqa: E402
import dividends as dv    # noqa: E402

import pandas as pd       # noqa: E402

DATES = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06",
         "2026-11-09", "2026-11-10"]


def rec(code, factors, dates=DATES):
    return {"code": code, "name": code,
            "bars": [{"d": d, "o": 10, "h": 11, "l": 9, "c": 10 * f, "v": 100.0,
                      "amt": 1000.0, "f": f, "trd": 1} for d, f in zip(dates, factors)]}


def kline(sym, rows):
    """Tencent's fqkline answer: rows are (date, element or None)."""
    day = []
    for d, el in rows:
        r = [d, "10.0", "10.0", "10.5", "9.5", "1000.0"]
        if el is not None:
            r.append(el)
        day.append(r)
    return json.dumps({"code": 0, "msg": "", "data": {sym: {"day": day}}}).encode()


def el(cash, ex, rec_d, year="2025", text=None):
    return {"nd": year, "fh_sh": cash, "djr": rec_d, "cqr": ex,
            "FHcontent": text or ("10派%s元" % cash)}


class Fake:
    """Stands in for the HTTP GET: answers per code, counts calls, can fail."""

    def __init__(self, answers=None, fail=(), bad=()):
        self.answers = answers or {}
        self.fail = set(fail)      # the source refuses (HTTP error, timeout)
        self.bad = set(bad)        # an answer without the stock
        self.calls = []

    def __call__(self, url):
        sym = url.split("param=")[1].split(",")[0]
        code = sym[2:]
        self.calls.append((code, url))
        if code in self.fail:
            raise dv.Refused("HTTP 501")
        if code in self.bad:
            return json.dumps({"code": 1, "msg": "bad", "data": {}}).encode()
        return self.answers.get(code) or kline(sym, [(DATES[-1], None)])


class Base(unittest.TestCase):
    def setUp(self):
        for p in ("bars", "snapshots"):
            shutil.rmtree(os.path.join(TMP, p), ignore_errors=True)
        for p in (md.META, md.LOG, dv.EVENTS, dv.SCAN):
            if os.path.exists(p):
                os.remove(p)
        shutil.rmtree(dv.LOCK, ignore_errors=True)
        os.makedirs(md.BARS, exist_ok=True)

    def scan(self, codes):
        dv._write_scan(codes)


class Parse(unittest.TestCase):
    def test_cash_per_share_and_dates(self):
        ev = dv.parse("600036", kline("sh600036", [
            ("2026-07-09", None),
            ("2026-07-10", el("10.03", "2026-07-10", "2026-07-09")),
        ]))
        self.assertEqual(len(ev), 1)
        e = ev[0]
        self.assertEqual(e["code"], "600036")
        self.assertEqual(e["ex_date"], "2026-07-10")
        self.assertEqual(e["record_date"], "2026-07-09")
        self.assertAlmostEqual(e["dps"], 1.003)
        self.assertEqual(e["fiscal_year"], "2025")
        self.assertEqual(e["content"], "10派10.03元")

    def test_cash_with_a_share_transfer_keeps_the_cash(self):
        ev = dv.parse("300750", kline("sz300750", [
            ("2023-04-26", el("25.2", "2023-04-26", "2023-04-25", "2022", "10派25.2元转8股"))]))
        self.assertAlmostEqual(ev[0]["dps"], 2.52)
        self.assertEqual(ev[0]["content"], "10派25.2元转8股")

    def test_no_cash_is_not_an_event(self):
        ev = dv.parse("600000", kline("sh600000", [
            ("2026-05-06", el("0", "2026-05-06", "2026-05-05", text="10转4股")),
            ("2026-05-07", el("", "2026-05-07", "2026-05-06", text="10送2股"))]))
        self.assertEqual(ev, [])

    def test_ex_date_falls_back_to_the_row(self):
        e = el("3", "", "2026-06-24")
        ev = dv.parse("600000", kline("sh600000", [("2026-06-25", e)]))
        self.assertEqual(ev[0]["ex_date"], "2026-06-25")

    def test_an_answer_without_the_stock_is_a_failure(self):
        with self.assertRaises(dv.FetchError):
            dv.parse("600000", json.dumps({"code": 1, "msg": "bad", "data": {}}).encode())
        with self.assertRaises(dv.FetchError):
            dv.parse("600000", b"<html>501</html>")

    def test_a_stock_without_bars_in_range_has_no_events(self):
        body = json.dumps({"code": 0, "data": {"sh600000": {"day": []}}}).encode()
        self.assertEqual(dv.parse("600000", body), [])

    def test_market_prefix(self):
        self.assertEqual(dv.symbol("600000"), "sh600000")
        self.assertEqual(dv.symbol("688981"), "sh688981")
        self.assertEqual(dv.symbol("000001"), "sz000001")
        self.assertEqual(dv.symbol("300750"), "sz300750")

    def test_only_shanghai_and_shenzhen_stocks(self):
        self.assertEqual(dv.stocks(["600000", "000001", "300750", "688981", "510300",
                                    "159915", "830799", "920001", "430047"]),
                         ["000001", "300750", "600000", "688981"])


class Daily(Base):
    def test_only_stocks_whose_factor_moved_are_fetched(self):
        md.ingest([rec("600000", [1, 1, 1, 1, 1, 1.05, 1.05]),   # ex-date 11-09
                   rec("000001", [1] * 7),                       # nothing
                   rec("510300", [1, 1, 1, 1, 1, 1.1, 1.1])],    # a fund: ignored
                  quiet=True)
        self.scan({"600000": ["2023-01-01", "2026-11-05"],
                   "000001": ["2023-01-01", "2026-11-05"]})
        fake = Fake({"600000": kline("sh600000", [
            ("2026-11-09", el("5", "2026-11-09", "2026-11-06"))])})
        out = dv.update(end="2026-11-10", get=fake, pace=0)
        self.assertEqual([c for c, _ in fake.calls], ["600000"])
        # The window reaches back before the move: the source's factor can
        # land days after the real ex-date.
        self.assertIn("sh600000,day,2026-09-30,2026-11-10", fake.calls[0][1])
        ev = dv.load()
        self.assertEqual(ev[["code", "ex_date"]].values.tolist(), [["600000", "2026-11-09"]])
        self.assertAlmostEqual(ev["dps"].iloc[0], 0.5)
        sc = dv.load_scan()
        self.assertEqual(sc["600000"], ["2023-01-01", "2026-11-10"])
        self.assertEqual(sc["000001"], ["2023-01-01", "2026-11-10"])
        self.assertNotIn("510300", sc)
        self.assertEqual(out["fetched"], 1)
        self.assertEqual(out["failed"], 0)

    def test_a_failed_fetch_keeps_the_old_coverage_and_is_retried(self):
        md.ingest([rec("600000", [1, 1, 1, 1, 1, 1.05, 1.05]),
                   rec("000001", [1] * 7)], quiet=True)
        self.scan({"600000": ["2023-01-01", "2026-11-05"],
                   "000001": ["2023-01-01", "2026-11-05"]})
        out = dv.update(end="2026-11-10", get=Fake(fail={"600000"}), pace=0)
        self.assertEqual(out["failed"], 1)
        sc = dv.load_scan()
        self.assertEqual(sc["600000"], ["2023-01-01", "2026-11-05"])
        self.assertEqual(sc["000001"], ["2023-01-01", "2026-11-10"])
        fake = Fake({"600000": kline("sh600000", [
            ("2026-11-09", el("5", "2026-11-09", "2026-11-06"))])})
        dv.update(end="2026-11-10", get=fake, pace=0)
        self.assertEqual([c for c, _ in fake.calls], ["600000"])
        self.assertEqual(dv.load_scan()["600000"], ["2023-01-01", "2026-11-10"])
        self.assertEqual(len(dv.load()), 1)

    def test_a_second_run_fetches_nothing(self):
        md.ingest([rec("600000", [1, 1, 1, 1, 1, 1.05, 1.05])], quiet=True)
        self.scan({"600000": ["2023-01-01", "2026-11-05"]})
        dv.update(end="2026-11-10", get=Fake(), pace=0)
        fake = Fake()
        dv.update(end="2026-11-10", get=fake, pace=0)
        self.assertEqual(fake.calls, [])

    def test_unscanned_stocks_are_filled_from_the_start_up_to_a_cap(self):
        md.ingest([rec(c, [1] * 7) for c in ("600000", "600001", "600002")], quiet=True)
        fake = Fake({"600001": kline("sh600001", [
            ("2024-07-01", el("2", "2024-07-01", "2024-06-28"))])})
        out = dv.update(end="2026-11-10", get=fake, pace=0, new_cap=2, since="2023-01-01")
        self.assertEqual([c for c, _ in fake.calls], ["600000", "600001"])
        self.assertIn(",day,2023-01-01,2026-11-10,", fake.calls[0][1])
        sc = dv.load_scan()
        self.assertEqual(sc["600000"], ["2023-01-01", "2026-11-10"])
        self.assertNotIn("600002", sc)
        self.assertEqual(out["unscanned"], 1)
        fake = Fake()
        dv.update(end="2026-11-10", get=fake, pace=0, new_cap=2, since="2023-01-01")
        self.assertEqual([c for c, _ in fake.calls], ["600002"])

    def test_a_refetch_replaces_the_events_inside_its_window(self):
        md.ingest([rec("600000", [1, 1, 1, 1, 1, 1.05, 1.05])], quiet=True)
        self.scan({"600000": ["2023-01-01", "2026-11-05"]})
        dv._merge({"600000": ("2023-01-01", "2026-11-05", [
            {"code": "600000", "ex_date": "2024-07-01", "record_date": "2024-06-28",
             "dps": 0.2, "fiscal_year": "2023", "content": "10派2元"},
            {"code": "600000", "ex_date": "2026-10-20", "record_date": "2026-10-19",
             "dps": 9.9, "fiscal_year": "2026", "content": "wrong"}])})
        fake = Fake({"600000": kline("sh600000", [
            ("2026-10-20", el("1", "2026-10-20", "2026-10-19", "2026")),
            ("2026-11-09", el("5", "2026-11-09", "2026-11-06"))])})
        dv.update(end="2026-11-10", get=fake, pace=0)
        ev = dv.load().set_index("ex_date")["dps"].to_dict()
        self.assertEqual(ev, {"2024-07-01": 0.2, "2026-10-20": 0.1, "2026-11-09": 0.5})

    def test_coverage_without_a_fetch_stops_at_the_stocks_last_bar(self):
        # 600000's bars stop at 11-04 (suspended, or tonight's pull missed
        # it); 000001's at 11-06. Moving their coverage to 11-10 would hide a
        # factor move on those days once the bars arrive.
        md.ingest([rec("600000", [1, 1, 1], DATES[:3]),
                   rec("000001", [1] * 5, DATES[:5]),
                   rec("000002", [1] * 7)], quiet=True)
        self.scan({"600000": ["2023-01-01", "2026-11-04"],
                   "000001": ["2023-01-01", "2026-11-03"],
                   "000002": ["2023-01-01", "2026-11-03"]})
        fake = Fake()
        dv.update(end="2026-11-10", get=fake, pace=0, new_cap=0)
        self.assertEqual(fake.calls, [])
        sc = dv.load_scan()
        self.assertEqual(sc["600000"], ["2023-01-01", "2026-11-04"])
        self.assertEqual(sc["000001"], ["2023-01-01", "2026-11-06"])
        self.assertEqual(sc["000002"], ["2023-01-01", "2026-11-10"])
        # The late bars land with a move on 11-09: it is still found.
        md.ingest([rec("000001", [1, 1, 1, 1, 1, 1.05, 1.05])], quiet=True)
        fake = Fake()
        dv.update(end="2026-11-10", get=fake, pace=0, new_cap=0)
        self.assertEqual([c for c, _ in fake.calls], ["000001"])


    def test_a_move_on_resumption_after_a_long_suspension_is_found(self):
        # Fetched while suspended: coverage is past its last bar (09-01) by
        # more than the lookback, and the factor steps on the first new bar.
        dates = ["2026-08-28", "2026-08-31", "2026-09-01", "2026-11-09", "2026-11-10"]
        md.ingest([rec("600000", [1, 1, 1, 1.05, 1.05], dates)], quiet=True)
        self.scan({"600000": ["2023-01-01", "2026-11-05"]})
        fake = Fake()
        dv.update(end="2026-11-10", get=fake, pace=0, new_cap=0)
        self.assertEqual([c for c, _ in fake.calls], ["600000"])

    def test_a_missing_factor_does_not_hide_a_later_move(self):
        r = rec("600000", [1, 1, 1, 1, 1, 1.05, 1.05])
        r["bars"][4]["f"] = float("nan")
        md.ingest([r], quiet=True)
        self.scan({"600000": ["2023-01-01", "2026-11-03"]})
        fake = Fake()
        dv.update(end="2026-11-10", get=fake, pace=0, new_cap=0)
        self.assertEqual([c for c, _ in fake.calls], ["600000"])

    def test_a_refusing_source_stops_the_night_early(self):
        codes = ["6000%02d" % i for i in range(10)]
        md.ingest([rec(c, [1] * 7) for c in codes], quiet=True)
        fake = Fake(fail=set(codes))
        out = dv.update(end="2026-11-10", get=fake, pace=0, max_failures=3)
        self.assertEqual(len(fake.calls), 3)
        self.assertTrue(out["stopped"])
        self.assertEqual(dv.load_scan(), {})

    def test_bad_answers_for_some_stocks_do_not_stop_the_night(self):
        # Only a refusing source stops the run: a fixed set of stocks the
        # source cannot answer must not block the ones sorted after them.
        codes = ["6000%02d" % i for i in range(10)]
        md.ingest([rec(c, [1] * 7) for c in codes], quiet=True)
        fake = Fake(bad=set(codes[:6]))
        out = dv.update(end="2026-11-10", get=fake, pace=0, max_failures=3)
        self.assertEqual(len(fake.calls), 10)
        self.assertFalse(out["stopped"])
        self.assertEqual(sorted(dv.load_scan()), codes[6:])

class Backfill(Base):
    def test_fills_what_is_not_covered_from_the_start_and_resumes(self):
        md.ingest([rec(c, [1] * 7) for c in ("600000", "600001", "600002")], quiet=True)
        self.scan({"600000": ["2023-01-01", "2026-11-10"]})
        fake = Fake()
        out = dv.backfill(since="2023-01-01", end="2026-11-10", get=fake, pace=0, limit=1)
        self.assertEqual([c for c, _ in fake.calls], ["600001"])
        self.assertEqual(out["left"], 1)
        fake = Fake()
        out = dv.backfill(since="2023-01-01", end="2026-11-10", get=fake, pace=0)
        self.assertEqual([c for c, _ in fake.calls], ["600002"])
        self.assertEqual(out["left"], 0)
        self.assertEqual(set(dv.load_scan()), {"600000", "600001", "600002"})

    def test_an_earlier_start_extends_existing_coverage(self):
        md.ingest([rec("600000", [1] * 7)], quiet=True)
        self.scan({"600000": ["2024-01-01", "2026-11-10"]})
        fake = Fake()
        dv.backfill(since="2023-01-01", end="2026-11-10", get=fake, pace=0)
        self.assertIn(",day,2023-01-01,2026-11-10,", fake.calls[0][1])
        self.assertEqual(dv.load_scan()["600000"], ["2023-01-01", "2026-11-10"])

    def test_an_earlier_range_keeps_the_later_events(self):
        md.ingest([rec("600000", [1] * 7)], quiet=True)
        dv._merge({"600000": ("2023-01-01", "2026-11-10", [
            {"code": "600000", "ex_date": "2024-07-01", "record_date": "2024-06-28",
             "dps": 0.2, "fiscal_year": "2023", "content": "10派2元"}])})
        fake = Fake({"600000": kline("sh600000", [
            ("2019-07-01", el("1", "2019-07-01", "2019-06-28", "2018"))])})
        dv.backfill(since="2018-01-01", end="2022-12-31", get=fake, pace=0)
        self.assertEqual(sorted(dv.load()["ex_date"]), ["2019-07-01", "2024-07-01"])
        self.assertEqual(dv.load_scan()["600000"], ["2018-01-01", "2026-11-10"])

    def test_a_range_with_a_gap_does_not_claim_the_gap(self):
        md.ingest([rec("600000", [1] * 7)], quiet=True)
        self.scan({"600000": ["2024-01-01", "2026-11-10"]})
        dv.backfill(since="2018-01-01", end="2020-12-31", get=Fake(), pace=0)
        self.assertEqual(dv.load_scan()["600000"], ["2024-01-01", "2026-11-10"])

    def test_stops_after_repeated_failures_and_keeps_what_it_got(self):
        codes = ["6000%02d" % i for i in range(10)]
        md.ingest([rec(c, [1] * 7) for c in codes], quiet=True)
        fake = Fake(fail=set(codes[1:]))
        out = dv.backfill(since="2023-01-01", end="2026-11-10", get=fake, pace=0,
                          max_failures=3, backoff=())
        self.assertTrue(out["stopped"])
        self.assertEqual(len(fake.calls), 4)
        self.assertEqual(set(dv.load_scan()), {codes[0]})

    def test_writes_wait_for_the_store_write_lock(self):
        md.ingest([rec("600000", [1] * 7)], quiet=True)
        os.makedirs(dv.LOCK)
        with open(os.path.join(dv.LOCK, "pid"), "w") as f:
            f.write(str(os.getpid()))
        with self.assertRaises(dv.LockBusy):
            dv.backfill(since="2023-01-01", end="2026-11-10", get=Fake(), pace=0,
                        lock_wait=0)
        self.assertEqual(dv.load_scan(), {})
        self.assertTrue(os.path.isdir(dv.LOCK))   # someone else's lock stays

    def test_a_stale_lock_is_taken_over(self):
        md.ingest([rec("600000", [1] * 7)], quiet=True)
        os.makedirs(dv.LOCK)
        with open(os.path.join(dv.LOCK, "pid"), "w") as f:
            f.write("999999999")
        dv.backfill(since="2023-01-01", end="2026-11-10", get=Fake(), pace=0, lock_wait=0)
        self.assertIn("600000", dv.load_scan())
        self.assertFalse(os.path.isdir(dv.LOCK))


class Store(Base):
    def test_files_are_replaced_atomically_and_readable(self):
        dv._merge({"600000": ("2023-01-01", "2026-11-10", [
            {"code": "600000", "ex_date": "2024-07-01", "record_date": "2024-06-28",
             "dps": 0.2, "fiscal_year": "2023", "content": "10派2元"}])})
        self.assertEqual(os.listdir(TMP).count("dividends.parquet.tmp"), 0)
        df = pd.read_parquet(dv.EVENTS)
        self.assertEqual(list(df.columns), dv.COLUMNS)
        with open(dv.SCAN, encoding="utf-8") as f:
            doc = json.load(f)
        self.assertEqual(doc["codes"]["600000"], ["2023-01-01", "2026-11-10"])

    def test_empty_store_reads_as_empty(self):
        self.assertEqual(len(dv.load()), 0)
        self.assertEqual(list(dv.load().columns), dv.COLUMNS)
        self.assertEqual(dv.load_scan(), {})


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
