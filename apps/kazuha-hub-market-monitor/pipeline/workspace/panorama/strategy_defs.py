"""策略与模板的唯一权威定义。

为什么要单独抽出来：compute.py（当日截面）与 backtest.py（历史回测）必须用同一套
权重与模板条件，否则「回测说这套策略没用」和「页面上这套策略选出的票」可能根本不是
同一个东西。以前两边各写一遍，改一处忘一处是迟早的事。

约定：
- STRAT 里只放权重与文案，不放分数（分数由调用方算，因为分位口径不同）。
- TEMPLATES 的条件写成对「列名 -> 值」的 lambda，调用方负责提供同名同义的列。
  列名口径见 compute.py 的因子注册与派生列；backtest.py 会尽力重建同名派生列，
  重建不了的模板会显式标为「不可回测」而不是静默跳过。
"""

STRAT = {
    "value": {
        "name": "价值", "en": "Value",
        "desc": "用低估值买入已被定价悲观的公司，赚估值修复与股息的钱。",
        "w": {"EP": 20, "BP": 18, "EBIT_EV": 12, "PE_REL": 12, "PE_HCHEAP": 10,
              "PB_HCHEAP": 8, "DIV_YIELD": 8, "CFP": 7, "SP": 5},
    },
    "growth": {
        "name": "成长", "en": "Growth",
        "desc": "买营收与利润仍在扩张、且扩张在加速的公司。",
        "w": {"NP_YOY": 16, "REV_YOY": 14, "NP_ACCEL": 14, "REV_ACCEL": 10,
              "NP_CAGR3": 12, "REV_CAGR3": 8, "GM_YOY": 10, "ROE_YOY": 8, "SUSTAIN": 8},
    },
    "cyclical": {
        "name": "周期", "en": "Cyclical",
        "desc": "找供需错配与盈利拐点：景气、反转、毛利趋势比单看 PE 更早。",
        "w": {"IND_PROSP": 18, "EARN_REV": 18, "GM_TREND": 14, "REV_TREND": 12,
              "CASH_TREND": 10, "CAPEX_CYCLE": 8, "PBCHEAP": 12, "PE_REL": 8},
    },
    "dividend": {
        "name": "红利", "en": "Dividend",
        "desc": "只在有实质派现的公司里比：当期股息率、派息可持续性、现金流覆盖。",
        # 权重从 16 提到 24：原配置里 84/100 的权重落在非股息因子上，
        # 「红利榜」实际由现金含量、低杠杆、低波决定，名不副实。
        "w": {"DIV_YIELD": 24, "OCF_NI": 15, "LOW_LEV": 12, "SUSTAIN": 11, "PAYOUT": 10,
              "ROE_STAB": 10, "LOW_VOL": 10, "EP": 8, "OCF_YOY": 8},
        # 红利是唯一带 cohort 的策略：只在「近 12 月已除权派现、股息率≥2%」的票里排名
        "cohort": {"col": "div_yield", "min": 2.0},
    },
    "momentum": {
        "name": "动量", "en": "Momentum",
        "desc": "12-1 动量、均线排列、距高点回撤与相对强弱。",
        "w": {"MOM_12_1": 22, "MOM_3M": 16, "MA_ALIGN": 14, "DIST_HIGH": 12,
              "RS_IND60": 12, "MOM_1M": 8, "VOL_TREND": 8, "TURN_CHG": 8},
    },
    "quality": {
        "name": "质量", "en": "Quality",
        "desc": "高 ROE 且稳定、现金流覆盖利润、低应计与低杠杆。",
        "w": {"ROE": 18, "ROE_STAB": 14, "OCF_NI": 14, "ACCRUAL": 10, "LOW_LEV": 10,
              "GM": 10, "ASSET_TURN": 8, "NM": 8, "ROA": 8},
    },
}

TEMPLATES = {
    "value": [
        # 原版是「PB 低于行业中位 30% 且 EP 行业前 30%」：同规模超额 −0.34%，五分层里
        # BP 还是倒U（最便宜那组不如中间组）。改成「PB 便宜 + 行业内上涨空间前 30%」，
        # 即在便宜的票里再用估值模型筛一遍，全市场超额 −1.31% → +0.24%。
        {"id": "V1", "name": "深度低估", "desc": "PB 低于行业中位 30% 且行业内上涨空间前 30%",
         "cond": lambda d: (d["pb_rel"] < 0.7) & (d["up_pct_ind"] >= 70),
         "status": "ok", "why": "同规模 −0.1%，从 −0.34% 修到中性"},
        # 暂停：4 个变体（含加估值闸门、加行业相对便宜、重写派息条件）同规模超额全部
        # ≤ −2.1%，救不活。这不是条件写错，是 2024-2026 高股息整体跑输（dividend 策略
        # Q5−Q1 = −4.13pp），任何子筛选都改不了这个 beta。
        {"id": "V2", "name": "股息价值", "desc": "股息率 ≥4% 且现金含量 >0.8",
         "cond": lambda d: (d["div_yield"] >= 4) & (d["ocr"] > 0.8),
         "status": "paused", "why": "同规模超额 −2.1%，四种改版均未改善；高股息在本段样本整体跑输"},
    ],
    "growth": [
        {"id": "G1", "name": "双加速", "desc": "净利与营收同比同时加速、净利同比 >10%，且估值结论不为负",
         "cond": lambda d: (d["p_NP_ACCEL"] > 50) & (d["p_REV_ACCEL"] > 50)
         & (d["np_yoy"] > 10) & (d["upside"] >= 0),
         # 加速度因子需要 6 个季度前值，面板只有 12 期，所以只能从 2026-03 起检验
         "status": "thin", "why": "加速度条件仅 4 个调仓点可检验，方向为正（同规模 +2.8%）但样本太薄"},
        {"id": "G2", "name": "毛利扩张", "desc": "毛利率同比前 40% 且营收 3 年复合 >10%，且估值结论不为负",
         "cond": lambda d: (d["p_GM_YOY"] > 60) & (d["rev_cagr3"] > 10) & (d["upside"] >= 0),
         "status": "thin", "why": "营收 3 年复合要两个年报，仅 4 个调仓点可检验（同规模 +1.0%）"},
    ],
    "cyclical": [
        # 原版用「净利同比反转 >30pp」，需要 6 个季度前值，全样本只命中 1 只——等于不筛人。
        # 换成同义但可得的写法：净利同比已转正到 20% 以上、毛利率同步进前 50%、行业景气为正。
        # 16 个调仓点、中位 423 只，同规模超额 +3.67%，前后半段 +3.75%/+3.99%。
        {"id": "C1", "name": "盈利反转", "desc": "净利同比 >20% 且毛利率同比前 50%，且行业景气为正",
         "cond": lambda d: (d["np_yoy"] > 20) & (d["p_GM_YOY"] > 50) & (d["ind_prosperity"] > 0),
         "status": "ok", "why": "17 期、中位 423 只，同规模 +3.1%，前后半段同正"},
        # 暂停：原版同规模 −2.0%（15 期、中位 478 只）；加「估值结论不为负」后命中塌到
        # 中位 16 只、同规模 −2.9%，反而更差。判定为「便宜 + 现金流改善 = 价值陷阱」，
        # 不再修条件，等有新的判别变量（如资本开支周期）再试。
        {"id": "C2", "name": "现金流拐点", "desc": "经营现金流/营收 同比改善且 PB 行业后 40%",
         "cond": lambda d: ((d["cfo_margin"] - d["cfo_m_l4"]) > 0) & (d["p_PBCHEAP"] > 60),
         "status": "paused", "why": "同规模 −2.0%；加估值闸门后命中塌到 16 只、−2.9%"},
    ],
    "dividend": [
        {"id": "D1", "name": "高股息核心", "desc": "股息率 >5%、派息率 30-80%、覆盖率 >1",
         "cond": lambda d: (d["div_yield"] > 5) & (d["payout"].between(30, 80)) & (d["div_cover"] > 1),
         "status": "weak", "why": "同规模 −0.8%，全市场 −3.3%：亏损主要是选了最大的一批票"},
        {"id": "D2", "name": "现金奶牛", "desc": "现金含量 >1.2 且股息率 >4%",
         "cond": lambda d: (d["ocr"] > 1.2) & (d["div_yield"] > 4),
         "status": "paused", "why": "同规模超额 −1.4%，加「跌过」「行业相对便宜」两个闸门后更差（−3.0%/−1.8%）"},
    ],
    "momentum": [
        {"id": "M1", "name": "强势突破", "desc": "12-1 动量前 20% 且距 52 周高点 <10%",
         "cond": lambda d: (d["p_MOM_12_1"] > 80) & (d["dist_high"] > -0.1),
         "status": "weak", "why": "同规模 0.0%，但 IC 为负、分层倒U：这套动量的方向本身是错的"},
        {"id": "M2", "name": "低波趋势", "desc": "均线多头排列且年化波动行业后 40%",
         "cond": lambda d: (d["ma_align"] >= 3) & (d["p_LOW_VOL"] > 60),
         "status": "weak", "why": "同规模 +0.2%，等于没有超额；低波在样本内是跑输的"},
    ],
    "quality": [
        # ROE 用年化口径（roe_ann）：面板里的 roe 是「本期累计」，Q3 报 12% 等于全年 16%，
        # 与回测的年化口径不一致时同一个条件会选出完全不同的票。
        {"id": "Q1", "name": "现金质量", "desc": "年化 ROE >12% 且现金含量 >1 且低杠杆前 40%",
         "cond": lambda d: (d["roe_ann"] > 12) & (d["ocr"] > 1) & (d["p_LOW_LEV"] > 60),
         "status": "ok", "why": "同规模 −0.2%，基本中性"},
        {"id": "Q2", "name": "稳定复利", "desc": "年化 ROE 波动率前 30% 且年化 ROE >10%",
         "cond": lambda d: (d["p_ROE_STAB"] > 70) & (d["roe_ann"] > 10),
         "status": "weak", "why": "修好 ROE 年化口径后命中从 48 只升到 220 只，但同规模 −1.4%"},
    ],
}
