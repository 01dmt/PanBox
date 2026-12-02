#!/bin/bash
# 导入远程抓取结果并重建索引。
#
# 用法：
#   scripts/gamers520_import_remote.sh ~/Downloads/results.tar.gz
#   scripts/gamers520_import_remote.sh ~/Downloads/out        # 也可以直接给目录
#
# 做三件事：解包/校验 part-*.jsonl → 拷进 data/gamers520/links/ → 重建全套产物并打印覆盖率变化。
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
PY=python3
LINKS_DIR="data/gamers520/links"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

SRC="${1:-}"
[ -z "$SRC" ] && { echo "用法: $0 <results.tar.gz | 目录>"; exit 1; }
[ -e "$SRC" ] || { echo "找不到 $SRC"; exit 1; }

mkdir -p "$LINKS_DIR"

# 展开来源
if [ -d "$SRC" ]; then
  cp -R "$SRC"/. "$TMP"/ 2>/dev/null
else
  tar -xzf "$SRC" -C "$TMP" || { echo "解包失败：$SRC"; exit 1; }
fi

NPARTS=$(find "$TMP" -name 'part-*.jsonl' -type f | wc -l | tr -d ' ')
if [ "$NPARTS" -eq 0 ]; then
  echo "压缩包/目录里没找到 part-*.jsonl"
  find "$TMP" -maxdepth 2 -type f | head -10
  exit 1
fi
echo "找到 ${NPARTS} 个分片文件"

before=$($PY - <<'EOF' 2>/dev/null
import json, pathlib
n = 0
for line in pathlib.Path("data/gamers520/shards/rest.jsonl").read_text(encoding="utf-8").splitlines():
    try:
        r = json.loads(line)
    except Exception:
        continue
    if r.get("pans"):
        n += 1
print(n)
EOF
)
echo "导入前：覆盖 ${before} 篇"

# 逐条校验后合并（按 id 去重，后来的覆盖先前的）
$PY - "$TMP" "$LINKS_DIR" <<'EOF'
import json, pathlib, sys
src, dst = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
merged: dict[int, dict] = {}
bad = 0
for f in sorted(src.rglob("part-*.jsonl")):
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            pid = int(rec["id"])
        except Exception:
            bad += 1
            continue
        pans = rec.get("pans") or []
        if not isinstance(pans, list):
            bad += 1
            continue
        merged[pid] = {
            "id": pid,
            "pans": [p for p in pans if isinstance(p, dict) and p.get("url")],
            "landing_url": rec.get("landing_url") or "",
            "file_password": rec.get("file_password") or "",
            "source": rec.get("source") or ("landing" if pans else "landing_empty"),
            **({"error": rec["error"]} if rec.get("error") else {}),
        }
out = dst / "part-9000.jsonl"
with out.open("w", encoding="utf-8") as fh:
    for pid in sorted(merged):
        fh.write(json.dumps(merged[pid], ensure_ascii=False) + "\n")
withpan = sum(1 for r in merged.values() if r["pans"])
print(f"校验：有效 {len(merged)} 条（其中有链接 {withpan} 条），损坏 {bad} 行 -> {out}")
EOF

echo "== 重建 =="
bash scripts/gamers520_rebuild.sh 2>&1 | grep -viE "notopenssl|warnings.warn" | grep -E "覆盖|待补|✅|❌" | tail -4
