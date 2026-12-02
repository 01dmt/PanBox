"""从 Internet Archive 的 Wayback 快照里捞「文章 → 落地页」映射。

思路：`/go?post_id=X` 是一个 302 跳转，Wayback 抓这类 URL 时会把**跳转目标**记进快照。
把 Wayback 里所有 `vip.gamers520.com/go?post_id=*` 的快照挨个取回来，解析出落地页 id，
就白捡一批映射——完全不碰被封的源站。

三件事：CDX 列表 → 逐条取快照 → 解析落地页 id 写入 landmap_wayback.jsonl。
IA 挂着的时候（返回 `Temporarily Offline`）直接退出，交给外层循环稍后重试。
"""
from __future__ import annotations

import json
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "gamers520"
OUT = DATA / "landmap_wayback.jsonl"
LOG = DATA / "wayback.log"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
LAND = re.compile(r"520\.gamers520\.com/(\d+)\.html")
POST = re.compile(r"post_id=(\d+)")
HOSTS = ("vip.gamers520.com", "www.gamers520.com")


def log(msg: str) -> None:
    line = f"[{time.strftime('%F %T')}] {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def fetch(url: str, timeout: int = 45) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def cdx(host: str) -> list[dict]:
    """列出该站所有 /go 快照。"""
    q = (f"http://web.archive.org/cdx/search/cdx?url={host}/go&matchType=prefix"
         "&output=json&fl=timestamp,original,statuscode&collapse=urlkey&limit=100000")
    raw = fetch(q, timeout=30)
    if not raw.lstrip().startswith("["):
        raise RuntimeError("离线或异常响应")
    rows = json.loads(raw)
    out = []
    for row in rows[1:]:
        if len(row) < 2:
            continue
        ts, original = row[0], row[1]
        if "post_id=" in original:
            out.append({"ts": ts, "url": original})
    return out


def snapshot_landing(ts: str, original: str) -> int | None:
    """取快照原文（`id_` 后缀 = 不做任何改写），解析落地页 id。"""
    target = f"https://web.archive.org/web/{ts}id_/{original}"
    try:
        body = fetch(target, timeout=45)
    except Exception:  # noqa: BLE001
        return None
    m = LAND.search(body)
    return int(m.group(1)) if m else None


def main() -> int:
    socket.setdefaulttimeout(20)
    log("wayback: 本轮开始")
    have: set[int] = set()
    if OUT.exists():
        for line in OUT.read_text(encoding="utf-8").splitlines():
            try:
                have.add(int(json.loads(line)["post_id"]))
            except Exception:  # noqa: BLE001
                continue
    rows: list[dict] = []
    try:
        for host in HOSTS:
            got = cdx(host)
            log(f"wayback: {host} 有 {len(got)} 条 /go 快照")
            rows.extend(got)
    except Exception as exc:  # noqa: BLE001
        log(f"wayback: CDX 不可用（{type(exc).__name__}: {exc}），稍后重试")
        return 1
    todo = [r for r in rows if int(POST.search(r["url"]).group(1)) not in have] if rows else []
    log(f"wayback: 待取快照 {len(todo)} 条")
    hits = 0
    for n, row in enumerate(todo, 1):
        pid = int(POST.search(row["url"]).group(1))
        lid = snapshot_landing(row["ts"], row["url"])
        if lid:
            hits += 1
            with OUT.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"post_id": pid, "landing_id": lid,
                                     "cache": f"wayback:{row['ts']}"}, ensure_ascii=False) + "\n")
            print(f"  {pid} → 落地页 {lid}", flush=True)
        if n % 50 == 0:
            log(f"wayback: {n}/{len(todo)}，命中 {hits}")
        time.sleep(1.0)
    log(f"wayback: 结束，命中 {hits} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
