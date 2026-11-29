"""同比口径：负基期下的增长率必须置空。

背景（2026-11-28 P0）
---------------------
三柏硕 001300 2026Q3 归母 -3,100.28 万元，上年同期 -460.02 万元。

    pct_change(4) = (cur - base) / base = (-2,640.26) / (-460.02) = +573.9%

报告把它当作「净利同比 +573.9%」，给予 99 分位、成长分 65.4。实际是亏损扩大
5.7 倍。负基期让除法把符号翻正——这是纯算术污染，不是数据缺失，也不会自己暴露。

数据源的 np_yoy 字段用的是同一个公式，同样被污染，所以「自算缺失就退回源端」
这条兜底路径救不了它，必须对两边都加基期门。

口径
----
1. 同比增长率只在基期 > 0 时有定义；基期 <= 0 一律 NaN。
2. 基期 > 0 而本期 < 0（转亏）保留，此时 yoy < -100% 有经济含义，不应抹掉。
3. 不用 abs(base) 之类的「保留符号」变体。那只是把翻正的增速改成翻负，仍然
   不是增长率，还会让下游误以为有一个可比较的数值（例如把「亏损扩大」写成
   「-573.9%」，读者会理解成下滑幅度，而实际基期是负的，无从谈幅度）。
4. 置空后由下游按「缺失不参与排名 + 覆盖率惩罚」处理，不按 0 分计。
"""
import pandas as pd


def yoy(pan, col, key="symbol", periods=4):
    """同一季度的同比增速（%），基期 <= 0 返回 NaN。

    pan 需按 key、报告期升序排好（各调用方本来就满足）。
    """
    cur = pd.to_numeric(pan[col], errors="coerce")
    base = pan.groupby(key)[col].shift(periods)
    out = (cur / base.where(base != 0) - 1) * 100
    return out.where(base > 0)


def gate(values, pan, base_col, key="symbol", periods=4):
    """对源端口径的同比字段做同一道基期门。

    源端 np_yoy / rev_yoy 与自算公式一致，因此可以用同一个基期判据。
    """
    base = pan.groupby(key)[base_col].shift(periods)
    return pd.to_numeric(values, errors="coerce").where(base > 0)


def stats(pan, col="net_income", key="symbol", periods=4):
    """诊断：负基期占比，供各步骤日志打印。"""
    cur = pd.to_numeric(pan[col], errors="coerce")
    base = pan.groupby(key)[col].shift(periods)
    ok = base.notna() & cur.notna()
    bad = ok & (base <= 0)
    n = int(ok.sum())
    return {"rows": n, "neg_base": int(bad.sum()),
            "pct": float(bad.sum() / n * 100) if n else 0.0}
