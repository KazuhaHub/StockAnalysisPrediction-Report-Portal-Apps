#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""仓位刻度 · 日更模块（趋势-估值边界）

它回答一个问题：**现在该用多重仓位承接候选池**，不回答「买哪只」。
所以它只输出总仓位预算，不参与个股打分、不改排序、不做风格轮动。

三个设计约束（来自 2026-11 的复核与细化检验，不是拍脑袋）：

1. 自变量是月频的（E/P 的 60 个月滚动分位、6 个月动量），日更不该制造伪精度。
   本模块输出「档位 + 距下一档 + 上次定档日」，不是「今日建议仓位 0.73」。
2. 规则极稀疏（20 年 13 年等于买入持有、年换手 3.1%），所以日更的正确形态是
   报警灯而非信号源：V 跌进 10% 分位才动手。
3. akshare 是这条链上唯一的外网依赖，必须与构建硬隔离：拉取失败沿用缓存、
   标 stale_days，绝不 exit 非零。日更链是 set -euo pipefail，一步退出整份报告就没了。

口径（与 tsmom_boundaries 的报告保持一致）：
    ep    = 100 / PE_TTM(沪深300)             盈利收益率
    v     = rpct(ep, 60, 36)                  60 个月滚动分位，低=贵
    ratio = 中证500静态PE / 沪深300静态PE      结构轴
    s     = rpct(ratio, 60, 36)
    mom6  = 沪深300 6 个月涨跌幅

用法：
    ./timing.py --dry-run                 # 只算不写，看今天什么状态
    ./timing.py                           # 写 data/timing.json + 运行日志
    ./timing.py --refresh                 # 强制联网刷新源数据
    ./timing.py --asof 2026-10-31 --dry-run   # 按指定日期截止（回补/验证跨月）
    ./timing.py --seed ../tsmom_boundaries/data   # 首次安装：从已有数据播种
"""
import argparse
import json
import os
import shutil
import sys
from datetime import date, datetime

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
SRC = os.path.join(DATA, "timing_src")
HIST = os.path.join(DATA, "timing_hist.csv")
RUNLOG = os.path.join(DATA, "timing_runs.csv")
OUTJSON = os.path.join(DATA, "timing.json")
STAMP = os.path.join(SRC, ".last_fetch")

W, MP = 60, 36          # 滚动窗口 / 最少样本
V_CUT, V_WARN = 0.10, 0.30
MOM_CUT = -0.15
PE_HI = 40.0            # 极端贵兜底（沪深300 很少触发，2007 年触发过）

BANDS = [(0.10, "极贵"), (0.30, "偏贵"), (0.70, "中性"), (0.85, "便宜"), (1.01, "极便宜")]


# ---------------------------------------------------------------- 基础
def rpct(s, w=W, mp=MP):
    """滚动分位：窗口内严格小于当前值的占比。先 dropna，否则 NaN 会压低分位。"""
    s = s.dropna()
    return s.rolling(w, min_periods=mp).apply(lambda x: (x[:-1] < x[-1]).mean(), raw=True)


def band_of(v):
    if v is None or pd.isna(v):
        return "未知"
    for hi, name in BANDS:
        if v <= hi:
            return name
    return "极便宜"


def s_note(s):
    """结构轴只输出文字提示，不参与任何仓位计算（corr 0.11，做不了风格轮动）。"""
    if s is None or pd.isna(s):
        return "结构比数据不足"
    if s >= 0.85:
        return "小盘相对大盘极贵（结构失衡）"
    if s >= 0.70:
        return "小盘相对偏贵"
    if s <= 0.15:
        return "大盘相对极贵（小盘超跌）"
    if s <= 0.30:
        return "小盘相对便宜"
    return "结构均衡"


def coef_of(v, mom6, pe):
    """机械系数。只用可复现的规则，任何人工判断都不进这个数。"""
    if pe is not None and not pd.isna(pe) and pe >= PE_HI:
        return 0.25, "PE≥40 兜底"
    if v is None or pd.isna(v):
        return 1.0, "样本不足，按满仓"
    if v <= V_CUT:
        if mom6 is not None and not pd.isna(mom6) and mom6 < 0:
            return 0.0, "A 档：极贵 + 动量为负"
        return 0.50, "A 档：极贵但动量未破"
    if v <= V_WARN and mom6 is not None and not pd.isna(mom6) and mom6 <= MOM_CUT:
        return 1.0, "B 档警戒：偏贵 + 动量弱（cut=1.0，机械上不动作）"
    return 1.0, "不干预"


# ---------------------------------------------------------------- 取数
def _read(path, cols):
    if not os.path.exists(path):
        return None
    d = pd.read_csv(path)
    miss = [c for c in cols if c not in d.columns]
    if miss:
        return None
    d = d[cols].copy()
    d["date"] = pd.to_datetime(d["date"])
    return d.dropna(subset=["date"]).sort_values("date").drop_duplicates("date")


RENAME = {"日期": "date", "指数": "idx", "滚动市盈率": "pe_ttm",
          "静态市盈率": "pe_static", "pe": "pe_static"}


def _norm(d):
    return d.rename(columns={k: v for k, v in RENAME.items() if k in d.columns})


def seed_from(src_dir):
    """首次安装：把已有研究数据复制过来，避免当场依赖网络。

    源文件列名两套口径（研究目录用 pe、akshare 原始用中文），统一成
    date/idx/pe_ttm/pe_static 再落盘，后面只认这一套。
    """
    os.makedirs(SRC, exist_ok=True)
    pairs = [("hs300_pe.csv", "hs300.csv"), ("pe_中证500.csv", "csi500.csv")]
    got = []
    for a, b in pairs:
        p = os.path.join(src_dir, a)
        if os.path.exists(p):
            d = _norm(pd.read_csv(p))
            d["date"] = pd.to_datetime(d["date"])
            d.sort_values("date").drop_duplicates("date").to_csv(
                os.path.join(SRC, b), index=False)
            got.append(b)
    if got:
        with open(STAMP, "w") as f:
            f.write(datetime.now().strftime("%Y-%m-%d"))
    return got


def fetch_net():
    """一次调用拿两张表：沪深300 的指数点位 + 滚动/静态 PE，中证500 的静态 PE。"""
    import akshare as ak

    def one(symbol, keep_static=True):
        d = ak.stock_index_pe_lg(symbol=symbol)
        ren = {"日期": "date", "指数": "idx", "滚动市盈率": "pe_ttm", "静态市盈率": "pe_static"}
        d = d.rename(columns={k: v for k, v in ren.items() if k in d.columns})
        cols = ["date", "idx", "pe_ttm", "pe_static"]
        d = d[[c for c in cols if c in d.columns]].copy()
        d["date"] = pd.to_datetime(d["date"])
        return d.sort_values("date").drop_duplicates("date")

    hs = one("沪深300")
    c5 = one("中证500")
    os.makedirs(SRC, exist_ok=True)
    hs.to_csv(os.path.join(SRC, "hs300.csv"), index=False)
    c5.to_csv(os.path.join(SRC, "csi500.csv"), index=False)
    with open(STAMP, "w") as f:
        f.write(datetime.now().strftime("%Y-%m-%d"))
    return {"hs300": len(hs), "csi500": len(c5)}


def ensure_sources(asof, refresh=False):
    """月度刷新：只有源数据落后于 asof 且今天还没试过，才联网。失败不抛。"""
    hs = _read(os.path.join(SRC, "hs300.csv"), ["date", "idx", "pe_ttm", "pe_static"])
    c5 = _read(os.path.join(SRC, "csi500.csv"), ["date", "idx", "pe_static"])
    mode, err = "cache", None
    last = None
    if hs is not None and len(hs):
        last = str(hs["date"].max().date())
    need = hs is None or c5 is None or (last is not None and last < asof)
    tried_today = os.path.exists(STAMP) and open(STAMP).read().strip() == date.today().isoformat()
    # --refresh 是强制语义，不受「今天已经试过」和数据已最新的影响，否则手动排错时会静默跳过
    if refresh or (need and not tried_today):
        try:
            info = fetch_net()
            hs = _read(os.path.join(SRC, "hs300.csv"), ["date", "idx", "pe_ttm", "pe_static"])
            c5 = _read(os.path.join(SRC, "csi500.csv"), ["date", "idx", "pe_static"])
            mode = "net"
            last = str(hs["date"].max().date())
            err = "fetched %s" % info
        except Exception as e:                                   # noqa: BLE001
            mode, err = "cache", "%s: %s" % (type(e).__name__, e)
    if hs is None or c5 is None:
        return None, None, {"mode": "none", "error": err}
    meta = {"mode": mode, "last_date": last,
            "stale_days": int((pd.Timestamp(asof) - pd.Timestamp(last)).days),
            "note": err}
    return hs, c5, meta


# ---------------------------------------------------------------- 计算
def build_panel(hs, c5):
    hs = hs.copy()
    hs["date"] = pd.to_datetime(hs["date"])
    hs = hs.set_index("date").sort_index()
    m = pd.DataFrame({
        "close": hs["idx"].resample("ME").last(),
        "pe_ttm": hs["pe_ttm"].resample("ME").last(),
        "pe_static": hs["pe_static"].resample("ME").last(),
    })
    # 当月未走完时 resample("ME") 会把最后一行标成月末，这里改回真实观测日，
    # 否则「定档日」会显示成未来的日期。
    if len(hs):
        last_obs = hs.index.max()
        if last_obs < m.index[-1]:
            m = m.rename(index={m.index[-1]: last_obs})
    c5 = c5.copy()
    c5["date"] = pd.to_datetime(c5["date"])
    c5 = c5.set_index("date")["pe_static"].resample("ME").last()
    # 中证500 的最后一行同样用真实观测日，保证与沪深300 对齐
    if len(c5) and str(c5.index[-1].date()) > str(m.index[-1].date()):
        c5 = c5.rename(index={c5.index[-1]: m.index[-1]})

    d = pd.DataFrame({"close": m["close"], "pe_ttm": m["pe_ttm"], "pe_static": m["pe_static"]})
    d["ep"] = 100.0 / d["pe_ttm"]
    d["ratio"] = c5.reindex(d.index).ffill() / d["pe_static"]
    d["v"] = rpct(d["ep"])
    d["s"] = rpct(d["ratio"])
    d["mom6"] = d["close"].pct_change(6)
    d["fwd12"] = d["close"].pct_change(12).shift(-12)
    return d.dropna(subset=["close"])


def triggers(row, panel):
    """把分位阈值换算成「指数还要涨跌几个点」。分位是 E/P 的，所以 PE 阈值取倒数。"""
    win = panel["ep"].iloc[-W:]
    cur_close, cur_pe = float(row["close"]), float(row["pe_ttm"])
    out = []
    spec = [("escalate", V_CUT, "A 档 · 减仓"), ("relax", V_WARN, "回到中性")]
    v = row["v"]
    for kind, q, name in spec:
        if pd.isna(v):
            continue
        if kind == "escalate" and v <= q:
            continue
        if kind == "relax" and v >= q:
            continue
        ep_thr = float(np.quantile(win.dropna(), q))
        pe_thr = 100.0 / ep_thr
        lvl = cur_close * pe_thr / cur_pe
        out.append({"kind": kind, "name": name, "v": q,
                    "pe": round(pe_thr, 2), "level": int(round(lvl)),
                    "need": round(lvl / cur_close - 1, 4)})
    return out


def cell_stats(panel, v, mom6):
    """当前档位的历史分布。样本小就明说，不拿 n=5 当证据。"""
    p = panel.dropna(subset=["v", "fwd12"]).copy()
    if p.empty:
        return {}
    band = band_of(v)
    g = p[[band_of(x) == band for x in p["v"]]]
    cond = (mom6 is not None and not pd.isna(mom6) and mom6 <= MOM_CUT)
    if cond:
        c = g[g["mom6"] <= MOM_CUT]
    else:
        c = g
    # 独立情景数：相隔 6 个月以上才算新情景，避免同一轮行情被数成十几条样本
    idx = list(c.index)
    epi = 0
    prev = None
    for t in idx:
        if prev is None or (t.to_period("M") - prev.to_period("M")).n >= 6:
            epi += 1
        prev = t
    def pack(x):
        if len(x) < 3:
            return {"n": int(len(x))}
        up, dn = x["fwd12"].quantile(.75), x["fwd12"].quantile(.25)
        return {"n": int(len(x)), "mean": round(float(x["fwd12"].mean()), 4),
                "median": round(float(x["fwd12"].median()), 4),
                "win": round(float((x["fwd12"] > 0).mean()), 3),
                "odds": round(float(abs(up / dn)), 2) if dn < 0 else None}
    return {"band": band, "band_stat": pack(g),
            "cell_stat": pack(c) if cond else None,
            "mom_cond": "mom6≤-15%" if cond else "未叠加动量条件",
            "episodes": epi}


def run(asof, dry=False, refresh=False, json_only=False):
    hs, c5, meta = ensure_sources(asof, refresh)
    if hs is None:
        print("❌ 无可用源数据（先 ./timing.py --seed <dir> 播种或检查网络）", file=sys.stderr)
        return 3
    hs = hs[hs["date"] <= pd.Timestamp(asof)]
    c5 = c5[c5["date"] <= pd.Timestamp(asof)]
    # 落后天数按「实际用到的最后一个观测日」算。回补模式下源数据本来就在 asof 之后，
    # 不能用源的全局末日相减，否则会出现负的 stale_days。
    meta["last_date"] = str(hs["date"].max().date())
    meta["stale_days"] = max(0, int((pd.Timestamp(asof) - hs["date"].max()).days))
    panel = build_panel(hs, c5)
    if len(panel) < MP:
        print("❌ 样本不足 %d 个月" % MP, file=sys.stderr)
        return 4

    row = panel.iloc[-1]
    prev = panel.iloc[-2] if len(panel) > 1 else row
    coef, reason = coef_of(row["v"], row["mom6"], row["pe_ttm"])
    lcoef, lreason = coef_of(prev["v"], prev["mom6"], prev["pe_ttm"])

    st = cell_stats(panel, row["v"], row["mom6"])
    band = band_of(row["v"])

    # 最近一次「真的动了」的定档：给使用者一个可核对的锚点，也用来验证模块在新数据上不失灵
    last_act = None
    for t, r in panel.iloc[::-1].iterrows():
        c, _ = coef_of(r["v"], r["mom6"], r["pe_ttm"])
        if c < 0.99:
            last_act = {"date": str(t.date()), "v": round(float(r["v"]), 4),
                        "coef": c,
                        "ret_since": round(float(row["close"] / r["close"] - 1), 4)}
            break

    out = {
        "asof": asof,
        "computed_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "src": meta,
        "state": {
            "date": str(row.name.date()),
            "close": round(float(row["close"]), 2),
            "pe_ttm": round(float(row["pe_ttm"]), 2),
            "pe_static": round(float(row["pe_static"]), 2),
            "ep": round(float(row["ep"]), 2),
            "v": None if pd.isna(row["v"]) else round(float(row["v"]), 4),
            "s": None if pd.isna(row["s"]) else round(float(row["s"]), 4),
            "ratio": round(float(row["ratio"]), 3),
            "mom6": None if pd.isna(row["mom6"]) else round(float(row["mom6"]), 4),
        },
        "band": band,
        "coef": coef,
        "coef_reason": reason,
        "structure": {
            "s": None if pd.isna(row["s"]) else round(float(row["s"]), 4),
            "ratio": round(float(row["ratio"]), 3),
            "note": s_note(row["s"]),
            "caveat": "只作提示：结构比与未来大小盘价差相关 +0.11，不能做风格轮动",
        },
        "locked": {
            "date": str(prev.name.date()),
            "v": None if pd.isna(prev["v"]) else round(float(prev["v"]), 4),
            "band": band_of(prev["v"]),
            "coef": lcoef,
            "coef_reason": lreason,
        },
        "flip": bool(abs(coef - lcoef) > 1e-9),
        "last_action": last_act,
        "triggers": triggers(row, panel),
        "window": {
            "n": int(min(len(panel), W)),
            "from": str(panel.index[max(0, len(panel) - W)].date()),
            "pe_min": round(float(panel["pe_ttm"].iloc[-W:].min()), 2),
            "pe_max": round(float(panel["pe_ttm"].iloc[-W:].max()), 2),
        },
        "stats": st,
        "evidence": {
            "level": "L3",
            "oos_ex_pp": 0.76,
            "ex_bubble_ex_pp": 0.50,
            "p_ex_bubble": 0.49,
            "note": "样本外年化超额 +0.76pp、剔除 2015/2021 双泡沫 +0.50pp（p=0.49）。"
                    "当日提示，不是交易指令。",
        },
        "warnings": [],
    }
    if meta.get("stale_days", 0) > 3:
        out["warnings"].append("源数据已落后 %d 天，读数沿用旧值" % meta["stale_days"])
    if st.get("cell_stat") and st["cell_stat"].get("n", 0) < 8:
        out["warnings"].append("当前档位仅有 %d 条样本，无判别力" % st["cell_stat"]["n"])

    if json_only:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        pr(out)
    if not dry:
        write(out, panel)
    return 0


def pr(o):
    s = o["state"]
    print("=" * 66)
    print("仓位刻度 · asof %s（数据截至 %s，源 %s，落后 %d 天）"
          % (o["asof"], s["date"], o["src"]["mode"], o["src"]["stale_days"]))
    print("=" * 66)
    print("沪深300 %s  PE %s  中证500/300 比值 %s"
          % (s["close"], s["pe_ttm"], s["ratio"]))
    print("V（E/P 60 月分位）%s → %s   结构比 S %s   6M 动量 %s"
          % (pct(s["v"]), o["band"], pct(s["s"]), pct(s["mom6"])))
    print("机械系数 %d%%  [%s]" % (round(o["coef"] * 100), o["coef_reason"]))
    print("上次定档 %s：V %s → %d%%" % (o["locked"]["date"], pct(o["locked"]["v"]),
                                        round(o["locked"]["coef"] * 100)))
    if o["flip"]:
        print("⚠️  与上次定档不同，需复核")
    if o.get("last_action"):
        la = o["last_action"]
        print("最近一次动作 %s：V %s → %d%%，此后指数 %+.1f%%"
              % (la["date"], pct(la["v"]), round(la["coef"] * 100), la["ret_since"] * 100))
    for t in o["triggers"]:
        print("  %s：V≤%d%% ↔ PE %s ↔ 指数 %s（%+.1f%%）"
              % (t["name"], t["v"] * 100, t["pe"], t["level"], t["need"] * 100))
    st = o["stats"]
    if st.get("band_stat", {}).get("n"):
        b = st["band_stat"]
        print("档位样本 n=%d 未来12月均值 %s 胜率 %s"
              % (b["n"], pct(b.get("mean")), pct(b.get("win"))))
    if st.get("cell_stat", {}).get("n"):
        c = st["cell_stat"]
        print("叠加%s：n=%d 均值 %s 胜率 %s 赔率 %s（独立情景 %d）"
              % (st["mom_cond"], c["n"], pct(c.get("mean")), pct(c.get("win")),
                 c.get("odds"), st["episodes"]))
    for w in o["warnings"]:
        print("  ! " + w)


def pct(x, nd=1):
    return "n/a" if x is None or (isinstance(x, float) and pd.isna(x)) else "%.*f%%" % (nd, x * 100)


def write(o, panel):
    with open(OUTJSON + ".tmp", "w", encoding="utf-8") as f:
        json.dump(o, f, ensure_ascii=False, indent=1)
    os.replace(OUTJSON + ".tmp", OUTJSON)

    # 月度面板：派生表，每次整体重算，保证可复现（不是日志）
    p = panel.copy()
    p.index.name = "date"
    p["band"] = [band_of(x) for x in p["v"]]
    p.round(6).to_csv(HIST, encoding="utf-8")

    # 运行日志：一天一行，重跑覆盖当天，历史不追加脏行
    row = {"run_date": date.today().isoformat(), "asof": o["asof"],
           "state_date": o["state"]["date"], "v": o["state"]["v"], "s": o["state"]["s"],
           "mom6": o["state"]["mom6"], "band": o["band"], "coef": o["coef"],
           "locked_coef": o["locked"]["coef"], "src": o["src"]["mode"],
           "stale_days": o["src"]["stale_days"]}
    rows = []
    if os.path.exists(RUNLOG):
        rows = [r for r in pd.read_csv(RUNLOG).to_dict("records")
                if r.get("run_date") != row["run_date"]]
    rows.append(row)
    pd.DataFrame(rows).to_csv(RUNLOG, index=False, encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--asof", default=None, help="截止日，默认取行情库最后一根 K 线")
    ap.add_argument("--dry-run", action="store_true", help="只算不写")
    ap.add_argument("--refresh", action="store_true", help="强制联网刷新源数据")
    ap.add_argument("--json", dest="json_only", action="store_true", help="输出 JSON")
    ap.add_argument("--soft", action="store_true",
                    help="挂链用：任何失败都返回 0，只打警告。日更链是 set -e，硬失败会带走整份报告")
    ap.add_argument("--seed", default=None, help="首次安装：从指定目录复制源数据")
    a = ap.parse_args()

    if a.seed:
        got = seed_from(a.seed)
        print("已播种：" + (", ".join(got) if got else "无匹配文件"))

    if a.asof:
        asof = a.asof
    else:
        try:
            sys.path.insert(0, HERE)
            from asof import asof_iso
            asof = asof_iso()
        except Exception:                                        # noqa: BLE001
            asof = date.today().isoformat()
    try:
        rc = run(asof, dry=a.dry_run, refresh=a.refresh, json_only=a.json_only)
    except Exception as e:                                       # noqa: BLE001
        if not a.soft:
            raise
        print("⚠️  仓位刻度失败（已忽略，不阻塞日更）：%s: %s" % (type(e).__name__, e),
              file=sys.stderr)
        return 0
    return 0 if a.soft else rc


if __name__ == "__main__":
    sys.exit(main())
