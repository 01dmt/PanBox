#!/bin/bash
# 监听 data/gamers520/links/ 的变化（远程服务器陆续拉回来的 part-*.jsonl），
# 一有新增就自动重建全套产物，这样边跑边拉也能随时看到覆盖率往上爬。
#
# 用法：scripts/gamers520_watch_links.sh [轮询秒数，默认 60]
# 停止：Ctrl-C 或 kill 本进程
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

INTERVAL="${1:-60}"
LOG="data/gamers520/watch_links.log"
mkdir -p data/gamers520

log() { echo "[$(date '+%F %T')] $*" | tee -a "$LOG"; }

fingerprint() {
  # 文件名 + 大小 + mtime 的摘要，任何新增/改动都会变
  ls -l data/gamers520/links 2>/dev/null | awk '{print $5, $6, $7, $8, $9}' | md5 2>/dev/null \
    || ls -l data/gamers520/links 2>/dev/null | awk '{print $5, $6, $7, $8, $9}' | md5sum | cut -d' ' -f1
}

last=""
log "开始监听 data/gamers520/links/（每 ${INTERVAL}s 检查一次）"
while true; do
  cur=$(fingerprint)
  if [ "$cur" != "$last" ]; then
    if [ -n "$last" ]; then
      log "检测到 links/ 有变化，开始重建"
      if bash scripts/gamers520_rebuild.sh >>"$LOG" 2>&1; then
        log "重建完成：$(grep -oE '覆盖 [0-9]+ 篇（[0-9.]+%）' "$LOG" | tail -1)"
      else
        log "⚠️ 重建失败，见 $LOG"
      fi
    fi
    last="$cur"
  fi
  sleep "$INTERVAL"
done
