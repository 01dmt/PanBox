"""用 Jina Reader（r.jina.ai）作为「干净出口」抓落地页。

被封的是我们自己的出口 IP；r.jina.ai 是第三方抓取服务，从它自己的机房取页面，
所以能拿到 vip/520 的落地页。请求带 `x-return-format: html` 时返回**原始 HTML**，
落地页里的 bdp 卡片（网盘链接 + 提取码）都在，能直接喂给本地解析器。

一次请求拿到一整篇：`/go` 会跟随 JS 跳转，返回的就是最终落地页。
免费额度实测 `x-ratelimit-limit: 20, 20;w=60` → 20 次/分钟。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gamers520_parse import parse_landing_html  # noqa: E402

DATA = ROOT / "data" / "gamers520"
LINKS = DATA / "links"
SHARD = DATA / "shards" / "rest.jsonl"
PWD = DATA / "pwdmap.json"
LOG = DATA / "jina.log"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
POSTID = re.compile(r"postid-(\d+)")


def log(msg: str) -> None:
    line = f"[{time.strftime('%F %T')}] {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def done_ids() -> set[int]:
    out: set[int] = set()
    for f in LINKS.glob("part-*.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                out.add(int(json.loads(line)["id"]))
            except Exception:  # noqa: BLE001
                continue
    return out


def pending_ids() -> list[int]:
    """还没拿到链接的文章，新文章优先。"""
    done = done_ids()
    out: list[int] = []
    for line in SHARD.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("pans"):
            continue
        if rec["id"] in done:
            continue
        out.append(rec["id"])
    out.sort(reverse=True)
    return out


def fetch(pid: int, timeout: int = 90) -> tuple[str, str]:
    url = f"https://r.jina.ai/https://vip.gamers520.com/go?post_id={pid}"
    req = urllib.request.Request(url, headers={"User-Agent": UA, "x-return-format": "html"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace"), r.headers.get("x-ratelimit-remaining", "?")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rate", type=float, default=18.0, help="每分钟请求数（免费额度 20）")
    ap.add_argument("--limit", type=int, default=0, help="本轮最多处理多少篇（0=不限）")
    ap.add_argument("--part-size", type=int, default=25)
    ap.add_argument("--max-fail", type=int, default=25, help="连续失败多少次后退出")
    args = ap.parse_args()
    LINKS.mkdir(parents=True, exist_ok=True)

    todo = pending_ids()
    if args.limit:
        todo = todo[: args.limit]
    log(f"jina: 待抓 {len(todo)} 篇，速率 {args.rate}/分钟，预计 {len(todo)/(args.rate*60):.1f} 小时")
    if not todo:
        log("jina: 没有待抓篇目")
        return 0

    pwdmap = json.loads(PWD.read_text(encoding="utf-8")) if PWD.exists() else {}
    idx = max([int(m.group(1)) for f in LINKS.glob("part-*.jsonl")
               if (m := re.search(r"part-(\d+)\.jsonl", f.name)) and int(m.group(1)) >= 9000] or [9000])
    interval = 60.0 / args.rate
    batch: list[dict] = []
    ok = fail = streak = 0
    started = time.time()

    def flush() -> None:
        nonlocal batch, idx
        if not batch:
            return
        idx += 1
        path = LINKS / f"part-{idx:04d}.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for rec in batch:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        log(f"jina: 落盘 {path.name}（{len(batch)} 篇）")
        batch = []

    for n, pid in enumerate(todo, 1):
        t0 = time.time()
        try:
            html, remaining = fetch(pid)
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 451):
                wait = 65
                log(f"jina: 被限流 HTTP {exc.code}，等待 {wait}s")
                time.sleep(wait)
                continue
            fail += 1
            streak += 1
            log(f"jina: {pid} HTTP {exc.code}")
            time.sleep(interval)
            continue
        except Exception as exc:  # noqa: BLE001
            fail += 1
            streak += 1
            log(f"jina: {pid} 异常 {type(exc).__name__}")
            time.sleep(interval)
            if streak >= args.max_fail:
                log(f"jina: 连续失败 {streak} 次，退出")
                break
            continue
        streak = 0
        m = POSTID.search(html)
        lid = int(m.group(1)) if m else 0
        pans = parse_landing_html(html)
        rec = {
            "id": pid,
            "landing_url": f"https://520.gamers520.com/{lid}.html" if lid else "",
            "pans": pans,
            "source": "landing" if pans else "none",
            "via": "jina",
        }
        if lid and str(lid) in pwdmap:
            rec["file_password"] = pwdmap[str(lid)]
        if not pans:
            rec["error"] = "no_pan_link"
        batch.append(rec)
        ok += 1
        if len(batch) >= args.part_size:
            flush()
        if n % 10 == 0:
            elapse = time.time() - started
            speed = n / elapse * 60
            eta = (len(todo) - n) / max(speed, 0.01) / 60
            log(f"jina: {n}/{len(todo)} 成功 {ok} 失败 {fail} ｜ {speed:.1f} 篇/分 ｜ 预计剩余 {eta:.1f} 小时 ｜ 剩余额度 {remaining}")
        sleep = interval - (time.time() - t0)
        if sleep > 0:
            time.sleep(sleep)
    flush()
    log(f"jina: 结束，成功 {ok} 失败 {fail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
