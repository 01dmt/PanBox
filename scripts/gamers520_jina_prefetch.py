"""把全部落地页内容先抓下来存成「落地页 → 网盘链接」字典（保险 + 加速用）。

为什么值得做：
- Jina 的 20 次/分钟额度平时只用掉 2 次（映射供给慢），空着也是空着；
- 落地站共 16,274 篇落地页，抓完就是一份**不依赖映射**的完整网盘链接库；
- 之后任何渠道拿到的「文章→落地页」映射都能**零请求**直接翻译成链接，
  哪怕源站彻底挂掉，这批数据也还在。

存到 `data/gamers520/landing_pans.jsonl`：{landing_id, file_password, pans}
"""
from __future__ import annotations

import json
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gamers520_parse import parse_landing_html  # noqa: E402

DATA = ROOT / "data" / "gamers520"
OUT = DATA / "landing_pans.jsonl"
PWD = DATA / "pwdmap.json"
LANDDATES = DATA / "landdates.json"
LOG = DATA / "jina_prefetch.log"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def log(msg: str) -> None:
    line = f"[{time.strftime('%F %T')}] {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def done() -> set[int]:
    out: set[int] = set()
    if OUT.exists():
        for line in OUT.read_text(encoding="utf-8").splitlines():
            try:
                out.add(int(json.loads(line)["landing_id"]))
            except Exception:  # noqa: BLE001
                continue
    return out


def all_landings() -> list[int]:
    ids: set[int] = set()
    if LANDDATES.exists():
        raw = json.loads(LANDDATES.read_text(encoding="utf-8"))
        for items in raw.values():
            for row in items:
                ids.add(int(row[0]))
    if PWD.exists():
        ids.update(int(k) for k in json.loads(PWD.read_text(encoding="utf-8")))
    return sorted(ids, reverse=True)


def main() -> int:
    socket.setdefaulttimeout(30)
    rate = float(sys.argv[1]) if len(sys.argv) > 1 else 12.0
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    ids = all_landings()
    have = done()
    todo = [i for i in ids if i not in have]
    if limit:
        todo = todo[:limit]
    pwd = json.loads(PWD.read_text(encoding="utf-8")) if PWD.exists() else {}
    log(f"prefetch: 落地页 {len(ids)} 篇，已完成 {len(have)}，待抓 {len(todo)}，速率 {rate}/分钟")
    interval = 60.0 / rate
    ok = fail = 0
    for n, lid in enumerate(todo, 1):
        t0 = time.time()
        req = urllib.request.Request(f"https://r.jina.ai/https://520.gamers520.com/{lid}.html",
                                     headers={"User-Agent": UA, "x-return-format": "html"})
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                html = r.read().decode("utf-8", "replace")
                left = r.headers.get("x-ratelimit-remaining", "?")
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 451):
                log(f"prefetch: 限流 {exc.code}，休息 60s")
                time.sleep(60)
                continue
            fail += 1
            log(f"prefetch: {lid} HTTP {exc.code}")
            time.sleep(interval)
            continue
        except Exception as exc:  # noqa: BLE001
            fail += 1
            log(f"prefetch: {lid} 异常 {type(exc).__name__}")
            time.sleep(interval)
            continue
        pans = parse_landing_html(html) if len(html) > 2000 else []
        rec = {"landing_id": lid, "file_password": pwd.get(str(lid), ""), "pans": pans}
        with OUT.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        ok += 1
        if n % 25 == 0:
            speed = n / (time.time() - t0 + 1e-9)
            log(f"prefetch: {n}/{len(todo)} 成功 {ok} 失败 {fail} ｜ 额度剩 {left} ｜ 本次 {speed:.2f}/s")
        sleep = interval - (time.time() - t0)
        if sleep > 0:
            time.sleep(sleep)
    log(f"prefetch: 结束，成功 {ok} 失败 {fail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
