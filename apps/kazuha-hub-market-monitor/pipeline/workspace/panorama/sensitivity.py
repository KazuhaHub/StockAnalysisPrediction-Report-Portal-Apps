"""策略权重敏感性：Top100 榜单是数据说了算，还是权重说了算？

做法：保持 compute.py 的打分口径不变（行业内分位、有效权重归一、覆盖率惩罚、极端波动惩罚），
只把每个策略内部的权重做 ±30% 的随机扰动，重复 N 次，看 Top100 名单重合度。

判读：
- 平均重合度 > 0.8：排名主要由因子结构决定，权重是次要的，调参意义不大。
- 0.5 ~ 0.8：权重有影响但名单骨架稳定，适合做小幅再校准。
- < 0.5：榜单基本是权重拍出来的，在拿到样本外证据之前不应把它当选股依据。
"""
import json
import os

import numpy as np
import pandas as pd

D = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(D, "data")
N = int(os.environ.get("PANORAMA_SENS_N", "30"))
TOP = int(os.environ.get("PANORAMA_SENS_TOP", "100"))
rng = np.random.default_rng(20261126)

m = pd.read_parquet(f"{DATA}/master_full.parquet")
strategies = json.load(open(f"{DATA}/site_payload.json"))["strategies"]
volpct = m.groupby("sw1")["vol_ann"].rank(pct=True) * 100


def score(w):
    num = pd.Series(0.0, index=m.index)
    den = pd.Series(0.0, index=m.index)
    tot = float(sum(w.values()))
    for fid, wt in w.items():
        col = m.get(f"p_{fid}")
        if col is None:
            continue
        num = num.add(col.fillna(0) * wt, fill_value=0)
        den = den.add(col.notna().astype(float) * wt, fill_value=0)
    cov = den / tot
    raw = num / den.replace(0, np.nan)
    anchor = max(w, key=lambda k: w[k])
    if f"p_{anchor}" in m:
        raw = raw.where(m[f"p_{anchor}"].notna())
    pen = 8 * (1 - cov) + 0.06 * (volpct.fillna(50) - 75).clip(lower=0)
    return raw - pen


out = {"n_sim": N, "top": TOP, "strategies": {}}
for key, s in strategies.items():
    w0 = s["w"]
    base = set(score(w0).nlargest(TOP).index)
    ov, counts = [], pd.Series(0, index=m.index)
    for _ in range(N):
        w = {k: v * float(rng.uniform(0.7, 1.3)) for k, v in w0.items()}
        top = score(w).nlargest(TOP)
        ov.append(len(base & set(top.index)) / TOP)
        counts.loc[top.index] += 1
    stable = counts[counts >= 0.8 * N]
    res = {"overlap_mean": round(float(np.mean(ov)), 3), "overlap_min": round(float(np.min(ov)), 3),
           "n_stable": int(len(stable)),
           "verdict": ("权重不敏感，排名由因子结构主导" if np.mean(ov) > 0.8 else
                       "权重有影响，名单骨架尚在" if np.mean(ov) > 0.5 else
                       "榜单主要由权重决定，样本外验证前不宜当选股依据")}
    out["strategies"][key] = res
    print(f"{key:10s} 平均重合 {res['overlap_mean']:.3f} 最低 {res['overlap_min']:.3f} "
          f"稳定入选 {res['n_stable']:3d} 只 → {res['verdict']}")

json.dump(out, open(f"{DATA}/sensitivity.json", "w"), ensure_ascii=False, indent=1)
