"""ETF flows across days without share data: the SSE gap is backfilled, a
change that still spans several trading days is a merged value, and merged
values stay out of single-day statistics."""
import contextlib
import csv
import datetime as dt
import io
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

    def test_category_flows_keep_the_merged_last_value_apart(self):
        # The page sums any window from these; the last value spans five
        # trading days, so a window of one to four days cannot use it.
        m = self.run_metrics()
        f = m["broad"]["flows"]
        cal = f["cal"]
        self.assertEqual(cal[-1], str(self.cal[-1].date()))
        n = len(cal) - 1
        self.assertEqual(f["merged"]["沪深300"], [[n - 4, n, 1387.5]])
        self.assertEqual(f["single"]["沪深300"][-5:], [None] * 5)
        self.assertEqual(f["funds"], [{"cat": "沪深300", "ex": "SH", "first": -1, "last": n,
                                       "gaps": [[n - 4, n]]}])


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
class CategoryFlows(unittest.TestCase):
    """What the page needs to total any window: per-category single-day sums,
    merged values with the days they span, and each fund's observed days."""

    def setUp(self):
        import metrics
        self.metrics = metrics
        self.dates = pd.DatetimeIndex(days(10))
        d = self.dates
        rows = [(d[i], "510300", 10.0, 1, "沪深300", "SH") for i in range(1, 10)]
        rows += [(d[3], "159919", 30.0, 3, "沪深300", "SZ"), (d[8], "159919", 50.0, 5, "沪深300", "SZ")]
        rows += [(d[9], "159915", 60.0, 2, "创业板指", "SZ")]
        self.flow = pd.DataFrame(rows, columns=COLS)

    def flows(self, dates=None):
        return self.metrics.category_flows(self.flow, self.dates if dates is None else dates,
                                           ["沪深300", "创业板指"])

    def test_a_fund_with_its_whole_history_says_so(self):
        # Only funds the share store holds from listing (seeded) are marked:
        # the page may then take a first share inside a range as the listing.
        f = self.metrics.category_flows(self.flow, self.dates, ["沪深300", "创业板指"],
                                        listed={"510300", "159915"})
        mark = {x["ex"] + x["cat"] + str(x["first"]): x.get("listed", False) for x in f["funds"]}
        self.assertEqual(sorted(mark.values()), [False, False, True])
        self.assertTrue(all("listed" not in x for x in self.flows()["funds"]))

    def test_the_seeded_funds_are_read_from_the_share_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "shares_seeded.json")
            self.assertEqual(self.metrics.seeded_codes(path), set())
            with open(path, "w") as fh:
                json.dump({"seeded": ["510300"], "pending": ["589200"], "done": None}, fh)
            self.assertEqual(self.metrics.seeded_codes(path), {"510300"})

    def test_single_days_and_merged_values_are_apart(self):
        f = self.flows()
        self.assertEqual(f["cal"], [str(x.date()) for x in self.dates])
        self.assertEqual(f["single"]["沪深300"], [None] + [10.0] * 9)
        self.assertEqual(f["single"]["创业板指"], [None] * 10)
        self.assertEqual(f["merged"]["沪深300"], [[1, 3, 30.0], [4, 8, 50.0]])
        self.assertEqual(f["merged"]["创业板指"], [[8, 9, 60.0]])

    def test_funds_carry_first_and_last_observation_and_gaps(self):
        f = self.flows()
        self.assertEqual(f["funds"], [
            {"cat": "创业板指", "ex": "SZ", "first": 7, "last": 9, "gaps": [[8, 9]]},
            {"cat": "沪深300", "ex": "SZ", "first": 0, "last": 8, "gaps": [[1, 3], [4, 8]]},
            {"cat": "沪深300", "ex": "SH", "first": 0, "last": 9, "gaps": []},
        ])

    def test_a_flow_on_a_day_outside_the_index_calendar_keeps_its_day(self):
        f = self.flows(self.dates.delete(8))
        self.assertIn(str(self.dates[8].date()), f["cal"])
        self.assertEqual(len(f["cal"]), 10)

    def test_nothing_after_the_last_index_day(self):
        f = self.flows(self.dates[:-1])
        self.assertEqual(f["cal"][-1], str(self.dates[8].date()))
        self.assertEqual(f["merged"]["创业板指"], [])

    def test_a_span_counted_on_another_calendar_starts_after_the_previous_share(self):
        # flow.py counts spans on its own calendar: one day more than here
        # (day 6 is missing from both the index and the flows).
        self.flow = self.flow[self.flow["date"] != self.dates[6]]
        self.flow.loc[(self.flow["code"] == "159919") & (self.flow["date"] == self.dates[8]), "span"] = 5
        f = self.flows(self.dates.delete(6))
        self.assertIn([4, 7, 50.0], f["merged"]["沪深300"])   # from right after day 3, not day 3
        sz = [x for x in f["funds"] if x["ex"] == "SZ" and x["cat"] == "沪深300"][0]
        self.assertEqual(sz["gaps"], [[1, 3], [4, 7]])

    def test_an_old_flow_table_without_spans_still_finds_its_gaps(self):
        # The gap between two shares is known from the days themselves; only
        # a fund's first value has no earlier share to measure from.
        self.flow = self.flow.drop(columns=["span"])
        f = self.flows()
        self.assertEqual(f["merged"]["沪深300"], [[4, 8, 50.0]])
        self.assertEqual(f["single"]["沪深300"][3], 40.0)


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


class Universe(unittest.TestCase):
    """The hand-curated fund table: every fund tracking 科创板200 is broad, in its own category."""

    def rows(self):
        import csv
        with open(PANEL / "feed" / "universe.csv", encoding="utf-8-sig") as fh:
            return list(csv.DictReader(fh))

    def test_every_star_market_200_fund_is_its_own_broad_category(self):
        import re
        tracks = [r for r in self.rows() if re.search(r"科创板?200", r["full2"] + r["基金简称"])]
        self.assertGreaterEqual(len(tracks), 12)
        self.assertEqual({r["基金代码"]: r["cat"] for r in tracks},
                         {r["基金代码"]: "科创200" for r in tracks})


# Broad-index ETFs by the index they track, as curated in universe.csv.
# Enhanced, dividend, free-cash-flow, sector and style variants stay 非宽基.
BROAD = {
    "科创100": "588030 588120 588190 588210 588220 588800 588880 588900 588980 589270 589950 589980",
    "科创综指": "589000 589050 589060 589080 589300 589500 589580 589600 589630 589660 589680 "
               "589770 589800 589860 589880 589890 589900 589990",
    "双创50": "588300 588310 588330 588350 588360 588380 588390 588400 588660 "
             "159012 159603 159780 159781 159782 159783",
    "中证A50": "512240 512250 560350 560820 561230 561750 562890 563080 563350 "
              "159136 159390 159591 159592 159593 159595 159596",
    "创业板指": "159808",
    "其他宽基": (
        "510020 510130 530100 530530 "                                   # 上证超大盘、中盘、580
        "512150 512550 560050 563000 159601 159602 "                     # 富时 / MSCI 中国A50
        "512060 512910 560380 561180 561200 561770 561880 562000 "       # 中证A100
        "159627 159630 159631 159661 159686 159923 "
        "515440 561730 561890 563330 159066 159078 "                     # 中证A股
        "159211 159212 159216 159219 159576 159706 159716 159721 159901 159961 159970 159975 "  # 深证100
        "512090 512160 512180 512360 512380 512520 512990 515160 515770 "  # MSCI 中国A股国际通
        "159902 "                                                         # 中小企业100
        "159150 159350 159578 159903 159943 159912 "                     # 深证50、主板50、成指、300
        "159287 159288 159289 159295 159541 159563 "                     # 创业板综指
        "159270 159571 159572 159573 159575 159814 159991"),             # 创业板200、创业板大盘
}


class BroadUniverse(unittest.TestCase):
    def test_each_broad_index_fund_is_in_its_category(self):
        with open(PANEL / "feed" / "universe.csv", encoding="utf-8-sig") as fh:
            got = {r["基金代码"]: r["cat"] for r in csv.DictReader(fh)}
        want = {c: cat for cat, codes in BROAD.items() for c in codes.split()}
        self.assertEqual({c: got.get(c) for c in want}, want)
        # Categories listed whole hold nothing else (no enhanced or stray fund).
        for cat in ("科创100", "科创综指", "双创50", "中证A50"):
            self.assertEqual(sorted(c for c, x in got.items() if x == cat), sorted(BROAD[cat].split()))

    def test_every_category_in_the_table_is_one_the_flows_keep(self):
        # flow.py reindexes the category table by CATS: a name missing there
        # (a typo in the CSV) would drop silently from the category figures.
        import ast
        src = (PANEL / "feed" / "flow.py").read_text(encoding="utf-8")
        cats = ast.literal_eval(src.split("CATS = ", 1)[1].split("]", 1)[0] + "]")
        with open(PANEL / "feed" / "universe.csv", encoding="utf-8-sig") as fh:
            used = {r["cat"] for r in csv.DictReader(fh)} - {"非宽基"}
        self.assertEqual(used, set(cats))


@unittest.skipIf(pd is None, "pandas not installed")
class NewCategory(unittest.TestCase):
    def test_new_categories_are_listed_and_coloured(self):
        import flow
        import metrics
        for cat in ("科创200", "科创100", "科创综指", "中证A50"):
            self.assertIn(cat, flow.CATS)
            self.assertLess(flow.CATS.index(cat), flow.CATS.index("其他宽基"))
            self.assertIn(cat, metrics.CAT_COLORS)
        self.assertEqual(set(flow.CATS), set(metrics.CAT_COLORS))
        self.assertEqual(len(set(metrics.CAT_COLORS.values())), len(metrics.CAT_COLORS))


@unittest.skipIf(pd is None, "pandas not installed")
class SeedNewCodes(unittest.TestCase):
    """A Shanghai fund added to the universe gets the share history the store
    already has for the others, once; a killed run resumes where it stopped."""

    def setUp(self):
        import shares
        self.shares = shares
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in (("STORE", os.path.join(tmp.name, "shares.parquet")), ("THROTTLE", 0)):
            p = patch.object(shares, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.cal = [d.date() for d in days(6, "2026-11-09")]
        self.store = shares._append(shares._load(), pd.DataFrame(
            {"date": pd.to_datetime(self.cal), "code": "510300", "shares": 1.0, "ex": "SH"}))
        self.uni = pd.DataFrame({"基金代码": ["510300", "589200", "159915"], "ex": ["SH", "SH", "SZ"],
                                 "cat": ["沪深300", "科创200", "创业板指"], "name": ["a", "b", "c"]})
        p = patch.object(shares, "universe", lambda: self.uni)
        p.start()
        self.addCleanup(p.stop)
        self.calls = []
        self.listed = self.cal[0]

    def fetch(self, day):
        self.calls.append(day)
        rows = [("510300", 1.0)] + ([("589200", 3.0)] if day >= self.listed else [])
        return pd.DataFrame({"date": [day] * len(rows), "code": [c for c, _ in rows],
                             "shares": [x for _, x in rows], "ex": "SH"})

    def held(self, code):
        df = self.shares._load()
        return sorted(df.loc[df["code"] == code, "date"].dt.date)

    def test_the_first_run_marks_what_is_held_and_fetches_nothing(self):
        self.uni = self.uni[self.uni["基金代码"] != "589200"]
        self.shares.seed_new_codes(self.store, fetch=self.fetch)
        self.assertEqual(self.calls, [])

    def test_a_new_fund_gets_every_held_day_once(self):
        self.uni, full = self.uni[self.uni["基金代码"] != "589200"], self.uni
        self.shares.seed_new_codes(self.store, fetch=self.fetch)
        self.uni = full
        store = self.shares.seed_new_codes(self.store, fetch=self.fetch)
        self.assertEqual(self.calls, self.cal)
        self.assertEqual(self.held("589200"), self.cal)
        self.calls.clear()
        self.shares.seed_new_codes(store, fetch=self.fetch)
        self.assertEqual(self.calls, [])

    def test_a_fund_listed_later_is_not_fetched_again_and_again(self):
        self.listed = self.cal[3]
        self.shares.seed_new_codes(self.store, fetch=self.fetch)   # no marker yet: 589200 is new
        self.assertEqual(self.held("589200"), self.cal[3:])
        self.calls.clear()
        self.shares.seed_new_codes(self.shares._load(), fetch=self.fetch)
        self.assertEqual(self.calls, [])

    def test_a_killed_run_resumes_after_the_last_saved_day(self):
        boom = self.cal[4]

        def dies(day):
            if day == boom:
                raise KeyboardInterrupt
            return self.fetch(day)
        with patch.object(self.shares, "SEED_CHUNK", 2):
            with self.assertRaises(KeyboardInterrupt):
                self.shares.seed_new_codes(self.store, fetch=dies)
            self.calls.clear()
            self.shares.seed_new_codes(self.shares._load(), fetch=self.fetch)
        self.assertEqual(self.calls, self.cal[4:])
        self.assertEqual(self.held("589200"), self.cal)

    def test_a_day_the_source_fails_stays_pending_until_it_comes(self):
        bad = self.cal[2]
        self.shares.seed_new_codes(self.store, fetch=lambda d: None if d == bad else self.fetch(d))
        self.assertNotIn(bad, self.held("589200"))
        self.calls.clear()
        self.shares.seed_new_codes(self.shares._load(), fetch=self.fetch)
        self.assertEqual(self.calls, [bad])
        self.assertEqual(self.held("589200"), self.cal)
        self.calls.clear()
        self.shares.seed_new_codes(self.shares._load(), fetch=self.fetch)
        self.assertEqual(self.calls, [])

    def test_a_run_out_of_time_stops_after_a_saved_chunk_and_the_next_resumes(self):
        def fetch(day):   # the budget is gone once the second day is fetched
            if day == self.cal[1]:
                self.clock = 10 ** 6
            return self.fetch(day)
        self.clock = 0
        out = io.StringIO()
        with patch.object(self.shares, "SEED_CHUNK", 2), \
                patch.object(self.shares, "_now", lambda: self.clock), \
                contextlib.redirect_stdout(out):
            self.shares.seed_new_codes(self.store, fetch=fetch)
        self.assertEqual(self.calls, self.cal[:2])
        self.assertIn("##progress 2/6", out.getvalue())
        self.calls.clear()
        with patch.object(self.shares, "SEED_CHUNK", 2):
            self.shares.seed_new_codes(self.shares._load(), fetch=self.fetch)
        self.assertEqual(self.calls, self.cal[2:])
        self.assertEqual(self.held("589200"), self.cal)

    def test_the_daily_run_seeds_a_fund_it_also_fetched_today(self):
        # The first run after the universe gains a fund: today's shares for it
        # are appended before seeding, yet it still gets the held days.
        with patch.object(self.shares, "fetch_sse", self.fetch), \
                patch.object(self.shares, "fetch_szse", lambda *a: None), \
                patch.object(self.shares, "fill_gaps", lambda old, upto: (old, [])):
            self.shares.daily()
        self.assertTrue(set(self.cal) <= set(self.held("589200")))


@unittest.skipIf(pd is None, "pandas not installed")
class AmountForNewCodes(unittest.TestCase):
    def test_a_fund_without_turnover_gets_its_history_others_the_last_days(self):
        import amount
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = os.path.join(tmp.name, "amount.parquet")
        pd.DataFrame({"date": pd.to_datetime([dt.date.today()]), "code": ["510300"],
                      "amount": [1.0]}).to_parquet(store, index=False)
        calls = {}

        def fetch(code, ex, start="2024-01-01"):
            calls[code] = start
            return pd.DataFrame({"date": pd.to_datetime([dt.date.today()]), "code": [code],
                                 "amount": [1.0]})
        with patch.object(amount, "STORE", store), patch.object(amount, "THROTTLE", 0), \
                patch.object(amount, "fetch", fetch), \
                patch.object(amount, "universe", lambda: [("510300", "SH"), ("589200", "SH")]):
            amount.daily()
        self.assertEqual(calls["589200"], amount.HISTORY_START)
        self.assertGreater(calls["510300"], amount.HISTORY_START)


@unittest.skipIf(pd is None, "pandas not installed")
class AmountSavesAsItGoes(unittest.TestCase):
    def test_a_killed_run_keeps_the_histories_it_fetched(self):
        import amount
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = os.path.join(tmp.name, "amount.parquet")
        calls = []

        def fetch(code, ex, start="2024-01-01"):
            if code == "589320":
                raise KeyboardInterrupt
            calls.append((code, start))
            return pd.DataFrame({"date": pd.to_datetime([dt.date.today()]), "code": [code],
                                 "amount": [1.0]})
        uni = [("589200", "SH"), ("589220", "SH"), ("589320", "SH")]
        with patch.object(amount, "STORE", store), patch.object(amount, "THROTTLE", 0), \
                patch.object(amount, "SAVE_EVERY", 1), patch.object(amount, "fetch", fetch), \
                patch.object(amount, "universe", lambda: uni):
            with self.assertRaises(KeyboardInterrupt):
                amount.daily()
            self.assertEqual(sorted(amount._load()["code"].unique()), ["589200", "589220"])


@unittest.skipIf(pd is None, "pandas not installed")
class NavFromSina(unittest.TestCase):
    """NAVs come from Sina, one request per fund for any span (eastmoney pages
    20 rows and throttles the server). The daily run updates every held fund
    first, then gives funds without NAVs their history within a time budget,
    saving as it goes, so a killed or cut-short run loses nothing and the next
    run carries on with the funds still without NAVs."""

    def setUp(self):
        import nav
        self.nav = nav
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = os.path.join(tmp.name, "nav.parquet")
        self.today = pd.Timestamp.today().normalize()
        pd.DataFrame({"date": [self.today - pd.Timedelta(days=3)], "code": ["510300"],
                      "nav": [1.0]}).to_parquet(self.store, index=False)
        self.codes = ["510300", "589200", "589220", "589320"]
        for name, value in (("STORE", self.store), ("THROTTLE", 0), ("SAVE_EVERY", 1),
                            ("universe", lambda: self.codes)):
            p = patch.object(nav, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.calls = []

    def fetch(self, code, start):
        self.calls.append((code, start))
        return pd.DataFrame({"date": [str(self.today.date())], "code": [code], "nav": [2.0]})

    def held(self):
        return sorted(self.nav._load()["code"].unique())

    def test_fetch_pages_through_sina_until_a_short_page(self):
        pages = {1: [{"fbrq": "2026-11-27 00:00:00", "jjjz": "0.91"},
                     {"fbrq": "2026-11-26 00:00:00", "jjjz": "0.8035"}],
                 2: [{"fbrq": "2026-11-25 00:00:00", "jjjz": "0.8114"}]}
        asked = []

        def get(params):
            asked.append(params)
            return {"result": {"status": {"code": 0},
                               "data": {"data": pages.get(params["page"], [])}}}
        with patch.object(self.nav, "_get", get), patch.object(self.nav, "PAGE", 2):
            df = self.nav.fetch("588140", "2024-01-01")
        self.assertEqual([a["page"] for a in asked], [1, 2])
        self.assertEqual(asked[0]["symbol"], "588140")
        self.assertEqual(asked[0]["datefrom"], "2024-01-01")
        self.assertEqual(list(df["date"]), ["2026-11-27", "2026-11-26", "2026-11-25"])
        self.assertEqual(list(df["nav"]), [0.91, 0.8035, 0.8114])
        with patch.object(self.nav, "_get", lambda params: {"result": {"data": {"data": []}}}):
            self.assertTrue(self.nav.fetch("999999", "2024-01-01").empty)

    def test_held_funds_first_from_their_last_nav_new_funds_from_history_start(self):
        with patch.object(self.nav, "fetch", self.fetch):
            self.nav.daily()
        self.assertEqual(self.calls[0], ("510300", str(
            (self.today - pd.Timedelta(days=3 + self.nav.OVERLAP_DAYS)).date())))
        self.assertEqual(self.calls[1:], [(c, self.nav.HISTORY_START) for c in self.codes[1:]])
        self.assertEqual(self.held(), sorted(self.codes))

    def test_a_killed_run_keeps_what_it_fetched_and_the_next_carries_on(self):
        def dies(code, start):
            if code == "589320":
                raise KeyboardInterrupt
            return self.fetch(code, start)
        with patch.object(self.nav, "fetch", dies), self.assertRaises(KeyboardInterrupt):
            self.nav.daily()
        self.assertEqual(self.held(), ["510300", "589200", "589220"])
        self.calls.clear()
        with patch.object(self.nav, "fetch", self.fetch):
            self.nav.daily()
        self.assertEqual([c for c, s in self.calls if s == self.nav.HISTORY_START], ["589320"])

    def test_the_run_stops_at_the_budget_and_prints_progress(self):
        def fetch(code, start):   # the budget is gone once 589200 is fetched
            if code == "589200":
                self.clock = 10 ** 6
            return self.fetch(code, start)
        self.clock = 0
        out = io.StringIO()
        with patch.object(self.nav, "fetch", fetch), \
                patch.object(self.nav, "_now", lambda: self.clock), \
                contextlib.redirect_stdout(out):
            self.nav.daily()
        # The held fund and one history fit; the rest wait for the next run.
        self.assertEqual([c for c, _ in self.calls], ["510300", "589200"])
        self.assertEqual(self.held(), ["510300", "589200"])
        marks = [ln for ln in out.getvalue().splitlines() if ln.startswith("##progress ")]
        self.assertEqual(marks, ["##progress 1/4", "##progress 2/4"])


if __name__ == "__main__":
    unittest.main()
