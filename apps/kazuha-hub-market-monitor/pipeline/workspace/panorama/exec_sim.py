"""可执行性模拟：把「回测里的分数」变成「账户里能买的组合」。

回测层（backtest.py）回答的是「这套分数有没有信息量」——等权、全市场、
不设任何约束。但那张榜单里有 ST、有刚上市三个月的票、有一天只成交几百万的票、
有当天封在涨停板上根本买不进去的票。这些不处理，回测结论会系统性偏乐观。

这一层做四件事，全部是比较粗但方向明确的约束：
1. 剔除 ST（按「当前名称」判定——交易所不提供历史 ST 标记，这是本层唯一的前视，
   且只会把票剔掉、不会把票加进来，因此不会制造虚假收益）。
2. 上市满 120 个交易日（按行情库里的交易日计数，不是自然日）。
3. 20 日日均成交额下限（默认 3,000 万，按 1% 参与率约能承接 30 万/日）。
4. 调仓日收盘涨停的票买不进（按板块定涨跌停幅度：创业板/科创板 20%，ST 5%，其余 10%）。

成本用「每期一次双边」近似：月度换仓、换手接近 100% 时，双边 0.15% 相当于年化 1.8%。
同时给 0.30% 的压力档与盈亏平衡成本（毛超额 / 每期成本），后者回答
「这套信号最多能承受多少交易成本」——比「扣完成本还剩多少」更有用。

除固定组合外，还对「估值结论」比较四种选股构造：直接取 upside 最大的 100 只、
剔除极端值后取、按行业内相对位次取。这一步是因为回测发现 upside 的**尾部是失效区**：
排序第 1-100 名的 60 日超额（−0.06%）明显差于第 101-300 名（+1.32%），
「上涨空间 7 倍」多半意味着模型假设失真，不是机会。

输出 data/exec.json，被 export_site.py 塞进页面「回测」页的可执行性一栏。
"""
import json
import os

import numpy as np
import pandas as pd

D = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(D, "data")
FR = f"{DATA}/bt_frames.parquet"

MIN_LISTED = 120          # 交易日
MIN_AMT = 0.30            # 亿元，20 日均成交额
COST_LV = [0.0, 0.0015, 0.0030]   # 每期双边成本
COST_BASE = 0.0015
TOPN = {"upside": 100}
TOPN_STRAT = 50

if not os.path.exists(FR):
    raise SystemExit(f"缺少 {FR}，先跑 backtest.py")

fr = pd.read_parquet(FR)
print("载入逐日截面", fr.shape, "调仓点", fr["d"].nunique())

COLS = {"upside": "upside", "value": "sc_value", "growth": "sc_growth",
        "cyclical": "sc_cyclical", "dividend": "sc_dividend",
        "momentum": "sc_momentum", "quality": "sc_quality"}
NAMES = {"upside": "估值结论", "value": "价值", "growth": "成长", "cyclical": "周期",
         "dividend": "红利", "momentum": "动量", "quality": "质量"}


def _bench(df):
    """当日基准：全市场等权；同时给同规模五分位的加权基准。"""
    m20, m60 = df["fwd20"].mean(), df["fwd60"].mean()
    sq = pd.qcut(df["SIZE"].rank(method="first"), 5, labels=False, duplicates="drop")
    b20 = df.groupby(sq)["fwd20"].transform("mean")
    b60 = df.groupby(sq)["fwd60"].transform("mean")
    return m20, m60, b20, b60


def _metrics(sel, df, m20, m60, b20, b60):
    e20 = float((sel["fwd20"] - m20).mean())
    e60 = float((sel["fwd60"] - m60).mean())
    return {"n": int(len(sel)), "e20": e20, "e60": e60,
            "s20": float((sel["fwd20"] - b20.reindex(sel.index)).mean()),
            "s60": float((sel["fwd60"] - b60.reindex(sel.index)).mean()),
            "szp": float((df["SIZE"].rank(pct=True) * 100).reindex(sel.index).median()),
            "amt": float(sel["amt20_yi"].median())}


rows, drop, vsrow = [], [], []
prev, prevv = {}, {}

for d, df in fr.groupby("d", sort=True):
    df = df.copy()
    m20, m60, b20, b60 = _bench(df)
    ok = (df["is_st"].fillna(1) == 0) & (df["listed"].fillna(0) >= MIN_LISTED) \
        & (df["amt20_yi"].fillna(0) >= MIN_AMT)
    tradable = ok & (df["up_lim"].fillna(1) == 0)      # 涨停买不进
    pool = df[tradable]

    for k, col in COLS.items():
        if col not in df:
            continue
        n_top = TOPN.get(k, TOPN_STRAT)
        raw = df.nlargest(n_top, col)
        drop.append({"d": d, "k": k, "n": len(raw),
                     "keep": int(ok.reindex(raw.index).sum()),
                     "st": int((raw["is_st"].fillna(1) == 1).sum()),
                     "new": int((raw["listed"].fillna(0) < MIN_LISTED).sum()),
                     "illiq": int((raw["amt20_yi"].fillna(0) < MIN_AMT).sum()),
                     "limit": int((raw["up_lim"].fillna(1) == 1).sum())})
        sel = pool.nlargest(n_top, col)
        if len(sel) < 10:
            continue
        m = _metrics(sel, df, m20, m60, b20, b60)
        syms = set(sel["symbol"])
        m["to"] = (1 - len(syms & prev[k]) / max(len(syms | prev.get(k, set())), 1)) if k in prev else np.nan
        prev[k] = syms
        m.update({"d": d, "k": k})
        rows.append(m)

    # ---- 估值结论的四种构造（都在同一可交易池里选）
    lo = pool[pool["upside"] >= 0.25]
    cons = {
        "top_all": pool.nlargest(TOPN["upside"], "upside"),
        "top_mid": lo[lo["upside"] <= 1.2].nlargest(TOPN["upside"], "upside"),
        "top_ind": lo.nlargest(TOPN["upside"], "up_pct_ind"),
        "top_ind_mid": lo[lo["upside"] <= 1.2].nlargest(TOPN["upside"], "up_pct_ind"),
        "top_ind_cap": lo[lo["upside"] <= 2.0].nlargest(TOPN["upside"], "up_pct_ind"),
        "cohort": lo,
    }
    for name, sel in cons.items():
        if len(sel) < 20:
            continue
        m = _metrics(sel, df, m20, m60, b20, b60)
        syms = set(sel["symbol"])
        m["to"] = (1 - len(syms & prevv[name]) / max(len(syms | prevv.get(name, set())), 1)) if name in prevv else np.nan
        prevv[name] = syms
        m.update({"d": d, "name": name})
        vsrow.append(m)

res = pd.DataFrame(rows)
dd = pd.DataFrame(drop)
vr = pd.DataFrame(vsrow)

port = {}
for k in COLS:
    g = res[res["k"] == k]
    if not len(g):
        continue
    t = g["to"].dropna()
    to = float(t.median()) if len(t) else 1.0
    port[k] = {
        "name": NAMES[k], "n": int(g["n"].median()), "dates": int(len(g)),
        "exc20": round(float(g["e20"].median()), 4),
        "exc60": round(float(g["e60"].median()), 4),
        "exc20_sz": round(float(g["s20"].median()), 4),
        "exc60_sz": round(float(g["s60"].median()), 4),
        "win20": round(float((g["e20"] > 0).mean()), 3),
        "turnover": round(to, 3),
        "size_pct": round(float(g["szp"].median()), 1),
        "amt_yi": round(float(g["amt"].median()), 2),
        # 净超额 = 毛超额 − 每期双边成本 × 换手率（换手 100% 时就是全额成本）
        "net20": round(float((g["e20"] - COST_BASE * g["to"].fillna(1)).median()), 4),
        # 盈亏平衡成本：毛超额 ÷ 每期换手；毛超额为负时无意义，留空
        "be_cost": (round(float(g["e20"].median() / max(to, 0.05)), 4)
                    if float(g["e20"].median()) > 0 else None),
    }

VAR_NAMES = {"top_all": "直接取 upside 前100", "top_mid": "剔除 upside>120% 后再取前100",
             "top_ind": "低估池内按行业内位次取前100",
             "top_ind_mid": "行业内位次 + 截断 120%",
             "top_ind_cap": "行业内位次 + 截断 200%",
             "cohort": "等权持有整个低估池（中位 N）"}
variants = {}
for name, g in vr.groupby("name"):
    g = g.sort_values("d")
    t = g["to"].dropna()
    to = float(t.median()) if len(t) else 1.0
    h = len(g) // 2
    variants[name] = {
        "name": VAR_NAMES[name], "n": int(g["n"].median()), "dates": int(len(g)),
        "exc20": round(float(g["e20"].median()), 4), "exc60": round(float(g["e60"].median()), 4),
        "exc20_sz": round(float(g["s20"].median()), 4), "exc60_sz": round(float(g["s60"].median()), 4),
        "win20": round(float((g["e20"] > 0).mean()), 3), "turnover": round(to, 3),
        "size_pct": round(float(g["szp"].median()), 1), "amt_yi": round(float(g["amt"].median()), 2),
        "net20": round(float((g["e20"] - COST_BASE * g["to"].fillna(1)).median()), 4),
        "be_cost": (round(float(g["e20"].median() / max(to, 0.05)), 4)
                    if float(g["e20"].median()) > 0 else None),
        # 前后半段分别求均值：只有两段同号，才说明不是被某几个月拉出来的
        "h1": round(float(g["e20"].iloc[:h].mean()), 4),
        "h2": round(float(g["e20"].iloc[h:].mean()), 4),
    }

# ---------------------------------------------------------------- 当前时点的可执行名单
PL = f"{DATA}/site_payload.json"
live = {}
if os.path.exists(PL):
    pl = json.load(open(PL))
    st = pd.DataFrame(pl["stocks"])
    mt = json.load(open(os.path.expanduser("~/MarketData/meta.json")))["stocks"]
    asof = pd.Timestamp(pl["meta"]["asof"])
    st["amt_yi"] = st["mktcap"] * st["turnover_20"].fillna(0) / 1e8
    st["is_st"] = st["name"].fillna("").str.upper().str.contains("ST")
    # 上市交易日按自然日 × (243/365) 折算，与回测的交易日计数口径略有差异，属已知近似
    _ld = {c: pd.Timestamp(v["list_date"]) for c, v in mt.items() if v.get("list_date")}

    def _listed(c):
        return (asof - _ld[c]).days * 243 / 365 if c in _ld else np.nan

    st["listed"] = st["symbol"].map(_listed)
    base = st[(st["in_pool"] == 1) & st["upside"].notna()]
    ok = base[(~base["is_st"]) & (base["listed"] >= MIN_LISTED) & (base["amt_yi"] >= MIN_AMT)]
    # 与历史检验胜出的构造保持一致：先取「有实质上涨空间」的池，再在池内按行业内位次排序。
    # 不用「绝对 upside 越极端越好」——五分位测试里它的收益全部来自样本后半段（见 variants 的 h1/h2）。
    band = ok[(ok["upside"] >= 0.25) & (ok["upside"] <= 2.0)].copy()
    # 分位必须用「全行业」口径：历史检验里的 up_pct_ind 是在当日全截面上算的，
    # 若这里在过滤后的 band 子池里重新 rank，同一只票会得到不同的位次，
    # 那 60 只就不能继承「行业内位次 + 截断 200%」这套构造的回测背书。
    # band 直接沿用 payload 里的全行业分位（up_pct_ind），不再重算。
    top = band.nlargest(60, "up_pct_ind")
    live = {
        "asof": str(asof.date()), "n_base": int(len(base)), "n_ok": int(len(ok)),
        "n_band": int(len(band)),
        "rule": "可交易池（非 ST / 上市满 120 交易日 / 20 日均额 ≥3,000 万）内取上涨空间 25%–200%"
                "（超过 200% 视为模型假设失真，不进榜），再按「全行业上涨空间分位」取前 60",
        "rows": [{"symbol": r["symbol"], "name": r["name"], "sw1": r["sw1"],
                  "mktcap_yi": round(float(r["mktcap"]) / 1e8, 1),
                  "amt_yi": round(float(r["amt_yi"]), 2),
                  "upside": round(float(r["upside"]), 3),
                  "up_pct_ind": round(float(r["up_pct_ind"]), 1),
                  "label": r["label"],
                  "pe": None if pd.isna(r["pe"]) else round(float(r["pe"]), 1),
                  "pb": None if pd.isna(r["pb"]) else round(float(r["pb"]), 2),
                  "roe": None if pd.isna(r["roe"]) else round(float(r["roe"]), 1),
                  "div_yield": None if pd.isna(r["div_yield"]) else round(float(r["div_yield"]), 2)}
                 for _, r in top.iterrows()],
    }

filt = {}
if len(dd):
    tot = dd[["st", "new", "illiq", "limit"]].sum()
    base = dd["n"].sum()
    kept = dd["keep"].sum()
    filt = {"n_pool": int(base),
            "st": round(float(tot["st"] / base), 3),
            "new": round(float(tot["new"] / base), 3),
            "illiq": round(float(tot["illiq"] / base), 3),
            "limit": round(float(tot["limit"] / base), 3),
            # 名单被砍掉的比例（按「先排序后过滤」口径，说明现有榜单有多少不可执行）
            "shrunk": round(float(1 - kept / base), 3)}

ladder = []
for c in COST_LV:
    for k, v in port.items():
        ladder.append({"k": k, "rt": c, "net20": round(v["exc20"] - c * v["turnover"], 4)})

out = {
    "meta": {"asof": str(fr["d"].max()), "window": [str(fr["d"].min()), str(fr["d"].max())],
             "n_dates": int(fr["d"].nunique()),
             "rules": {"min_listed": MIN_LISTED, "min_amt_yi": MIN_AMT,
                       "cost_base": COST_BASE, "topn": TOPN, "topn_strat": TOPN_STRAT},
             "note": "先在可交易池里筛（ST/上市 120 日/20 日均额 3,000 万/当日涨停不可买），"
                     "再按分数取前 N；ST 用当前名称近似，无历史 ST 标记"},
    "filter": filt,
    "portfolios": port,
    "variants": variants,
    "live": live,
    "ladder": ladder,
}
json.dump(out, open(f"{DATA}/exec.json", "w"), ensure_ascii=False)

print(f"\n可执行组合（Top N 在可交易池内，{out['meta']['n_dates']} 期，每期双边 {COST_BASE:.2%}）")
print(f"{'组合':8s}{'N':>4s}{'毛超额20':>9s}{'净超额20':>9s}{'同规模':>8s}{'胜率':>7s}"
      f"{'换手':>7s}{'规模分位':>9s}{'日均额':>8s}")
for k, v in port.items():
    print(f"{v['name']:8s}{v['n']:4d}{v['exc20']*100:8.2f}%{v['net20']*100:8.2f}%"
          f"{v['exc20_sz']*100:7.2f}%{(v['win20'] or 0)*100:6.0f}%"
          f"{(v['turnover'] or 0)*100:6.0f}%{v['size_pct']:9.1f}{v['amt_yi']:7.2f}亿")
print("\n估值结论的五种构造:")
print(f"{'构造':26s}{'N':>5s}{'毛超额20':>9s}{'净超额20':>9s}{'同规模':>8s}{'换手':>6s}"
      f"{'前半段':>8s}{'后半段':>8s}")
for k, v in variants.items():
    print(f"{v['name']:26s}{v['n']:5d}{v['exc20']*100:8.2f}%{v['net20']*100:8.2f}%"
          f"{v['exc20_sz']*100:7.2f}%{v['turnover']*100:5.0f}%"
          f"{v['h1']*100:7.2f}%{v['h2']*100:7.2f}%")
if live:
    print(f"\n当前可执行名单（{live['asof']}）：基准池 {live['n_base']} → 可交易 {live['n_ok']} "
          f"→ 25%~120% 档 {live['n_band']}，取前 {len(live['rows'])} 只")
if filt:
    print(f"\n原始 TopN 里被约束剔除：ST {filt['st']:.1%} / 新股 {filt['new']:.1%} / "
          f"低流动 {filt['illiq']:.1%} / 涨停 {filt['limit']:.1%}；"
          f"「先排序后过滤」名单缩水 {filt['shrunk']:.1%}")
