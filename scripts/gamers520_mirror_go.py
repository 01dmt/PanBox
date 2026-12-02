"""从 Cloudflare 缓存镜像（www.gamer520.com）白捡「文章 → 落地页」映射。

背景：vip / 520 都在被封的源站 IP 上，但 www.gamer520.com 在 Cloudflare 后面，
被 CF 缓存过的 `/go?post_id=` 响应（cf-cache-status: HIT）能直接给我们落地页 id。
缓存未命中的会返回 520，不消耗源站配额、也不落盘。

收益：这些篇目将来抓取时**省掉 /go 那一跳**（每篇 2 次请求 → 1 次）。
"""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "gamers520"
OUT = DATA / "landmap_mirror.jsonl"
MISSES = DATA / "landmap_mirror_misses.jsonl"
PENDING = DATA / "openclaw" / "pending.jsonl"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
LAND = re.compile(r"520\.gamers520\.com/(\d+)\.html")


def load_done() -> set[int]:
    done: set[int] = set()
    if OUT.exists():
        for line in OUT.read_text(encoding="utf-8").splitlines():
            try:
                done.add(int(json.loads(line)["post_id"]))
            except Exception:  # noqa: BLE001
                continue
    return done


def load_misses(retest_hours: float) -> set[int]:
    """读「上次没命中」的记录；未被长期重测的 id 先跳过，避免每轮空跑 1.7 万次。"""
    fresh: set[int] = set()
    if not MISSES.exists():
        return fresh
    cutoff = time.time() - retest_hours * 3600
    for line in MISSES.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
            if float(rec.get("ts", 0)) > cutoff:
                fresh.add(int(rec["post_id"]))
        except Exception:  # noqa: BLE001
            continue
    return fresh


def main() -> int:
    import urllib.error
    import urllib.request

    socket.setdefaulttimeout(25)

    ids = [int(json.loads(l)["id"]) for l in PENDING.read_text(encoding="utf-8").splitlines()]
    done = load_done()
    retest_hours = float(os.environ.get("RETEST_HOURS", "6"))
    misses = load_misses(retest_hours)
    todo = [i for i in ids if i not in done and i not in misses]
    delay = float(sys.argv[1]) if len(sys.argv) > 1 else 1.5
    workers = int(os.environ.get("WORKERS", "1"))
    print(f"跳过 {len(misses)} 个 {retest_hours:g} 小时内已试未命中的 id")
    print(f"mirror_go: 待试 {len(todo)} 篇（已记录 {len(done)}），间隔 {delay}s")
    hits = 0
    lock = __import__("threading").Lock()
    with OUT.open("a", encoding="utf-8") as fh:
        def one(pid: int) -> tuple[int, str, str]:
            req = urllib.request.Request(f"https://www.gamer520.com/go?post_id={pid}",
                                         headers={"User-Agent": UA})
            try:
                with urllib.request.urlopen(req, timeout=12) as r:
                    return pid, r.headers.get("cf-cache-status", ""), r.read().decode("utf-8", "replace")
            except urllib.error.HTTPError:
                return pid, "ERR", ""
            except Exception:  # noqa: BLE001
                return pid, "EXC", ""

        def run_parallel(chunk: list[int]) -> None:
            nonlocal hits
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for pid, cache, body in pool.map(one, chunk):
                    m = LAND.search(body)
                    with lock:
                        if m:
                            hits += 1
                            fh.write(json.dumps({"post_id": pid, "landing_id": int(m.group(1)),
                                                 "cache": cache}, ensure_ascii=False) + "\n")
                            fh.flush()
                            print(f"{pid} → 落地页 {m.group(1)}（{cache}）｜累计 {hits}", flush=True)
                        else:
                            with MISSES.open("a", encoding="utf-8") as mf:
                                mf.write(json.dumps({"post_id": pid, "ts": time.time()}) + "\n")

        if workers > 1:
            for i in range(0, len(todo), 200):
                chunk = todo[i:i + 200]
                run_parallel(chunk)
                print(f"  ... 并行已试 {min(i + 200, len(todo))}/{len(todo)}，命中 {hits}", flush=True)
            print(f"mirror_go: 结束，命中 {hits} 篇 → {OUT}")
            return 0

        for n, pid in enumerate(todo, 1):
            req = urllib.request.Request(f"https://www.gamer520.com/go?post_id={pid}",
                                         headers={"User-Agent": UA})
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    body = r.read().decode("utf-8", "replace")
                    cache = r.headers.get("cf-cache-status", "")
            except urllib.error.HTTPError:
                cache, body = "ERR", ""
            except Exception as exc:  # noqa: BLE001
                print(f"  {pid} 异常 {type(exc).__name__}", flush=True)
                time.sleep(delay)
                continue
            m = LAND.search(body)
            if m:
                hits += 1
                fh.write(json.dumps({"post_id": pid, "landing_id": int(m.group(1)),
                                     "cache": cache}, ensure_ascii=False) + "\n")
                fh.flush()
                print(f"[{n}/{len(todo)}] {pid} → 落地页 {m.group(1)}（{cache}）｜累计 {hits}", flush=True)
            if not m:
                with MISSES.open("a", encoding="utf-8") as mf:
                    mf.write(json.dumps({"post_id": pid, "ts": time.time()}, ensure_ascii=False) + "\n")
            if n % 50 == 0:
                print(f"  ... 已试 {n}，命中 {hits}", flush=True)
            time.sleep(delay)
    print(f"mirror_go: 结束，命中 {hits} 篇 → {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
