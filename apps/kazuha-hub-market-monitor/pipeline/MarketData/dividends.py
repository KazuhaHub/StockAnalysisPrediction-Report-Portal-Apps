# -*- coding: utf-8 -*-
"""Cash dividend events next to the bars: dividends.parquet + dividends_scan.json.

Source: Tencent's unadjusted daily kline (web.ifzq.gtimg.cn fqkline, bfq).
On an ex-date row it carries a seventh element
    {"nd": "2025", "fh_sh": "10.03", "djr": "2026-07-09", "cqr": "2026-07-10",
     "FHcontent": "10派10.03元"}
fh_sh is cash per 10 shares (pre-distribution shares), djr the record date,
cqr the ex-date. A bonus or transfer issue shows only in FHcontent; it is not a
cash event, and an element with no cash is skipped. The data server has no
dividend endpoint, and eastmoney is not used by this app.

Why not fetch the whole market every night: Tencent's WAF blocks this host
after a burst of fqkline requests (HTTP 501, see workspace/analysis/panel/feed).
A cash dividend always moves the back-adjusted factor in the store, so the
nightly step fetches only the stocks whose factor moved since their last scan,
plus a capped number of stocks never scanned (new listings, and the initial
fill). ``backfill`` fills the rest on demand.

Coverage is kept per code as [scanned from, scanned through] in
dividends_scan.json. A reader needs it to tell "paid nothing" from "not looked
at": a stock outside its coverage has an unknown yield, not a zero one.

The window fetched for a moved factor starts LOOKBACK days before the move:
the source's factor can land days after the real ex-date (fix_adjbreaks.py),
and by then the coverage has already moved past that date.

Writes go under the store's write lock (.mdwrite.lock, locklib.sh): update.sh
holds it for the whole run and calls ``update --lock-held``; ``backfill`` takes
it for each flush. Every flush re-reads both files and merges, so a backfill
and a nightly run never drop each other's rows.

Run:
    python3 dividends.py update [--end YYYY-MM-DD] [--lock-held]
    python3 dividends.py backfill [--since 2023-01-01] [--limit N]
    python3 dividends.py status
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import shutil
import sys
import time
import urllib.error
import urllib.request

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import market_data as md  # noqa: E402

EVENTS = os.path.join(md.ROOT, "dividends.parquet")
SCAN = os.path.join(md.ROOT, "dividends_scan.json")
LOCK = os.path.join(md.ROOT, ".mdwrite.lock")
COLUMNS = ["code", "ex_date", "record_date", "dps", "fiscal_year", "content"]

URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,%s,%s,%d,bfq"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
# The yield is a trailing-year sum and the Panorama backtest starts 2024-06-30,
# so its first date needs ex-dates from mid-2023: start at 2023-01-01.
SINCE = os.environ.get("MD_DIV_SINCE", "2023-01-01")
# Unscanned stocks a night: about 15 minutes at the pace below, so the initial
# fill completes in about six nights without a manual run.
NEW_CAP = int(os.environ.get("MD_DIV_NEW_CAP", "1000"))
PACE = float(os.environ.get("MD_DIV_PACE", "0.8"))     # seconds between requests
LOOKBACK = 40                                          # calendar days before a factor move
FLUSH_EVERY = 200
MAX_FAILURES = 5                                       # in a row: the source is refusing us
BACKOFF = (5, 15, 60)
LOCK_WAIT = 900
# A backfill waits out a whole nightly run (about two hours) rather than drop
# what it fetched.
BACKFILL_LOCK_WAIT = 3 * 3600


class FetchError(Exception):
    pass


class Refused(FetchError):
    """The source refused or did not answer (HTTP error, timeout). Only these
    count towards stopping a run: an answer without the stock is that stock's
    problem, and a fixed set of them must not block the stocks after them."""


class LockBusy(Exception):
    pass


# ---------------------------------------------------------------- source
def symbol(code: str) -> str:
    return ("sh" if code[0] in "69" else "sz") + code


def stocks(codes) -> list[str]:
    """Shanghai and Shenzhen A shares: funds and the Beijing exchange are out."""
    return sorted(c for c in codes if c[:2] in ("60", "68", "00", "30"))


def _http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        raise Refused("HTTP %d" % e.code) from e
    except (urllib.error.URLError, OSError) as e:
        raise Refused(str(e)) from e


def parse(code: str, body: bytes) -> list[dict]:
    try:
        doc = json.loads(body)
        node = doc["data"][symbol(code)]
    except (ValueError, KeyError, TypeError) as e:
        raise FetchError("no data for %s" % code) from e
    if doc.get("code") not in (0, None) or not isinstance(node, dict):
        raise FetchError("no data for %s" % code)
    out = []
    for row in node.get("day") or node.get("qfqday") or []:
        if len(row) < 7 or not isinstance(row[6], dict):
            continue
        e = row[6]
        try:
            cash = float(e.get("fh_sh") or 0)
        except (TypeError, ValueError):
            cash = 0.0
        if not cash > 0:
            continue
        out.append({"code": code,
                    "ex_date": str(e.get("cqr") or row[0])[:10],
                    "record_date": str(e.get("djr") or "")[:10],
                    "dps": cash / 10.0,
                    "fiscal_year": str(e.get("nd") or ""),
                    "content": str(e.get("FHcontent") or "")})
    return out


def fetch(code: str, start: str, end: str, get=None) -> list[dict]:
    n = (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days + 10
    return parse(code, (get or _http_get)(URL % (symbol(code), start, end, n)))


# ---------------------------------------------------------------- files
def load() -> pd.DataFrame:
    if not os.path.exists(EVENTS):
        return pd.DataFrame({c: pd.Series(dtype="float64" if c == "dps" else "object")
                             for c in COLUMNS})
    return pd.read_parquet(EVENTS)[COLUMNS]


def load_scan() -> dict:
    if not os.path.exists(SCAN):
        return {}
    with open(SCAN, encoding="utf-8") as f:
        return {c: list(v) for c, v in json.load(f).get("codes", {}).items()}


def _replace(path: str, write) -> None:
    tmp = path + ".tmp"
    write(tmp)
    os.replace(tmp, path)


def _write_scan(codes: dict) -> None:
    def w(p):
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "source": "tencent fqkline bfq",
                       "codes": dict(sorted(codes.items()))}, f, ensure_ascii=False)
    _replace(SCAN, w)


def _write_events(df: pd.DataFrame) -> None:
    df = df[COLUMNS].sort_values(["code", "ex_date"]).reset_index(drop=True)
    _replace(EVENTS, lambda p: df.to_parquet(p, index=False))


def _day(d: str, n: int) -> str:
    return (dt.date.fromisoformat(d) + dt.timedelta(days=n)).isoformat()


def _union(old, s: str, e: str) -> list:
    """Coverage after scanning [s, e]: the union when the ranges touch; with a
    gap between them only one range can be claimed, the later one."""
    if not old:
        return [s, e]
    if s <= _day(old[1], 1) and e >= _day(old[0], -1):
        return [min(old[0], s), max(old[1], e)]
    return list(old) if old[1] >= e else [s, e]


def _merge(results: dict) -> None:
    """results: code -> (start, end, events or None). Events replace the
    code's events inside [start, end]; None only extends coverage (nothing to
    fetch: the factor did not move). Coverage: see _union."""
    if not results:
        return
    ev = load()
    scan = load_scan()
    fetched = {}
    new = []
    for code, (s, e, rows) in results.items():
        if rows is not None:
            fetched[code] = (s, e)
            new.extend(rows)
        old = scan.get(code)
        scan[code] = _union(old, s, e)
    if fetched:
        inside = [c in fetched and fetched[c][0] <= d <= fetched[c][1]
                  for c, d in zip(ev["code"], ev["ex_date"])]
        keep = ev[~pd.Series(inside, index=ev.index, dtype=bool)]
        parts = [f for f in (keep, pd.DataFrame(new, columns=COLUMNS)) if len(f)]
        out = pd.concat(parts, ignore_index=True) if parts else keep
        _write_events(out.drop_duplicates(["code", "ex_date"], keep="last"))
    _write_scan(scan)


# ---------------------------------------------------------------- lock
def _alive(pid: str) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True


def _acquire(who: str, wait: float) -> None:
    waited = 0.0
    while True:
        try:
            os.mkdir(LOCK)
            for k, v in (("pid", os.getpid()), ("who", who),
                         ("at", time.strftime("%F %T"))):
                with open(os.path.join(LOCK, k), "w") as f:
                    f.write("%s\n" % v)
            return
        except FileExistsError:
            try:
                with open(os.path.join(LOCK, "pid")) as f:
                    pid = f.read().strip()
            except OSError:
                pid = ""
            if pid and not _alive(pid):
                print("清理残留写锁（pid %s 已不在）" % pid)
                shutil.rmtree(LOCK, ignore_errors=True)
                continue
            if waited >= wait:
                raise LockBusy("store write lock held (%s)" % pid)
            time.sleep(5)
            waited += 5


def _release() -> None:
    shutil.rmtree(LOCK, ignore_errors=True)


def _locked_merge(results: dict, lock: bool, wait: float, who: str) -> None:
    if not results:
        return
    if not lock:
        _merge(results)
        return
    _acquire(who, wait)
    try:
        _merge(results)
    finally:
        _release()


# ---------------------------------------------------------------- runs
def _sleep(pace: float) -> None:
    if pace > 0:
        time.sleep(pace * (0.75 + random.random() / 2))


def _last_date() -> str | None:
    meta = md._read_meta()
    dr = meta.get("date_range") or []
    return dr[-1] if dr else None


def _moves(scan: dict, codes: list[str], end: str) -> tuple[dict, dict]:
    """Scanned stocks whose factor moved after their scan date, with the date
    of the first move; and the scanned stocks with new bars but no move, with
    their last bar date. Coverage without a fetch only reaches a stock's own
    last bar: a stock whose bars are late (suspended, or missed by tonight's
    pull) must still have its next bars checked for a move."""
    scanned = [c for c in codes if c in scan and scan[c][1] < end]
    if not scanned:
        return {}, {}
    lo = min(scan[c][1] for c in scanned)
    start = str((dt.date.fromisoformat(lo) - dt.timedelta(days=LOOKBACK)).isoformat())
    df = md.load(codes=scanned, start=start, end=end, columns=["code", "date", "factor"],
                 as_datetime=False)
    moved, still = {}, {}
    groups = dict(tuple(df.groupby("code"))) if len(df) else {}
    work = {}
    for c in scanned:
        g = groups.get(c)
        through = scan[c][1]
        if g is None or g.empty:
            continue
        g = g[g["factor"].notna()].sort_values("date")
        before = g[g["date"] <= through]
        after = g[(g["date"] > through) & (g["date"] <= end)]
        if after.empty:
            continue
        work[c] = (before["factor"].iloc[-1] if len(before) else None, after)
    # The reference is the stock's last factor on or before its scan date,
    # however old: after a suspension longer than the window loaded above it
    # lies before that window, and the step on the first new bar is the move.
    far = [c for c, (prev, _) in work.items() if prev is None]
    if far:
        old = md.load(codes=far, end=max(scan[c][1] for c in far),
                      columns=["code", "date", "factor"], as_datetime=False)
        old = old[old["factor"].notna()].sort_values("date")
        for c, g in old.groupby("code"):
            g = g[g["date"] <= scan[c][1]]
            if len(g):
                work[c] = (g["factor"].iloc[-1], work[c][1])
    for c, (prev, after) in work.items():
        f = after["factor"].tolist()
        d = after["date"].tolist()
        if prev is None:          # no earlier bar at all: compare within the new ones
            prev = f[0]
        hit = None
        for i, x in enumerate(f):
            if abs(x - prev) > 1e-9 * max(1.0, abs(prev)):
                hit = d[i]
                break
            prev = x
        if hit is None:
            still[c] = d[-1]
        else:
            moved[c] = hit
    return moved, still


def update(end=None, get=None, pace=PACE, new_cap=NEW_CAP, since=SINCE,
           lock=False, lock_wait=LOCK_WAIT, max_failures=MAX_FAILURES,
           quiet=False) -> dict:
    end = end or _last_date()
    if not end:
        raise SystemExit("store has no bars")
    codes = stocks(md.codes())
    scan = load_scan()
    moved, still = _moves(scan, codes, end)
    unscanned = [c for c in codes if c not in scan]
    # From the earlier of the stock's scan date and LOOKBACK before the move:
    # the window must touch the coverage, or the scan could not move on.
    todo = [(c, min(scan[c][1], _day(moved[c], -LOOKBACK))) for c in sorted(moved)]
    todo += [(c, since) for c in unscanned[:max(new_cap, 0)]]
    results = {c: (scan[c][1], last, None) for c, last in still.items()}
    # update.sh holds the store's write lock meanwhile: a source that refuses
    # or hangs must not keep it for hours (Panorama gives up after 25 minutes).
    failed, n_ev, first, streak, stopped, tried = 0, 0, True, 0, False, 0
    for c, start in todo:
        if streak >= max_failures:
            stopped = True
            break
        if not first:
            _sleep(pace)
        first = False
        tried += 1
        try:
            rows = fetch(c, start, end, get)
            streak = 0
        except FetchError as e:
            failed += 1
            streak += isinstance(e, Refused)
            if not quiet:
                print("   %s: %s" % (c, e))
            continue
        n_ev += len(rows)
        results[c] = (start, end, rows)
    _locked_merge(results, lock, lock_wait, "dividends update")
    out = {"end": end, "moved": len(moved), "fetched": tried - failed, "failed": failed,
           "events": n_ev, "stopped": stopped,
           "unscanned": len([c for c in unscanned if c not in results])}
    if not quiet:
        print("分红：因子变动 %(moved)d 只，取到 %(fetched)d 只（%(events)d 条派现），失败 %(failed)d，"
              "未扫描还剩 %(unscanned)d 只（截至 %(end)s）" % out
              + ("；源端连续失败，本晚提前停" if stopped else ""))
    return out


def backfill(since=SINCE, end=None, get=None, pace=PACE, limit=None,
             max_failures=MAX_FAILURES, backoff=BACKOFF, lock_wait=BACKFILL_LOCK_WAIT,
             quiet=False) -> dict:
    end = end or _last_date()
    if not end:
        raise SystemExit("store has no bars")
    scan = load_scan()
    todo = [c for c in stocks(md.codes()) if c not in scan or scan[c][0] > since]
    if limit is not None:
        left_after = todo[limit:]
        todo = todo[:limit]
    else:
        left_after = []
    buf, done, streak, stopped, first = {}, 0, 0, False, True
    for i, c in enumerate(todo):
        if not first:
            _sleep(pace)
        first = False
        try:
            rows = fetch(c, since, end, get)
            streak = 0
        except FetchError as e:
            if not isinstance(e, Refused):
                if not quiet:
                    print("   %s: %s" % (c, e))
                left_after.append(c)
                continue
            streak += 1
            if not quiet:
                print("   %s: %s（连续失败 %d）" % (c, e, streak))
            if streak >= max_failures:
                stopped = True
                left_after = todo[i:] + left_after
                break
            if backoff:
                time.sleep(backoff[min(streak - 1, len(backoff) - 1)])
            left_after.append(c)
            continue
        buf[c] = (since, end, rows)
        done += 1
        if len(buf) >= FLUSH_EVERY:
            _locked_merge(buf, True, lock_wait, "dividends backfill")
            buf = {}
            if not quiet:
                print("   已写入 %d/%d" % (done, len(todo)))
    _locked_merge(buf, True, lock_wait, "dividends backfill")
    out = {"done": done, "left": len(set(left_after)), "stopped": stopped}
    if not quiet:
        print("分红回补：完成 %(done)d 只，剩 %(left)d 只%(s)s" %
              dict(out, s="（源端连续拒绝，已停）" if stopped else ""))
    return out


def status() -> dict:
    scan = load_scan()
    ev = load()
    codes = stocks(md.codes())
    last = _last_date()
    return {"stocks": len(codes), "scanned": sum(c in scan for c in codes),
            "current": sum(c in scan and scan[c][1] == last for c in codes),
            "events": len(ev), "last_bar": last}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    u = sub.add_parser("update")
    u.add_argument("--end")
    u.add_argument("--lock-held", action="store_true",
                   help="the caller (update.sh) holds the store write lock")
    b = sub.add_parser("backfill")
    b.add_argument("--since", default=SINCE)
    b.add_argument("--end")
    b.add_argument("--limit", type=int)
    sub.add_parser("status")
    a = ap.parse_args(argv)
    if a.cmd == "update":
        out = update(end=a.end, lock=not a.lock_held)
        return 1 if out["failed"] else 0
    if a.cmd == "backfill":
        out = backfill(since=a.since, end=a.end, limit=a.limit)
        return 2 if out["stopped"] else 0
    print(json.dumps(status(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
