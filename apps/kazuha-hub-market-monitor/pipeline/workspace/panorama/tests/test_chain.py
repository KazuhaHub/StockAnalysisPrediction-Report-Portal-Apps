"""The screener's metrics on a synthetic store, pinned to values computed here
from the inputs.

Each test names one metric definition from the 2026-11-28 package (the
colleagues' audit) or from our own adaptations (returns on back-adjusted
closes, panels read straight from the store). The chain runs once for the
class: build_master, compute, health, snapshot, diff and export_site on 125
codes; health keeps no rebalancing date at that size (it needs 800 codes a
date), which is fine here, backtest needs 800 and is left to the full-size
comparison with the colleagues' package.
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
PANORAMA = os.path.dirname(HERE)
PIPELINE = os.path.dirname(os.path.dirname(PANORAMA))
sys.path.insert(0, HERE)
import synth  # noqa: E402

ASOF = "2026-11-27"
STEPS = ["build_master", "compute", "health", "snapshot", "diff", "export_site"]
TAX = 0.15


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def run_chain(root, steps=STEPS):
    work = os.path.join(root, "panorama")
    os.makedirs(os.path.join(work, "site"), exist_ok=True)
    for f in glob.glob(os.path.join(PANORAMA, "*.py")):
        shutil.copy2(f, work)
    shutil.copy2(os.path.join(PIPELINE, "MarketData", "market_data.py"),
                 os.path.join(root, "MarketData"))
    env = {"HOME": root, "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "PANORAMA_ASOF": ASOF, "PANORAMA_PRICE": "bars", "LANG": "C.UTF-8",
           "ARROW_DEFAULT_MEMORY_POOL": "system"}
    for s in steps:
        p = subprocess.run([sys.executable, s + ".py"], cwd=work, env=env,
                           capture_output=True, text=True)
        if p.returncode:
            raise AssertionError("%s failed:\n%s" % (s, (p.stdout + p.stderr)[-4000:]))
    return work


class Chain(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pano-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.truth = synth.build(cls.tmp, n=120)
        cls.work = run_chain(cls.tmp)
        data = os.path.join(cls.work, "data")
        cls.master = pd.read_parquet(os.path.join(data, "master_full.parquet")).set_index("symbol")
        cls.V = pd.read_parquet(os.path.join(data, "valuation.parquet"))
        cls.payload = load_json(os.path.join(data, "site_payload.json"))
        cls.market = load_json(os.path.join(data, "market.json"))
        pan = pd.DataFrame(load_json(os.path.join(data, "panel.json")))
        cls.pan = pan.set_index(["symbol", "report_period"])
        bars = pd.concat(pd.read_parquet(p) for p in sorted(
            glob.glob(os.path.join(cls.tmp, "MarketData", "bars", "*.parquet"))))
        bars = bars[(bars["volume"] > 0) & (bars["date"] >= "2023-06-01")]
        cls.adj = bars.pivot(index="date", columns="code", values="close").sort_index()
        cls.real = (bars.assign(p=bars["close"] / bars["factor"])
                    .pivot(index="date", columns="code", values="p").sort_index())
        cls.sp = cls.truth["special"]

    def ttm(self, code, col, rp="20260930"):
        cur = self.pan.loc[(code, rp), col]
        return cur + self.pan.loc[(code, "20251231"), col] - self.pan.loc[(code, "20250930"), col]

    # ---------------------------------------------------------------- growth
    def test_year_on_year_growth_needs_a_positive_base(self):
        # 001300-like: -4.6m a year ago, -31.0m now. Dividing by the negative
        # base gave +573.9%; a growth rate is undefined there.
        self.assertTrue(np.isnan(self.master.loc[self.sp["NEGBASE"], "np_yoy"]))
        code = "600000"
        want = (self.pan.loc[(code, "20260930"), "net_income"]
                / self.pan.loc[(code, "20250930"), "net_income"] - 1) * 100
        if self.pan.loc[(code, "20250930"), "net_income"] > 0:
            self.assertAlmostEqual(self.master.loc[code, "np_yoy"], want, places=6)

    def test_multi_year_cagr_comes_from_the_panels_annual_reports(self):
        # No fundamentals_hist.json in the data directory: FY2022 -> FY2025
        # from panel.json, three years.
        code = "600000"
        a = self.pan.loc[(code, "20221231"), "revenue"]
        b = self.pan.loc[(code, "20251231"), "revenue"]
        self.assertAlmostEqual(self.master.loc[code, "rev_cagr3"], ((b / a) ** (1 / 3) - 1) * 100, places=6)

    # ---------------------------------------------------------------- cash flow
    def test_operating_cash_flow_is_trailing_twelve_months(self):
        # The panel's operating_cf is year-to-date; ocfps x shares gave the
        # same nine months and set them against twelve months of profit.
        for code in ("600000", "600001", "600002"):
            ocf = self.ttm(code, "operating_cf")
            self.assertAlmostEqual(self.master.loc[code, "pcf"],
                                   self.master.loc[code, "mktcap"] / ocf,
                                   delta=1e-9 * abs(self.master.loc[code, "mktcap"] / ocf))

    # ---------------------------------------------------------------- valuation
    def test_epv_is_net_of_net_debt(self):
        # EBIT x (1 - t) / WACC values the firm; the per-share equity value
        # subtracts net debt (total liabilities - current assets, the inverse
        # of the page's EV), and EBIT is the trailing twelve months.
        fl = pd.DataFrame(load_json(os.path.join(self.work, "data", "fundamentals_latest.json")))
        fl = fl.set_index("symbol")
        mf = pd.read_parquet(os.path.join(self.work, "data", "master_full.parquet"))
        checked = 0
        for i, code in enumerate(mf["symbol"]):
            epv = self.V["EPV"].iloc[i]
            if not np.isfinite(epv):
                continue
            sh = self.pan.loc[(code, "20260930"), "shares_outstanding"]
            rev = self.pan.loc[(code, "20260930"), "revenue"]
            ebit = self.ttm(code, "revenue") * fl.loc[code, "operating_profit"] / rev
            nd = self.pan.loc[(code, "20260930"), "total_liabilities"] - fl.loc[code, "current_assets"]
            want = ebit / sh * (1 - TAX) / mf["wacc"].iloc[i] - nd / sh
            self.assertAlmostEqual(epv, want, delta=1e-6 * max(1.0, abs(want)), msg=code)
            checked += 1
        self.assertGreater(checked, 10)

    def test_relative_pe_is_undefined_for_a_loss(self):
        # (1 - PE / industry median) for a negative PE is above 100: a loss
        # ranked as the cheapest stock of its industry.
        code = self.sp["LOSS"]
        self.assertLess(self.master.loc[code, "pe"], 0)
        i = [r["symbol"] for r in self.payload["stocks"]].index(code)
        self.assertIsNone(self.payload["pct"]["PE_REL"][i])
        # Its own PE history has profitable months, but a percentile of an
        # older PE is not its current valuation.
        vh = pd.read_parquet(os.path.join(self.work, "data", "val_hist.parquet"))
        self.assertGreaterEqual(int(vh.loc[vh["symbol"] == code, "pe"].notna().sum()), 12)
        self.assertTrue(np.isnan(self.master.loc[code, "pe_pct"]))

    def test_market_median_pe_counts_profitable_stocks_only(self):
        pe = self.master["pe"]
        self.assertAlmostEqual(self.market["median_pe"], float(pe[pe > 0].median()), places=6)
        self.assertAlmostEqual(self.market["median_pe_all"], float(pe.median()), places=6)

    # ---------------------------------------------------------------- dividends
    def test_dividend_yield_is_trailing_cash_over_price(self):
        ev = pd.DataFrame(self.truth["events"])
        ev = ev[(ev["ex_date"] <= ASOF) & (ev["ex_date"] > str((pd.Timestamp(ASOF) - pd.Timedelta(days=365)).date()))]
        dps = ev.groupby("symbol")["dps"].sum()
        for code in dps.index[:10]:
            if code not in self.master.index or not np.isfinite(self.master.loc[code, "price"]):
                continue
            self.assertAlmostEqual(self.master.loc[code, "div_yield"],
                                   dps[code] / self.master.loc[code, "price"] * 100, places=6)
        none = [c for c in self.master.index if c not in dps.index
                and np.isfinite(self.master.loc[c, "price"])]
        self.assertTrue(none)
        self.assertTrue((self.master.loc[none, "div_yield"] == 0).all())

    # ---------------------------------------------------------------- trend
    def test_moving_average_alignment_needs_a_250_day_average(self):
        self.assertTrue(np.isnan(self.master.loc[self.sp["YOUNG"], "ma_align"]))
        self.assertFalse(np.isnan(self.master.loc["600000", "ma_align"]))

    def test_breadth_counts_only_stocks_with_a_formed_average(self):
        # Over the screener's universe (no Beijing exchange, no delisted).
        adj = self.adj[[c for c in self.adj.columns if c in self.master.index]]
        ma120 = adj.rolling(120).mean()
        last = adj.index[-1]
        ok = ma120.loc[last].notna()
        self.assertLess(ok.sum(), len(ok))
        want = float((adj.loc[last, ok] > ma120.loc[last, ok]).mean() * 100)
        self.assertAlmostEqual(self.market["above_ma120_pct"], want, places=6)

    def test_ex_dividend_day_is_not_a_loss(self):
        # Ours: returns on back-adjusted closes. The crafted stock's traded
        # price drops 30% on an ex-date inside the last three months while its
        # total return is flat.
        code = self.sp["DIVIDEND"]
        self.assertLess(self.real[code].iloc[-1] / self.real[code].iloc[-70], 0.75)
        for col in ("ret_3m", "ret_6m", "mom_12_1", "dist_high"):
            self.assertAlmostEqual(self.master.loc[code, col], 0.0, places=9, msg=col)

    # ---------------------------------------------------------------- universe
    def test_beijing_exchange_is_not_in_the_universe(self):
        self.assertNotIn(self.sp["BSE"], self.master.index)

    def test_export_carries_the_new_columns(self):
        with open(os.path.join(self.work, "site", "data.js"), encoding="utf-8") as f:
            site = f.read()
        doc = json.loads(site[len("window.PANORAMA="):-1])
        for c in ("n_methods_calc", "n_methods_dropped", "up_pct_ind", "disp_raw", "imp_g_capped"):
            self.assertIn(c, doc["cols"])


class WithoutDividendEvents(unittest.TestCase):
    """Ours: the app has no dividend source yet. Without dividends.csv a
    yield is unknown, not zero: zero would publish every stock as a
    non-payer and score it so."""

    def test_yield_is_unknown_not_zero(self):
        tmp = tempfile.mkdtemp(prefix="pano-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        synth.build(tmp, n=40)
        os.remove(os.path.join(tmp, "panorama", "data", "dividends.csv"))
        work = run_chain(tmp, ["build_master", "compute"])
        m = pd.read_parquet(os.path.join(work, "data", "master_full.parquet"))
        self.assertTrue(m["price"].notna().any())
        self.assertTrue(m["div_yield"].isna().all())
        self.assertTrue(m["dps"].isna().all())
        self.assertTrue(m["s_dividend"].isna().all())

    def test_an_empty_dividends_csv_is_no_table(self):
        tmp = tempfile.mkdtemp(prefix="pano-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        synth.build(tmp, n=40)
        with open(os.path.join(tmp, "panorama", "data", "dividends.csv"), "w") as f:
            f.write("symbol,dps,ex_date\n")
        work = run_chain(tmp, ["build_master", "compute"])
        m = pd.read_parquet(os.path.join(work, "data", "master_full.parquet"))
        self.assertTrue(m["price"].notna().any())
        self.assertTrue(m["div_yield"].isna().all())


class WithStoreDividends(unittest.TestCase):
    """Ours: the market-monitor app keeps dividend events in the bar store
    (MarketData/dividends.py) with a per-code scan range. The store wins over
    dividends.csv, and a stock counts as a non-payer (yield 0) only when its
    scan covers the trailing year up to the as-of date (7 days' grace);
    otherwise its yield is unknown."""

    def test_yield_follows_the_store_and_its_coverage(self):
        tmp = tempfile.mkdtemp(prefix="pano-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        truth = synth.build(tmp, n=40)
        ev = pd.DataFrame(truth["events"])
        lo = str((pd.Timestamp(ASOF) - pd.Timedelta(days=365)).date())
        ttm = ev[(ev["ex_date"] <= ASOF) & (ev["ex_date"] > lo)]
        payers = sorted(set(ttm["symbol"]))
        # dividends.csv stays in place with doubled amounts: the store must win.
        csv = os.path.join(tmp, "panorama", "data", "dividends.csv")
        doubled = pd.read_csv(csv, dtype={"symbol": str})
        doubled["dps"] *= 2
        doubled.to_csv(csv, index=False)
        store = os.path.join(tmp, "MarketData")
        pd.DataFrame({"code": ev["symbol"], "ex_date": ev["ex_date"],
                      "record_date": ev["ex_date"], "dps": ev["dps"],
                      "fiscal_year": "2025", "content": "x"}).to_parquet(
            os.path.join(store, "dividends.parquet"), index=False)
        meta = load_json(os.path.join(store, "meta.json"))["stocks"]
        codes = sorted(meta)
        payer, unseen, short, stale, grace = payers[0], payers[1], payers[2], payers[3], payers[4]
        cov = {c: ["2023-01-01", ASOF] for c in codes if c != unseen}
        cov[short] = ["2026-03-01", ASOF]          # does not reach a year back
        cov[stale] = ["2023-01-01", "2026-11-10"]  # scan stopped 17 days ago
        cov[grace] = ["2023-01-01", "2026-11-23"]  # 4 days ago: inside the grace
        with open(os.path.join(store, "dividends_scan.json"), "w") as f:
            json.dump({"version": 1, "codes": cov}, f)
        work = run_chain(tmp, ["build_master", "compute"])
        m = pd.read_parquet(os.path.join(work, "data", "master_full.parquet")).set_index("symbol")
        dps = ttm.groupby("symbol")["dps"].sum()
        for c in (payer, grace):
            self.assertAlmostEqual(m.loc[c, "div_yield"], dps[c] / m.loc[c, "price"] * 100, places=6)
        for c in (unseen, short, stale):
            self.assertTrue(np.isnan(m.loc[c, "div_yield"]), c)
        quiet = [c for c in m.index if c not in dps.index and c in cov
                 and np.isfinite(m.loc[c, "price"])]
        self.assertTrue(quiet)
        self.assertTrue((m.loc[quiet, "div_yield"] == 0).all())


if __name__ == "__main__":
    unittest.main()
