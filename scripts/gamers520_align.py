"""用「时间 + 顺序」把 vip 文章对齐到 520 落地页，绕开逐篇 /go。

依据（实测）：
- 落地页由插件在文章发布后数小时内生成，两边时间都严格单调；
- 245 段已知映射 + 镜像捡到的映射可作为锚点校验单调性；
- 两个锚点之间的空档里，若文章数 == 落地页数，则一一对应（高置信）；
- 否则用日期窗口（落地页日期 - 文章日期 ∈ [0, 36h]）缩小候选，仍唯一才采用。

输出 `data/gamers520/align_map.jsonl`：{post_id, landing_id, method, confidence}
"""
from __future__ import annotations

import json
import re
import sys
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "gamers520"
SHARD = DATA / "shards" / "rest.jsonl"
LANDDATES = DATA / "landdates.json"
OUT = DATA / "align_map.jsonl"
WINDOW_HOURS = 36


def parse_ts(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat((text or "").strip())
    except ValueError:
        return None


def load_posts() -> list[tuple[int, datetime]]:
    out = []
    for line in SHARD.read_text(encoding="utf-8").splitlines():
        rec = json.loads(line)
        ts = parse_ts(rec.get("published", ""))
        if ts:
            out.append((rec["id"], ts))
    out.sort(key=lambda x: (x[1], x[0]))
    return out


def load_landings() -> list[tuple[int, datetime]]:
    raw = json.loads(LANDDATES.read_text(encoding="utf-8"))
    rows = []
    for items in raw.values():
        for lid, ds in items:
            ts = parse_ts(ds)
            if ts:
                rows.append((int(lid), ts))
    rows.sort(key=lambda x: (x[1], x[0]))
    return rows


def load_anchors() -> dict[int, int]:
    out: dict[int, int] = {}
    for f in (DATA / "links").glob("part-*.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            m = re.search(r"/(\d+)\.html", rec.get("landing_url") or "")
            if m and isinstance(rec.get("id"), int):
                out[rec["id"]] = int(m.group(1))
    for f in (DATA / "landing_map").glob("part-*.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                m = re.search(r"/(\d+)\.html", rec.get("landing") or "")
                if m:
                    out[int(rec["id"])] = int(m.group(1))
            except Exception:  # noqa: BLE001
                continue
    mf = DATA / "landmap_mirror.jsonl"
    if mf.exists():
        for line in mf.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                out[int(rec["post_id"])] = int(rec["landing_id"])
            except Exception:  # noqa: BLE001
                continue
    return out


def main() -> int:
    posts = load_posts()
    lands = load_landings()
    anchors = load_anchors()
    post_idx = {pid: i for i, (pid, _) in enumerate(posts)}
    land_idx = {lid: i for i, (lid, _) in enumerate(lands)}
    print(f"文章 {len(posts)} 篇 ｜ 落地页 {len(lands)} 条 ｜ 锚点 {len(anchors)} 个")

    # 锚点必须双向单调，否则去掉冲突的
    valid = sorted((post_idx[p], land_idx[l], p, l) for p, l in anchors.items()
                   if p in post_idx and l in land_idx)
    clean = []
    for item in valid:
        if clean and (item[0] <= clean[-1][0] or item[1] <= clean[-1][1]):
            continue
        clean.append(item)
    print(f"单调性检查后保留锚点 {len(clean)} 个（丢弃 {len(valid) - len(clean)} 个冲突锚点）")

    post_times = [t for _, t in posts]
    land_times = [t for _, t in lands]
    results: list[dict] = []
    used: set[int] = set()

    def try_window(p_lo: int, p_hi: int, l_lo: int, l_hi: int) -> None:
        """空档内用日期窗口 + 顺序约束做一对一匹配。"""
        p_slice = list(range(p_lo + 1, p_hi))
        l_slice = list(range(l_lo + 1, l_hi))
        if not p_slice or not l_slice:
            return
        if len(p_slice) == len(l_slice):
            for pi, li in zip(p_slice, l_slice):
                pid, lid = posts[pi][0], lands[li][0]
                results.append({"post_id": pid, "landing_id": lid, "method": "1:1", "confidence": "high"})
                used.add(pid)
            return
        # 数量不等：逐篇找唯一候选
        ls = [land_times[i] for i in l_slice]
        assigned: set[int] = set()
        for pi in p_slice:
            pid, ts = posts[pi]
            lo = bisect_left(ls, ts)
            hi = bisect_right(ls, ts + timedelta(hours=WINDOW_HOURS))
            cand = [l_slice[k] for k in range(lo, hi) if l_slice[k] not in assigned]
            if len(cand) == 1:
                li = cand[0]
                results.append({"post_id": pid, "landing_id": lands[li][0], "method": "window",
                                "confidence": "medium"})
                assigned.add(li)
                used.add(pid)

    prev = (-1, -1)
    for pi, li, _p, _l in clean:
        try_window(prev[0], pi, prev[1], li)
        prev = (pi, li)
    try_window(prev[0], len(posts), prev[1], len(lands))

    with OUT.open("w", encoding="utf-8") as fh:
        for rec in sorted(results, key=lambda r: -r["post_id"]):
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    hi = sum(1 for r in results if r["confidence"] == "high")
    print(f"对齐结果：{len(results)} 篇（高置信 {hi}，窗口匹配 {len(results) - hi}）→ {OUT}")

    # 交叉验证：拿锚点当金标准，看高置信区间是否命中
    probe = [a for a in clean]
    hits = wrong = 0
    pred = {r["post_id"]: r["landing_id"] for r in results}
    for pi, li, p, l in probe:
        if p in pred:
            if pred[p] == l:
                hits += 1
            else:
                wrong += 1
    if hits + wrong:
        print(f"自检（与锚点比对）：正确 {hits}，错误 {wrong}"
              f"（注：锚点本身参与了约束，真实准确率需留出验证）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
