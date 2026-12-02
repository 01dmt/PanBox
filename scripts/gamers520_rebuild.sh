#!/bin/bash
# 重建 gamers520 归档的全部产物：合并分片 → SQLite/CSV/Markdown → 浏览页 → 自检。
# 用途：把远程抓回来的 data/gamers520/links/part-*.jsonl 合并进索引时执行一次。
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
PY=python3
echo "== 1/4 合并分片 =="
$PY -u scripts/gamers520_rest.py build || exit 1
echo "== 2/4 重建 SQLite / CSV / Markdown =="
$PY -u scripts/gamers520_index.py || exit 1
echo "== 3/4 重建浏览页 =="
$PY -u scripts/gamers520_viewer.py || exit 1
echo "== 4/4 全链路自检 =="
$PY -u scripts/gamers520_summary.py >/dev/null
$PY -u scripts/gamers520_verify.py
