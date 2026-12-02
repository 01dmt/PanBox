#!/bin/bash
# gamers520 逐篇链接解析的无人值守监督器（v2）。
#
# 站点会按出口 IP 做 WAF 封禁（实测可持续数小时），本脚本的做法是：
#   1) 先探测是否可访问：直连源站（DNS 钉扎）优先，其次本机代理链路；两种都被封就等；
#   2) 解封后用保守并发/速率跑一轮 links（脚本自身断点续跑，失败篇目不落盘）；
#   3) 每轮结束重建全部产物（build → index → viewer → verify），随时可交付；
#   4) 仍有缺口就继续等解封重试；只有在**真的跑过一轮却毫无进展**时才判定该收尾停止。
#
# 用法：scripts/gamers520_supervise.sh [workers] [rate]
#   默认 2 并发 / 3 req/s。被封过一次就不要再往上调。
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
# 退出时别把子进程丢成孤儿
cleanup() { pkill -P $$ 2>/dev/null; pkill -f "scripts/gamers520_rest.py" 2>/dev/null; }
trap cleanup EXIT INT TERM

# 单实例锁：避免多个监督器同时探测/抓取（2026-11-16 发现 pkill 未杀掉旧实例导致双跑）
LOCKFILE="data/gamers520/supervise.pid"
mkdir -p data/gamers520
if [ -f "$LOCKFILE" ]; then
  OLD=$(cat "$LOCKFILE" 2>/dev/null)
  if [ -n "$OLD" ] && kill -0 "$OLD" 2>/dev/null && [ "$OLD" != "$$" ]; then
    echo "已有监督器在跑（PID ${OLD}），本实例退出" >&2
    exit 0
  fi
fi
echo $$ > "$LOCKFILE"
trap 'rm -f "$LOCKFILE"' EXIT

# CLEAN_ORPHANS：清掉上一次残留的抓取子进程。孤儿进程会一直重试，
# 既白耗流量，又可能让站点封禁一直被续期（2026-11-16 发现两个跑了 17~21 小时的残留进程）。
pkill -f "scripts/gamers520_rest.py links" 2>/dev/null && sleep 1

WORKERS="${1:-2}"
RATE="${2:-3}"
LOG="data/gamers520/supervise.log"
PY=python3
mkdir -p data/gamers520

log() { echo "[$(date '+%F %T')] $*" | tee -a "$LOG"; }

remaining() {
  $PY - <<'EOF' 2>/dev/null
import json, pathlib
p = pathlib.Path("data/gamers520/shards/rest.jsonl")
if not p.exists():
    print(22632); raise SystemExit
n = 0
for line in p.read_text(encoding="utf-8").splitlines():
    try:
        r = json.loads(line)
    except Exception:
        continue
    if not r.get("pans") and r.get("error") != "no_landing":
        n += 1   # 站点已确认没有落地页的不再计入待补
print(n)
EOF
}

# 探测可用通路：返回 0 表示可用，置全局 MODE_FLAG 为对应参数
MODE_FLAG=""
probe_modes() {
  if $PY -u scripts/gamers520_rest.py probe >>"$LOG" 2>&1; then
    MODE_FLAG=""; return 0
  fi
  if $PY -u scripts/gamers520_rest.py probe --no-pin >>"$LOG" 2>&1; then
    MODE_FLAG="--no-pin"; return 0
  fi
  return 1
}

rebuild() {
  $PY -u scripts/gamers520_rest.py build >>"$LOG" 2>&1
  $PY -u scripts/gamers520_index.py >>"$LOG" 2>&1
  $PY -u scripts/gamers520_viewer.py >>"$LOG" 2>&1
  $PY -u scripts/gamers520_verify.py --quiet >>"$LOG" 2>&1 || log "⚠️ verify 有不合格项，见日志"
}

prev_left=""
stall=0
quick=0
for round in $(seq 1 500); do
  left=$(remaining)
  log "===== 第 ${round} 轮 ｜ 仍缺网盘链接 ${left} 篇 ====="
  if [ "$left" -le 0 ] 2>/dev/null; then
    log "全部文章已带网盘链接，收尾"
    break
  fi

  if ! probe_modes; then
    # 探测本身就是「再次违规」：2026-11-16 实测每 2 分钟探一次会让封禁一直续期。
    # 改成每小时只探一次（一天 24 次、48 个请求），给站点足够安静时间自我解除。
    # 探测间隔指数退避：1h → 2h → 4h → 8h → 12h 封顶。
    # 理由：30+ 小时每小时探一次，一次窗口都没撞上，更像是「探测在给封禁续期」。
    # 越探越久地安静下去，把机会留给真正解封的那一刻。
    blocked_rounds=$((${blocked_rounds:-0} + 1))
    wait_s=$((3600 * (1 << (blocked_rounds - 1))))
    [ "$wait_s" -gt 43200 ] && wait_s=43200
    log "两种通路都被拦截（第 ${blocked_rounds} 次连续被挡），${wait_s}s 后再探（指数退避，安静优先）"
    unblocked=0
    for _ in $(seq 1 48); do          # 最长等待 48 小时
      sleep "$wait_s"
      if probe_modes; then
        log "已解封（模式: ${MODE_FLAG:-直连源站}），继续抓取"
        unblocked=1
        blocked_rounds=0
        break
      fi
    done
    [ "$unblocked" -eq 0 ] && log "等待 48 小时仍未解封，退出"
    [ "$unblocked" -eq 0 ] && break
  fi

  log "开始抓取：workers=${WORKERS} rate=${RATE} 模式=${MODE_FLAG:-直连源站}"
  # 只花 1 次请求的高价值探测：落地站 REST 是否暴露源文章 id（暴露则能省掉 1.7 万次 /go）
  if [ ! -f data/gamers520/meta_probe.json ]; then
    $PY -u scripts/gamers520_meta_probe.py $MODE_FLAG >>"$LOG" 2>&1 || true
  fi
  # 窗口大小自适应：
  #   小窗口（上一轮被熔断）→ 直接两跳，每 2 次请求换 1 篇，产出确定性最高；
  #   大窗口（上一轮全程没被拦）→ 先投资 landbulk，164 次请求换之后每篇省一跳。
  bulk_pages=$(cat data/gamers520/landing_bulk/pages.done 2>/dev/null | wc -w | tr -d ' ')
  [ -z "$bulk_pages" ] && bulk_pages=0
  headroom=$(cat data/gamers520/headroom 2>/dev/null || echo 0)
  if [ "$headroom" = "1" ] && [ "$bulk_pages" -lt 170 ]; then
    log "landbulk: 窗口宽裕，批量抓落地页内容（已完成 ${bulk_pages} 页 / 约 164 页）"
    $PY -u scripts/gamers520_rest.py landbulk --limit 60 --rate "$RATE" $MODE_FLAG >>"$LOG" 2>&1 || true
  fi

  # 源站窗口很窄（实测每次放行 ~7 次请求），先把额度全砸在 `/go` 一跳上：
  # 1 次请求换 1 条「文章→落地页」映射，落地页内容交给 Jina 去抓（不被封）。
  go_out=$($PY -u scripts/gamers520_go_map.py --limit 60 --rate "$RATE" $MODE_FLAG 2>&1)
  printf '%s\n' "$go_out" >>"$LOG"
  printf '%s' "$go_out" | grep -q "哨兵未放行" && log "go_map: 本窗口已封，跳过后续"

  # 每轮限量，让轮次短一点、更快回到探测，抓住源站短暂放行的窗口
  links_out=$($PY -u scripts/gamers520_rest.py links --workers "$WORKERS" --rate "$RATE" --limit 600 $MODE_FLAG 2>&1)
  rc=$?
  printf '%s\n' "$links_out" >>"$LOG"
  rebuild
  now_left=$(remaining)
  log "本轮结束 rc=${rc}，本轮补上 $((left - now_left)) 篇，剩余缺失 ${now_left} 篇"

  # 只有「真正跑过却毫无新增」才算停滞；被封/熔断导致的 0 进展不计入
  tripped=0
  printf '%s' "$links_out" | grep -q "提前结束本轮" && tripped=1
  if [ "$now_left" -ge "$left" ] && [ "$tripped" -eq 0 ]; then
    stall=$((stall + 1))
    log "本轮无进展（stall=${stall}/3）"
    if [ "$stall" -ge 12 ]; then
      log "连续 ${stall} 轮实际抓取无新增，剩余 ${now_left} 篇多为站点已下架/无网盘分享，停止重试"
      break
    fi
  else
    stall=0
  fi

  # 自适应速率：被熔断就退档，顺畅且量大就小步提档
  got=$((left - now_left))
  if [ "$tripped" -eq 1 ]; then
    echo 0 > data/gamers520/headroom
    new_rate=$($PY -c "print(max(2.0, round(${RATE} - 2.0, 1)))")
    RATE="$new_rate"
    if [ "$got" -eq 0 ]; then
      quick=$((quick + 1))
    else
      quick=0
    fi
    cool=$((3600 * (1 + quick)))
    [ "$cool" -gt 21600 ] && cool=21600
    log "本轮被限流熔断（连续 ${quick} 次零产出），冷却 ${cool}s 后再试"
    sleep "$cool"
  elif [ "$got" -gt 0 ]; then
    echo 1 > data/gamers520/headroom
  fi
  if [ "$tripped" -eq 0 ] && [ "$got" -gt 300 ]; then
    new_rate=$($PY -c "print(min(12.0, round(${RATE} + 1.0, 1)))")
    if [ "$new_rate" != "$RATE" ]; then
      log "本轮顺畅补上 ${got} 篇，速率 ${RATE} → ${new_rate} req/s"
      RATE="$new_rate"
    fi
  fi

  if [ "$rc" -ne 0 ] && [ "$tripped" -eq 0 ]; then
    log "本轮异常退出（rc=${rc}），冷却 180s 后重试"
    sleep 180
  fi
done

rebuild
log "监督器结束，当前仍缺 $(remaining) 篇"
