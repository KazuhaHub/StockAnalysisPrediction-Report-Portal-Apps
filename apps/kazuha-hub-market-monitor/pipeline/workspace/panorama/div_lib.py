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
import os

import numpy as np
import pandas as pd

D = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(D, "data")


def load_events():
    p = f"{DATA}/dividends.csv"
    if not os.path.exists(p):
        return pd.DataFrame(columns=["symbol", "dps", "ex_date"])
    df = pd.read_csv(p, dtype={"symbol": str})
    df["symbol"] = df["symbol"].str.zfill(6)
    df["ex_date"] = pd.to_datetime(df["ex_date"], errors="coerce")
    df["dps"] = pd.to_numeric(df["dps"], errors="coerce")
    return df.dropna(subset=["ex_date", "dps"]).sort_values("ex_date")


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
