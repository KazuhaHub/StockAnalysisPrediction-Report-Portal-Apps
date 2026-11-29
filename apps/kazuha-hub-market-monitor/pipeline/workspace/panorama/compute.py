"""因子 → 行业分位 → 六策略 → 九法估值 → 因子体检 → 导出前端数据。

口径要点（与页面「方法与数据」一致）：
1. 所有因子先按申万一级行业内转 0-100 分位，缺失不参与排名，也不按 0 分计。
2. 策略分 = Σ(权重 × 分位)/Σ有效权重 − 数据缺口惩罚 − 极端波动惩罚。
   缺失因子按「剩余有效权重归一」处理（分母只算有值的因子），再按覆盖率 cov 扣分，
   即 8×(1−cov)：缺失越多、归一后的分数越不可信，靠惩罚拉下来，而不是把缺失当 0 分。
3. 共振分 = 六维均值 − 0.35×标准差 + 0.10×最高分（惩罚偏科）。
4. 估值综合价只在「≥2 个方法可用且离散度 < 阈值」时输出，否则打标签不给价。
"""
import json
import os
import warnings

import numpy as np
import pandas as pd

from asof import asof_iso, report_period
from strategy_defs import STRAT, TEMPLATES  # noqa: E402  与回测共用的唯一权威定义
import yoy_lib  # noqa: E402

_PERIOD_LABEL, _PERIOD_RP = report_period()

warnings.filterwarnings("ignore")
D = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(D, "data")

# ------------------------------------------------------------------ 参数
# 折现与税率参数外置：以前 RF 写死在代码里（还标着某个日期的国债收益率），
# 利率变了只能改源码，而且历史报告用的是哪一版参数完全不可追溯。
# 现在以 data/params.json 为准，文件不存在时用下面的默认值；每次运行把生效值写进 payload。
_DEFAULTS = {"rf": 0.0161, "erp": 0.055, "g_term": 0.025, "years": 10,
             "tax": 0.15, "kd": 0.040, "disp_pct": 85}
_params = dict(_DEFAULTS)
_pf = os.path.join(DATA, "params.json")
if os.path.exists(_pf):
    try:
        _params.update({k: v for k, v in json.load(open(_pf)).items() if k in _DEFAULTS})
    except Exception as e:
        print("params.json 读取失败，使用默认参数：", e)
RF = _params["rf"]           # 10Y 国债
ERP = _params["erp"]         # 股权风险溢价
G_TERM = _params["g_term"]   # 永续增长
YEARS = int(_params["years"])  # 显性预测期（十年两阶段，成长股不吃亏）
TAX = _params["tax"]         # 有效税率
KD = _params["kd"]           # 债务成本
DISP_MAX = 0.60      # 旧口径，保留做参考
DISP_PCT = _params["disp_pct"]  # 分歧门槛：行业内 log 离散度分位 >85% 才标「分歧过大」

m = pd.read_parquet(f"{DATA}/master.parquet")
m["sw1"] = m["sw1"].fillna("未分类")


def wz(s, lo=0.01, hi=0.99):
    s = pd.to_numeric(s, errors="coerce")
    a, b = s.quantile(lo), s.quantile(hi)
    return s.clip(a, b)


def safe_div(a, b):
    a = pd.to_numeric(a, errors="coerce")
    b = pd.to_numeric(b, errors="coerce")
    r = a / b.replace(0, np.nan)
    return r.replace([np.inf, -np.inf], np.nan)


# ------------------------------------------------------------------ 派生字段
# 报告期 → 年化因子。2026Q3 的 operating_profit / operating_cf / ocfps 都是「年初至今累计」，
# 只有 net_income / revenue 的 ttm_* 是真 TTM。任何把累计值当年度流量的地方都要先还原。
_QMAP = {"0331": 1, "0630": 2, "0930": 3, "1231": 4}
m["_q"] = m["report_period"].astype(str).str[4:8].map(_QMAP).fillna(4).astype(int)
m["q_ann"] = 4.0 / m["_q"]

m["eps_ttm"] = safe_div(m["ttm_net_income"], m["shares_outstanding"])
m["ocr"] = safe_div(m["ocf_ttm"], m["ttm_net_income"])          # 现金含量（TTM/TTM）
m["accrual"] = safe_div(m["ttm_net_income"] - m["ocf_ttm"], m["total_assets"])
m["asset_turn"] = safe_div(m["ttm_revenue"], m["total_assets"])
m["inv_days"] = safe_div(m["inventory"], m["ttm_revenue"]) * 365
m["rec_days"] = safe_div(m["receivables"], m["ttm_revenue"]) * 365
# EBIT 还原成 TTM：营业利润率是比值，用 TTM 营收乘回去；营收缺失时退回线性年化。
# 旧写法直接把 9 个月营业利润当年度现金流，DCFF / EPV / 反向DCF 全体低估约 25%。
_margin = safe_div(m["operating_profit"], m["revenue"])
m["ebit_ttm"] = (m["ttm_revenue"] * _margin).where(m["ttm_revenue"] > 0)
m["ebit_ttm"] = m["ebit_ttm"].fillna(m["operating_profit"] * m["q_ann"])
m["ebit"] = m["ebit_ttm"]
m["ev"] = m["mktcap"] + m["total_liabilities"].fillna(0) - m["current_assets"].fillna(0)
m["ebit_ev"] = safe_div(m["ebit_ttm"], m["ev"])
m["fcf_ps"] = safe_div(m["ocf_ttm"], m["shares_outstanding"]) * 0.62   # 资本开支经验扣减
m["roa"] = pd.to_numeric(m["roa"], errors="coerce")

# 多年复合增速：逐股 PIT，用「当时已披露的年报」算，不再硬编码 FY2023→FY2025。
# 旧口径有三个问题：窗口写死（FY2026 年报出来后必须改代码）、指数是 1/2 却叫 3 年复合、
# 且回补历史时会用到当时尚未披露的年报（前视）。现在年数按每股实际间隔取，≥2 年才出值。
_ASOF_TS = pd.Timestamp(asof_iso())
_pan_c = pd.DataFrame(json.load(open(f"{DATA}/panel.json")))
_pan_c["symbol"] = _pan_c["symbol"].astype(str).str.zfill(6)
_pan_c["rp"] = _pan_c["report_period"].astype(str)
_pan_c["avail"] = pd.to_datetime(_pan_c["available_at"].astype(str), errors="coerce")
for _c in ("revenue", "net_income"):
    _pan_c[_c] = pd.to_numeric(_pan_c[_c], errors="coerce")
_fy = _pan_c[_pan_c["rp"].str.endswith("1231") & (_pan_c["avail"] <= _ASOF_TS)].copy()
_fy["yr"] = _fy["rp"].str[:4].astype(int)
_fy = _fy.sort_values(["symbol", "yr"])


def _cagr_per_stock(col):
    """每只股票：最新已披露年报 vs 最早可得年报，年数 = 实际间隔。返回 (cagr%, 年数)。"""
    out, yrs = {}, {}
    for sym, g in _fy.groupby("symbol"):
        g = g.dropna(subset=[col])
        if len(g) < 2:
            continue
        a, b = g.iloc[0], g.iloc[-1]
        n = int(b["yr"] - a["yr"])
        if n < 2 or a[col] <= 0 or b[col] <= 0:
            continue
        out[sym] = ((b[col] / a[col]) ** (1.0 / n) - 1) * 100
        yrs[sym] = n
    return pd.Series(out), pd.Series(yrs)


rev_cagr3, _ry = _cagr_per_stock("revenue")
np_cagr3, _ny = _cagr_per_stock("net_income")
m["rev_cagr3"] = m["symbol"].map(rev_cagr3)
m["np_cagr3"] = m["symbol"].map(np_cagr3)
CAGR_YEARS = int(pd.concat([_ry, _ny]).median()) if len(_ry) else 0
CAGR_SPAN = "%d→%d" % (_fy["yr"].min(), _fy["yr"].max()) if len(_fy) else "无可用年报"
print(f"复合增速：逐股PIT年报 {CAGR_SPAN}，中位年数 {CAGR_YEARS}，"
      f"营收可算 {int(m['rev_cagr3'].notna().sum())} 只 / 净利 {int(m['np_cagr3'].notna().sum())} 只")

# 股息率（PIT：近 12 个月**已除权**现金分红 / 现价）
# 旧口径来自 div_seed.csv：只有 248 只「股息率≥4%」的静态快照，覆盖率 4.7%，
# 且 dps 由 yield×当前价反推 —— 价格变化不改变股息率（循环定义）。
# 后果有两层：红利策略 95% 的股票靠缺失惩罚参与排名；股息率无法回测。
# 现在改为全市场派现事件表（fetch_dividends.py），按除权日做 PIT 汇总，不看预案。
import div_lib as _dv  # noqa: E402

_ev = _dv.load_events()
_dps = _dv.ttm_dps(_ev, _ASOF_TS)
m["dps"] = m["symbol"].map(_dps)
# 有价格但无派现记录 = 真实的不分红，记 0 而不是缺失（缺失会被当成「没数据」放过）
# Ours: only where the event table has looked over the whole trailing year
# (div_lib.known). Elsewhere the yield is unknown: a partial sum would read
# low, and without any event table 0 would pass for "pays nothing".
_known = _dv.known(_dv.load_coverage(), _ASOF_TS, m["symbol"]).to_numpy()
m.loc[~_known, "dps"] = np.nan
m.loc[m["price"].notna() & m["dps"].isna() & _known, "dps"] = 0.0
if not _known.any():
    print("⚠ 无分红事件表：股息率未知（不按 0 计），红利策略与 DDM 本次不可用")
elif not _known.all():
    print(f"⚠ 分红事件表未覆盖 {int((~_known).sum())} 只：这些票股息率未知（不按 0 计）")
m["div_yield"] = safe_div(m["dps"], m["price"]) * 100
m["payout"] = (m["dps"] / m["eps_ttm"].where(m["eps_ttm"] > 0) * 100)
m["div_cover"] = safe_div(m["ocfps_ttm"], m["dps"].where(m["dps"] > 0))
print(f"股息 PIT：近12月有派现 {int((m['dps'] > 0).sum())} 只 / 全市场 {int(m['price'].notna().sum())} 只，"
      f"股息率中位 {m['div_yield'].median():.2f}%，≥4% 共 {int((m['div_yield'] >= 4).sum())} 只")

# 行业景气：行业内净利润同比中位数
m["ind_prosperity"] = m.groupby("sw1")["np_yoy"].transform("median")
m["ind_np_yoy"] = m["np_yoy"]
m["rs_ind60"] = m["ret_3m"] - m.groupby("sw1")["ret_3m"].transform("median")
m["ind_pe_med"] = m.groupby("sw1")["pe"].transform(lambda s: s[(s > 0) & (s < 200)].median())
m["ind_pb_med"] = m.groupby("sw1")["pb"].transform(lambda s: s[(s > 0) & (s < 30)].median())
m["pe_rel"] = safe_div(m["pe"], m["ind_pe_med"])      # <1 便宜
m["pb_rel"] = safe_div(m["pb"], m["ind_pb_med"]).where(m["pb"] > 0)   # 负净资产不是「便宜」

# 用面板算存货/资产同比（lag 4 期）
panl = pd.DataFrame(json.load(open(f"{DATA}/panel.json")))
panl["symbol"] = panl["symbol"].astype(str).str.zfill(6)
for c in ["inventory", "total_assets", "revenue", "net_income", "operating_cf", "ocfps",
          "gross_margin", "roe"]:
    panl[c] = pd.to_numeric(panl[c], errors="coerce")
panl = panl.sort_values(["symbol", "report_period"])
panl["inv_yoy_calc"] = yoy_lib.yoy(panl, "inventory")
panl["ta_yoy_calc"] = yoy_lib.yoy(panl, "total_assets")
panl["ocfps_yoy_calc"] = yoy_lib.yoy(panl, "ocfps")
last2 = panl.groupby("symbol").tail(1).set_index("symbol")
m["inv_yoy"] = m["symbol"].map(last2["inv_yoy_calc"])
m["ta_yoy"] = m["symbol"].map(last2["ta_yoy_calc"])
m["ocfps_yoy"] = m["symbol"].map(last2["ocfps_yoy_calc"])
# ROE 稳定性：必须先把每一期年化，否则序列里 62% 的波动是「Q1 低、Q4 高」的季节性，
# 这个因子实际在测季节性而不是稳定性——高 ROE 的公司反而被排到最不稳定那一档，
# 模板 Q2（ROE 稳定前 30% 且 ROE>10%）因此在全市场只剩 4 只命中。
_qmap0 = {"0331": 1, "0630": 2, "0930": 3, "1231": 4}
panl["_q0"] = panl["report_period"].astype(str).str[4:8].map(_qmap0).fillna(4)
panl["_roe_ann"] = panl["roe"] * 4.0 / panl["_q0"]
m["roe_std"] = m["symbol"].map(
    panl.groupby("symbol")["_roe_ann"].apply(
        lambda s: s.tail(8).std() if s.notna().sum() >= 6 else np.nan))
m["roe_trend"] = m["symbol"].map(
    panl.groupby("symbol")["_roe_ann"].apply(lambda s: (s.tail(4).mean() - s.tail(8).head(4).mean())
                                            if s.notna().sum() >= 6 else np.nan))
_q = panl.groupby("symbol").tail(1).set_index("symbol")["report_period"].astype(str).str[4:8]
_qmap = {"0331": 1, "0630": 2, "0930": 3, "1231": 4}
m["roe_ann"] = m["roe"] * (4.0 / m["symbol"].map(_q).map(_qmap).fillna(4))
m["roa_ann"] = m["roa"] * (4.0 / m["symbol"].map(_q).map(_qmap).fillna(4))
m["gm_std"] = m["symbol"].map(panl.groupby("symbol")["gross_margin"].apply(lambda s: s.tail(8).std()))

# ------------------------------------------------------------------ 因子注册表
F = []          # (id, 中文名, 组, 方向(+1 大更好 / -1 小更好), 值列)


def reg(fid, name, group, direction, series, note=""):
    F.append({"id": fid, "name": name, "group": group, "dir": direction,
              "note": note})
    m[f"raw_{fid}"] = pd.to_numeric(series, errors="coerce")


# 一次性损益嫌疑：TTM 净利率 > 50% 且 净利/经营现金流 > 2。
# 这类样本的 PE 在经济上没有意义（如重整收益、处置股权），若照常参与
# EP 排名与 PE 相对估值，会把「靠一次性收益做出来的低 PE」顶到价值榜首位。
_ni = m["ttm_net_income"]
_ocf = m["ocf_ttm"]
_nm = _ni / m["ttm_revenue"].replace(0, np.nan)
m["oneoff"] = ((_ni > 0) & (_nm > 0.5) & ((_ni / _ocf.replace(0, np.nan)) > 2)).fillna(False)
print(f"一次性损益嫌疑 {int(m['oneoff'].sum())} 只，PE 类估值与 EP 因子对其不适用")
_ep_raw = safe_div(1, m["pe"]).where(~m["oneoff"])
# 行业相对 PE：亏损股的 PE 为负，(1 − 负/正) > 100，会被行业分位顶到满分，
# 等于把「没有盈利」奖励成「相对同行最便宜」。必须只在 PE > 0 时有定义。
_pe_rel_raw = ((1 - m["pe"] / m["ind_pe_med"]) * 100).where((m["pe"] > 0) & (~m["oneoff"]))

reg("EP", "盈利收益率 EP", "价值", 1, _ep_raw, "1/PE(TTM)，剔除一次性损益嫌疑")
reg("BP", "账面市值比 BP", "价值", 1, safe_div(1, m["pb"]), "1/PB")
reg("SP", "营收市值比 SP", "价值", 1, safe_div(1, m["ps"]), "1/PS")
reg("CFP", "现金流市值比", "价值", 1, safe_div(1, m["pcf"]), "OCF/市值")
reg("EBIT_EV", "EBIT/EV", "价值", 1, m["ebit_ev"], "EV=市值+总负债-流动资产")
reg("PE_HCHEAP", "自身PE历史分位(反向)", "价值", 1, (1 - m["pe_pct"]) * 100, "三年月度 PE 分位")
reg("PB_HCHEAP", "自身PB历史分位(反向)", "价值", 1, (1 - m["pb_pct"]) * 100, "三年月度 PB 分位")
reg("PE_REL", "行业相对PE折价", "价值", 1, _pe_rel_raw, "行业 PE 中位/个股 PE，剔除一次性损益嫌疑")
reg("DIV_YIELD", "股息率", "价值", 1, m["div_yield"], "近12月已除权派现/现价，全市场PIT")

reg("REV_YOY", "营收同比", "成长", 1, m["rev_yoy"])
reg("NP_YOY", "净利同比", "成长", 1, m["np_yoy"])
reg("NP_ACCEL", "净利加速度", "成长", 1, m["np_yoy_c"] - m["np_yoy_c_l4"], "本期同比 − 四期前同比")
reg("REV_ACCEL", "营收加速度", "成长", 1, m["rev_yoy_c"] - m["rev_yoy_c_l4"])
reg("REV_CAGR3", "营收多年复合", "成长", 1, m["rev_cagr3"],
    f"逐股PIT年报 {CAGR_SPAN}，中位{CAGR_YEARS}年复合")
reg("NP_CAGR3", "净利多年复合", "成长", 1, m["np_cagr3"], f"同口径，中位{CAGR_YEARS}年复合")
reg("GM_YOY", "毛利率同比变动", "成长", 1, m["gross_margin"] - m["gm_l4"])
reg("ROE_YOY", "ROE同比变动", "成长", 1, m["roe"] - m["roe_l4"])
reg("OCF_YOY", "每股现金流同比", "成长", 1, m["ocfps_yoy"])
reg("PAYOUT", "股利支付率", "红利", 1, m["payout"], "近12月派现/TTM每股收益，全市场PIT")
reg("RET_12M", "12月总动量", "动量", 1, m["ret_12m"])
reg("SUSTAIN", "可持续增长率", "成长", 1, m["roe_ann"] / 100 * (1 - m["payout"].fillna(30) / 100) * 100)

reg("ROE", "ROE(年化)", "质量", 1, m["roe_ann"])
reg("ROA", "ROA(年化)", "质量", 1, m["roa_ann"])
reg("ROE_STAB", "ROE稳定性", "质量", -1, m["roe_std"], "近8期ROE标准差，小更好")
reg("GM", "毛利率", "质量", 1, m["gross_margin"])
reg("NM", "净利率", "质量", 1, m["net_margin"])
reg("OCF_NI", "现金含量 OCF/NI", "质量", 1, m["ocr"])
reg("ACCRUAL", "低应计", "质量", -1, m["accrual"], "应计越低越好")
reg("LOW_LEV", "低杠杆", "质量", -1, m["asset_liability_ratio"])
reg("CURRENT", "流动比率", "质量", 1, safe_div(m["current_assets"], m["current_liabilities"]))
reg("ASSET_TURN", "总资产周转", "质量", 1, m["asset_turn"])
reg("INV_DAYS", "存货周转天数", "质量", -1, m["inv_days"])
reg("REC_DAYS", "应收周转天数", "质量", -1, m["rec_days"])

reg("IND_PROSP", "行业景气度", "周期", 1, m["ind_prosperity"], "行业内净利同比中位")
reg("EARN_REV", "盈利反转", "周期", 1, m["np_yoy_c"] - m["np_yoy_c_l6"], "本期同比 − 六期前同比（约1.5年）")
reg("GM_TREND", "毛利率趋势", "周期", 1, m["gross_margin"] - m["gm_l8"])
reg("REV_TREND", "营收趋势", "周期", 1, m["rev_yoy_c"] - m["rev_yoy_c_l6"])
reg("CASH_TREND", "现金流趋势", "周期", 1, m["cfo_margin"] - m["cfo_m_l4"], "经营现金流/营收 的同比变化")
reg("CAPEX_CYCLE", "扩张纪律", "周期", -1, m["ta_yoy"] - m["rev_yoy"], "资产增速−营收增速")
reg("PBCHEAP", "PB绝对便宜", "周期", -1, m["pb"])

reg("MOM_12_1", "12-1动量", "动量", 1, m["mom_12_1"], "剔除最近1月")
reg("MOM_3M", "3月动量", "动量", 1, m["ret_3m"])
reg("MOM_1M", "1月动量", "动量", 1, m["ret_1m"])
reg("MA_ALIGN", "均线多头排列", "动量", 1, m["ma_align"], "0-4 分")
reg("DIST_HIGH", "距52周高点", "动量", 1, m["dist_high"])
reg("RS_IND60", "行业内相对强弱", "动量", 1, m["rs_ind60"], "60日收益−行业中位")
reg("VOL_TREND", "波动趋势", "动量", -1, m["vol_ratio"], "20日/120日波动，升温扣分")
reg("TURN_CHG", "换手变化", "动量", -1, m["turnover_chg"])

reg("LOW_VOL", "低波动", "风险", -1, m["vol_ann"])
reg("BETA", "低Beta", "风险", -1, m["beta252"])
reg("SIZE", "小市值", "风险", -1, np.log(m["mktcap"]))
reg("ILLIQ", "非流动性溢价", "风险", 1, m["amihud"])
reg("MAX_RET", "低彩票效应", "风险", -1, m["max_ret_20"])
reg("TURNOVER", "低换手", "风险", -1, m["turnover_20"])

# ------------------------------------------------------------------ 行业分位
for f in F:
    col = f"raw_{f['id']}"
    v = m[col]
    if f["dir"] < 0:
        v = -v
    g = v.groupby(m["sw1"])
    pct = g.rank(pct=True, method="average") * 100
    # 行业内同一值太多时会挤在 50 分，用 min_periods 控制
    m[f"p_{f['id']}"] = pct.round(1).where(v.notna())
    f["coverage"] = float(v.notna().mean())
    f["ind_coverage"] = float(v.notna().groupby(m["sw1"]).mean().mean())

# ------------------------------------------------------------------ 策略
# 策略权重见 strategy_defs.STRAT（与回测共用同一份定义）

volpct = m.groupby("sw1")["vol_ann"].rank(pct=True) * 100
for k, s in STRAT.items():
    if k == "dividend":
        continue        # 红利单独口径，见下
    num = pd.Series(0.0, index=m.index)
    den = pd.Series(0.0, index=m.index)
    tot = float(sum(s["w"].values()))
    for fid, w in s["w"].items():
        col = f"p_{fid}"
        num = num.add(m[col].fillna(0) * w, fill_value=0)
        den = den.add(m[col].notna().astype(float) * w, fill_value=0)
    cov = den / tot
    raw = num / den.replace(0, np.nan)
    anchor = max(s["w"], key=lambda k: s["w"][k])
    raw = raw.where(m[f"p_{anchor}"].notna())
    pen = 8 * (1 - cov) + 0.06 * (volpct.fillna(50) - 75).clip(lower=0)
    s["score"] = (raw - pen).round(1)
    s["cov"] = cov.round(3)
    m[f"s_{k}"] = s["score"]
    m[f"cov_{k}"] = cov

# ------------------------------------------------------------------ 红利：cohort 内排名
# 两处与原口径不同，都是为了避免「名字叫红利、排名与股息无关」：
# 1. 限定 cohort：只有近 12 月真实派过现（股息率 ≥2%）的票参与排名，其余记 NaN（不适用），
#    而不是给 95% 的票打「缺失惩罚」分再和派现公司混排。
# 2. 派息率不按单调方向排：>100% 是吃老本、<20% 是没意愿，50% 附近最健康，用倒 U 打分。
# 3. 分位在 cohort 内、全市场范围做，不做行业内分位 —— 「这个行业普遍不分红」不该被抬成高分。
DIV_COHORT_MIN = 2.0
DC = (m["div_yield"] >= DIV_COHORT_MIN).fillna(False)
m["div_cohort"] = DC
_dirs = {f["id"]: f["dir"] for f in F}
_dnum = pd.Series(0.0, index=m.index)
_dden = pd.Series(0.0, index=m.index)
_dtot = float(sum(STRAT["dividend"]["w"].values()))
for fid, w in STRAT["dividend"]["w"].items():
    if fid == "PAYOUT":
        v = -(m["payout"] - 50).abs()
        v = v.where(m["payout"].between(0, 200))
    else:
        v = m[f"raw_{fid}"]
        if _dirs.get(fid, 1) < 0:
            v = -v
    p = v.where(DC).rank(pct=True) * 100
    _dnum = _dnum.add(p.fillna(0) * w, fill_value=0)
    _dden = _dden.add(p.notna().astype(float) * w, fill_value=0)
_dcov = (_dden / _dtot).where(DC)
_draw = (_dnum / _dden.replace(0, np.nan)).where(DC)
_dpen = 8 * (1 - _dcov) + 0.06 * (volpct.fillna(50) - 75).clip(lower=0)
STRAT["dividend"]["score"] = (_draw - _dpen).round(1)
STRAT["dividend"]["cov"] = _dcov.round(3)
STRAT["dividend"]["cohort_min"] = DIV_COHORT_MIN
STRAT["dividend"]["n_cohort"] = int(DC.sum())
m["s_dividend"] = STRAT["dividend"]["score"]
m["cov_dividend"] = STRAT["dividend"]["cov"]
print(f"红利 cohort：股息率≥{DIV_COHORT_MIN}% 共 {int(DC.sum())} 只参与排名，"
      f"覆盖均值 {np.nanmean(_dcov):.3f}")

S = pd.DataFrame({k: m[f"s_{k}"] for k in STRAT})
m["resonance"] = (S.mean(axis=1) - 0.35 * S.std(axis=1) + 0.10 * S.max(axis=1)).round(1)


def _neutralize_size(v, sw):
    """行业内对 log 市值做秩回归，取残差。仅用于诊断，不用于生产排名。

    注意：直接拿残差排序会把暴露从小市值档「反推」到另一端 ——
    实测 Top50 市值分位从 64~90 掉到 14~20，等于换了一个反向小市值押注，
    而小市值恰恰是可执行性最差的一档。所以这里只报「规模中性 IC」，
    榜单改用下面的分层选取。
    """
    rv = v.groupby(sw).rank(pct=True)
    zs = np.log(m["mktcap"]).groupby(sw).rank(pct=True)
    out = pd.Series(np.nan, index=v.index)
    for g, idx in rv.groupby(sw).groups.items():
        a, b = rv.loc[idx], zs.loc[idx]
        ok = a.notna() & b.notna()
        if int(ok.sum()) < 30:
            continue
        A = np.column_stack([np.ones(int(ok.sum())), b[ok].values])
        coef, *_ = np.linalg.lstsq(A, a[ok].values, rcond=None)
        out.loc[idx[ok]] = a[ok].values - A @ coef
    return out.where(rv.notna())


_size_pct = (np.log(m["mktcap"]).rank(pct=True) * 100)
# 可执行性代理：日成交额 ≈ 总市值 × 20日换手。用来回答「小市值档到底买不买得进」。
m["_amt_yi"] = m["mktcap"] * m["turnover_20"].fillna(0) / 1e8
m["_sq"] = pd.qcut(_size_pct.rank(method="first"), 5,
                   labels=["最小", "偏小", "中盘", "偏大", "最大"]).values
PER_BUCKET = 15
_size_neutral = {}
for k in STRAT:
    col = f"s_{k}"
    if m[col].notna().sum() < 200:
        continue
    r = _neutralize_size(m[col], m["sw1"])
    _size_neutral[k] = {
        # 分层选股：每个市值档各取前 15，规模暴露由「每档取几只」控制，而不是靠回归残差
        "buckets": {str(b): [{"s": row.symbol, "v": round(float(getattr(row, col)), 1)}
                             for row in m.loc[m["_sq"] == b].nlargest(PER_BUCKET, col)
                             [["symbol", col]].itertuples(index=False)]
                    for b in m["_sq"].cat.categories},
        "size_pct_raw50": round(float(_size_pct.reindex(m[col].nlargest(50).index).median()), 1),
        "resid_ic_rank": round(float(r.corr(m[col], method="spearman")), 3),
    }
# 各市值档的规模与流动性（与策略无关，只放一份）
_size_neutral["_meta"] = {
    str(b): {"n": int((m["_sq"] == b).sum()),
             "mktcap_yi": round(float(m.loc[m["_sq"] == b, "mktcap"].median() / 1e8), 0),
             "amt_yi": round(float(m.loc[m["_sq"] == b, "_amt_yi"].median()), 2)}
    for b in m["_sq"].cat.categories}
print("规模暴露：原始 Top50 市值分位",
      {k: v["size_pct_raw50"] for k, v in _size_neutral.items() if not k.startswith("_")})

# ------------------------------------------------------------------ 估值

# ------------------------------------------------------------------ 估值
def industry_med(col, lo, hi):
    return m.groupby("sw1")[col].transform(lambda s: s[(s > lo) & (s < hi)].median())


m["ind_pe"] = industry_med("pe", 0, 200)
m["ind_pb"] = industry_med("pb", 0, 30)

beta = m["beta252"].fillna(1.0).clip(0.4, 2.0)
m["ke"] = (RF + beta * ERP).clip(0.085, 0.15)
m["g1"] = m["rev_cagr3"].fillna(m["np_yoy"].clip(-20, 40)).clip(-3, 22) / 100
m["wacc"] = m["ke"] * m["equity"].fillna(0) / (m["equity"].fillna(0) + m["total_liabilities"].fillna(0)).replace(0, np.nan)
m["wacc"] = m["wacc"].fillna(m["ke"]).clip(0.06, 0.16)
m.loc[m["equity"].fillna(0) <= 0, "wacc"] = m["ke"]


def two_stage(base, g1, r, terminal=G_TERM, years=YEARS, clip_g=True):
    """base: 当期每股现金流；g1: 显性期增速；r: 折现率。返回每股价值。

    clip_g=False 仅供反向 DCF 使用：正向估值把增速限制在 30% 以内是风险控制，
    但反解「市价隐含多少增速」时如果也压到 30%，答案会被系统性截断在 30% 以下
    —— 2026-11-28 实测 implied_g 最大值 29.9，页面却写着上界 60%。
    """
    if not np.isfinite(base) or base <= 0 or not (r > terminal):
        return np.nan
    g1 = float(np.clip(g1, -0.15, 0.60) if not clip_g else np.clip(g1, -0.05, 0.30))
    v, cf = 0.0, base
    for t in range(1, years + 1):
        g = g1 + (terminal - g1) * (t - 1) / max(years - 1, 1)
        cf = cf * (1 + g)
        v += cf / (1 + r) ** t
    tv = cf * (1 + terminal) / (r - terminal)
    v += tv / (1 + r) ** years
    return v


rows = []
FIN = ("银行", "非银金融")
for i, r in m.iterrows():
    px = r["price"]
    out = {"PE_REL": np.nan, "PB_REL": np.nan, "PE_HIST": np.nan, "PB_HIST": np.nan,
           "DCFE": np.nan, "DCFF": np.nan, "DDM": np.nan, "EPV": np.nan,
           "PEG": np.nan, "RI": np.nan, "IMP_G": np.nan, "IMP_G_CAP": 0}
    if not np.isfinite(px) or px <= 0:
        rows.append(out)
        continue
    eps, bps = r["eps_ttm"], r["bps"]
    roe = r["roe_ann"] / 100 if np.isfinite(r["roe_ann"]) else np.nan
    g3 = r["rev_cagr3"] if np.isfinite(r["rev_cagr3"]) else np.nan
    ok_pe = (np.isfinite(eps) and eps > 0 and np.isfinite(r["pe"])
             and 0 < r["pe"] <= 150 and not bool(r["oneoff"]))
    ke, wacc, g1 = r["ke"], r["wacc"], r["g1"]
    is_fin = r["sw1"] in FIN
    # 1-2 相对行业
    if ok_pe and np.isfinite(r["ind_pe"]):
        out["PE_REL"] = eps * r["ind_pe"]
    if np.isfinite(r["ind_pb"]) and np.isfinite(bps) and bps > 0:
        out["PB_REL"] = bps * r["ind_pb"]
    # 3-4 自身历史带
    if ok_pe and np.isfinite(r["pe_med"]):
        out["PE_HIST"] = eps * r["pe_med"]
    if np.isfinite(r["pb_med"]) and np.isfinite(bps) and bps > 0:
        out["PB_HIST"] = bps * r["pb_med"]
    ebit_ps = (r["ebit"] / r["shares_outstanding"]) if (np.isfinite(r["ebit"]) and r["shares_outstanding"] > 0) else np.nan
    # 企业价值 → 股权价值的桥。DCFF / EPV / 反向 DCF 折出来的都是「企业经营价值」，
    # 而 PE/PB/FCFE/RI 给的是「每股股权价值」。不扣净债就把两者放进同一个加权中位数、
    # 再和股价比，等于拿 EV 和市值比：净现金公司被系统性低估、高杠杆公司被系统性高估。
    # 净债口径必须与页面 EV 定义（市值 + 总负债 − 流动资产）互逆，否则桥和倍数互相打脸。
    _tl, _ca = r.get("total_liabilities"), r.get("current_assets")
    _nd = (_tl - _ca) if (np.isfinite(_tl) and np.isfinite(_ca)) else np.nan
    _sh = r["shares_outstanding"]
    nd_ps = (_nd / _sh) if (np.isfinite(_nd) and np.isfinite(_sh) and _sh > 0) else np.nan
    if not is_fin:
        # 5 FCFE
        if ok_pe and np.isfinite(roe) and roe > 0.06 and np.isfinite(g3) and -10 <= g3 <= 40:
            g_use = min(g1, roe * 0.7)
            reinv = float(np.clip(g_use / max(roe, 0.03), 0, 0.70))
            out["DCFE"] = two_stage(max(eps * (1 - reinv), 0), g_use, ke)
        # 6 FCFF
        if np.isfinite(ebit_ps) and ebit_ps > 0 and np.isfinite(g3) and -25 <= g3 <= 45 and np.isfinite(nd_ps):
            rref = roe if (np.isfinite(roe) and roe > 0.02) else 0.10
            g_use = min(g1, rref * 0.7)
            reinv = float(np.clip(g_use / max(rref, 0.03), 0, 0.70))
            _ev_ps = two_stage(max(ebit_ps * (1 - TAX) * (1 - reinv), 0), g_use, wacc)
            out["DCFF"] = _ev_ps - nd_ps      # 桥后为负 = 这个 EV 撑不起净债，股权价值判为 0 以下
        # 8 EPV
        if np.isfinite(ebit_ps) and ebit_ps > 0 and np.isfinite(nd_ps):
            out["EPV"] = ebit_ps * (1 - TAX) / wacc - nd_ps

    # 7 DDM
    # 适用范围必须收窄：股利折现隐含「要求股息率 = ke − g」，本模型 ke≥8.5%、g≤5.5%，
    # 等于要求 3% 以上的股息率。若对 1% 股息率的股票照算，DDM 会给出 0.1~0.2 倍现价，
    # 把「模型不适用」伪装成「严重高估」。旧 seed 只有 ≥4% 的 247 只，恰好掩盖了这个问题；
    # 换成全市场 PIT 口径后必须显式设门槛，否则 2815 只被同一把偏空的尺子拉低。
    dps = r["dps"]
    _dy = r["div_yield"]
    if (np.isfinite(dps) and dps > 0 and np.isfinite(_dy) and _dy >= 3.0
            and np.isfinite(r["payout"]) and 20 <= r["payout"] <= 90):
        pay = (r["payout"] / 100) if np.isfinite(r["payout"]) else 0.4
        pay = float(np.clip(pay, 0, 0.9))
        gd = float(np.clip(min(g1, (roe * (1 - pay)) if (np.isfinite(roe) and roe > 0) else 0.02), -0.05, 0.12))
        if ke - gd >= 0.03:
            out["DDM"] = dps * (1 + gd) / (ke - gd)
    # 9 PEG（目标 PEG=1，公允 PE 上下限 8~45）
    g = r["np_cagr3"] if np.isfinite(r["np_cagr3"]) else np.nan
    if ok_pe and np.isfinite(g) and 5 <= g <= 50:
        out["PEG"] = eps * float(np.clip(g, 8, 45))
    # 10 剩余收益（年化 ROE，B 逐步滚动）
    if np.isfinite(bps) and bps > 0 and np.isfinite(roe) and 0.02 <= roe <= 0.40 and ke > G_TERM:
        gb = float(np.clip(min(roe * 0.7, max(g1, 0.02)), 0.0, 0.20))
        b = bps
        v = bps
        for t in range(1, YEARS + 1):
            v += (roe - ke) * b / (1 + ke) ** t
            b = b * (1 + gb)
        # 终值不给增长：十年后超额收益不再扩大
        tv = (roe - ke) * b / (ke * (1 + ke) ** YEARS)
        out["RI"] = v + tv
    # 反向 DCF：在「再投资率取历史水平」的假设下，反解当前价格隐含的显性期增速
    # 注意目标值：折出来的是企业价值/股，而市场给的是股权价格/股 →
    # 反解的是「EV/股 = 股价 + 净债/股」，否则净现金公司会显得「隐含增速极低」。
    ig, ig_cap = np.nan, 0
    try:
        if (not is_fin and np.isfinite(ebit_ps) and ebit_ps > 0
                and np.isfinite(wacc) and np.isfinite(nd_ps)):
            rref0 = roe if (np.isfinite(roe) and roe > 0.02) else 0.10
            reinfix = float(np.clip(max(g1, 0) / max(rref0, 0.03), 0, 0.70))
            cf = ebit_ps * (1 - TAX) * (1 - reinfix)
            _ev_target = px + nd_ps
            lo, hi = -0.15, 0.60

            def f(gg):
                vv = two_stage(cf, gg, wacc, clip_g=False)
                return (vv if vv == vv else 0) - _ev_target

            if cf > 0:
                if f(hi) > 0:
                    for _ in range(60):
                        mid = (lo + hi) / 2
                        if f(mid) < 0:
                            lo = mid
                        else:
                            hi = mid
                    ig = (lo + hi) / 2 * 100
                else:
                    # 连 60% 的显性期增速都撑不起现价：这是「高于区间」，不是「没有数据」。
                    ig, ig_cap = 60.0, 1
    except Exception:
        pass
    out["IMP_G"] = ig
    out["IMP_G_CAP"] = ig_cap
    rows.append(out)

V = pd.DataFrame(rows, index=m.index)
METHODS = [("PE_REL", "相对行业 PE", 1.0), ("PB_REL", "相对行业 PB", 1.0),
           ("PE_HIST", "自身历史 PE", 0.8), ("PB_HIST", "自身历史 PB", 0.8),
           ("DCFE", "两阶段 DCF(FCFE)", 0.7), ("DCFF", "两阶段 DCF(FCFF)", 0.7),
           ("DDM", "股利折现 DDM", 0.6), ("EPV", "EPV（已扣净债，股权口径）", 0.7),
           ("PEG", "PEG 折价", 0.5), ("RI", "剩余收益 RI", 0.9)]

W = pd.Series({k: w for k, _, w in METHODS})
ids = [k for k, _, _ in METHODS]
V_M = V.drop(columns=['IMP_G'], errors='ignore')
A = V_M[ids].copy()
for k in ids:
    okm = A[k].notna() & (A[k] > 0) & (A[k] / m["price"]).between(0.10, 10)
    A[k] = A[k].where(okm)

# 合成：加权中位数（对数空间）。用中位数而不是均值，是为了让「一个模型算飞了」不带走整条结论。
# 注意 0.1–10 倍价格比过滤的真实后果：被剔除的值既不进合成价，也不进离散度——
# 也就是说分歧最大的那部分样本被「去掉」而不是「计入」，disp 因此系统性偏低。
# 这里同时留一份未过滤的 raw 离散度，用于压力测试与披露，不参与标签。
LR = np.log(A.div(m["price"], axis=0).where(A > 0))
n_ok = A[ids].notna().sum(axis=1)
disp = LR.std(axis=1, skipna=True)
_LR_raw = np.log(V_M[ids].div(m["price"], axis=0).where(V_M[ids] > 0))
disp_raw = _LR_raw.std(axis=1, skipna=True)

Wv = np.array([W[k] for k in ids], dtype=float)
LRv = LR[ids].values
out = np.full(len(LRv), np.nan)
for i in range(len(LRv)):
    row = LRv[i]
    msk = np.isfinite(row)
    if msk.sum() == 0:
        continue
    v = row[msk]
    w = Wv[msk]
    o = np.argsort(v)
    v, w = v[o], w[o]
    cw = np.cumsum(w) / w.sum()
    j = int(np.searchsorted(cw, 0.5))
    out[i] = v[min(j, len(v) - 1)]
comp = pd.Series(np.exp(out) * m["price"].values, index=m.index)
m["n_methods"] = n_ok
# 0.1–10 倍过滤会丢掉 6.6% 的方法值（1,947 个，涉及 1,068 只）。这些值不进合成价，
# 但必须留下计数：否则「方法数 2」既可能是只算出 2 个，也可能是算了 6 个、丢了 4 个。
n_raw = V_M[ids].notna().sum(axis=1)
m["n_methods_calc"] = n_raw
m["n_methods_dropped"] = n_raw - n_ok
m["composite"] = comp
m["upside"] = comp / m["price"] - 1
# 行业内相对位次：绝对值法系统性低于市价，跨行业不可比；行业内分位回答「相对同行贵不贵」。
# 回测里两条口径同向（IC60：相对 0.064 / 绝对 0.067），但组合层面「行业内位次」更稳，
# 所以它作为第二口径、参与筛选与展示，不替换绝对标签（否则跨行业比较失去锚）。
_cnt = m.groupby("sw1")["upside"].transform("count")
m["up_pct_ind"] = (m.groupby("sw1")["upside"].rank(pct=True) * 100).where(_cnt >= 10)
m["disp"] = disp
m["disp_raw"] = disp_raw

m["disp_pct"] = m.groupby("sw1")["disp"].rank(pct=True) * 100
m["disp_raw_pct"] = m.groupby("sw1")["disp_raw"].rank(pct=True) * 100


def label(r):
    if not np.isfinite(r["composite"]) or r["n_methods"] == 0:
        return "数据不足"
    if r["n_methods"] == 1:
        return "单一方法参考"
    if np.isfinite(r["disp_pct"]) and r["disp_pct"] > DISP_PCT:
        return "分歧过大"
    u = r["upside"]
    if u >= 0.6:
        return "显著低估"
    if u >= 0.25:
        return "低估"
    if u > -0.25:
        return "合理"
    if u > -0.55:
        return "高估"
    return "显著高估"


m["label"] = m.apply(label, axis=1)
m["in_pool"] = m["price"].notna() & m["composite"].notna()
m["valid"] = m["in_pool"] & ~m["label"].isin(["分歧过大", "单一方法参考", "数据不足"])

# 模板（每策略 2 个，对全市场求交；条件定义在 strategy_defs.TEMPLATES）
# 必须排在估值之后：现在的条件用到了 upside / up_pct_ind（「好公司也要看价格」），
# 排在估值之前这两列不存在，模板会静默变成 0 命中——这种错不报错，只是榜单空着。
for k, lst in TEMPLATES.items():
    for t in lst:
        try:
            t["n"] = int(t["cond"](m).sum())
        except Exception as e:
            t["n"] = 0
            print("template err", t["id"], e)
print("模板命中", {t["id"]: t["n"] for k in TEMPLATES for t in TEMPLATES[k]})

# 四象限：估值 × 质量
m["q_pct"] = m.groupby("sw1")["s_quality"].rank(pct=True) * 100
# 注意：upside 为 NaN 时 (NaN > 0.25) 是 False，于是 ~cheap 也是 True，
# 会把「没有估值结论」的股票全归进「又贵又差」。必须先筛出可判定样本再分象限。
cheap = m["upside"] > 0.25
good = m["q_pct"] > 50
m["quad"] = "未分类"
_sel = m["in_pool"] & m["upside"].notna() & m["q_pct"].notna()
m.loc[_sel & cheap & good, "quad"] = "便宜好公司"
m.loc[_sel & cheap & ~good, "quad"] = "价值陷阱"
m.loc[_sel & ~cheap & good, "quad"] = "优质但贵"
m.loc[_sel & ~cheap & ~good, "quad"] = "又贵又差"

# 画像：按行业-因子结构粗分为 金融/周期/红利/成长/均衡
def profile(r):
    if r["sw1"] in ("银行", "非银金融"):
        return "金融"
    if np.isfinite(r["div_yield"]) and r["div_yield"] >= 4:
        return "红利"
    if np.isfinite(r["p_REV_CAGR3"]) and r["p_REV_CAGR3"] > 70 and np.isfinite(r["p_GM"]) and r["p_GM"] > 60:
        return "成长"
    if r["sw1"] in ("钢铁", "煤炭", "有色金属", "基础化工", "石油石化", "建筑材料"):
        return "周期"
    return "均衡"


m["profile"] = m.apply(profile, axis=1)

# ------------------------------------------------------------------ 导出
keep = ["symbol", "name", "sw1", "board", "price", "mktcap", "pe", "pb", "ps", "pcf",
        "eps_ttm", "bps", "roe", "roa", "gross_margin", "net_margin", "rev_yoy",
        "np_yoy", "rev_cagr3", "np_cagr3", "payout", "div_yield", "dps", "div_cover",
        "div_cohort",
        "mom_12_1", "ret_1m", "ret_3m", "ret_12m", "vol_ann", "beta252", "ma_align",
        "dist_high", "turnover_20", "amihud", "pe_pct", "pb_pct", "pe_med", "pb_med",
        "ind_pe", "ind_pb", "ind_prosperity", "ke", "g1", "wacc", "n_methods",
        "n_methods_calc", "n_methods_dropped",
        "composite", "upside", "up_pct_ind", "disp", "label", "quad", "profile", "q_pct",
        "resonance", "s_value", "s_growth", "s_cyclical", "s_dividend", "s_momentum",
        "s_quality", "cov_value", "cov_growth", "cov_cyclical", "cov_dividend",
        "cov_momentum", "cov_quality", "in_pool", "valid"]
keep = [k for k in keep if k in m.columns]
mm = m[keep].copy()
for k, _, _ in METHODS:
    mm["v_" + k] = V[k]
mm["implied_g"] = V["IMP_G"]
mm["imp_g_capped"] = V["IMP_G_CAP"].fillna(0).astype(int)

# 名字：meta.json 里有
import json as _j
meta = _j.load(open(os.path.expanduser("~/MarketData/meta.json")))
names = {k: v.get("name") for k, v in meta["stocks"].items()}
mm["name"] = mm["symbol"].map(names).fillna(mm.get("name", ""))

payload = {
    "meta": {
        "asof": asof_iso(), "report_period": _PERIOD_LABEL,
        "n_universe": int(len(m)), "n_pool": int(m["in_pool"].sum()),
        "n_valid": int(m["valid"].sum()), "n_price": int(m["price"].notna().sum()),
        "rf": RF, "erp": ERP, "g_term": G_TERM, "years": YEARS,
        "params": _params,
        "cagr": {"mode": "per-stock PIT annual reports", "span": CAGR_SPAN,
                 "median_years": CAGR_YEARS},
        "disp_pct_gate": DISP_PCT,
        "n_factors": len(F),
        "n_div_cohort": int(DC.sum()),
        # 综合价中位相对现价的偏离。十法里五种是相对法、五种是绝对法，绝对法整体保守，
        # 所以「上涨空间 −14%」不等于「全市场高估 14%」——这是模型自身的水平偏置。
        "median_upside": round(float(m["upside"].median()), 4),
        # 分歧度双口径：disp 剔除 0.1–10 倍离群方法值后计算（参与标签），disp_raw 不剔除。
        # 两者差多少就是「分歧被低估」的量级，页面上直接写出来，不留隐含假设。
        "disp": {"med": round(float(m["disp"].median()), 4),
                 "med_raw": round(float(m["disp_raw"].median()), 4),
                 "n_dropped_vals": int((m["n_methods_dropped"] > 0).sum()),
                 "vals_dropped": int(m["n_methods_dropped"].sum())},
        "div": {"cohort_min": DIV_COHORT_MIN, "n_cohort": int(DC.sum()),
                "n_paid": int((m["dps"] > 0).sum()),
                "median_yield": round(float(m.loc[DC, "div_yield"].median()), 2),
                "n_ddm": int(A["DDM"].notna().sum())},
        "labels": {k: int(v) for k, v in m["label"].value_counts().items()},
        "quads": {k: int(v) for k, v in m["quad"].value_counts().items()},
        "profiles": {k: int(v) for k, v in m["profile"].value_counts().items()},
        "coverage": {k: {"n": int(m[f"cov_{k}"].notna().sum()),
                         "mean": round(float(m[f"cov_{k}"].mean()), 3)} for k in STRAT},
    },
    "factors": F,
    "strategies": {k: {"name": v["name"], "en": v["en"], "desc": v["desc"],
                       "w": v["w"],
                       "cohort_min": v.get("cohort_min"),
                       "n_cohort": v.get("n_cohort"),
                       "templates": [{kk: vv for kk, vv in t.items() if kk != "cond"}
                                     for t in TEMPLATES[k]]} for k, v in STRAT.items()},
    "methods": [{"id": k, "name": n, "weight": w,
                 "cov": int(A[k].notna().sum())} for k, n, w in METHODS],
    "size_neutral": _size_neutral,
    "stocks": mm.replace({np.nan: None}).to_dict(orient="records"),
    "pct": {f["id"]: [None if pd.isna(x) else int(x) for x in m[f"p_{f['id']}"]]
            for f in F},
}
json.dump(payload, open(f"{DATA}/site_payload.json", "w"), ensure_ascii=False)
m.to_parquet(f"{DATA}/master_full.parquet", index=False)
V.to_parquet(f"{DATA}/valuation.parquet")

print("pool", payload["meta"]["n_pool"], "valid", payload["meta"]["n_valid"])
print("labels", payload["meta"]["labels"])
print("quads", payload["meta"]["quads"])
print("methods cov", [(k, int(A[k].notna().sum())) for k, _, _ in METHODS])
print("payload MB", round(os.path.getsize(f"{DATA}/site_payload.json") / 1e6, 1))
