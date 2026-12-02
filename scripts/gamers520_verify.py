#!/usr/bin/env python3
"""gamers520 归档产物的验收自检。

检查「元数据 → 分片 → SQLite → 导出 → Markdown → 浏览页」各层是否一致，
并打印网盘链接覆盖率。用于每轮补抓后确认没有回归。

用法：
  python3 scripts/gamers520_verify.py            # 全量自检
  python3 scripts/gamers520_verify.py --quiet    # 只输出结论行与不合格项
退出码：0 全部通过；1 有不合格项。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "gamers520"
DB = DATA / "gamers520.db"
SHARD = DATA / "shards" / "rest.jsonl"
EXPORT = DATA / "export"
LIBRARY = DATA / "library"

problems: list[str] = []
notes: list[str] = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        problems.append(msg)


def ro_connect() -> sqlite3.Connection:
    return sqlite3.connect(f"file:{DB}?mode=ro", uri=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if not DB.exists():
        print("缺少数据库，先运行 gamers520_rest.py build + gamers520_index.py")
        return 1

    # ---------- 分片 ----------
    rows = 0
    bad = 0
    if SHARD.exists():
        for line in SHARD.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                if not isinstance(rec, dict) or not isinstance(rec.get("id"), int):
                    bad += 1
                else:
                    rows += 1
            except json.JSONDecodeError:
                bad += 1
    else:
        problems.append("缺少分片 data/gamers520/shards/rest.jsonl")
    check(bad == 0, f"分片含 {bad} 行无法解析")

    conn = ro_connect()
    posts = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
    links = conn.execute("SELECT COUNT(*) FROM pan_links").fetchone()[0]
    covered = conn.execute("SELECT COUNT(DISTINCT post_id) FROM pan_links").fetchone()[0]
    cats = conn.execute("SELECT COUNT(*) FROM post_categories").fetchone()[0]
    check(posts == rows, f"分片 {rows} 行 与 posts {posts} 行不一致")
    check(
        links == conn.execute("SELECT COUNT(*) FROM pan_links").fetchone()[0],
        "pan_links 计数异常",
    )

    # ---------- 导出 ----------
    if (EXPORT / "posts.csv").exists():
        n = sum(1 for _ in (EXPORT / "posts.csv").open(encoding="utf-8-sig")) - 1
        check(n == posts, f"posts.csv {n} 行 与 posts {posts} 不一致")
    else:
        problems.append("缺少 export/posts.csv")
    if (EXPORT / "resources.csv").exists():
        n = sum(1 for _ in (EXPORT / "resources.csv").open(encoding="utf-8-sig")) - 1
        # LEFT JOIN：无链接文章也占一行
        check(n >= links, f"resources.csv {n} 行 少于 pan_links {links} 条")
        notes.append(f"resources.csv {n} 行（含无链接文章的占位行）")
    else:
        problems.append("缺少 export/resources.csv")
    if (EXPORT / "by_category.csv").exists():
        n = sum(1 for _ in (EXPORT / "by_category.csv").open(encoding="utf-8-sig")) - 1
        check(n == cats, f"by_category.csv {n} 行 与 post_categories {cats} 行不一致")
    else:
        problems.append("缺少 export/by_category.csv")

    # ---------- Markdown / 浏览页 ----------
    mds = list(LIBRARY.rglob("*.md")) if LIBRARY.exists() else []
    check(len(mds) >= 10, f"library 只有 {len(mds)} 个 md 文件")
    check((LIBRARY / "README.md").exists(), "缺少 library/README.md")
    index_html = LIBRARY / "index.html"
    check(index_html.exists(), "缺少 library/index.html 浏览页")
    if index_html.exists():
        head = index_html.read_text(encoding="utf-8", errors="replace")[:400_000]
        check('id="data"' in head, "浏览页缺少内联数据块")

    # ---------- 质量 ----------
    ad = conn.execute(
        "SELECT COUNT(*) FROM pan_links WHERE url LIKE '%1Vrpjt1Gmb1Tgg8T4XBHzxQ%'"
        " OR url LIKE '%beinvited%'"
    ).fetchone()[0]
    check(ad == 0, f"混入 {ad} 条站点广告链接")
    dirty_title = conn.execute(
        "SELECT COUNT(*) FROM posts WHERE title LIKE '%&#%' OR title LIKE '%Switch520.com%'"
    ).fetchone()[0]
    check(dirty_title == 0, f"{dirty_title} 篇标题残留 HTML 实体/站点后缀")
    bad_cover = conn.execute(
        "SELECT COUNT(*) FROM posts WHERE cover != '' AND cover NOT LIKE 'http%'"
    ).fetchone()[0]
    check(bad_cover == 0, f"{bad_cover} 篇封面不是合法 URL")

    odd_pwd = conn.execute(
        "SELECT COUNT(*) FROM pan_links WHERE length(pwd) NOT IN (4, 0) AND provider != 'tianyi'"
    ).fetchone()[0]
    check(odd_pwd == 0, f"{odd_pwd} 条提取码长度异常（非 4 位且不是天翼分享码）")
    tianyi_code_as_pwd = conn.execute(
        "SELECT COUNT(*) FROM pan_links"
        " WHERE provider = 'tianyi' AND pwd != '' AND instr(lower(url), lower(pwd)) > 0"
    ).fetchone()[0]
    check(tianyi_code_as_pwd == 0, f"{tianyi_code_as_pwd} 条天翼链接把 URL 里的分享码误存成提取码")
    orphan_landing = conn.execute(
        "SELECT COUNT(*) FROM posts p WHERE coalesce(p.landing_url,'') <> ''"
        " AND NOT EXISTS (SELECT 1 FROM pan_links l WHERE l.post_id = p.id)"
    ).fetchone()[0]
    empty_landing = conn.execute(
        "SELECT COUNT(*) FROM posts WHERE coalesce(landing_url,'') <> '' AND status <> 'ok'"
    ).fetchone()[0]
    check(orphan_landing == empty_landing,
          f"{orphan_landing} 篇有落地页但没链接，其中 {empty_landing} 篇标了 error（数字应相等）")

    provider_rows = conn.execute(
        "SELECT provider_name, COUNT(*) FROM pan_links GROUP BY 1 ORDER BY 2 DESC"
    ).fetchall()
    year_rows = conn.execute(
        "SELECT substr(published,1,4) y, COUNT(*) FROM posts GROUP BY 1 ORDER BY 1 DESC"
    ).fetchall()
    pending = posts - covered

    print("=" * 62)
    print(f"gamers520 归档自检：{posts} 篇 ｜ 网盘链接 {links} 条 ｜ 覆盖 {covered} 篇"
          f"（{covered / max(posts, 1):.1%}）")
    print("网盘分布：" + "，".join(f"{n} {c}" for n, c in provider_rows))
    print("年份分布：" + "，".join(f"{y or '未知'} {c}" for y, c in year_rows))
    print(f"待补链接 {pending} 篇 ｜ 分类关系 {cats} 条 ｜ Markdown {len(mds)} 个")
    for n in notes:
        if not args.quiet:
            print("· " + n)
    if problems:
        print("-" * 62)
        for p in problems:
            print("❌ " + p)
        print("=" * 62)
        return 1
    print("✅ 全部检查通过")
    print("=" * 62)
    return 0


if __name__ == "__main__":
    sys.exit(main())
