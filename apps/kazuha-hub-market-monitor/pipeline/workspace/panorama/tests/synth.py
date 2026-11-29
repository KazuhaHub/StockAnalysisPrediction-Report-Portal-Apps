"""A synthetic bar store and Panorama data directory with known values.

The chain reads a bar store (``~/MarketData``: yearly parquet partitions and
``meta.json``) and a data directory (``panel.json``, ``industry.json``,
``fundamentals_latest.json``, ``mktcap_tx.csv``, ``code_name.csv``,
``dividends.csv``). ``build`` writes both under ``root`` with the shapes the
real files have, so the chain's scripts can run end to end, and returns the
truth the tests compare against.

A few codes are crafted for a single metric each (see ``SPECIAL``); the rest
are random but reproducible from ``seed``. ``cash_dividends=False`` keeps
every factor constant, so traded and back-adjusted closes give the same
returns: on that store the chain's output must not depend on which of the two
a return is measured on.
"""
import json
import os

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

SCHEMA = pa.schema([("code", pa.string()), ("date", pa.string()),
                    ("open", pa.float64()), ("high", pa.float64()),
                    ("low", pa.float64()), ("close", pa.float64()),
                    ("volume", pa.float64()), ("amount", pa.float64()),
                    ("factor", pa.float64()), ("tradestatus", pa.int8())])

INDUSTRIES = [("银行", "801780"), ("医药生物", "801150"), ("电子", "801080"),
              ("机械设备", "801890"), ("基础化工", "801030"), ("计算机", "801750"),
              ("汽车", "801880"), ("食品饮料", "801120"), ("电力设备", "801730"),
              ("公用事业", "801160")]
PERIODS = ["20221231", "20230331", "20230630", "20230930", "20231231",
           "20240331", "20240630", "20240930", "20241231",
           "20250331", "20250630", "20250930", "20251231",
           "20260331", "20260630", "20260930"]
# Days after the period end at which a report becomes available.
LAG = {"0331": 28, "0630": 58, "0930": 28, "1231": 110}

# Crafted codes. NEGBASE: net income negative a year ago and more negative
# now. YOUNG: about 200 trading days of history, so no 250-day average.
# LOSS: profitable, then a loss over the last four quarters. DIVIDEND: one large cash dividend
# 30 trading days before the end, otherwise a flat total return.
SPECIAL = {"NEGBASE": "603901", "YOUNG": "603902", "LOSS": "603903",
           "DIVIDEND": "603904", "BSE": "830001"}


def _codes(n):
    out = []
    for i in range(n):
        if i % 5 == 3:
            out.append("30%04d" % i)
        elif i % 7 == 5:
            out.append("688%03d" % (i % 1000))
        else:
            out.append("60%04d" % i)
    return sorted(set(out) - set(SPECIAL.values()))


def _board(code):
    if code.startswith("300"):
        return "创业板"
    if code.startswith("688"):
        return "科创板"
    if code.startswith("8"):
        return "北交所"
    return "主板"


def build(root, n=120, seed=7, start="2022-06-01", end="2026-11-27",
          cash_dividends=True):
    rng = np.random.default_rng(seed)
    md_dir = os.path.join(root, "MarketData")
    data = os.path.join(root, "panorama", "data")
    os.makedirs(os.path.join(md_dir, "bars"), exist_ok=True)
    os.makedirs(data, exist_ok=True)

    codes = _codes(n) + sorted(SPECIAL.values())
    days = pd.bdate_range(start, end)
    nd = len(days)
    truth = {"codes": codes, "days": [str(d.date()) for d in days], "events": [],
             "special": dict(SPECIAL)}

    # ------------------------------------------------------------ bars
    frames, meta, events = [], {}, []
    for k, code in enumerate(codes):
        first = 0
        if code == SPECIAL["YOUNG"]:
            first = nd - 200
        elif k % 17 == 4:
            first = int(rng.integers(50, 400))
        drift, vol = rng.normal(0.0002, 0.0003), rng.uniform(0.012, 0.03)
        if code == SPECIAL["DIVIDEND"]:
            drift, vol = 0.0, 0.0
        r = rng.normal(drift, vol, nd)
        r[:first] = 0
        real = rng.uniform(4, 60) * np.cumprod(1 + r)
        factor = np.full(nd, rng.uniform(1.0, 3.0))
        # Cash dividends: the traded price drops by the dividend on the ex-date
        # and the factor rises so that the back-adjusted close is continuous.
        ex = []
        if cash_dividends and code != SPECIAL["DIVIDEND"] and k % 3 != 0:
            ex = sorted(rng.choice(np.arange(max(first, 1) + 5, nd - 5),
                                   size=int(rng.integers(1, 4)), replace=False))
        if code == SPECIAL["DIVIDEND"] and cash_dividends:
            ex = [nd - 30]
        for t in ex:
            dps = round(float(real[t - 1]) * (0.30 if code == SPECIAL["DIVIDEND"]
                                              else rng.uniform(0.01, 0.06)), 3)
            ratio = real[t - 1] / (real[t - 1] - dps)
            real[t:] = real[t:] - dps * real[t:] / real[t - 1]
            factor[t:] = factor[t:] * ratio
            events.append({"symbol": code, "dps": dps, "ex_date": str(days[t].date())})
        volume = rng.uniform(2e5, 5e6, nd)
        # Suspensions: zero-volume placeholder bars.
        susp = rng.random(nd) < 0.01
        volume[susp] = 0
        close = real * factor
        df = pd.DataFrame({
            "code": code, "date": [str(d.date()) for d in days],
            "open": close, "high": close * 1.01, "low": close * 0.99, "close": close,
            "volume": volume, "amount": volume * real, "factor": factor,
            "tradestatus": np.int8(1)})
        frames.append(df.iloc[first:])
        meta[code] = {"name": "股票%s" % code, "board": _board(code),
                      "list_date": str(days[first].date()),
                      "first": str(days[first].date()), "last": str(days[-1].date())}
    meta[codes[3]]["name"] = "*ST样本"
    bars = pd.concat(frames, ignore_index=True)
    bars["year"] = bars["date"].str[:4]
    for y, g in bars.groupby("year"):
        t = pa.Table.from_pandas(g.drop(columns="year"), schema=SCHEMA, preserve_index=False)
        pq.write_table(t, os.path.join(md_dir, "bars", "%s.parquet" % y))
    with open(os.path.join(md_dir, "meta.json"), "w") as f:
        json.dump({"stocks": meta}, f, ensure_ascii=False)
    truth["events"] = events

    # ------------------------------------------------------------ financials
    panel, latest, ind_rows, tx = [], [], [], []
    for k, code in enumerate(codes):
        sw, swc = INDUSTRIES[k % len(INDUSTRIES)]
        ind_rows.append({"symbol": code, "industry_name": sw, "industry_code": swc})
        shares = float(rng.uniform(2e8, 5e9))
        rev_q = float(rng.uniform(2e8, 8e9))
        margin = float(rng.uniform(-0.05, 0.25))
        growth = float(rng.normal(0.03, 0.05))
        equity = rev_q * rng.uniform(2, 8)
        assets = equity * rng.uniform(1.3, 3.0)
        cum = {}
        for j, rp in enumerate(PERIODS):
            y, md_ = rp[:4], rp[4:]
            q = {"0331": 1, "0630": 2, "0930": 3, "1231": 4}[md_]
            rq = rev_q * (1 + growth) ** j * (1 + rng.normal(0, 0.05))
            ni_q = rq * (margin + rng.normal(0, 0.02))
            if code == SPECIAL["LOSS"]:
                # Profitable for years, then a loss over the last four quarters:
                # its PE history has positive months, its current PE is negative.
                ni_q = abs(rq) * (0.15 if j < len(PERIODS) - 4 else -0.05)
            ocf_q = ni_q * rng.uniform(0.6, 1.6)
            if q == 1:
                cum[y] = {"rev": 0.0, "ni": 0.0, "ocf": 0.0}
            c = cum.setdefault(y, {"rev": 0.0, "ni": 0.0, "ocf": 0.0})
            c["rev"] += rq
            c["ni"] += ni_q
            c["ocf"] += ocf_q
            ni = c["ni"]
            if code == SPECIAL["NEGBASE"] and rp == "20250930":
                ni = -4.6002e6
            if code == SPECIAL["NEGBASE"] and rp == "20260930":
                ni = -3.100028e7
            equity_j = equity * (1 + 0.02 * j)
            row = {
                "symbol": code, "report_period": rp,
                "available_at": str((pd.Timestamp(rp) + pd.Timedelta(days=LAG[md_])).date()),
                "revenue": c["rev"], "net_income": ni, "operating_cf": c["ocf"],
                "total_assets": assets * (1 + 0.02 * j),
                "total_liabilities": assets * (1 + 0.02 * j) - equity_j,
                "equity": equity_j, "shares_outstanding": shares,
                "eps": ni / shares, "bps": equity_j / shares, "ocfps": c["ocf"] / shares,
                "roe": ni / equity_j * 100, "roa": ni / (assets * (1 + 0.02 * j)) * 100,
                "gross_margin": float(rng.uniform(15, 45)),
                "net_margin": ni / c["rev"] * 100,
                "operating_margin": ni / c["rev"] * 115,
                "asset_liability_ratio": (1 - equity_j / (assets * (1 + 0.02 * j))) * 100,
                "rev_yoy": None, "np_yoy": None,
                "ttm_net_income": None, "ttm_revenue": None,
                "inventory": c["rev"] * 0.1, "receivables": c["rev"] * 0.15,
            }
            panel.append(row)
        last = panel[-1]
        latest.append({"symbol": code, "current_assets": last["total_assets"] * 0.45,
                       "current_liabilities": last["total_liabilities"] * 0.6,
                       "fixed_assets": last["total_assets"] * 0.3,
                       "inventory": last["inventory"], "receivables": last["receivables"],
                       "operating_profit": last["net_income"] * 1.2,
                       "total_cf": last["operating_cf"] * 0.5})
        tx.append({"code": code, "tx_shares": shares})
    # The source's year-on-year and TTM fields: the same formulas as the
    # chain's own, where the base exists (the chain recomputes and gates them).
    p = pd.DataFrame(panel).sort_values(["symbol", "report_period"])
    for col, src in (("rev_yoy", "revenue"), ("np_yoy", "net_income")):
        base = p.groupby("symbol")[src].shift(4)
        p[col] = ((p[src] / base - 1) * 100).where(base.notna())
    p = p.astype(object).where(p.notna(), None)
    with open(os.path.join(data, "panel.json"), "w") as f:
        json.dump(p.to_dict(orient="records"), f, ensure_ascii=False)
    with open(os.path.join(data, "fundamentals_latest.json"), "w") as f:
        json.dump(latest, f, ensure_ascii=False)
    with open(os.path.join(data, "industry.json"), "w") as f:
        json.dump(ind_rows, f, ensure_ascii=False)
    pd.DataFrame(tx).to_csv(os.path.join(data, "mktcap_tx.csv"), index=False)
    names = [{"code": c, "name": meta[c]["name"]} for c in codes]
    names[1]["name"] = "退市样本"
    pd.DataFrame(names).to_csv(os.path.join(data, "code_name.csv"), index=False)
    ev = pd.DataFrame(events, columns=["symbol", "dps", "ex_date"])
    ev["period"] = "20251231"
    ev["progress"] = "实施方案"
    ev.to_csv(os.path.join(data, "dividends.csv"), index=False)
    truth["delisted"] = names[1]["code"]
    return truth
