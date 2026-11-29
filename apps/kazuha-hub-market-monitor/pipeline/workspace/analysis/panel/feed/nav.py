#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""净值库：ETF 单位净值，落 parquet 长表（date, code, nav）。

数据来源：新浪财经基金净值 stock.finance.sina.com.cn CaihuiFundInfoService.getNav
  · 按起止日期查询，一页可取 1000 条，一只基金一次请求即可取全历史；
    实测 2024-01 起 510300、159915、588140 与天天基金 f10/lsjz 单位净值逐日一致。
  · 天天基金一页只给 20 条且限流本机出口，不再使用。
  · ETF 单位净值通常 T+1 可取；日更时已有净值的基金从最后一条往前几天起取，
    新纳入的基金从 HISTORY_START 起取全历史，限时完成，余下的下次继续。

用法：
    python3 nav.py --backfill 2024-01-01   # 回溯全部宽基 ETF 历史净值
    python3 nav.py --daily                 # 日更
    python3 nav.py --status
"""
import os
import sys
import time

import pandas as pd
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
STORE = os.path.join(HERE, "..", "data", "nav.parquet")
UNIV = os.path.join(HERE, "universe.csv")

URL = ("https://stock.finance.sina.com.cn/fundInfo/api/openapi.php/"
       "CaihuiFundInfoService.getNav")
HEAD = {"User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")}
THROTTLE = 0.25
PAGE = 1000          # rows per request
SAVE_EVERY = 20      # funds fetched between saves
# How far back a fund without any NAV is fetched (a fund new to the universe).
HISTORY_START = "2024-01-01"
# A held fund is fetched from this many days before its last NAV, so a NAV
# published late or a run missed for a while is filled in.
OVERLAP_DAYS = 10
# Seconds the daily run may spend on NAVs, held funds first, then new funds'
# history; what is left is fetched on the next run (held funds keep their
# last NAV meanwhile). The etf job as a whole has 90 minutes.
BUDGET_S = 15 * 60
_now = time.monotonic


def universe():
    u = pd.read_csv(UNIV, dtype={"基金代码": str})
    return u[u["cat"] != "非宽基"]["基金代码"].tolist()


def _load():
    if os.path.exists(STORE):
        df = pd.read_parquet(STORE)
        df["date"] = pd.to_datetime(df["date"])
        df["code"] = df["code"].astype(str)
        return df
    return pd.DataFrame({"date": pd.Series(dtype="datetime64[ns]"),
                         "code": pd.Series(dtype="object"),
                         "nav": pd.Series(dtype="float64")})


def _save(df):
    df["date"] = pd.to_datetime(df["date"])
    df["code"] = df["code"].astype(str)
    df = df.drop_duplicates(subset=["date", "code"], keep="last")
    df = df.sort_values(["date", "code"]).reset_index(drop=True)
    df.to_parquet(STORE, index=False)
    return df


def _get(params):
    r = requests.get(URL, params=params, headers=HEAD, timeout=10)
    r.raise_for_status()
    return r.json()


def fetch(code, start=HISTORY_START):
    """One fund's unit NAVs from `start` on, newest first."""
    rows, page = [], 1
    while True:
        d = _get({"symbol": code, "datefrom": start,
                  "dateto": str(pd.Timestamp.today().date()), "page": page, "num": PAGE})
        lst = ((d.get("result") or {}).get("data") or {}).get("data") or []
        rows.extend(lst)
        if len(lst) < PAGE:
            break
        page += 1
        time.sleep(THROTTLE)
    out = []
    for x in rows:
        try:
            day = pd.Timestamp(str(x["fbrq"])[:10])
            out.append({"date": str(day.date()), "code": code, "nav": float(x["jjjz"])})
        except Exception:
            continue
    return pd.DataFrame(out)


def backfill(start=HISTORY_START):
    old = _load()
    have = set(old["code"].unique()) if not old.empty else set()
    codes = universe()
    todo = [c for c in codes if c not in have]
    print("[nav] 待抓 %d 只（已有 %d）" % (len(todo), len(have)))
    buf, t0 = [], time.time()
    for i, c in enumerate(todo, 1):
        try:
            df = fetch(c, start)
            if not df.empty:
                buf.append(df)
        except Exception as e:
            print("  %s 失败 %s" % (c, repr(e)[:80]), file=sys.stderr)
        if i % 25 == 0 or i == len(todo):
            if buf:
                old = _save(pd.concat([old] + buf, ignore_index=True))
                buf = []
            el = time.time() - t0
            print("  %d/%d 用时 %.0fs 剩余 %.0fs" % (i, len(todo), el, el / i * (len(todo) - i)))
        time.sleep(THROTTLE)
    if buf:
        old = _save(pd.concat([old] + buf, ignore_index=True))
    old = old[old["date"] >= pd.Timestamp(start)]
    _save(old)
    print("[nav] 完成，%d 行，%s ~ %s" % (len(old), old["date"].min().date(), old["date"].max().date()))


def daily():
    """日更：限时内先给已有净值的基金补最近一段，再给新纳入的基金取全历史。

    每 SAVE_EVERY 只落一次盘，被杀或超时都不丢已取的；没取到的基金沿用库内净值
    （新基金库里仍无净值），下次日更接着取。"""
    old = _load()
    codes = universe()
    last = old.groupby("code")["date"].max() if not old.empty else pd.Series(dtype="datetime64[ns]")
    held = [c for c in codes if c in last.index]
    new = [c for c in codes if c not in last.index]
    total, deadline = len(codes), _now() + BUDGET_S
    buf, done, left, empty = [], 0, 0, []
    if new:
        print("[nav] 新纳入 %d 只，取 %s 起的全历史" % (len(new), HISTORY_START))
    for c in held + new:
        if _now() >= deadline:
            left = total - done
            break
        if c in last.index:
            start = str((last[c] - pd.Timedelta(days=OVERLAP_DAYS)).date())
        else:
            start = HISTORY_START
        try:
            df = fetch(c, start)
            if not df.empty:
                buf.append(df)
            elif c in new:
                empty.append(c)
        except Exception as e:
            print("  %s 失败 %s" % (c, repr(e)[:60]), file=sys.stderr)
        done += 1
        if len(buf) >= SAVE_EVERY:
            old, buf = _save(pd.concat([old] + buf, ignore_index=True)), []
        if done % SAVE_EVERY == 0 or c in new:
            print("##progress %d/%d" % (done, total), flush=True)
        time.sleep(THROTTLE)
    if buf:
        old = _save(pd.concat([old] + buf, ignore_index=True))
    if empty:
        print("[nav] 新基金源站无净值（未覆盖或尚未上市），下次再试：%s" % "、".join(empty),
              file=sys.stderr)
    if left:
        print("[nav] 时限到，余下 %d 只下次再取" % left, file=sys.stderr)
    print("[nav] 日更完成，最新 %s" % (old["date"].max().date() if not old.empty else "—"))
    return 0


def status():
    df = _load()
    if df.empty:
        print("[nav] 空库")
        return
    print("[nav] %d 行 / %d 只 / %s ~ %s"
          % (len(df), df["code"].nunique(), df["date"].min().date(), df["date"].max().date()))


def main():
    if "--backfill" in sys.argv:
        i = sys.argv.index("--backfill")
        backfill(sys.argv[i + 1] if len(sys.argv) > i + 1 else "2024-01-01")
    elif "--daily" in sys.argv:
        return daily()
    else:
        status()
    return 0


if __name__ == "__main__":
    sys.exit(main())
