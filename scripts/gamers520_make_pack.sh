#!/bin/bash
# 重新生成远程抓取包（data/gamers520/openclaw/ + gamers520-openclaw.tar.gz）。
#
# 什么时候用：站点新增文章后、或上一批远程结果已合并、想再跑一轮剩余篇目时。
# 会按当前 data/gamers520/shards/rest.jsonl 重新算「还没网盘链接」的篇目（新文章优先），
# 并排除已经确认「站点没有落地页」的篇目（error=no_landing）。
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
PY=python3
PACK="data/gamers520/openclaw"

mkdir -p "$PACK"

$PY - <<'EOF'
import json, pathlib, shutil
pack = pathlib.Path("data/gamers520/openclaw")
pending, no_landing, pwd = [], 0, {}
for line in pathlib.Path("data/gamers520/shards/rest.jsonl").read_text(encoding="utf-8").splitlines():
    try:
        r = json.loads(line)
    except Exception:
        continue
    if r.get("pans"):
        continue
    if r.get("error") in ("no_landing",):
        no_landing += 1
        continue
    pending.append(int(r["id"]))
pending.sort(reverse=True)
with (pack / "pending.jsonl").open("w", encoding="utf-8") as fh:
    for pid in pending:
        fh.write(json.dumps({"id": pid}, ensure_ascii=False) + "\n")

for f in sorted(pathlib.Path("data/gamers520/rest/pan").glob("page-*.json")):
    for p in json.loads(f.read_text(encoding="utf-8")):
        title = (p.get("title") or {}).get("rendered", "").strip()
        if title:
            pwd[str(p["id"])] = title
(pack / "pwdmap.json").write_text(json.dumps(pwd, ensure_ascii=False), encoding="utf-8")

shutil.copy("scripts/gamers520_parse.py", pack / "gamers520_parse.py")
(pack / "out").mkdir(exist_ok=True)
if not (pack / "out" / ".keep").exists():
    (pack / "out" / ".keep").write_text("")
print(f"待抓 {len(pending)} 篇 ｜ 已确认无落地页 {no_landing} 篇 ｜ 密码表 {len(pwd)} 条")
EOF

rm -rf /tmp/pkg && mkdir -p /tmp/pkg/gamers520-openclaw
cp -R "$PACK"/. /tmp/pkg/gamers520-openclaw/
rm -f /tmp/pkg/gamers520-openclaw/out/*.jsonl 2>/dev/null
tar -czf data/gamers520/gamers520-openclaw.tar.gz -C /tmp/pkg gamers520-openclaw
echo "重新打包：data/gamers520/gamers520-openclaw.tar.gz（$(du -h data/gamers520/gamers520-openclaw.tar.gz | cut -f1)）"
