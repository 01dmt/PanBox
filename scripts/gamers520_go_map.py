"""只跑 `/go` 这一跳，把「文章 → 落地页」映射单独攒下来。

落地页内容现在可以走 Jina 拿（20 次/分钟、不被封），所以源站那点可怜额度
（实测每次放行 ~7 次请求）应该**全部花在 /go 上**：一次请求换一条映射，
而不是像以前那样一次窗口只换 3~4 篇文章。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import gamers520_net as net  # noqa: E402
from gamers520_parse import parse_go_redirect  # noqa: E402

DATA = ROOT / "data" / "gamers520"
LANDMAP = DATA / "landing_map"
SHARD = DATA / "shards" / "rest.jsonl"
VIP = "https://vip.gamers520.com"


def log(msg: str) -> None:
    print(f"[{time.strftime('%F %T')}] {msg}", flush=True)


def existing() -> set[int]:
    out: set[int] = set()
    files = list(LANDMAP.glob("part-*.jsonl")) + [DATA / "landmap_mirror.jsonl"]
    for f in files:
        if not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                out.add(int(rec.get("id") or rec.get("post_id")))
            except Exception:  # noqa: BLE001
                continue
    for f in (DATA / "links").glob("part-*.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                if rec.get("landing_url"):
                    out.add(int(rec["id"]))
            except Exception:  # noqa: BLE001
                continue
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--rate", type=float, default=2.0)
    ap.add_argument("--no-pin", action="store_true")
    ap.add_argument("--sentinel", type=int, default=23904)
    args = ap.parse_args()
    LANDMAP.mkdir(parents=True, exist_ok=True)
    net.setup_pinning() if not args.no_pin else net.setup_pinning(())
    throttle = net.Throttle(args.rate)
    s = net.make_session()

    # 哨兵：站点被限流时常返回 200 空响应，先确认通路真的开了
    r = net.get(s, f"{VIP}/go?post_id={args.sentinel}", throttle, log=log)
    if r is None or not parse_go_redirect(r.text or ""):
        log("go_map: 哨兵未放行，本轮放弃")
        return 1

    done = existing()
    todo = []
    for line in SHARD.read_text(encoding="utf-8").splitlines():
        rec = json.loads(line)
        if rec.get("pans") or rec["id"] in done:
            continue
        todo.append(rec["id"])
    todo.sort(reverse=True)
    todo = todo[: args.limit]
    log(f"go_map: 待取映射 {len(todo)} 篇，速率 {args.rate}/s")

    idx = max([int(m.group(1)) for f in LANDMAP.glob("part-*.jsonl")
               if (m := re.search(r"part-(\d+)\.jsonl", f.name))] or [0])
    got = 0
    streak = 0
    buf: list[dict] = []
    for pid in todo:
        r = net.get(s, f"{VIP}/go?post_id={pid}", throttle, log=log)
        if r is None:
            streak += 1
            if streak >= 5:
                log(f"go_map: 连续 {streak} 次失败，结束本轮")
                break
            continue
        landing = parse_go_redirect(r.text or "")
        if not landing:
            streak += 1
            if streak >= 10:
                log(f"go_map: 连续 {streak} 次空响应，判定被限流")
                break
            continue
        streak = 0
        got += 1
        buf.append({"id": pid, "landing": landing})
        if len(buf) >= 20:
            idx += 1
            with (LANDMAP / f"part-{idx:04d}.jsonl").open("w", encoding="utf-8") as fh:
                for rec in buf:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            log(f"go_map: 落盘 part-{idx:04d}.jsonl（{len(buf)} 条）")
            buf = []
    if buf:
        idx += 1
        with (LANDMAP / f"part-{idx:04d}.jsonl").open("w", encoding="utf-8") as fh:
            for rec in buf:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        log(f"go_map: 落盘 part-{idx:04d}.jsonl（{len(buf)} 条）")
    log(f"go_map: 本轮拿到 {got} 条映射")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
