"""历史因子截面重建：体检（health.py）与回测（backtest.py）共用的唯一因子口径。

为什么独立出来：compute.py 只算「今天」的横截面，没法回答「这个因子在过去有没有用」。
以前在 health.py 里另写一套因子公式，两边口径一旦漂移（例如 LOW_VOL 用 120 日还是 250 日），
体检结论就和页面上的因子不是同一个东西。这里统一：raw 值 + 方向，调用方只负责取截面。

口径约定：
1. 价格水平用 close/factor（真实价）：EP、BP、SP、CFP、市值、换手。随时间度量的量
   （收益、动量、均线、高点、波动、Beta）用后复权收盘价，否则每个除权日都被算成下跌。
   剔除 volume==0 的停牌日行。
2. 财务按 available_at 生效（PIT），每个调仓点只取「当时已披露」的最后一期。
3. TTM 自算：本期累计 + 上年年报 − 上年同期累计；12 月期等于累计值。与 build_master 一致。
4. 所有因子存 raw 值，方向放在 FACTORS[fid]["dir"]，由调用方乘进去，避免两处各写一遍正负号。
"""
import json
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.expanduser("~/MarketData"))
import market_data as md  # noqa: E402
import yoy_lib  # noqa: E402
from features import store_panels  # noqa: E402

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")

# 组、方向（+1 大更好 / -1 小更好）、来源
FACTORS = {
    # ---- 价格类：全历史可重建
    "MOM_12_1":  {"group": "动量", "dir": 1, "src": "price"},
    "MOM_3M":    {"group": "动量", "dir": 1, "src": "price"},
    "MOM_1M":    {"group": "动量", "dir": 1, "src": "price"},
    "RET_12M":   {"group": "动量", "dir": 1, "src": "price"},
    "DIST_HIGH": {"group": "动量", "dir": 1, "src": "price"},
    "MA_ALIGN":  {"group": "动量", "dir": 1, "src": "price"},
    "RS_IND60":  {"group": "动量", "dir": 1, "src": "price"},
    "LOW_VOL":   {"group": "风险", "dir": -1, "src": "price"},
    "VOL_TREND": {"group": "动量", "dir": -1, "src": "price"},
    "MAX_RET":   {"group": "风险", "dir": -1, "src": "price"},
    "BETA":      {"group": "风险", "dir": -1, "src": "price"},
    "SIZE":      {"group": "风险", "dir": -1, "src": "price"},
    "TURNOVER":  {"group": "风险", "dir": -1, "src": "price"},
    "TURN_CHG":  {"group": "动量", "dir": -1, "src": "price"},
    "ILLIQ":     {"group": "风险", "dir": 1, "src": "price"},
    # ---- 财务类：PIT 面板可重建
    "EP":        {"group": "价值", "dir": 1, "src": "fund"},
    "BP":        {"group": "价值", "dir": 1, "src": "fund"},
    "SP":        {"group": "价值", "dir": 1, "src": "fund"},
    "CFP":       {"group": "价值", "dir": 1, "src": "fund"},
    "ROE":       {"group": "质量", "dir": 1, "src": "fund"},
    "ROA":       {"group": "质量", "dir": 1, "src": "fund"},
    "GM":        {"group": "质量", "dir": 1, "src": "fund"},
    "NM":        {"group": "质量", "dir": 1, "src": "fund"},
    "LOW_LEV":   {"group": "质量", "dir": -1, "src": "fund"},
    "ACCRUAL":   {"group": "质量", "dir": -1, "src": "fund"},
    "ASSET_TURN": {"group": "质量", "dir": 1, "src": "fund"},
    "REV_YOY":   {"group": "成长", "dir": 1, "src": "fund"},
    "NP_YOY":    {"group": "成长", "dir": 1, "src": "fund"},
    "GM_YOY":    {"group": "成长", "dir": 1, "src": "fund"},
    "NP_ACCEL":  {"group": "成长", "dir": 1, "src": "fund"},
    "REV_ACCEL": {"group": "成长", "dir": 1, "src": "fund"},
    "IND_PROSP": {"group": "周期", "dir": 1, "src": "fund"},
}
# 注册了但这里没有历史口径的因子，必须显式说清原因，不能悄悄漏掉
UNTESTABLE = {
    "EBIT_EV": "operating_profit 只有最新截面（fundamentals_latest），历史期不可得",
    "DIV_YIELD": "股息来自静态种子 div_seed.csv，无历史分红序列",
    "PAYOUT": "同上，历史派息率不可得",
    "PE_HCHEAP": "自身历史分位需逐日重建估值带，归入回测层处理",
    "PB_HCHEAP": "同上",
    "PE_REL": "行业相对 PE 可由 EP 与行业中位推导，暂未纳入",
    "SUSTAIN": "依赖派息率，历史不可得",
    "ROE_STAB": "需 8 期滚动窗口，样本期偏短，暂列待补",
    "GM_TREND": "需 8 期窗口，暂列待补",
    "REV_TREND": "需 6 期窗口，暂列待补",
    "EARN_REV": "需 6 期窗口，暂列待补",
    "CASH_TREND": "需 4 期窗口，暂列待补",
    "CAPEX_CYCLE": "需 4 期窗口，暂列待补",
    "PBCHEAP": "与 BP 同源反向，不重复检验",
    "CURRENT": "流动资产/负债只有最新截面",
    "INV_DAYS": "存货周转口径待补",
    "REC_DAYS": "应收周转口径待补",
    "OCF_YOY": "每股现金流同比需 4 期窗口，暂列待补",
    "REV_CAGR3": "年报序列长度有限，见 compute.py 动态窗口",
    "NP_CAGR3": "同上",
}


def load_industry():
    ind = pd.DataFrame(json.load(open(f"{DATA}/industry.json")))
    ind["symbol"] = ind["symbol"].astype(str).str.zfill(6)
    return ind.drop_duplicates("symbol").set_index("symbol")["industry_name"]


def prep_panel():
    """PIT 面板 + 自算 TTM / 同比 / 滞后项。返回按 avail 排序的面板。"""
    pan = pd.DataFrame(json.load(open(f"{DATA}/panel.json")))
    pan["symbol"] = pan["symbol"].astype(str).str.zfill(6)
    pan["rp"] = pan["report_period"].astype(str)
    for c in ["revenue", "net_income", "operating_cf", "total_assets", "total_liabilities",
              "equity", "shares_outstanding", "bps", "roe", "roa", "gross_margin",
              "net_margin", "asset_liability_ratio", "ttm_net_income", "ttm_revenue",
              "rev_yoy", "np_yoy"]:
        pan[c] = pd.to_numeric(pan[c], errors="coerce")
    pan["avail"] = pd.to_datetime(pan["available_at"].astype(str), errors="coerce")
    pan = pan.dropna(subset=["avail"]).sort_values(["symbol", "rp"])

    # 净资产为负时 ROE 无经济含义（与 build_master 一致）
    pan.loc[pan["equity"] <= 0, "roe"] = np.nan

    pan["_y"] = pan["rp"].str[:4].astype(int)
    pan["_m"] = pan["rp"].str[4:6].astype(int)

    def _ttm(col):
        key = pd.MultiIndex.from_arrays([pan["symbol"], pan["_y"], pan["_m"]])
        ser = pd.Series(pan[col].values, index=key)
        fy = ser.reindex(pd.MultiIndex.from_arrays(
            [pan["symbol"], pan["_y"] - 1, np.full(len(pan), 12)])).values
        sm = ser.reindex(pd.MultiIndex.from_arrays(
            [pan["symbol"], pan["_y"] - 1, pan["_m"]])).values
        calc = np.where(pan["_m"].values == 12, pan[col].values,
                        pan[col].values + fy - sm)
        return pd.Series(calc, index=pan.index)

    for c, out in [("net_income", "ttm_net_income"), ("revenue", "ttm_revenue"),
                   ("operating_cf", "ttm_ocf")]:
        new = _ttm(c)
        pan[out] = new.where(new.notna(), pan[out] if out in pan else np.nan)

    g = pan.groupby("symbol")
    # 负基期置空：源端口径同一公式，兜底值也要过同一道基期门（见 yoy_lib）
    pan["rev_yoy_raw"] = pan["rev_yoy"]
    pan["np_yoy_raw"] = pan["np_yoy"]
    pan["rev_yoy_c"] = yoy_lib.yoy(pan, "revenue")
    pan["np_yoy_c"] = yoy_lib.yoy(pan, "net_income")
    pan["np_yoy"] = pan["np_yoy_c"].fillna(yoy_lib.gate(pan["np_yoy_raw"], pan, "net_income"))
    pan["rev_yoy"] = pan["rev_yoy_c"].fillna(yoy_lib.gate(pan["rev_yoy_raw"], pan, "revenue"))
    pan["gm_l4"] = g["gross_margin"].shift(4)
    pan["np_yoy_c_l4"] = g["np_yoy_c"].shift(4)
    pan["rev_yoy_c_l4"] = g["rev_yoy_c"].shift(4)
    pan["_q"] = pan["_m"].map({3: 1, 6: 2, 9: 3, 12: 4}).fillna(4)
    return pan.sort_values("avail")


def load_prices(codes, start, end):
    """``(px, adj, amt)``: traded prices, back-adjusted closes and amounts.

    Read as wide panels straight from the store: the long table of every code
    since 2022 does not fit the app's 2 GiB container (features.store_panels).
    """
    return store_panels(md, codes, start, end)


def month_ends(px, since, upto=None):
    last = pd.Series(px.index, index=px.index).groupby([px.index.year, px.index.month]).max()
    ds = [d for d in last.tolist() if d >= pd.Timestamp(since)]
    if upto:
        ds = [d for d in ds if d <= pd.Timestamp(upto)]
    return ds


def price_factor_history(adj, px, amt, dates):
    """逐因子算全历史、只保留调仓点行，避免 20+ 个 3000×5800 面板同时在内存里。

    Time-series factors are measured on back-adjusted closes ``adj``; the
    traded price ``px`` only turns amounts into share counts.
    """
    ret = adj.pct_change()
    out = {}

    def take(name, df):
        out[name] = df.reindex(dates)

    take("MOM_12_1", adj.shift(21).pct_change(231))
    take("MOM_3M", adj.pct_change(63))
    take("MOM_1M", adj.pct_change(21))
    take("RET_12M", adj.pct_change(252))
    take("DIST_HIGH", adj / adj.rolling(250, min_periods=60).max() - 1)
    ma20, ma60 = adj.rolling(20).mean(), adj.rolling(60).mean()
    ma120, ma250 = adj.rolling(120).mean(), adj.rolling(250).mean()
    take("MA_ALIGN", (adj > ma20).astype(float) + (ma20 > ma60).astype(float)
         + (ma60 > ma120).astype(float) + (ma120 > ma250).astype(float))
    del ma20, ma60, ma120, ma250
    # 与 compute.py 的 rs_ind60 同口径：生产端用 ret_3m，即 63 个交易日。
    # 旧代码这里是 60，同名因子两端口径不同，IC 无法与页面排名对照。
    r60 = adj.pct_change(63).reindex(dates)
    out["RS_IND60"] = r60.sub(r60.median(axis=1), axis=0)   # 先减全市场中位，行业内残差在 IC 阶段再处理
    del r60
    v20 = ret.rolling(20).std()
    v120 = ret.rolling(120).std()
    take("LOW_VOL", ret.rolling(250, min_periods=120).std() * np.sqrt(252))
    take("VOL_TREND", v20 / v120)
    del v20, v120
    take("MAX_RET", ret.rolling(20).max())
    mkt = ret.mean(axis=1)
    beta = ret.rolling(252, min_periods=120).cov(mkt).div(mkt.rolling(252, min_periods=120).var(), axis=0)
    take("BETA", beta)
    del beta
    shr = amt / px                       # 成交股数（amount 为真实元、price 为真实价）
    to20 = shr.rolling(20).mean()
    take("TURN_CHG", to20 / shr.rolling(120).mean())
    out["_TO20"] = to20.reindex(dates)   # 换手率在调仓点除以当时股本
    del to20, shr
    amih = ret.abs() / (amt / 1e8)
    take("ILLIQ", amih.rolling(60).mean())
    del amih
    return out


def fund_snapshot(pan, d):
    """调仓点 d 上「当时已披露」的最后一期财务，返回以 symbol 为索引的原始字段表。

    TTM 的降级口径（重要）：面板只有 2023-12 起的 12 期，2024 年各季度缺「上年同期」，
    滚动 TTM 在数学上就拼不出来（源数据 ttm_* 列在 2024 年报之前也基本为空）。
    因此 TTM 缺失时退化为「本期累计 × 4 / 季度数」的年化值，而不是留空——
    留空会让 2024 下半年的 EP、SP、ACCRUAL 整块消失，回测窗口凭空少掉 9 个月。
    """
    sub = pan[pan["avail"] <= d].groupby("symbol").tail(1).set_index("symbol")
    f = pd.DataFrame(index=sub.index)
    _q = sub["_q"].replace(0, 4)
    ni = sub["ttm_net_income"].fillna(sub["net_income"] * 4 / _q)
    rev = sub["ttm_revenue"].fillna(sub["revenue"] * 4 / _q)
    ocf = sub["ttm_ocf"].fillna(sub["operating_cf"] * 4 / _q)
    f["shares"] = sub["shares_outstanding"]
    f["eps_ttm"] = ni / sub["shares_outstanding"].replace(0, np.nan)
    f["bps"] = sub["bps"]
    f["ttm_revenue"] = rev
    f["ttm_ocf"] = ocf
    f["ttm_ni"] = ni
    f["ROE"] = sub["roe"] * 4 / _q
    f["ROA"] = sub["roa"] * 4 / _q
    f["GM"] = sub["gross_margin"]
    f["NM"] = sub["net_margin"]
    f["LOW_LEV"] = sub["asset_liability_ratio"]
    f["ACCRUAL"] = (ni - ocf) / sub["total_assets"].replace(0, np.nan)
    f["ASSET_TURN"] = rev / sub["total_assets"].replace(0, np.nan)
    # 同比：自算优先（严格同季对比），缺失时退回源数据的同比字段
    f["REV_YOY"] = sub["rev_yoy_c"].fillna(sub["rev_yoy"])
    f["NP_YOY"] = sub["np_yoy_c"].fillna(sub["np_yoy"])
    f["GM_YOY"] = sub["gross_margin"] - sub["gm_l4"]
    f["NP_ACCEL"] = sub["np_yoy_c"] - sub["np_yoy_c_l4"]
    f["REV_ACCEL"] = sub["rev_yoy_c"] - sub["rev_yoy_c_l4"]
    return f


def factors_at(d, px, ph, pan, ind):
    """单个调仓点的完整因子截面（raw 值，未乘方向）。"""
    p = px.loc[d].dropna()
    f = pd.DataFrame(index=p.index)
    f["price"] = p
    for k, df in ph.items():
        if k.startswith("_"):
            continue
        if d in df.index:
            f[k] = df.loc[d].reindex(p.index)
    fs = fund_snapshot(pan, d).reindex(p.index)
    mktcap = fs["shares"] * p
    f["EP"] = fs["eps_ttm"] / p
    f["BP"] = fs["bps"] / p
    f["SP"] = fs["ttm_revenue"] / mktcap
    f["CFP"] = fs["ttm_ocf"] / mktcap
    f["SIZE"] = np.log(mktcap)
    f["TURNOVER"] = ph["_TO20"].loc[d].reindex(p.index) / fs["shares"]
    for k in ["ROE", "ROA", "GM", "NM", "LOW_LEV", "ACCRUAL", "ASSET_TURN",
              "REV_YOY", "NP_YOY", "GM_YOY", "NP_ACCEL", "REV_ACCEL"]:
        f[k] = fs[k]
    f["sw1"] = f.index.map(ind)
    f["IND_PROSP"] = f.groupby("sw1")["NP_YOY"].transform("median")
    # 行业相对强弱：60 日收益 − 行业内中位（与 compute.py 的 rs_ind60 一致）
    if "RS_IND60" in f:
        f["RS_IND60"] = f["RS_IND60"] - f.groupby("sw1")["RS_IND60"].transform("median")
    return f
