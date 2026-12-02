"""用 Jina Reader 直接抓「落地页」内容（520.gamers520.com/<id>.html）。

已实测：vip 的 /go 对 Jina 的机房 IP 返回空响应，但 **520 的落地页可以正常取到**
（40KB 左右，含 bdp 卡片、网盘链接、提取码）。

所以流程是：
  1. `gamers520_mirror_go.py` 从 Cloudflare 镜像白捡「文章 → 落地页」映射；
  2. 本脚本按映射逐篇抓落地页，解析出网盘链接；
  3. `gamers520_rebuild.sh` 合并进索引。

免费额度实测 20 次/分钟（响应头 x-ratelimit-limit）。
"""
from __future__ import annotations

import argparse
import json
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
MAP = DATA / "landmap_mirror.jsonl"
PWD = DATA / "pwdmap.json"
LOG = DATA / "jina_land.log"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rate", type=float, default=18.0, help="每分钟请求数（免费额度 20）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--part-size", type=int, default=20)
    ap.add_argument("--max-fail", type=int, default=20)
    args = ap.parse_args()
    LINKS.mkdir(parents=True, exist_ok=True)

    pairs: dict[int, int] = {}
    # 自抓的 landing_map（源站窗口里用 /go 换来的）+ 镜像捡的
    for f in (DATA / "landing_map").glob("part-*.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                m = re.search(r"/(\d+)\.html", rec.get("landing") or "")
                if m:
                    pairs[int(rec["id"])] = int(m.group(1))
            except Exception:  # noqa: BLE001
                continue
    if MAP.exists():
        for line in MAP.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                pairs[int(rec["post_id"])] = int(rec["landing_id"])
            except Exception:  # noqa: BLE001
                continue
    done = done_ids()
    todo = [(p, l) for p, l in sorted(pairs.items(), reverse=True) if p not in done]
    if args.limit:
        todo = todo[: args.limit]
    log(f"jina_land: 映射 {len(pairs)} 条，待抓 {len(todo)} 篇，速率 {args.rate}/分钟，"
        f"预计 {len(todo)/(args.rate*60):.1f} 小时")
    if not todo:
        return 0

    pwdmap = json.loads(PWD.read_text(encoding="utf-8")) if PWD.exists() else {}
    # 预抓库：命中就不必再请求 Jina
    store: dict[int, list[dict]] = {}
    pre = DATA / "landing_pans.jsonl"
    if pre.exists():
        for line in pre.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                store[int(rec["landing_id"])] = rec.get("pans") or []
            except Exception:  # noqa: BLE001
                continue
        log(f"jina_land: 预抓库已载入 {len(store)} 篇落地页")
    idx = max([int(m.group(1)) for f in LINKS.glob("part-*.jsonl")
               if (m := re.search(r"part-(\d+)\.jsonl", f.name)) and int(m.group(1)) >= 9000] or [9000])
    interval = 60.0 / args.rate
    batch: list[dict] = []
    cache: dict[int, list[dict]] = {}
    ok = fail = streak = 0
    started = time.time()
    remaining = "?"

    def flush() -> None:
        nonlocal batch, idx
        if not batch:
            return
        idx += 1
        with (LINKS / f"part-{idx:04d}.jsonl").open("w", encoding="utf-8") as fh:
            for rec in batch:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        log(f"jina_land: 落盘 part-{idx:04d}.jsonl（{len(batch)} 篇）")
        batch = []

    for n, (pid, lid) in enumerate(todo, 1):
        t0 = time.time()
        if lid in cache:
            pans = cache[lid]
        elif lid in store:
            pans = store[lid]
        else:
            url = f"https://r.jina.ai/https://520.gamers520.com/{lid}.html"
            req = urllib.request.Request(url, headers={"User-Agent": UA, "x-return-format": "html"})
            try:
                with urllib.request.urlopen(req, timeout=90) as r:
                    html = r.read().decode("utf-8", "replace")
                    remaining = r.headers.get("x-ratelimit-remaining", "?")
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 451):
                    log(f"jina_land: 限流 HTTP {exc.code}，等 65s")
                    time.sleep(65)
                    continue
                fail += 1
                streak += 1
                log(f"jina_land: {pid}→{lid} HTTP {exc.code}")
                time.sleep(interval)
                if streak >= args.max_fail:
                    log("jina_land: 连续失败过多，退出")
                    break
                continue
            except Exception as exc:  # noqa: BLE001
                fail += 1
                streak += 1
                log(f"jina_land: {pid}→{lid} 异常 {type(exc).__name__}")
                time.sleep(interval)
                if streak >= args.max_fail:
                    log("jina_land: 连续失败过多，退出")
                    break
                continue
            streak = 0
            pans = parse_landing_html(html) if len(html) > 2000 else []
            if pans:
                cache[lid] = pans
        rec = {
            "id": pid,
            "landing_url": f"https://520.gamers520.com/{lid}.html",
            "pans": pans,
            "source": "landing" if pans else "none",
            "via": "jina_land",
        }
        if str(lid) in pwdmap:
            rec["file_password"] = pwdmap[str(lid)]
        if not pans:
            rec["error"] = "no_pan_link"
        batch.append(rec)
        ok += 1
        if len(batch) >= args.part_size:
            flush()
        if n % 20 == 0:
            speed = n / (time.time() - started) * 60
            eta = (len(todo) - n) / max(speed, 0.01) / 60
            log(f"jina_land: {n}/{len(todo)} 成功 {ok} 失败 {fail} ｜ {speed:.1f} 篇/分 ｜ "
                f"剩余约 {eta:.1f} 小时 ｜ 额度剩 {remaining}")
        sleep = interval - (time.time() - t0)
        if sleep > 0:
            time.sleep(sleep)
    flush()
    log(f"jina_land: 结束，成功 {ok} 失败 {fail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
