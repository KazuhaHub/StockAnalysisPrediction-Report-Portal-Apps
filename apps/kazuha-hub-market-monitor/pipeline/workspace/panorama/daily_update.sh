#!/usr/bin/env bash
# Panorama 日更：行情库就绪 → 主数据集 → 因子与估值 → 快照 → 对比 → 导出 → 构建
# 用法：
#   ./daily_update.sh                 # 用本地行情库最后一根 K 线
#   PANORAMA_ASOF=2026-11-12 ./daily_update.sh   # 指定日期（回补/复现）
set -euo pipefail

cd "$(dirname "$0")"

# 解释器：优先用 PY 环境变量；否则按「本机 CommandLineTools → PATH 里的 python3」探测。
# 服务器上没有 /Library/Developer/...，靠这一层兜住，不改任何计算脚本。
if [[ -z "${PY:-}" ]]; then
  for _c in /Library/Developer/CommandLineTools/usr/bin/python3 python3; do
    if [[ -x "$_c" ]] || command -v "$_c" >/dev/null 2>&1; then PY="$_c"; break; fi
  done
fi
[[ -n "${PY:-}" ]] || { echo "❌ 找不到 python3，请先 pip install -r requirements.txt"; exit 1; }
PY=$(command -v "$PY" || echo "$PY")

OUT="out"
mkdir -p "$OUT" shots

# 行情库位置：脚本内部读 ~/MarketData，服务器上用软链或 MARKET_DATA_DIR 对齐。
MDIR="${MARKET_DATA_DIR:-$HOME/MarketData}"

ts() { date +%H:%M:%S; }

# ---------- 0 数据新鲜度闸门 ----------
# ASOF 是从本地 K 线推导的，「ASOF == 最后一根 K 线」是同义反复，挡不住
# 「今天是交易日但昨晚行情库更新失败」——那晚会拿旧数据算出一份看起来全新的报告。
# 所以向服务端要交易日历做真校验；显式指定 PANORAMA_ASOF（回补历史）时跳过。
# ---------- 0.0 等行情库写完 ----------
# update.sh（21:00 主跑 + 23:30 兜底）与补票 ingest 都会重写 bars/ 与 meta.json。
# 分区是 os.replace 原子替换，读不到半个 parquet；但会读到「一部分票有今日 bar、
# 一部分还没有」的混合截面——动量/波动因子当场错位，而报告看起来一切正常。
# 所以先等写锁放开再取 ASOF：ASOF 本身也是从库里推出来的，得等它定下来。
WL="$MDIR/.mdwrite.lock"
waited=0
while [[ -d "$WL" ]] && (( waited < 1500 )); do
  holder=$(cat "$WL/who" 2>/dev/null || echo "?")
  if (( waited % 60 == 0 )); then
    echo "[$(ts)] 行情库正在写入（${holder}），已等 ${waited}s"
  fi
  sleep 15
  waited=$((waited + 15))
done
if [[ -d "$WL" ]]; then
  echo "❌ 行情库写入超过 25 分钟未结束（$(cat "$WL/who" 2>/dev/null || echo '?')），拒绝在混合截面上出报告。"
  exit 4
fi

ASOF=$($PY -c "from asof import asof_iso; print(asof_iso())")
if [[ -z "${PANORAMA_ASOF:-}" ]]; then
  set +e
  FRESH=$($PY check_freshness.py 2>&1 | tail -1)
  FRESH_RC=$?
  set -e
  echo "[$(ts)] 新鲜度：${FRESH}"
  if [[ "$FRESH" == STALE* ]]; then
    echo "❌ 行情库不是最新的（${FRESH}）。先跑行情库 update，本次拒绝发布。"
    exit 2
  fi
else
  echo "[$(ts)] 回补模式 PANORAMA_ASOF=${ASOF}，跳过新鲜度校验"
fi
echo "[$(ts)] ASOF=$ASOF"

# ---------- 1 计算链 ----------
run() {
  local name=$1; shift
  echo "[$(ts)] $name"
  "$@" > "$OUT/last_${name}.log" 2>&1 || { echo "❌ $name 失败，日志：$OUT/last_${name}.log"; tail -20 "$OUT/last_${name}.log"; exit 3; }
}

# export_site reads these when they exist, with no date check: a step that
# skips (backtest writes no frames without a qualifying date) or soft-fails
# (timing without a source) would republish an earlier run's result under
# today's date. Remove them so a missing step shows as missing.
rm -f data/backtest.json data/bt_frames.parquet data/exec.json data/sensitivity.json data/timing.json

# Dividend events feed the PIT dividend yield and DDM. In the market-monitor
# app they live next to the bars (MarketData/dividends.py, filled from
# Tencent's kline by the marketdata job), with a per-stock scan range; a stock
# outside its range has an unknown yield. The package's eastmoney refresh
# (fetch_dividends.py) is not used; data/dividends.csv is read only when the
# store has no dividend table.
if [[ -f "$MDIR/dividends_scan.json" ]]; then
  echo "[$(ts)] dividends: store ($MDIR/dividends.parquet)"
elif [[ -f data/dividends.csv ]]; then
  echo "[$(ts)] dividends.csv: $(($(wc -l < data/dividends.csv) - 1)) events (seeded, not refreshed)"
else
  echo "[$(ts)] ⚠ no dividend events: dividend yields unknown, no dividend ranking or DDM"
fi

run master     $PY build_master.py
run compute    $PY compute.py
# 权重敏感性：每次 ±30% 扰动重算 Top100，验证「榜单是不是权重拍出来的」。<1 秒，排在 export 前。
run sensitivity $PY sensitivity.py
# health 必须排在 export 前面：体检结果（IC / 分层）会写进 data/health.json，
# export 直接把它塞进 payload。漏掉这一步，页面上的因子体检会一直是旧数。
run health     $PY health.py
# 回测层：策略分/共振/模板/upside 的历史检验。必须排在 export 前，结果进 payload。
run backtest   $PY backtest.py
# 可执行性层：回测回答「有没有信息量」，这层回答「账户里买不买得到」。依赖 backtest 的
# 逐日截面与 compute 的当日 payload，所以必须排在两者之后、export 之前。
run exec       $PY exec_sim.py
# timing 必须排在 snapshot 前面：快照要把当日刻度一起存下来，否则回看时这栏是空的。
# --soft 是硬要求：它依赖 akshare（本链唯一外网依赖），硬失败会带走整份报告。
run timing     $PY timing.py --soft
run snapshot   $PY snapshot.py
run diff       $PY diff.py
run export     $PY export_site.py

# ---------- 2 构建 ----------
TAG=${ASOF//-/}
TARGET="$OUT/Panorama_${TAG}.html"
# MM_NO_HTML (set by the market-monitor app): data only, skip the HTML page.
if [ "${MM_NO_HTML:-}" != "1" ]; then
# 构建器：包内自带 tools/build_report.py；本机没带则回落到 skill 目录。
if [[ -x "${BUILD_REPORT:-}" ]]; then BR="$BUILD_REPORT"
elif [[ -f tools/build_report.py ]]; then BR="tools/build_report.py"
else BR="$HOME/.workbuddy/skills/html-report/scripts/build_report.py"; fi
echo "[$(ts)] build → $TARGET"
"$PY" "$BR" site/index.src.html "$TARGET" > "$OUT/last_build.log" 2>&1 \
  || { echo "❌ 构建失败"; tail -20 "$OUT/last_build.log"; exit 4; }
cp -f "$TARGET" "Panorama_全策略选股与十法估值.html"
# 静态服务器直接吃 out/index.html，不用改 nginx 配置里的文件名。
cp -f "$TARGET" "$OUT/index.html"
else
echo "[$(ts)] build skipped (MM_NO_HTML)"
fi

# ---------- 3 摘要 ----------
$PY summary.py
echo "[$(ts)] ✅ 完成：$TARGET"
