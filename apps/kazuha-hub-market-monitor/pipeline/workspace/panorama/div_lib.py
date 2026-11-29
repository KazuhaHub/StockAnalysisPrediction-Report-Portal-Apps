"""股息率的 PIT 口径：近 12 个月「已除权」现金分红 / 最新价。

为什么不能用 div_seed.csv：
1. 那是「股息率≥4%」的静态快照（248 只），本身就被筛过，用它算全市场分位会把
   95% 的股票当成「没数据」，策略靠覆盖率惩罚而非真实差异排名。
2. 旧口径 dps = div_yield/100×当前价，价格一变股息率不动 —— 循环定义，
   等于假设股息率恒定，这恰恰是红利因子要否定的东西。

本模块口径：
    yield(d) = Σ dps(除权日在 (d-365, d]) / price(d)
    payout(d) = Σ dps(同上) / eps_ttm(d)
只用真实派到账的现金（除权日为准），不看预案，因此任何历史调仓点都不会前视。
"""
import json
import os

import numpy as np
import pandas as pd

D = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(D, "data")
# Ours: the market-monitor app keeps the events next to the bars
# (MarketData/dividends.py, from Tencent's kline) with a per-code scan range.
MD = os.environ.get("MARKET_DATA_HOME") or os.path.expanduser("~/MarketData")
STORE_EVENTS = os.path.join(MD, "dividends.parquet")
STORE_SCAN = os.path.join(MD, "dividends_scan.json")
# A scan a few days behind still counts: a missed night (source down) would
# otherwise blank every yield; the cost is an ex-date inside the gap read late.
GRACE_DAYS = 7


def _store():
    return os.path.exists(STORE_SCAN)


def load_events():
    if _store():
        if not os.path.exists(STORE_EVENTS):
            return pd.DataFrame(columns=["symbol", "dps", "ex_date"])
        df = pd.read_parquet(STORE_EVENTS, columns=["code", "dps", "ex_date"])
        df = df.rename(columns={"code": "symbol"})
    else:
        p = f"{DATA}/dividends.csv"
        if not os.path.exists(p):
            return pd.DataFrame(columns=["symbol", "dps", "ex_date"])
        df = pd.read_csv(p, dtype={"symbol": str})
    df["symbol"] = df["symbol"].astype(str).str.zfill(6)
    df["ex_date"] = pd.to_datetime(df["ex_date"], errors="coerce")
    df["dps"] = pd.to_numeric(df["dps"], errors="coerce")
    return df.dropna(subset=["ex_date", "dps"]).sort_values("ex_date")


def load_coverage():
    """Which stocks the event table has looked at, and over which dates.

    None: dividends.csv, the package's own whole-market table, taken as
    complete. Otherwise a frame indexed by symbol with from / through
    (empty when there is no event source at all: nothing is known)."""
    if _store():
        with open(STORE_SCAN, encoding="utf-8") as f:
            codes = json.load(f).get("codes", {})
        cov = pd.DataFrame.from_dict(codes, orient="index", columns=["from", "through"])
        return cov.apply(pd.to_datetime)
    if os.path.exists(f"{DATA}/dividends.csv") and len(load_events()):
        return None
    return pd.DataFrame(columns=["from", "through"], dtype="datetime64[ns]")


def known(cov, d, index, days=365):
    """True where "no event in the trailing year" means the stock paid nothing:
    its scan reaches back over the whole window and up to d (with grace)."""
    index = pd.Index(index)
    if cov is None:
        return pd.Series(True, index=index)
    d = pd.Timestamp(d)
    c = cov.reindex(index)
    ok = (c["from"] <= d - pd.Timedelta(days=days - 1)) & \
         (c["through"] >= d - pd.Timedelta(days=GRACE_DAYS))
    return ok.fillna(False).astype(bool)


def ttm_dps(ev, d, days=365):
    """截至 d（含）的近 12 个月已除权每股现金分红，按 symbol 汇总。"""
    d = pd.Timestamp(d)
    sub = ev[(ev["ex_date"] <= d) & (ev["ex_date"] > d - pd.Timedelta(days=days))]
    if sub.empty:
        return pd.Series(dtype=float)
    return sub.groupby("symbol")["dps"].sum()


def apply(df, price_col="price", eps_col="eps_ttm", ev=None):
    """给截面 df 加 div_yield / dps_ttm / payout_pit 三列（index 为 symbol）。"""
    ev = load_events() if ev is None else ev
    d = df["_d"].iloc[0] if "_d" in df.columns else None
    s = ttm_dps(ev, d) if d is not None else pd.Series(dtype=float)
    out = df.copy()
    out["dps_ttm"] = out.index.map(s)
    px = out[price_col].replace(0, np.nan)
    out["div_yield_pit"] = out["dps_ttm"] / px * 100
    eps = out[eps_col].replace(0, np.nan)
    out["payout_pit"] = (out["dps_ttm"] / eps * 100).where(eps > 0)
    return out


def cohort_stats(ev, d):
    """某个日期上「有派现记录」的股票集合大小，用于页面披露口径。"""
    return int(ttm_dps(ev, d).shape[0])
