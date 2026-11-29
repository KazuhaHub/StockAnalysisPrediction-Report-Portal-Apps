"""ETF flows across days without share data: the SSE gap is backfilled, a
change that still spans several trading days is a merged value, and merged
values stay out of single-day statistics."""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import numpy as np
    import pandas as pd
    import pyarrow  # noqa: F401  (parquet engine)
except ImportError:  # CI sets MM_REQUIRE_PANDAS
    if os.environ.get("MM_REQUIRE_PANDAS"):
        raise
    pd = None

PANEL = Path(__file__).resolve().parent.parent / "workspace" / "analysis" / "panel"
sys.path.insert(0, str(PANEL))
sys.path.insert(0, str(PANEL / "feed"))


def days(n, start="2026-03-02"):
    return list(pd.bdate_range(start, periods=n))


@unittest.skipIf(pd is None, "pandas not installed")
class MergedSpans(unittest.TestCase):
    def setUp(self):
        import flow
        self.flow = flow

    def test_a_four_day_gap_is_one_merged_value_spanning_five_days(self):
        cal = pd.DatetimeIndex(days(7))
        observed = [cal[0], cal[1], cal[6]]          # cal[2..5] have no shares
        sh = pd.DataFrame({"date": observed, "code": "510300",
                           "shares": [100e8, 101e8, 111e8], "ex": "SH"})
        nv = pd.DataFrame({"date": cal, "code": "510300", "nav": 2.0})
        got = self.flow.compute_flows(sh, nv, cal).set_index("date")
        self.assertEqual(list(got.index), [cal[1], cal[6]])
        self.assertEqual(got.loc[cal[1], "span"], 1)
        self.assertEqual(got.loc[cal[6], "span"], 5)
        self.assertAlmostEqual(got.loc[cal[6], "flow"], 20.0)   # (111-101) x 2, in 100M
        # Nothing is invented for the days without shares.
        self.assertNotIn(cal[3], got.index)


@unittest.skipIf(pd is None, "pandas not installed")
class Metrics(unittest.TestCase):
    """metrics.main end to end on synthetic stores: the merged last day is
    not the latest single-day flow and breaks a streak; window sums keep it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        cal = pd.DatetimeIndex(days(260))
        rng = np.random.default_rng(1)
        flows = rng.normal(0, 30, len(cal))
        flows[-13] = -10.0          # the streak starts after an outflow
        flows[-12:-5] = 50.0        # a seven-day inflow streak
        flows[-5:] = 10.0           # five more positive days, the last merged
        span = np.ones(len(cal), dtype=int)
        span[-1] = 5
        nf = pd.DataFrame({"date": cal, "code": "510300", "flow": flows, "span": span,
                           "cat": "沪深300", "name": "x", "ex": "SH"})
        nf.loc[len(nf) - 1, "flow"] = 1387.5
        # The four gap days have no SSE flow at all.
        nf = nf.drop(index=range(len(nf) - 5, len(nf) - 1)).reset_index(drop=True)
        nf.to_parquet(self.data / "flow.parquet", index=False)
        pd.DataFrame({"沪深300": nf.set_index("date")["flow"]}).rename_axis("date").to_parquet(
            self.data / "flow_bycat.parquet")
        pd.DataFrame({"date": cal, "code": "510300", "amount": 100.0}).to_parquet(
            self.data / "amount.parquet", index=False)
        close = 3000 + np.cumsum(rng.normal(0, 10, len(cal)))
        pd.DataFrame({"date": cal, "open": close, "high": close, "low": close, "close": close}).to_parquet(
            self.data / "index.parquet", index=False)
        pd.DataFrame({"date": cal, "sh_ye": 1.0, "sz_ye": 1.0}).to_parquet(
            self.data / "margin.parquet", index=False)
        pd.DataFrame({"date": cal, "code": "510300", "shares": 1.0, "ex": "SH"}).to_parquet(
            self.data / "shares.parquet", index=False)
        pd.DataFrame({"date": cal, "code": "510300", "nav": 1.0}).to_parquet(
            self.data / "nav.parquet", index=False)
        import metrics
        self.metrics = metrics
        p = patch.object(metrics, "DATA", str(self.data))
        p.start()
        self.addCleanup(p.stop)
        self.cal = cal

    def run_metrics(self):
        self.metrics.main()
        with open(self.data / "metrics.json", encoding="utf-8") as f:
            return json.load(f)

    def test_the_merged_last_day_is_not_a_single_day_flow(self):
        m = self.run_metrics()
        c = m["current"]
        self.assertIsNone(c["last_nf"])
        self.assertEqual(c["last_span"], 5)
        self.assertEqual(c["last_merged"], 1387.5)
        # Window sums stay exact: the merged value covers the gap days.
        self.assertEqual(c["last5"], 1388)

    def test_the_merged_day_and_the_gap_break_streaks(self):
        m = self.run_metrics()
        self.assertEqual(m["current"]["streak_pos"], 0)
        top = m["runs_top"][0]
        self.assertEqual(top["days"], 7)
        self.assertEqual(top["end"], str(self.cal[-6].date()))

    def test_a_day_without_sse_shares_yet_does_not_become_the_latest_day(self):
        # Shanghai publishes shares the next day: after the close the index
        # and turnover already have today.
        nxt = self.cal[-1] + pd.offsets.BDay(1)
        for name, extra in (("index.parquet", {"open": 3000.0, "high": 3000.0, "low": 3000.0, "close": 3000.0}),
                            ("amount.parquet", {"code": "510300", "amount": 100.0})):
            df = pd.read_parquet(self.data / name)
            pd.concat([df, pd.DataFrame([{"date": nxt, **extra}])]).to_parquet(self.data / name, index=False)
        m = self.run_metrics()
        self.assertEqual(m["current"]["last_date"], str(self.cal[-1].date()))
        self.assertEqual(m["current"]["last_span"], 5)

    def test_series_mark_the_merged_value_and_leave_gap_days_empty(self):
        m = self.run_metrics()
        s = m["series"]
        self.assertEqual(s["dates"][-1], str(self.cal[-1].date()))
        self.assertEqual(s["nf"][-1], 1387.5)
        self.assertEqual(s["nf_span"][-1], 5)
        self.assertEqual(s["nf"][-5:-1], [None] * 4)
        self.assertEqual(m["scope"]["merged_days"], 1)

    def test_category_windows_are_trading_days_back_from_the_latest_day(self):
        m = self.run_metrics()
        w = {x["key"]: x for x in m["broad"]["windows"]}
        self.assertEqual(list(w), ["1", "2", "3", "5", "7", "20", "ytd"])
        self.assertEqual(w["5"]["start"], str(self.cal[-5].date()))
        self.assertEqual(w["5"]["end"], str(self.cal[-1].date()))
        self.assertEqual(w["5"]["days"], 5)
        self.assertEqual(w["ytd"]["start"], str(self.cal[self.cal.year == self.cal[-1].year][0].date()))

    def test_a_short_window_inside_a_merged_value_has_no_value(self):
        # The last value spans five trading days: one, two or three days
        # cannot be told apart from it, so they show nothing, not 1387.5.
        m = self.run_metrics()
        w = {x["key"]: x for x in m["broad"]["windows"]}
        for k in ("1", "2", "3"):
            self.assertIsNone(w[k]["values"]["沪深300"], k)
            self.assertEqual(w[k]["missing"]["沪深300"], 1, k)
        self.assertEqual(w["5"]["values"]["沪深300"], 1387.5)
        self.assertEqual(w["5"]["missing"]["沪深300"], 0)
        self.assertAlmostEqual(w["20"]["values"]["沪深300"], m["current"]["last20"], delta=0.5)


@unittest.skipIf(pd is None, "pandas not installed")
class DailyTotal(unittest.TestCase):
    def test_one_fund_missing_a_day_does_not_merge_the_whole_day(self):
        import metrics
        d = pd.Timestamp("2026-11-20")
        f = pd.DataFrame({"date": [d] * 4, "code": list("abcd"), "flow": [1.0, 2.0, 3.0, 4.0],
                          "span": [1, 1, 1, 3]})
        nf, span = metrics.sse_daily(f)
        self.assertEqual(nf[d], 10.0)
        self.assertEqual(span[d], 1)
        f["span"] = [5, 5, 5, 1]
        self.assertEqual(metrics.sse_daily(f)[1][d], 5)
        # Weighed by money: one heavyweight's multi-day change merges the day.
        f["span"], f["flow"] = [1, 1, 1, 4], [1.0, 1.0, 1.0, 500.0]
        self.assertEqual(metrics.sse_daily(f)[1][d], 4)


COLS = ["date", "code", "flow", "span", "cat", "ex"]


@unittest.skipIf(pd is None, "pandas not installed")
class CategoryWindows(unittest.TestCase):
    """Per-category window totals count only flows whose whole span lies
    inside the window, and say how many funds the window misses."""

    def setUp(self):
        import metrics
        self.metrics = metrics
        self.dates = pd.DatetimeIndex(days(10))
        d = self.dates
        rows = [(d[i], "510300", 10.0, 1, "沪深300", "SH") for i in range(1, 10)]
        # A Shenzhen fund seen on days 0, 3 and 8: nothing yet for day 9.
        rows += [(d[3], "159919", 30.0, 3, "沪深300", "SZ"), (d[8], "159919", 50.0, 5, "沪深300", "SZ")]
        # A Shenzhen-only category whose last value spans six days.
        rows += [(d[3], "159915", 3.0, 3, "创业板指", "SZ"), (d[9], "159915", 60.0, 6, "创业板指", "SZ")]
        self.flow = pd.DataFrame(rows, columns=COLS)

    def windows(self, ns, **kw):
        got = self.metrics.category_windows(self.flow, self.dates, ["沪深300", "创业板指"], ns, **kw)
        return {w["key"]: w for w in got}

    def test_one_day(self):
        w = self.windows([1])["1"]
        self.assertEqual((w["start"], w["end"]), (str(self.dates[9].date()),) * 2)
        self.assertEqual(w["values"], {"沪深300": 10.0, "创业板指": None})
        self.assertEqual(w["missing"], {"沪深300": 1, "创业板指": 1})
        self.assertEqual(w["funds"], {"沪深300": 2, "创业板指": 1})

    def test_a_value_reaching_before_the_window_is_left_out(self):
        w = self.windows([2])["2"]
        self.assertEqual(w["values"]["沪深300"], 20.0)       # not 70 with the merged 50
        self.assertEqual(w["missing"]["沪深300"], 1)

    def test_a_value_whose_whole_span_is_inside_counts(self):
        w = self.windows([7])["7"]
        self.assertEqual(w["values"], {"沪深300": 120.0, "创业板指": 60.0})
        # 159919 has no day-9 share yet; 159915's day-3 value reaches day 1.
        self.assertEqual(w["missing"], {"沪深300": 1, "创业板指": 1})

    def test_a_fully_observed_window_misses_nothing(self):
        self.flow = self.flow[self.flow["code"] == "510300"]
        w = self.windows([9])["9"]
        self.assertEqual(w["values"], {"沪深300": 90.0, "创业板指": None})
        self.assertEqual(w["missing"], {"沪深300": 0, "创业板指": 0})
        self.assertEqual(w["funds"], {"沪深300": 1, "创业板指": 0})

    def test_a_fund_its_exchange_left_behind_is_gone_but_its_flows_stay(self):
        # 159919 stopped on day 3 while 159915, also Shenzhen, reached day 9:
        # more than two days behind its exchange, it is no longer expected,
        # yet the flows it had still count.
        self.flow = self.flow[~((self.flow["code"] == "159919") & (self.flow["date"] == self.dates[8]))]
        w = self.windows([1, 9], stale=2)
        self.assertEqual(w["1"]["funds"]["沪深300"], 1)
        self.assertEqual(w["1"]["missing"]["沪深300"], 0)
        self.assertEqual(w["9"]["values"]["沪深300"], 120.0)    # 90 + 159919's 30

    def test_a_whole_exchange_behind_is_a_gap_not_gone_funds(self):
        # No Shenzhen share since day 3 at all: the funds are missing, not gone.
        self.flow = self.flow[self.flow["date"] <= self.dates[3]].copy()
        self.flow = pd.concat([self.flow, pd.DataFrame(
            [(self.dates[i], "510300", 10.0, 1, "沪深300", "SH") for i in range(4, 10)], columns=COLS)])
        w = self.windows([1], stale=2)["1"]
        self.assertEqual(w["missing"], {"沪深300": 1, "创业板指": 1})

    def test_shares_first_seen_after_the_window_start_do_not_cover_it(self):
        # Shenzhen snapshots began on day 6: three days of flow are not the
        # year to date, nor seven days.
        self.flow = pd.DataFrame([(self.dates[i], "159915", 1.0, 1, "创业板指", "SZ") for i in (7, 8, 9)]
                                 + [(self.dates[i], "510300", 1.0, 1, "沪深300", "SH") for i in range(1, 10)],
                                 columns=COLS)
        w = self.windows([3, 7, "ytd"])
        self.assertEqual(w["3"]["missing"]["创业板指"], 0)
        self.assertEqual(w["7"]["values"]["创业板指"], 3.0)
        self.assertEqual(w["7"]["missing"]["创业板指"], 1)
        self.assertEqual(w["ytd"]["missing"]["创业板指"], 1)
        # The fund seen from day 0 covers every window.
        self.assertEqual(w["ytd"]["missing"]["沪深300"], 0)

    def test_a_flow_on_a_day_outside_the_index_calendar_still_counts(self):
        dates = self.dates.delete(8)                  # no index/turnover on day 8
        got = self.metrics.category_windows(self.flow, dates, ["沪深300"], [2])
        # Day 8 sits between the window's two days: its 10 is inside.
        self.assertEqual(got[0]["values"]["沪深300"], 30.0)

    def test_an_old_flow_table_without_spans_is_read_as_single_days(self):
        self.flow = self.flow.drop(columns=["span"])
        self.assertEqual(self.windows([2])["2"]["values"]["沪深300"], 70.0)

    def test_year_to_date_starts_at_the_first_day_of_the_latest_year(self):
        self.dates = pd.DatetimeIndex(days(6, "2026-12-29"))
        self.flow = pd.DataFrame([(d, "510300", 1.0, 1, "沪深300", "SH") for d in self.dates[1:]],
                                 columns=COLS)
        w = self.windows(["ytd"])["ytd"]
        self.assertEqual(w["start"], "2027-01-01")
        self.assertEqual(w["days"], 3)
        self.assertEqual(w["values"]["沪深300"], 3.0)


@unittest.skipIf(pd is None, "pandas not installed")
class Backfill(unittest.TestCase):
    def setUp(self):
        import shares
        self.shares = shares
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in (("STORE", os.path.join(tmp.name, "shares.parquet")), ("THROTTLE", 0)):
            p = patch.object(shares, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.cal = [d.date() for d in days(10, "2026-11-09")]   # 11-09 .. 11-20
        held = [self.cal[i] for i in (0, 1, 2, 3, 4, 9)]          # 11-16 .. 11-19 missing
        self.store = self.shares._append(self.shares._load(), pd.DataFrame(
            {"date": pd.to_datetime(held), "code": "510300", "shares": 1.0, "ex": "SH"}))
        self.calls = []

    def fetch(self, day):
        self.calls.append(day)
        return pd.DataFrame({"date": [day], "code": ["510300"], "shares": [2.0], "ex": ["SH"]})

    def test_fills_the_missing_sse_days_then_a_rerun_is_a_no_op(self):
        with patch.object(self.shares, "universe", lambda: pd.DataFrame(
                {"基金代码": ["510300"], "ex": ["SH"], "cat": ["沪深300"], "name": ["x"]})):
            store, filled = self.shares.fill_gaps(self.store, self.cal[-1], self.cal, fetch=self.fetch)
            self.assertEqual(filled, self.cal[5:9])
            self.assertEqual(self.calls, self.cal[5:9])
            have = set(self.shares._load()["date"].dt.date)
            self.assertTrue(set(self.cal) <= have)
            self.calls.clear()
            _, again = self.shares.fill_gaps(store, self.cal[-1], self.cal, fetch=self.fetch)
            self.assertEqual(again, [])
            self.assertEqual(self.calls, [])

    def test_a_day_the_source_cannot_give_stays_missing_for_the_next_run(self):
        with patch.object(self.shares, "universe", lambda: pd.DataFrame(
                {"基金代码": ["510300"], "ex": ["SH"], "cat": ["沪深300"], "name": ["x"]})):
            _, filled = self.shares.fill_gaps(
                self.store, self.cal[-1], self.cal,
                fetch=lambda d: None if d == self.cal[6] else self.fetch(d))
        self.assertNotIn(self.cal[6], filled)
        self.assertNotIn(self.cal[6], set(self.shares._load()["date"].dt.date))

    def test_never_reaches_before_the_first_sse_day_or_past_upto(self):
        with patch.object(self.shares, "universe", lambda: pd.DataFrame(
                {"基金代码": ["510300"], "ex": ["SH"], "cat": ["沪深300"], "name": ["x"]})):
            early = [dt.date(2026, 11, 2)] + self.cal
            self.shares.fill_gaps(self.store, self.cal[6], early, fetch=self.fetch)
        self.assertEqual(self.calls, self.cal[5:7])


if __name__ == "__main__":
    unittest.main()
