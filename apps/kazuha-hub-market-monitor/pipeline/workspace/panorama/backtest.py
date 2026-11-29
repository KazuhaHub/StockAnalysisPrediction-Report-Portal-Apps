"""回测层：六策略分数、共振分、12 个模板、以及 upside（估值结论）的历史检验。

为什么必须单独一层：health.py 只回答「单个因子方向对不对」，没有人回答
「按这套系统选出来的票，后来表现如何」。而后者才是这套系统能不能用的判据。

口径（都是硬约束，不满足就标「不可回测」，不静默给数）：
1. 只用当时可见的数据：财务按 available_at、派息按除权日、价格按当日收盘。
2. 同一套定义：策略权重与模板条件一律来自 strategy_defs.py，与当日截面完全同源。
3. 缺历史口径的因子不参与打分，但必须披露「可测权重占比」——占比低的策略，
   回测结论只说明可测的那部分，不能反过来否定整个策略。
4. 不做成本与可执行性调整（见页面说明），因此结论只能用于「有没有信息量」的判断，
   不能当成可实现收益。
"""
import json
import os
import warnings

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
from asof import asof_iso  # noqa: E402
import div_lib as dv  # noqa: E402
import factor_lib as fl  # noqa: E402
import yoy_lib  # noqa: E402
from strategy_defs import STRAT, TEMPLATES  # noqa: E402

D = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(D, "data")
END = asof_iso()
SINCE = os.environ.get("PANORAMA_BT_SINCE", "2024-06-30")
RF, ERP = 0.0161, 0.055      # 与 compute.py 参数一致；历史 rf 未逐日重建（已知简化）
G_TERM, YEARS, TAX = 0.025, 10, 0.15
HORIZONS = (20, 60)

print("回测窗口起点", SINCE, "→", END)
meta = json.load(open(os.path.expanduser("~/MarketData/meta.json")))["stocks"]
# 与报告池同口径：北交所不纳入（2026-11-18 决定）。保留已退出/无当期财报的样本，
# 否则回测会产生生存者偏差；这里只剔除「明确不做」的板块。
codes = sorted([c for c, v in meta.items() if (v.get("board") or "") != "北交所"])
# Traded prices for price levels (valuation, size); back-adjusted closes for
# every return (factors, daily moves, forward returns), so an ex-dividend day
# is not counted as a loss.
px, adj, amt = fl.load_prices(codes, start="2022-06-01", end=END)
dates = fl.month_ends(px, SINCE)
pan = fl.prep_panel()
ind = fl.load_industry()
ph = fl.price_factor_history(adj, px, amt, dates)
ev = dv.load_events()
div_cov = dv.load_coverage()   # ours: a 0 needs a scan covering the date
print("调仓点", len(dates), dates[0].date(), "→", dates[-1].date())

# ---------------------------------------------------------------- 可执行性所需的时点信息
# 涨跌停幅度按板块定：创业板/科创板 20%，其余 10%；ST 5%。名称只有「当前」的版本，
# 历史 ST 状态无从获取，所以 ST 判定带轻微前视——可执行性模拟里会明确披露这一点，
# 并且只用于「剔除」，不会把某只票「加进来」，因此不会制造虚假收益。
_ret1 = adj.pct_change()
_amt20 = amt.rolling(20).mean()
_f0 = px.apply(lambda s: s.first_valid_index())          # 首个有效交易日（上市近似）
_f0_pos = px.index.get_indexer(_f0.values)
_bd = {c: str(meta[c].get("board") or "") for c in codes}
_nm = {c: str(meta[c].get("name") or "") for c in codes}
_LIM = {}
for c in codes:
    if _bd[c] in ("创业板", "科创板"):
        _LIM[c] = 0.20
    elif "ST" in _nm[c].upper():
        _LIM[c] = 0.05
    else:
        _LIM[c] = 0.10


# ---------------------------------------------------------------- 面板派生（时点值）
_g = pan.groupby("symbol")
pan["cfo_margin"] = pan["ttm_ocf"] / pan["ttm_revenue"].replace(0, np.nan)
pan["ocfps_calc"] = pan["ttm_ocf"] / pan["shares_outstanding"].replace(0, np.nan)
_g = pan.groupby("symbol")
pan["cfo_m_l4"] = _g["cfo_margin"].shift(4)
pan["np_yoy_c_l6"] = _g["np_yoy_c"].shift(6)
# ROE 稳定性必须用年化序列：面板的 roe 是本期累计，Q1 低 Q4 高，直接求标准差
# 测的是季节性。与 compute.py 的修复保持一致（否则同一模板在两处选出的票不同）。
pan["_roe_ann"] = pan["roe"] * 4.0 / pan["_q"].replace(0, 4)
pan["roe_std8"] = pan.groupby("symbol")["_roe_ann"].transform(
    lambda s: s.rolling(8, min_periods=6).std())
pan["roe_l4"] = _g["roe"].shift(4)
pan["ocfps_yoy_c"] = yoy_lib.yoy(pan, "ocfps_calc")
pan = pan.sort_values(["symbol", "rp"])

# 自身历史 PE/PB 中位（近 24 个月月末），用于 PE_HIST / PB_HIST。
# 只算月末网格，避免逐日重建；财务序列只有 12 期，早于 2024-04 的月份自然缺席。
GRID = fl.month_ends(px, "2021-12-31")
_pe_h, _pb_h = {}, {}
for g in GRID:
    if g not in px.index:
        continue
    fs = fl.fund_snapshot(pan, g)
    p = px.loc[g]
    if fs.empty:
        continue
    eps = fs["eps_ttm"].reindex(p.index)
    bps = fs["bps"].reindex(p.index)
    _pe_h[g] = (p / eps.where(eps > 0)).where(lambda s: (s > 0) & (s < 300))
    _pb_h[g] = (p / bps.where(bps > 0)).where(lambda s: (s > 0) & (s < 50))
print("历史估值网格", len(_pe_h), "个月末")


def _pct_ind(v, sw):
    return v.groupby(sw).rank(pct=True, method="average") * 100


def _two_stage(base, g1, r, terminal=G_TERM, years=YEARS):
    base, g1, r = (np.asarray(x, dtype=float) for x in (base, g1, r))
    ok = np.isfinite(base) & np.isfinite(g1) & np.isfinite(r) & (base > 0) & (r > terminal)
    g1c = np.clip(np.where(np.isfinite(g1), g1, 0), -0.05, 0.30)
    cf = np.where(ok, base, 0.0)
    v = np.zeros(len(base))
    disc = np.where(ok, 1 + np.where(np.isfinite(r), r, 0.1), 1.0)
    for t in range(1, years + 1):
        g = g1c + (terminal - g1c) * (t - 1) / max(years - 1, 1)
        cf = cf * (1 + g)
        v += cf / disc ** t
    tv = cf * (1 + terminal) / np.where(ok, np.where(np.isfinite(r), r, 0.1) - terminal, 1)
    v += tv / disc ** years
    return np.where(ok, v, np.nan)


def _wmedian_log(ratios, weights):
    """加权中位数（对数空间），与 compute.py 的合成口径一致。"""
    lr = np.log(np.where(ratios > 0, ratios, np.nan))
    out = np.full(lr.shape[0], np.nan)
    for i in range(lr.shape[0]):
        row = lr[i]
        msk = np.isfinite(row)
        if not msk.any():
            continue
        v, w = row[msk], weights[msk]
        o = np.argsort(v)
        v, w = v[o], w[o]
        cw = np.cumsum(w) / w.sum()
        out[i] = v[min(int(np.searchsorted(cw, 0.5)), len(v) - 1)]
    return np.exp(out)


def _neutralize(v, sz, sw):
    """行业内对 log 市值做秩回归取残差（规模中性化）。

    做法：把得分与市值都在行业内转成 0-1 秩，再逐行业 OLS 取残差。
    这样得到的 IC 回答的是「去掉小市值这个共同暴露之后，分数还剩多少信息」。
    """
    rv = v.groupby(sw).rank(pct=True)
    zs = sz.groupby(sw).rank(pct=True)
    out = pd.Series(np.nan, index=v.index)
    for g_, idx in rv.groupby(sw).groups.items():
        a, b = rv.loc[idx], zs.loc[idx]
        good = a.notna() & b.notna()
        if int(good.sum()) < 30:
            continue
        A = np.column_stack([np.ones(int(good.sum())), b[good].values])
        coef, *_ = np.linalg.lstsq(A, a[good].values, rcond=None)
        out.loc[idx[good]] = a[good].values - A @ coef
    return out


def _cagr_at(d, col):
    """截至 d 已披露的年报里，最近两个年度的复合增速（%）。"""
    fy = pan[(pan["_m"] == 12) & (pan["avail"] <= d)][["symbol", "rp", col]]
    fy = fy.sort_values(["symbol", "rp"])
    g = fy.groupby("symbol")
    last = g.tail(1).set_index("symbol")
    first = g.head(1).set_index("symbol")
    yrs = (last["rp"].str[:4].astype(int) - first["rp"].str[:4].astype(int))
    ok = (yrs >= 2) & (first[col] > 0) & (last[col] > 0)
    return (((last[col] / first[col]) ** (1 / yrs.where(yrs > 0, np.nan)) - 1) * 100).where(ok)


METHODS = [("PE_REL", 1.0), ("PB_REL", 1.0), ("PE_HIST", 0.8), ("PB_HIST", 0.8),
           ("DCFE", 0.7), ("RI", 0.9), ("PEG", 0.5)]
MW = np.array([w for _, w in METHODS])

bt_dates, ic = [], {k: {"20": [], "60": []} for k in list(STRAT) + ["resonance", "upside"]}
layers = {k: {h: [] for h in HORIZONS} for k in list(STRAT) + ["resonance", "upside"]}
ic_sz = {k: [] for k in list(STRAT) + ["resonance", "upside"]}
tpl_sz = []
tpl_rows = []
up_rows = []
dec_rows = []
size_rows = []
width = []
wcov_acc = {k: [] for k in STRAT}
FRAMES = []          # 逐调仓点精简截面，落盘给 exec_sim / 模板变体复用
UP_REL = []          # upside 相对口径（行业内分位）的逐日 IC，用于标签校准
realize = []         # 低估组合逐期兑现

# 真实调仓区间：本期调仓日收盘 → 下一调仓日收盘。固定 20 个交易日与「一个月」不等长
# （27 个相邻区间里只有 3 个恰好 20 日，15 个跳空 1–3 日，9 个重叠 1–6 日），
# 用 fwd20 逐月复利出来的累计净值会重复计入或漏掉收益。累计曲线改用区间收益链接，
# fwd20/fwd60 仍保留，仅用于 IC、分层这类横截面统计。
_dl = [d for d in dates if d in px.index]
_next_d = {_dl[i]: _dl[i + 1] for i in range(len(_dl) - 1)}

for d in dates:
    if d not in px.index:
        continue
    f = fl.factors_at(d, px, ph, pan, ind)
    if len(f) < 800:
        continue
    idx = px.index.get_loc(d)
    # 成交时点：信号由当日收盘价算出，所以不可能在当日收盘成交。前视收益一律从
    # 下一交易日收盘起算（T+1 买入），否则回测把「用收盘价决策」和「用收盘价成交」
    # 当成同一件事，等于白送一个交易日的先手。
    _e1 = adj.iloc[idx + 1].reindex(f.index) if idx + 1 < len(px.index) else None
    if _e1 is None:
        continue
    f["entry"] = _e1
    for h in HORIZONS:
        f[f"fwd{h}"] = ((adj.iloc[idx + 1 + h].reindex(f.index) / f["entry"] - 1)
                        if idx + 1 + h < len(px.index) else np.nan)
    _nd = _next_d.get(d)
    if _nd is None:
        f["fwdm"] = np.nan
        _span = np.nan
    else:
        f["fwdm"] = adj.loc[_nd].reindex(f.index) / f["entry"] - 1
        _span = (px.index.get_loc(_nd) - (idx + 1))
    f = f[f["fwd20"].notna() | f["fwd60"].notna()]
    if len(f) < 800:
        continue
    # 分层与分桶一律用「相对当日全市场等权均值」的超额。
    # 直接用原始收益跨日取平均会被高波动月份主导：同一天里 Q1 与 Q5 都是 6%，
    # 但某个月全市场 +8%、另一个月 −15%，简单平均出来的组间差异与逐日 IC 会打架。
    for h in HORIZONS:
        f[f"exc{h}"] = f[f"fwd{h}"] - f[f"fwd{h}"].mean()
    f["_d"] = d
    sw = f["sw1"].fillna("未分类")

    # ---- 财务与股息（PIT）
    sub = pan[pan["avail"] <= d].groupby("symbol").tail(1).set_index("symbol")
    sub = sub.reindex(f.index)
    _q = sub["_q"].replace(0, 4)
    ni = sub["ttm_net_income"].fillna(sub["net_income"] * 4 / _q)
    rev = sub["ttm_revenue"].fillna(sub["revenue"] * 4 / _q)
    ocf = sub["ttm_ocf"].fillna(sub["operating_cf"] * 4 / _q)
    eps = ni / sub["shares_outstanding"].replace(0, np.nan)
    bps = sub["bps"]
    ocfps = ocf / sub["shares_outstanding"].replace(0, np.nan)
    roe_ann = sub["roe"] * 4 / _q
    f["eps_ttm"] = eps
    f["bps"] = bps
    f["roe"] = roe_ann
    f["roe_ann"] = roe_ann
    f["np_yoy"] = sub["np_yoy_c"].fillna(sub["np_yoy"])
    f["rev_yoy"] = sub["rev_yoy_c"].fillna(sub["rev_yoy"])
    f["ocr"] = ocf / ni.replace(0, np.nan)
    f["cfo_margin"] = ocf / rev.replace(0, np.nan)
    f["cfo_m_l4"] = sub["cfo_m_l4"]
    f["np_yoy_c"] = sub["np_yoy_c"]
    f["np_yoy_c_l6"] = sub["np_yoy_c_l6"]
    f["ind_prosperity"] = f.groupby("sw1")["np_yoy"].transform("median")
    _dps = dv.ttm_dps(ev, d).reindex(f.index)
    f["dps_ttm"] = _dps
    _kn = dv.known(div_cov, d, f.index)
    f.loc[~_kn, "dps_ttm"] = np.nan
    f.loc[f["price"].notna() & _dps.isna() & _kn, "dps_ttm"] = 0.0
    f["div_yield"] = f["dps_ttm"] / f["price"] * 100
    f["payout"] = f["dps_ttm"] / eps.where(eps > 0) * 100
    f["div_cover"] = ocfps / f["dps_ttm"].where(f["dps_ttm"] > 0)
    # 模板条件沿用当日截面的列名（小写），这里补别名，避免 M1/M2 静默失效
    f["dist_high"] = f["DIST_HIGH"]
    f["ma_align"] = f["MA_ALIGN"]
    f["rev_cagr3"] = _cagr_at(d, "revenue").reindex(f.index)
    f["np_cagr3"] = _cagr_at(d, "net_income").reindex(f.index)
    # 当日截面有、但 factor_lib 未注册的因子：在回测里补上，否则价值/红利策略的
    # 「可测权重」会被低估，回测结论看起来像是「策略无效」，其实只是没测到。
    f["DIV_YIELD"] = f["div_yield"]
    f["PAYOUT"] = f["payout"]
    f["OCF_NI"] = f["ocr"]
    f["SUSTAIN"] = f["roe"] / 100 * (1 - f["payout"].fillna(30) / 100) * 100
    f["OCF_YOY"] = sub["ocfps_yoy_c"]
    f["ROE_STAB"] = sub["roe_std8"]
    f["ROE_YOY"] = sub["roe"] - sub["roe_l4"]
    f["EARN_REV"] = f["np_yoy_c"] - f["np_yoy_c_l6"]
    EXTRA_DIR = {"DIV_YIELD": 1, "PAYOUT": 1, "OCF_NI": 1, "SUSTAIN": 1, "OCF_YOY": 1,
                 "ROE_STAB": -1, "ROE_YOY": 1, "EARN_REV": 1, "PE_REL": 1,
                 "PE_HCHEAP": 1, "PB_HCHEAP": 1}

    # 自身历史估值带（PE_HIST/PB_HIST 与 PE_HCHEAP/PB_HCHEAP 共用一份月末网格）
    _pew = [_pe_h[g].reindex(f.index) for g in _pe_h if g <= d][-24:]
    _pbw = [_pb_h[g].reindex(f.index) for g in _pb_h if g <= d][-24:]
    _pe_ = f["price"] / eps.where(eps > 0)
    _pb_ = f["price"] / bps.where(bps > 0)
    _ind_pe = _pe_.groupby(sw).transform(lambda s: s[(s > 0) & (s < 200)].median())
    _ind_pb = _pb_.groupby(sw).transform(lambda s: s[(s > 0) & (s < 30)].median())
    f["pb_rel"] = _pb_ / _ind_pb
    f["PE_REL"] = (1 - _pe_ / _ind_pe) * 100


    def _own_pct(hist, cur, min_n=6):
        arr = np.column_stack([h.values for h in hist]) if hist else None
        if arr is None or arr.shape[1] < min_n:
            return pd.Series(np.nan, index=cur.index)
        ok = np.isfinite(arr)
        cnt = ok.sum(axis=1)
        cv = cur.values.reshape(-1, 1)
        less = ((arr <= cv) & ok).sum(axis=1)
        # cur 本身无效（亏损/负净资产）时必须置空。旧写法里 NaN 参与比较恒为 False，
        # less=0 → 分位 0 → PE_HCHEAP=100，把「没有 PE」当成「史上最便宜」。
        valid = np.isfinite(cur.values)
        return pd.Series(np.where(valid & (cnt >= min_n),
                                  less / np.maximum(cnt, 1) * 100, np.nan),
                         index=cur.index)


    f["PE_HCHEAP"] = 100 - _own_pct(_pew, _pe_)
    f["PB_HCHEAP"] = 100 - _own_pct(_pbw, _pb_)

    # ---- 行业分位（与当日截面同口径：行业内 rank）
    for fid in list(fl.FACTORS) + list(EXTRA_DIR):
        if fid not in f.columns:
            continue
        d_ = EXTRA_DIR.get(fid, fl.FACTORS.get(fid, {}).get("dir", 1))
        v = f[fid]
        if d_ < 0:
            v = -v
        f[f"p_{fid}"] = _pct_ind(v, sw)
    f["p_PBCHEAP"] = _pct_ind(-f["BP"], sw)
    f["p_PAYOUT_BAL"] = _pct_ind(-(f["payout"] - 50).abs(), sw)
    # ROE 稳定性：近 8 期 ROE 标准差，小更好（模板 Q2 需要）
    f["p_ROE_STAB"] = _pct_ind(sub["roe_std8"].mul(-1), sw)

    # ---- 六策略打分（只在可测因子集上，权重按可测部分归一）
    volpct = f.groupby("sw1")["vol_ann"].rank(pct=True) * 100 if "vol_ann" in f else None
    for k, s in STRAT.items():
        coh = s.get("cohort")
        DC = (f[coh["col"]] >= coh["min"]).fillna(False) if coh else None
        testable = {fid: w for fid, w in s["w"].items() if fid in f.columns}
        if not testable:
            continue
        tot = float(sum(s["w"].values()))
        num = pd.Series(0.0, index=f.index)
        den = pd.Series(0.0, index=f.index)
        for fid, w in testable.items():
            if coh:     # cohort 策略在 cohort 内、全市场排名（不做行业内分位）
                v = -(f["payout"] - 50).abs() if fid == "PAYOUT" else f[fid]
                if EXTRA_DIR.get(fid, fl.FACTORS.get(fid, {}).get("dir", 1)) < 0:
                    v = -v
                p = v.where(DC).rank(pct=True) * 100
            else:
                p = f[f"p_{fid}"]
            num = num.add(p.fillna(0) * w, fill_value=0)
            den = den.add(p.notna().astype(float) * w, fill_value=0)
        cov = den / tot
        raw = num / den.replace(0, np.nan)
        anchor = max(testable, key=lambda x: testable[x])
        raw = raw.where(DC) if coh else raw.where(f[f"p_{anchor}"].notna())
        pen = 8 * (1 - cov)
        if volpct is not None:
            pen = pen + 0.06 * (volpct.fillna(50) - 75).clip(lower=0)
        sc = raw - pen
        if coh:
            sc = sc.where(DC)
        f[f"sc_{k}"] = sc
        wcov_acc[k].append(sum(testable.values()) / tot)
    sc_cols = [f"sc_{k}" for k in STRAT if f"sc_{k}" in f]
    S = f[sc_cols]
    f["resonance"] = S.mean(axis=1) - 0.35 * S.std(axis=1) + 0.10 * S.max(axis=1)

    # ---- 估值代理（7 法，PIT）：历史 upside 的 IC 只能这样测
    beta = f["BETA"].fillna(1.0).clip(0.4, 2.0) if "BETA" in f else pd.Series(1.0, index=f.index)
    ke = (RF + beta * ERP).clip(0.085, 0.15)
    np_c = f["np_cagr3"]
    g1 = (f["rev_cagr3"].fillna(f["np_yoy"].clip(-20, 40))).clip(-3, 22) / 100
    pe_med = (pd.concat(_pew, axis=1).median(axis=1) if len(_pew) >= 6
              else pd.Series(np.nan, index=f.index))
    pb_med = (pd.concat(_pbw, axis=1).median(axis=1) if len(_pbw) >= 6
              else pd.Series(np.nan, index=f.index))
    p_ = f["price"]
    roe_ = f["roe"] / 100
    V_ = pd.DataFrame(index=f.index)
    V_["PE_REL"] = eps * _ind_pe
    V_["PB_REL"] = bps * _ind_pb
    V_["PE_HIST"] = eps * pe_med
    V_["PB_HIST"] = bps * pb_med
    # DCFE：只有 ROE>6% 且增速合理时才成立
    ok_roe = roe_.between(0.06, 0.60)
    g_use = np.minimum(g1, roe_ * 0.7)
    reinv = (g_use / roe_.clip(lower=0.03)).clip(0, 0.70)
    base = (eps * (1 - reinv)).where(ok_roe & f["rev_cagr3"].between(-10, 40))
    V_["DCFE"] = _two_stage(base.values, g_use.values, ke.values)
    # RI
    ok_ri = bps.gt(0) & roe_.between(0.02, 0.40)
    gb = np.minimum(roe_ * 0.7, np.maximum(g1, 0.02)).clip(0, 0.20)
    b = bps.fillna(0).values.astype(float)
    vv = b.copy()
    for t in range(1, YEARS + 1):
        vv = vv + (roe_.fillna(0).values - ke.values) * b / (1 + ke.values) ** t
        b = b * (1 + gb.fillna(0).values)
    tv = (roe_.fillna(0).values - ke.values) * b / (ke.values * (1 + ke.values) ** YEARS)
    V_["RI"] = np.where(ok_ri.values, vv + tv, np.nan)
    V_["PEG"] = (eps * np.clip(np_c, 8, 45)).where(eps > 0)

    R = V_.div(p_, axis=0)
    R = R.where((R > 0.10) & (R < 10))
    MIDS = [k for k, _ in METHODS]
    comp = _wmedian_log(R[MIDS].values, MW) * p_.values
    f["upside"] = comp / p_.values - 1
    # 相对口径：同一行业内比「谁更便宜」。绝对值法系统性低于市价，且不同行业
    # 的绝对折价不可比，行业内位次才是「这只票相对同行贵不贵」的答案。
    f["up_pct_ind"] = (f["upside"].groupby(sw).rank(pct=True) * 100).where(
        f.groupby(sw)["upside"].transform("count") >= 10)

    # ---- 记录 IC 与分层
    for k in list(STRAT) + ["resonance", "upside"]:
        col = "upside" if k == "upside" else ("resonance" if k == "resonance" else f"sc_{k}")
        if col not in f:
            continue
        base_df = f[[col, "fwd20", "fwd60", "exc20", "exc60", "SIZE", "sw1"]].rename(columns={col: "v"})
        for h in HORIZONS:
            s = base_df.dropna(subset=["v", f"fwd{h}"])
            if len(s) < 200 or s["v"].nunique() < 10:
                continue
            ic[k][str(h)].append({"d": str(d.date()),
                                  "v": round(float(s["v"].corr(s[f"fwd{h}"], method="spearman")), 4)})
            if h == 20 and s["SIZE"].notna().sum() > 300:
                _sw = s["sw1"].fillna("未分类")
                nv = _neutralize(s["v"], s["SIZE"], _sw)
                nf = _neutralize(s[f"fwd{h}"], s["SIZE"], _sw)
                mm = nv.notna() & nf.notna()
                if int(mm.sum()) > 200:
                    ic_sz[k].append(round(float(nv[mm].corr(nf[mm], method="spearman")), 4))
            if h == 20:
                continue
            try:
                q = pd.qcut(s["v"].rank(method="first"), 5, labels=[1, 2, 3, 4, 5])
                g = s.groupby(q)[f"exc{h}"].mean()
                layers[k][h].append({f"Q{i}": round(float(g.loc[i]) * 100, 2) for i in range(1, 6)})
                if ic[k]["60"]:
                    ic[k]["60"][-1]["ls"] = round(float(g.loc[5] - g.loc[1]) * 100, 2)
            except Exception:
                pass
    bt_dates.append(str(d.date()))
    width.append({"d": str(d.date()), "n": int(len(f)),
                  "n_upside": int(f["upside"].notna().sum()),
                  "n_div": int(f[f"sc_dividend"].notna().sum()) if "sc_dividend" in f else 0})

    # ---- 可执行性所需的当日状态（涨跌停、上市交易日数、流动性）
    f["ret1"] = _ret1.loc[d].reindex(f.index)
    f["amt20_yi"] = _amt20.loc[d].reindex(f.index) / 1e8
    f["listed"] = float(idx) - pd.Series(_f0_pos, index=px.columns).reindex(f.index)
    f["is_st"] = np.array([1 if "ST" in _nm.get(str(c), "").upper() else 0 for c in f.index], dtype=float)
    f["lim"] = pd.Series([_LIM.get(str(c), 0.10) for c in f.index], index=f.index)
    f["up_lim"] = (f["ret1"] >= f["lim"] - 0.004).astype(float)
    f["dn_lim"] = (f["ret1"] <= -f["lim"] + 0.004).astype(float)

    # ---- upside 相对口径（行业内分位）的 IC，用来判断标签要不要校准
    _r60 = f[["up_pct_ind", "fwd60"]].dropna()
    _r20 = f[["up_pct_ind", "fwd20"]].dropna()
    _a60 = f[["upside", "fwd60"]].dropna()
    if len(_r60) > 500:
        UP_REL.append({
            "d": str(d.date()),
            "ic20": round(float(_r20["up_pct_ind"].corr(_r20["fwd20"], method="spearman")), 4)
            if len(_r20) > 500 else None,
            "ic60": round(float(_r60["up_pct_ind"].corr(_r60["fwd60"], method="spearman")), 4),
            "ic60_abs": round(float(_a60["upside"].corr(_a60["fwd60"], method="spearman")), 4)
            if len(_a60) > 500 else None,
        })

    # ---- 低估组合的逐期兑现（等权买入「低估 + 显著低估」，持有 20/60 个交易日）
    _low = f[f["upside"] >= 0.25]
    _low20 = _low["fwd20"].dropna()
    _low60 = _low["fwd60"].dropna()
    # 同规模对照：低估组里各票按市值五分位取对应基准，再加权——否则「低估组合跑赢」
    # 里会混进规模收益（虽然这批票的规模分位中位只有 46，接近中性，仍须验一遍）
    _sq5 = pd.qcut(f["SIZE"].rank(method="first"), 5, labels=False)
    _bm20 = f.groupby(_sq5)["fwd20"].transform("mean").reindex(_low.index)
    _bm60 = f.groupby(_sq5)["fwd60"].transform("mean").reindex(_low.index)
    _bm_m = f.groupby(_sq5)["fwdm"].transform("mean").reindex(_low.index)
    _lm = _low["fwdm"].dropna()
    if len(_low) >= 20:
        realize.append({
            "d": str(d.date()), "n": int(len(_low)),
            "d_end": str(_nd.date()) if _nd is not None else None,
            "n_deep": int((_low["upside"] >= 0.6).sum()),
            "span": int(_span) if np.isfinite(_span) else None,
            "fwd20": round(float(_low20.mean()), 4) if len(_low20) > 10 else None,
            "fwd60": round(float(_low60.mean()), 4) if len(_low60) > 10 else None,
            "fwdm": round(float(_lm.mean()), 4) if len(_lm) > 10 else None,
            "mktm": round(float(f["fwdm"].mean()), 4) if np.isfinite(f["fwdm"].mean()) else None,
            "excm": round(float(_lm.mean() - f["fwdm"].mean()), 4) if len(_lm) > 10 else None,
            "excm_sz": round(float((_low["fwdm"] - _bm_m).mean()), 4) if len(_lm) > 10 else None,
            "exc20": round(float(_low20.mean() - f["fwd20"].mean()), 4) if len(_low20) > 10 else None,
            "exc60": round(float(_low60.mean() - f["fwd60"].mean()), 4) if len(_low60) > 10 else None,
            "exc20_sz": round(float((_low["fwd20"] - _bm20).mean()), 4) if len(_low20) > 10 else None,
            "exc60_sz": round(float((_low["fwd60"] - _bm60).mean()), 4) if len(_low60) > 10 else None,
        })

    # ---- 落盘精简截面：exec_sim 与模板变体网格都吃这一份，避免三次重算因子
    _keep = [c for c in f.columns if c.startswith("p_")]
    _keep += ["price", "SIZE", "ret1", "amt20_yi", "listed", "is_st", "lim", "up_lim", "dn_lim",
              "fwd20", "fwd60", "exc20", "exc60", "upside", "up_pct_ind", "resonance",
              # 模板条件与变体网格要用的原始列（不做分位，直接留值）
              "pb_rel", "div_yield", "ocr", "np_yoy", "rev_cagr3", "np_yoy_c", "np_yoy_c_l6",
              "cfo_margin", "cfo_m_l4", "payout", "div_cover", "ind_prosperity", "roe", "roe_ann",
              "ma_align", "dist_high", "RET_12M", "MOM_12_1", "BP", "ILLIQ", "TURNOVER",
              "VOL_TREND", "LOW_VOL", "ROE", "eps_ttm", "bps"]
    _keep += [f"sc_{k}" for k in STRAT if f"sc_{k}" in f]
    _keep = [c for c in dict.fromkeys(_keep) if c in f.columns]
    _slim = f[_keep].copy()
    _slim.insert(0, "symbol", [str(x).zfill(6) for x in _slim.index])
    _slim.insert(0, "d", str(d.date()))
    _slim["sw1"] = sw.values
    FRAMES.append(_slim)

    # ---- 模板命中（同一份 strategy_defs 条件）
    uni = f["fwd60"].mean()
    for k, lst in TEMPLATES.items():
        for t in lst:
            try:
                hit = t["cond"](f)
                hit = hit.fillna(False) if hasattr(hit, "fillna") else pd.Series(hit, index=f.index)
                sub_h = f.loc[hit, "fwd60"].dropna()
                szp_ = (f["SIZE"].rank(pct=True) * 100).reindex(sub_h.index)
                # 同规模对照：模板选的票往往偏大/偏小，拿全市场均值当基准等于把
                # 规模收益算进「模板超额」。这里按市值五分位分组求均值再相减。
                _sq = pd.qcut(f["SIZE"].rank(method="first"), 5, labels=False)
                _bench = f.groupby(_sq)["fwd60"].transform("mean").reindex(sub_h.index)
                tpl_rows.append({"d": str(d.date()), "id": t["id"], "strategy": k,
                                 "n": int(len(sub_h)), "fwd60": float(sub_h.mean()) if len(sub_h) else np.nan,
                                 "uni": float(uni),
                                 "bench_sz": float((sub_h.values - _bench.values).mean()) if len(sub_h) else np.nan,
                                 "size": float(szp_.median()) if szp_.notna().any() else np.nan})
            except Exception:
                tpl_rows.append({"d": str(d.date()), "id": t["id"], "strategy": k, "n": 0,
                                 "fwd60": np.nan, "uni": float(uni), "size": np.nan})

    # ---- upside 分桶（标签口径）与规模暴露
    u = f[["upside", "exc20", "exc60", "fwd20", "fwd60"]].dropna(subset=["upside"])
    if len(u) > 500:
        qq = pd.qcut(u["upside"].rank(method="first"), 10, labels=False)
        gg = u.groupby(qq)["exc60"].mean()
        dec_rows.append({int(i + 1): float(gg.get(i, np.nan)) * 100 for i in range(10)})
    for lo, hi, lab in [(0.6, np.inf, "显著低估"), (0.25, 0.6, "低估"),
                        (-0.25, 0.25, "合理"), (-0.55, -0.25, "高估"),
                        (-np.inf, -0.55, "显著高估")]:
        sk = u[(u["upside"] >= lo) & (u["upside"] < hi)]
        up_rows.append({"d": str(d.date()), "label": lab, "n": int(len(sk)),
                        "exc20": float(sk["exc20"].mean()) if len(sk) else np.nan,
                        "exc60": float(sk["exc60"].mean()) if len(sk) else np.nan,
                        "fwd20": float(sk["fwd20"].mean()) if len(sk) else np.nan,
                        "fwd60": float(sk["fwd60"].mean()) if len(sk) else np.nan})
    # 规模暴露：各策略 Top100 的市值分位中位（>50 = 偏小盘）
    if "SIZE" in f:
        sz = f["SIZE"]
        szp = sz.rank(pct=True) * 100
        row = {"d": str(d.date())}
        for k in STRAT:
            col = f"sc_{k}"
            if col not in f:
                continue
            top = f[col].nlargest(min(100, f[col].notna().sum())).index
            row[k] = round(float(szp.reindex(top).median()), 1) if len(top) else None
        size_rows.append(row)


# ---------------------------------------------------------------- 汇总
def _stat(vals):
    a = np.array([x for x in vals if x is not None and np.isfinite(x)], dtype=float)
    if len(a) < 3:
        return {"mean": None, "win": None, "icir": None, "t": None, "n": int(len(a))}
    sd = a.std(ddof=1)
    return {"mean": round(float(a.mean()), 4), "win": round(float((a > 0).mean()), 3),
            "icir": round(float(a.mean() / sd), 3) if sd > 0 else None,
            "t": round(float(a.mean() / sd * np.sqrt(len(a))), 2) if sd > 0 else None,
            "n": int(len(a))}


def _shape(a):
    a = np.array(a, dtype=float)
    if not np.isfinite(a).all():
        return "样本不足"
    if np.all(np.diff(a) > 0):
        return "单调增"
    if np.all(np.diff(a) < 0):
        return "单调减"
    rng = a.max() - a.min()
    if rng <= 0:
        return "无序"
    return "弱正向（非单调）" if a[4] > a[0] else "弱负向（非单调）"


def _layer_summary(rows):
    """分层汇总。主统计量取逐日中位数，而不是跨日平均。

    为什么：2024-2026 有几个月的横截面离散度极大（单月个股间差 30%+），
    直接对「百分点」求平均会让这几个月主导结论，出现「均值为负、中位为正」
    或「均值正、逐日 IC 为负」的自相矛盾。中位数对这类厚尾稳健，
    与逐日 IC 的方向也更一致。均值另存一份，供对照。
    """
    if not rows:
        return {}
    df = pd.DataFrame(rows)
    med = {f"Q{i}": round(float(df[f"Q{i}"].median()), 2) for i in range(1, 6)}
    mean_ls = round(float((df["Q5"] - df["Q1"]).mean()), 2)
    med["Q5_Q1"] = round(med["Q5"] - med["Q1"], 2)
    med["Q5_Q1_mean"] = mean_ls
    med["ls_win"] = round(float(((df["Q5"] - df["Q1"]) > 0).mean()), 3)
    med["shape"] = _shape([med[f"Q{i}"] for i in range(1, 6)])
    med["n"] = len(df)
    med["basis"] = "逐日中位（超额，相对当日全市场等权）"
    return med


strat_out = {}
for k in STRAT:
    s20, s60 = _stat([x["v"] for x in ic[k]["20"]]), _stat([x["v"] for x in ic[k]["60"]])
    wcov = round(float(np.median(wcov_acc[k])) if wcov_acc[k] else 0.0, 3)
    strat_out[k] = {
        "name": STRAT[k]["name"], "n_dates": s20["n"],
        "ic20_mean": s20["mean"], "ic20_win": s20["win"], "icir20": s20["icir"], "t20": s20["t"],
        "ic60_mean": s60["mean"], "t60": s60["t"],
        "layers60": _layer_summary(layers[k][60]),
        # 可测权重占比：低于 0.6 时结论只覆盖可测部分
        "weight_covered": wcov,
        "ic20_sz": _stat(ic_sz[k])["mean"], "t20_sz": _stat(ic_sz[k])["t"],
        "ic20_sz_series": ic_sz[k],
        "ic_series": ic[k]["20"],
        "ic60_series": ic[k]["60"],
        "size_top100_pct": round(float(np.nanmedian([r.get(k) for r in size_rows
                                                     if r.get(k) is not None])), 1)
        if any(r.get(k) is not None for r in size_rows) else None,
    }
res_out = {"ic20_mean": _stat([x["v"] for x in ic["resonance"]["20"]])["mean"],
           "t20": _stat([x["v"] for x in ic["resonance"]["20"]])["t"],
           "ic60_mean": _stat([x["v"] for x in ic["resonance"]["60"]])["mean"],
           "t60": _stat([x["v"] for x in ic["resonance"]["60"]])["t"],
           "ic20_sz": _stat(ic_sz["resonance"])["mean"], "t20_sz": _stat(ic_sz["resonance"])["t"],
           "layers60": _layer_summary(layers["resonance"][60]),
           "ic_series": ic["resonance"]["20"], "ic60_series": ic["resonance"]["60"]}
u20, u60 = _stat([x["v"] for x in ic["upside"]["20"]]), _stat([x["v"] for x in ic["upside"]["60"]])
up_df = pd.DataFrame(up_rows)
buckets = []
for lab in ["显著低估", "低估", "合理", "高估", "显著高估"]:
    g = up_df[up_df["label"] == lab]
    buckets.append({"label": lab, "n": int(g["n"].sum()),
                    "exc20": round(float(g["exc20"].median()), 3) if g["exc20"].notna().any() else None,
                    "exc60": round(float(g["exc60"].median()), 3) if g["exc60"].notna().any() else None,
                    "fwd20": round(float(g["fwd20"].mean()), 3) if g["fwd20"].notna().any() else None,
                    "fwd60": round(float(g["fwd60"].mean()), 3) if g["fwd60"].notna().any() else None})
# 十分位（upside 从低到高）
deciles = []
if dec_rows:
    dd = pd.DataFrame(dec_rows)
    for i in range(10):
        col = i + 1
        deciles.append({"q": col, "v": round(float(dd[col].median()), 2) if dd[col].notna().any() else None})
upside_out = {
    "ic20_mean": u20["mean"], "ic20_win": u20["win"], "t20": u20["t"], "n": u20["n"],
    "ic60_mean": u60["mean"], "t60": u60["t"],
    "ic20_sz": _stat(ic_sz["upside"])["mean"], "t20_sz": _stat(ic_sz["upside"])["t"],
    "layers60": _layer_summary(layers["upside"][60]),
    "buckets": buckets, "deciles": deciles, "ic_series": ic["upside"]["20"],
    "ic60_series": ic["upside"]["60"],
}

tpl = pd.DataFrame(tpl_rows)
tpl_out = []
for k, lst in TEMPLATES.items():
    for t in lst:
        g = tpl[tpl["id"] == t["id"]]
        act = g[g["n"] > 0]
        excess = (act["fwd60"] - act["uni"]) if len(act) else pd.Series(dtype=float)
        tpl_out.append({
            "id": t["id"], "name": t["name"], "strategy": STRAT[k]["name"], "desc": t["desc"],
            "n_dates": int(len(act)), "hits_median": int(act["n"].median()) if len(act) else 0,
            "fwd60_hit": round(float(act["fwd60"].mean()), 3) if len(act) and act["fwd60"].notna().any() else None,
            "fwd60_uni": round(float(act["uni"].mean()), 3) if len(act) else None,
            "excess": round(float(excess.median()), 3) if len(excess) else None,
            "excess_mean": round(float(excess.mean()), 3) if len(excess) else None,
            "win": round(float((excess > 0).mean()), 3) if len(excess) else None,
            "size_pct": round(float(act["size"].median()), 1) if len(act) and act["size"].notna().any() else None,
            "excess_sz": round(float(act["bench_sz"].median()), 3) if len(act) and act["bench_sz"].notna().any() else None,
            "win_sz": round(float((act["bench_sz"] > 0).mean()), 3) if len(act) and act["bench_sz"].notna().any() else None,
            "status": "ok" if len(act) >= 6 else "样本不足（有效调仓点<6）",
        })

# ---------------------------------------------------------------- 相对口径对照
rel = pd.DataFrame(UP_REL) if UP_REL else pd.DataFrame()
rel_out = {}
if len(rel) >= 5:
    _s20, _s60 = _stat(rel["ic20"].tolist()), _stat(rel["ic60"].tolist())
    _sa = _stat(rel["ic60_abs"].tolist())
    q_exc = []
    if FRAMES:
        _all = pd.concat(FRAMES, ignore_index=True)
        _q = _all.dropna(subset=["up_pct_ind", "exc60"]).copy()
        _q["qq"] = _q.groupby("d")["up_pct_ind"].transform(
            lambda s: pd.qcut(s.rank(method="first"), 5, labels=False))
        g = _q.groupby(["d", "qq"])["exc60"].median().unstack()
        q_exc = [{"q": int(i) + 1, "v": round(float(g[i].median()) * 100, 2)} for i in range(5) if i in g]
        del _all, _q, g
    rel_out = {"n": len(rel), "ic20": _s20["mean"], "t20": _s20["t"],
               "ic60": _s60["mean"], "t60": _s60["t"],
               "ic60_abs": _sa["mean"], "t60_abs": _sa["t"], "quint": q_exc,
               "note": "行业内 upside 分位；与绝对 upside 同一批调仓点对照"}

# ---------------------------------------------------------------- 低估组合兑现（等权链接）
real_out = {}
if realize:
    rd = pd.DataFrame(realize)
    # 累计净值走「真实调仓区间」：最后一期没有下一调仓日，自然落在曲线末端而不是外推 20 日
    rm = rd.dropna(subset=["fwdm"]).reset_index(drop=True)
    curve, cum, cum_m, cum_s = [], 1.0, 1.0, 1.0
    for _, r in rm.iterrows():
        cum *= (1 + r["fwdm"])
        cum_m *= (1 + r["mktm"])
        bm = r["fwdm"] - (r["excm_sz"] if r["excm_sz"] is not None else r["excm"])
        cum_s *= (1 + bm)
        curve.append({"d": r["d_end"] or r["d"], "start": r["d"],
                      "port": round(cum - 1, 4), "mkt": round(cum_m - 1, 4),
                      "sz": round(cum_s - 1, 4), "exc": round(r["excm"], 4)})
    # 旧口径（固定 20 日逐期复利）保留为对照，用来说明日历错位带来多少差
    r20 = rd.dropna(subset=["fwd20"]).reset_index(drop=True)
    _c20 = 1.0
    for v in r20["fwd20"]:
        _c20 *= (1 + v)
    real_out = {
        "rows": realize,
        "curve": curve,
        "n_periods": int(len(rm)),
        "n_rows": int(len(rd)),
        "n_median": int(rd["n"].median()),
        "span_med": int(rd["span"].median()) if rd["span"].notna().any() else None,
        "span_range": [int(rd["span"].min()), int(rd["span"].max())] if rd["span"].notna().any() else None,
        "span_n20": int((rd["span"] == 20).sum()),
        "exc20_med": round(float(rd["exc20"].median()), 4) if rd["exc20"].notna().any() else None,
        "exc60_med": round(float(rd["exc60"].median()), 4) if rd["exc60"].notna().any() else None,
        "excm_med": round(float(rd["excm"].median()), 4) if rd["excm"].notna().any() else None,
        "excm_mean": round(float(rd["excm"].mean()), 4) if rd["excm"].notna().any() else None,
        "excm_sz_med": round(float(rd["excm_sz"].median()), 4) if rd["excm_sz"].notna().any() else None,
        "excm_sz_mean": round(float(rd["excm_sz"].mean()), 4) if rd["excm_sz"].notna().any() else None,
        "exc20_sz_med": round(float(rd["exc20_sz"].median()), 4) if rd["exc20_sz"].notna().any() else None,
        "exc60_sz_med": round(float(rd["exc60_sz"].median()), 4) if rd["exc60_sz"].notna().any() else None,
        "win20": round(float((rd["excm"] > 0).mean()), 3) if rd["excm"].notna().any() else None,
        "cum_port": round(cum - 1, 4), "cum_mkt": round(cum_m - 1, 4),
        "cum_sz": round(cum_s - 1, 4),
        "cum_port_20": round(_c20 - 1, 4),
        "note": "等权买入「低估+显著低估」（upside≥25%），按下一调仓日收盘换仓；不含成本，见可执行性一栏",
    }

if FRAMES:
    _fr = pd.concat(FRAMES, ignore_index=True)
    for c in _fr.columns:
        if _fr[c].dtype == "float64":
            _fr[c] = _fr[c].astype("float32")
    _fr.to_parquet(f"{DATA}/bt_frames.parquet", index=False)
    print("逐日截面落盘", len(_fr), "行 ×", _fr.shape[1], "列")
    del _fr

out = {
    "meta": {
        "window": [bt_dates[0] if bt_dates else None, bt_dates[-1] if bt_dates else None],
        "n_dates": len(bt_dates), "since": SINCE, "asof": END,
        "n_codes": int(px.shape[1]),
        "horizons": list(HORIZONS),
        "note": "月度调仓、等权、不含成本；成本与涨跌停/流动性约束见 exec_sim.py 的可执行性一栏",
        "width": width,
        "params": {"rf": RF, "erp": ERP, "g_term": G_TERM, "years": YEARS, "tax": TAX},
        "methods": [k for k, _ in METHODS],
        "method_note": "回测的 upside 只用可重建的 7 法（PE_REL/PB_REL/PE_HIST/PB_HIST/DCFE/RI/PEG），"
                       "与生产端 10 法不完全同源：历史 operating_profit 不可得，DCFF/EPV 无法重建；"
                       "DDM 依赖的历史派现 cohort 在样本早期过薄。",
    },
    "strategies": strat_out,
    "resonance": res_out,
    "upside": upside_out,
    "upside_rel": rel_out,
    "realize": real_out,
    "templates": tpl_out,
}

json.dump(out, open(f"{DATA}/backtest.json", "w"), ensure_ascii=False)

print(f"\n回测 {len(bt_dates)} 个调仓点 {out['meta']['window'][0]} → {out['meta']['window'][1]}")
print(f"{'策略':6s}{'n':>3s}{'IC20':>9s}{'t':>7s}{'IC60':>9s}{'t':>7s}{'Q5-Q1':>8s}  形态   可测权重")
for k, v in strat_out.items():
    L = v["layers60"]
    print(f"{k:6s}{v['n_dates']:3d}{(v['ic20_mean'] or 0):9.4f}{(v['t20'] or 0):7.2f}"
          f"{(v['ic60_mean'] or 0):9.4f}{(v['t60'] or 0):7.2f}{(L.get('Q5_Q1', 0)):8.2f}  "
          f"{L.get('shape', '—'):8s}{v['weight_covered']:.0%}")
print(f"共振   IC20 {res_out['ic20_mean']} t={res_out['t20']}  IC60 {res_out['ic60_mean']} t={res_out['t60']}")
print(f"upside IC20 {u20['mean']} t={u20['t']}  IC60 {u60['mean']} t={u60['t']}  n={u20['n']}")
if rel_out:
    print(f"相对口径（行业内分位）IC20 {rel_out['ic20']} t={rel_out['t20']}  "
          f"IC60 {rel_out['ic60']} t={rel_out['t60']}  vs 绝对 IC60 {rel_out['ic60_abs']}")
    print("  五分位 60 日超额中位:", {x['q']: x['v'] for x in rel_out['quint']})
if real_out:
    print(f"低估组合兑现 {real_out['n_periods']} 期 中位命中 {real_out['n_median']} 只  "
          f"20日超额中位 {real_out['exc20_med']} 胜率 {real_out['win20']}  "
          f"同规模超额 {real_out['exc20_sz_med']}  "
          f"累计 {real_out['cum_port']:.1%} vs 市场 {real_out['cum_mkt']:.1%}")
print("标签桶 60日超额:", {b["label"]: b["exc60"] for b in buckets})
print("\n模板命中 vs 全市场（fwd60 超额）:")
for t in tpl_out:
    print(f"  {t['id']:3s}{t['name']:8s} 有效点{t['n_dates']:3d} 中位命中{t['hits_median']:4d} "
          f"超额 {('%.2f%%' % (t['excess'] * 100)) if t['excess'] is not None else '—':>8s} "
          f"胜率 {('%.0f%%' % (t['win'] * 100)) if t['win'] is not None else '—':>5s} {t['status']}")
