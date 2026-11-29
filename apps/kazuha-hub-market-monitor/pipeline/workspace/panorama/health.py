"""因子体检：月度截面 Rank IC + 五分层，滚动窗口（2024-06 起至最近月末调仓点）。

只做能做的：不做行业中性后的多头组合，只看「方向对不对、单调不单调、显著不显著」。

2026-11-26 修订（四处会静默误导结论的地方）：
1. 窗口不再写死上限。原先把调仓点截到 2026-09-30，日更每天打印同一组旧数字，
   体检等于冻结。现在滚到最近月末；前视收益未满期的记 NaN，并按 horizon 分别计有效期数。
2. 因子口径统一走 factor_lib（与主模型同源），覆盖因子从 6 个扩到 32 个；
   算不了的进 untestable 并写明原因，不悄悄漏掉。
3. 每个因子补 ICIR、t 值与多重检验校正（Bonferroni / BH）。|IC| 大但 t 小的不算有效。
4. 五分层对全部因子做，并自动判定形态：单调增 / 单调减 / 倒U / U / 无序。
   IC 为负但分层非单调时**不可反向使用**——最低分位往往才是最差的一组。
"""
import json
import os
import warnings
from statistics import NormalDist

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
from asof import asof_iso  # noqa: E402
import factor_lib as fl  # noqa: E402

D = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(D, "data")
END = asof_iso()
SINCE = os.environ.get("PANORAMA_HEALTH_SINCE", "2024-06-30")

meta = json.load(open(os.path.expanduser("~/MarketData/meta.json")))["stocks"]
# 与报告池同口径：北交所不纳入（2026-11-18 决定）。旧版本把 354 只北交所票
# 也算进因子 IC —— 报告说「不做北交所」，体检证据里却有它们。
codes = sorted([c for c, v in meta.items() if (v.get("board") or "") != "北交所"])
# Traded prices for EP/BP; back-adjusted closes for momentum, volatility and
# forward returns, so an ex-dividend day is not counted as a loss.
px, adj, amt = fl.load_prices(codes, start="2023-06-01", end=END)
dates = fl.month_ends(px, SINCE)
print("调仓点", len(dates), dates[0].date(), "→", dates[-1].date())

pan = fl.prep_panel()
ind = fl.load_industry()
ph = fl.price_factor_history(adj, px, amt, dates)

FIDS = list(fl.FACTORS)
ic = {f: {"d20": [], "ic20": [], "d60": [], "ic60": [], "dind": [], "ic_ind20": []} for f in FIDS}
layers = {f: [] for f in FIDS}
layers20 = {f: [] for f in FIDS}
width_rows = []

for d in dates:
    if d not in px.index:
        continue
    f = fl.factors_at(d, px, ph, pan, ind)
    if len(f) < 800:
        continue
    idx = px.index.get_loc(d)
    for h in (20, 60):
        f[f"fwd{h}"] = ((adj.iloc[idx + h] / adj.loc[d] - 1).reindex(f.index)
                        if idx + h < len(px.index) else np.nan)
    width_rows.append({"d": str(d.date()), "n": int(len(f)),
                       "n_mom": int(f["MOM_12_1"].notna().sum()),
                       "n_ep": int(f["EP"].notna().sum())})

    for fac in FIDS:
        if fac not in f:
            continue
        dirn = fl.FACTORS[fac]["dir"]
        base = f[[fac, "fwd20", "fwd60", "sw1"]].copy()
        base["v"] = base[fac] * dirn          # 方向调整后：值越大应当越好
        for h in (20, 60):
            s = base.dropna(subset=[fac, f"fwd{h}"])
            if len(s) < 200:
                continue
            v = float(s["v"].corr(s[f"fwd{h}"], method="spearman"))
            ic[fac][f"d{h}"].append(str(d.date()))
            ic[fac][f"ic{h}"].append(round(v, 4))
            if h == 20:
                # 行业级因子（如 IND_PROSP，同行业内所有股票取值相同）在行业内没有变异，
                # 硬算行业内秩相关会得到 ICIR 几百、 t 上千的病态值。先查行业内方差占比。
                tot = float(s["v"].var())
                resid = s["v"] - s.groupby("sw1")["v"].transform("mean")
                if tot <= 0 or float(resid.var()) / tot < 0.05:
                    continue        # 行业内无变异：不做行业内 IC，留空而不是给假数
                z = s.groupby("sw1")[["v", "fwd20"]].transform(lambda x: x.rank(pct=True))
                ic[fac]["dind"].append(str(d.date()))
                ic[fac]["ic_ind20"].append(round(float(z["v"].corr(z["fwd20"], method="spearman")), 4))
        # 五分层（60 日与 20 日各一套）
        for h, store in ((60, layers), (20, layers20)):
            s = base.dropna(subset=[fac, f"fwd{h}"])
            if len(s) < 300 or s["v"].nunique() < 5:
                continue
            try:
                s = s.assign(q=pd.qcut(s["v"].rank(method="first"), 5, labels=[1, 2, 3, 4, 5]))
                g = s.groupby("q")[f"fwd{h}"].mean()
                store[fac].append({"d": str(d.date()), "n": int(len(s)),
                                   **{f"Q{k}": round(float(v) * 100, 2) for k, v in g.items()}})
            except Exception:
                pass


def shape_of(means):
    """五分层均值形态。单调性不能用秩相关代替：IC 为负时最低分位可能才是最差组。

    必须带幅度门槛：中间组只要比两端高一分钱就判「倒U」，会把噪声说成结构。
    这里要求峰（谷）超出两端的部分至少占全距的 35%，否则只报「弱正向/弱负向（非单调）」。
    """
    a = np.array(means, dtype=float)
    if not np.isfinite(a).all():
        return "样本不足"
    if np.all(np.diff(a) > 0):
        return "单调增"
    if np.all(np.diff(a) < 0):
        return "单调减"
    rng = float(a.max() - a.min())
    if rng <= 0:
        return "无序"
    pk, tr = int(np.argmax(a)), int(np.argmin(a))
    if pk in (1, 2, 3) and (a[pk] - max(a[0], a[4])) > 0.35 * rng:
        return "倒U型"
    if tr in (1, 2, 3) and (min(a[0], a[4]) - a[tr]) > 0.35 * rng:
        return "U型"
    return "弱正向（非单调）" if a[4] > a[0] else "弱负向（非单调）"


def layer_summary(rows):
    if not rows:
        return {}
    lay = pd.DataFrame(rows)
    out = {k: round(float(lay[k].mean()), 2) for k in ["Q1", "Q2", "Q3", "Q4", "Q5"]}
    means = [out[f"Q{k}"] for k in range(1, 6)]
    out["Q5_Q1"] = round(out["Q5"] - out["Q1"], 2)
    out["shape"] = shape_of(means)
    out["mono"] = out["shape"] == "单调增"
    out["n"] = len(lay)
    return out


def stat(v):
    a = np.array(v, dtype=float)
    a = a[np.isfinite(a)]
    if len(a) < 3:
        return {"mean": None, "win": None, "icir": None, "t": None, "n": int(len(a))}
    sd = a.std(ddof=1)
    return {"mean": round(float(a.mean()), 4), "win": round(float((a > 0).mean()), 3),
            "icir": round(float(a.mean() / sd), 3) if sd > 0 else None,
            "t": round(float(a.mean() / sd * np.sqrt(len(a))), 2) if sd > 0 else None,
            "n": int(len(a))}


factors = {}
for k in FIDS:
    s20, s60, si = stat(ic[k]["ic20"]), stat(ic[k]["ic60"]), stat(ic[k]["ic_ind20"])
    factors[k] = {
        "group": fl.FACTORS[k]["group"], "dir": fl.FACTORS[k]["dir"],
        "dates": ic[k]["d20"], "ic20": ic[k]["ic20"], "ic60": ic[k]["ic60"],
        "ic_ind20": ic[k]["ic_ind20"],
        "n": s20["n"], "n20": s20["n"], "n60": s60["n"], "n_ind20": si["n"],
        "ic20_mean": s20["mean"], "ic20_win": s20["win"],
        "ic60_mean": s60["mean"], "ic60_win": s60["win"],
        "ic_ind20_mean": si["mean"], "ic_ind20_win": si["win"],
        "icir20": s20["icir"], "t20": s20["t"],
        "icir_ind20": si["icir"], "t_ind20": si["t"],
        "layers60": layer_summary(layers[k]), "layers20": layer_summary(layers20[k]),
    }

# ---- 多重检验校正：测了 32 个因子，挑显著的那个必须过校正后的门槛
n_tests = sum(1 for v in factors.values() if (v["n20"] or 0) >= 10)
z_bonf = NormalDist().inv_cdf(1 - 0.025 / max(n_tests, 1)) if n_tests else 2.0
tested = [(k, v) for k, v in factors.items() if (v["n20"] or 0) >= 10 and v["t20"] is not None]
# Benjamini-Hochberg：把 |t| 近似为正态，按 p 值排序找最大满足 p_(i) <= i/m*α 的集合
ps = sorted([(2 * (1 - NormalDist().cdf(abs(v["t20"]))), k) for k, v in tested])
m = len(ps)
bh_cut = 0
for i, (p, k) in enumerate(ps, start=1):
    if p <= i / max(m, 1) * 0.05:
        bh_cut = i
bh_keep = sorted([k for i, (p, k) in enumerate(ps, start=1) if i <= bh_cut])

for k, v in factors.items():
    t, n = v["t20"], v["n20"] or 0
    if n < 10:
        verdict = "样本不足"
    elif t is None:
        verdict = "不可判定"
    elif abs(t) >= z_bonf and t > 0:
        verdict = "有效（过Bonferroni校正）"
    elif k in bh_keep and t > 0:
        verdict = "有效（过BH-FDR）"
    elif t >= 2:
        verdict = "弱正证据（未过多重校正）"
    elif t <= -2:
        verdict = "方向与假设相反"
    else:
        verdict = "无显著预测力"
    shp = (v["layers60"] or {}).get("shape")
    if shp in ("倒U型", "U型") and n >= 10:
        verdict += f"；分层{shp}，不可线性/反向使用"
    elif shp and "非单调" in shp and n >= 10:
        verdict += f"；{shp}"
    v["verdict"] = verdict
    # 反向可用必须同时满足：分层单调减 **且** IC 为负。只看形态会把 IC 为正的因子也标成可反向。
    v["reverse_ok"] = bool(shp == "单调减" and (v["ic20_mean"] or 0) < 0)

health = {
    "asof": str(dates[-1].date()) if dates else None,
    "generated_for": END,
    "n_dates": len(dates),
    "n_codes": int(px.shape[1]),
    "n_factors_tested": len(FIDS),
    "window": {"first": str(dates[0].date()), "last": str(dates[-1].date()),
               "note": "滚动窗口；前视收益未满期的调仓点按 horizon 自动缺席，见各因子 n20/n60"},
    "width": width_rows,
    "factors": factors,
    "untestable": fl.UNTESTABLE,
    "multitest": {"n_tests": n_tests, "alpha": 0.05,
                  "bonferroni_t": round(float(z_bonf), 2), "bh_keep": bh_keep},
    "momentum_layers": layers["MOM_12_1"],
    "momentum_summary": layer_summary(layers["MOM_12_1"]),
    "layers60": {k: v["layers60"] for k, v in factors.items()},
}
json.dump(health, open(f"{DATA}/health.json", "w"), ensure_ascii=False)

print("dates", health["n_dates"], "窗口", health["window"]["first"], "→", health["window"]["last"],
      "｜ 因子", len(FIDS), "｜ 校正门槛 |t|≥", health["multitest"]["bonferroni_t"])
print(f"{'因子':10s}{'组':4s}{'n20':>4s}{'IC20':>9s}{'胜率':>6s}{'t':>7s}  |{'行业内IC':>9s}{'ICIR':>7s}{'t':>7s}  分层形态")
for k, v in factors.items():
    print(f"{k:10s}{v['group']:4s}{(v['n20'] or 0):4d}"
          f"{(v['ic20_mean'] if v['ic20_mean'] is not None else float('nan')):9.4f}"
          f"{(v['ic20_win'] or 0):6.2f}{(v['t20'] or 0):7.2f}  |"
          f"{(v['ic_ind20_mean'] if v['ic_ind20_mean'] is not None else float('nan')):9.4f}"
          f"{(v['icir_ind20'] or 0):7.2f}{(v['t_ind20'] or 0):7.2f}  "
          f"{(v['layers60'] or {}).get('shape', '—')}")
print("BH-FDR 通过:", bh_keep)
print("momentum", health["momentum_summary"])
