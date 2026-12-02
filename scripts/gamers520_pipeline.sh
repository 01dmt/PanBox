#!/usr/bin/env bash
# gamers520 后台流水线：镜像捡映射 + Jina 抓落地页 + 定期重建 + 源站窄窗口主管
# 用法：bash scripts/gamers520_pipeline.sh start|stop|status
set -uo pipefail
cd "$(dirname "$0")/.."
PIDDIR=data/gamers520/pids
mkdir -p "$PIDDIR"

start_one() {  # name command...
  local name=$1; shift
  if [ -f "$PIDDIR/$name.pid" ] && kill -0 "$(cat "$PIDDIR/$name.pid")" 2>/dev/null; then
    echo "  $name 已在运行（pid $(cat "$PIDDIR/$name.pid")）"
    return
  fi
  nohup "$@" >>"data/gamers520/$name.log" 2>&1 &
  echo $! >"$PIDDIR/$name.pid"
  echo "  $name 启动（pid $!）"
}

stop_one() {
  local name=$1
  if [ -f "$PIDDIR/$name.pid" ]; then
    local pid; pid=$(cat "$PIDDIR/$name.pid")
    pkill -P "$pid" 2>/dev/null
    kill -9 "$pid" 2>/dev/null
    rm -f "$PIDDIR/$name.pid"
    echo "  $name 已停止"
  fi
}

case "${1:-status}" in
  start)
    echo "启动流水线："
    start_one mirror_go  bash -c 'while true; do WORKERS=8 python3 -u scripts/gamers520_mirror_go.py 0.05; sleep 1800; done'
    # 一个进程串行跑：先消化积压映射，再抓新落地页——两者共用一个 20 次/分钟的额度
    start_one jina       bash -c 'while true; do python3 -u scripts/gamers520_jina_land.py --rate 18 --limit 60; python3 -u scripts/gamers520_jina_prefetch.py 15 60; sleep 30; done'
    # Internet Archive 快照捞映射：IA 挂了就每 20 分钟重试一次
    start_one wayback    bash -c 'while true; do python3 -u scripts/gamers520_wayback.py; sleep 3600; done'
    start_one rebuild    bash -c 'while true; do sleep 600; bash scripts/gamers520_rebuild.sh; done'
    start_one supervise  bash scripts/gamers520_supervise.sh
    ;;
  stop)
    echo "停止流水线："
    for n in supervise rebuild wayback jina jina_land prefetch mirror_go; do stop_one "$n"; done
    ;;
  status)
    for n in mirror_go jina wayback rebuild supervise; do
      if [ -f "$PIDDIR/$n.pid" ] && kill -0 "$(cat "$PIDDIR/$n.pid")" 2>/dev/null; then
        echo "  $n 运行中（pid $(cat "$PIDDIR/$n.pid")）"
      else
        echo "  $n 未运行"
      fi
    done
    ;;
esac
