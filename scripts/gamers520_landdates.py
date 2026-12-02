"""通过 Jina 拉取落地站 REST 的「落地页 id + 日期」，用于把落地页对齐到 vip 文章。

落地页是插件在文章发布后几小时内自动生成的，两边时间都单调，
因此可以用「日期 + 顺序」做序列对齐，反推「文章 → 落地页」映射，
从而绕开必须逐篇请求 vip `/go` 的限制。
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "gamers520"
OUT = DATA / "landdates.json"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
URL = ("https://r.jina.ai/https://520.gamers520.com/wp-json/wp/v2/posts"
       "?per_page=100&page={page}&orderby=id&order=desc&_fields=id,date")


def main() -> int:
    pages = int(sys.argv[1]) if len(sys.argv) > 1 else 170
    data = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    start = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    for page in range(start, pages + 1):
        if str(page) in data:
            continue
        try:
            req = urllib.request.Request(URL.format(page=page), headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=120) as r:
                txt = r.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001
            print(f"page {page}: 异常 {type(exc).__name__}", flush=True)
            time.sleep(20)
            continue
        m = re.search(r"(\[\s*\{.*?\}\s*\])", txt, re.S)
        if not m:
            print(f"page {page}: 没有 JSON（可能到头了）len={len(txt)}", flush=True)
            break
        try:
            rows = json.loads(m.group(1))
        except json.JSONDecodeError:
            print(f"page {page}: JSON 解析失败", flush=True)
            time.sleep(10)
            continue
        if not rows:
            print(f"page {page}: 空页，结束", flush=True)
            break
        data[str(page)] = [[r["id"], r["date"]] for r in rows]
        OUT.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        print(f"page {page}: +{len(rows)} 条（累计 {sum(len(v) for v in data.values())}）", flush=True)
        time.sleep(3.2)
    total = sum(len(v) for v in data.values())
    print(f"完成：{len(data)} 页 / {total} 条 → {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
