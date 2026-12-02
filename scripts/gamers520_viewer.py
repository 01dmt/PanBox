#!/usr/bin/env python3
"""为 gamers520 资源索引库生成离线可双击打开的静态浏览页。

读取 data/gamers520/gamers520.db（只读，file:...?mode=ro），输出单文件
data/gamers520/library/index.html：内联 CSS/JS + 内联 JSON 数据，
无外部依赖、无 CDN、不需要服务器，双击即可在浏览器里按站点分类翻查。

分类导航严格复用 scripts/gamers520_index.py 的 NAV_TREE（用 ast 只读解析，
不 import 该模块，避免触发它的副作用）：8 个一级分组 → 28 个分类节点，
没有文章的组/分类同样渲染（灰色 + 计数 0），与 library/README.md 的树一致。

页面能力：
  - 左：一级分组 / 分类树（带计数，可折叠）
  - 中：分页列表（每页 60 条，2.2 万条也不会卡）
  - 右：详情（网盘链接、提取码一键复制、文件/解压密码、原文链接、摘要）
  - 顶：标题关键词搜索（中文直接匹配）、按网盘过滤、按年份过滤、只看有网盘链接

用法：
  python3 scripts/gamers520_viewer.py                        # 生成 + 自检
  python3 scripts/gamers520_viewer.py --limit 200 --out /tmp/index.html
  python3 scripts/gamers520_viewer.py --db /tmp/x.db --out /tmp/index.html
  python3 scripts/gamers520_viewer.py --no-check             # 只生成

只读 SQLite、不联网、不装依赖、幂等可重复执行（后台监督器重跑索引后重跑即可）。
"""
from __future__ import annotations

import argparse
import ast
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data" / "gamers520"
DEFAULT_DB = DATA_DIR / "gamers520.db"
DEFAULT_OUT = DATA_DIR / "library" / "index.html"
INDEXER = ROOT / "scripts" / "gamers520_index.py"

EXCERPT_LIMIT = 160
DATA_SCRIPT_OPEN = '<script id="data" type="application/json">'
SNAPSHOT_FMT = "%Y-%m-%d %H:%M"


# --------------------------------------------------------------- 导航树读取 ----
def read_nav_tree(indexer: Path = INDEXER) -> List[Dict[str, Any]]:
    """只读解析 gamers520_index.py 里的 NAV_TREE 字面量（不 import，无副作用）。"""
    try:
        source = indexer.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"读取分类导航失败：{indexer}（{exc}）")
    module = ast.parse(source, filename=str(indexer))
    for node in module.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == "NAV_TREE":
                tree = ast.literal_eval(node.value)
                if not isinstance(tree, list) or not tree:
                    raise SystemExit("NAV_TREE 不是非空列表，请检查 gamers520_index.py")
                return tree
    raise SystemExit(f"{indexer} 里没有找到 NAV_TREE")


def count_nav_leaves(nav_tree: Sequence[Dict[str, Any]]) -> int:
    """NAV_TREE 里真实分类（叶子）的个数，用于生成后的导航统计。"""
    total = 0
    for group in nav_tree:
        stack = list(group.get("children") or [])
        while stack:
            child = stack.pop()
            if "children" in child:
                stack.extend(child.get("children") or [])
            elif child.get("slug"):
                total += 1
    return total


def build_catalog(nav_tree: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """展开成 [{name, order, leaves:[{slug, name, group, order}]}]，叶子按导航顺序编号。"""
    groups: List[Dict[str, Any]] = []
    order = 0

    def walk(children: Sequence[Dict[str, Any]], group: str, leaves: List[Dict[str, Any]]) -> None:
        nonlocal order
        for child in children:
            if "children" in child:  # 导航上的三级小分组（PC游戏 / 修改器），继续下钻
                walk(child.get("children") or [], group, leaves)
                continue
            slug = child.get("slug")
            if not slug:
                continue
            order += 1
            leaves.append({"slug": slug, "name": child.get("name") or slug,
                           "group": group, "order": order})

    for index, group in enumerate(nav_tree, 1):
        leaves: List[Dict[str, Any]] = []
        walk(group.get("children") or [], group.get("name") or "", leaves)
        groups.append({"name": group.get("name") or f"分组{index}", "order": index,
                       "leaves": leaves})

    # 与 gamers520_index.py 的 _build_nav 一致：NAV_TREE 的「未分类」组本身没有子节点，
    # 由 uncategorized 这个兜底分类挂到最后那个组里。
    known = {leaf["slug"] for group in groups for leaf in group["leaves"]}
    if "uncategorized" not in known:
        host = next((group for group in groups if group["name"] == "未分类"), groups[-1])
        host["leaves"].append({"slug": "uncategorized", "name": "未分类",
                               "group": host["name"], "order": order + 1})
    return groups


# ------------------------------------------------------------------ 数据读取 ----
def open_readonly(db_path: Path) -> sqlite3.Connection:
    """只读打开（file:...?mode=ro），不与后台监督器的写入抢锁。"""
    uri = "file:" + quote(str(db_path.resolve()), safe="/") + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    except sqlite3.Error as exc:
        raise SystemExit(f"只读打开数据库失败：{db_path}（{exc}）")
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        pass
    return conn


def clean_text(value: Any) -> str:
    """HTML 实体解码 + 压缩空白（原始分片里的 &nbsp; / &#8230; 直接显示会很难看）。"""
    if value is None:
        return ""
    text = html.unescape(str(value))
    text = text.replace("\u00a0", " ").replace("\u2028", " ").replace("\u2029", " ")
    return re.sub(r"\s+", " ", text).strip()


def year_month(published: Any) -> str:
    match = re.match(r"(\d{4})-(\d{2})", str(published or ""))
    return f"{match.group(1)}-{match.group(2)}" if match else ""


def split_tags(value: Any) -> List[str]:
    text = clean_text(value)
    if not text:
        return []
    return [part.strip() for part in re.split(r"[,，;；|/]", text) if part.strip()]


EXCERPT_TAIL = re.compile(r"(?:\s*\[(?:…|\.{2,})\])+\s*$")


def excerpt_text(value: Any) -> str:
    """摘要：解码实体、去掉抓取时留下的「[…]」截断标记，再按 160 字截断。"""
    text = EXCERPT_TAIL.sub("", clean_text(value))
    return text[:EXCERPT_LIMIT].strip()


def load_posts(conn: sqlite3.Connection, limit: Optional[int]) -> List[sqlite3.Row]:
    sql = """
        SELECT id, url, title, primary_slug, primary_category, published,
               file_password, unzip_password, excerpt, tags
        FROM posts
        ORDER BY CASE WHEN published IS NULL OR published = '' THEN 1 ELSE 0 END,
                 published DESC, id DESC
    """
    params: Tuple[Any, ...] = ()
    if limit:
        sql += " LIMIT ?"
        params = (int(limit),)
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.Error as exc:
        raise SystemExit(f"读取 posts 失败：{exc}")


def load_links(conn: sqlite3.Connection, post_ids: set) -> Dict[int, List[Dict[str, str]]]:
    sql = """
        SELECT post_id, provider, provider_name, url, pwd
        FROM pan_links
        ORDER BY post_id, provider_name, url
    """
    links: Dict[int, List[Dict[str, str]]] = {}
    try:
        rows = conn.execute(sql).fetchall()
    except sqlite3.Error as exc:
        raise SystemExit(f"读取 pan_links 失败：{exc}")
    for row in rows:
        post_id = int(row["post_id"])
        if post_ids and post_id not in post_ids:
            continue
        url = clean_text(row["url"])
        if not url:
            continue
        name = clean_text(row["provider_name"]) or clean_text(row["provider"]) or "其他网盘"
        links.setdefault(post_id, []).append({
            "name": name,
            "url": url,
            "pwd": clean_text(row["pwd"]),
        })
    return links


# ------------------------------------------------------------------ 组装数据 ----
def build_payload(conn: sqlite3.Connection, catalog: List[Dict[str, Any]],
                  limit: Optional[int]) -> Dict[str, Any]:
    rows = load_posts(conn, limit)
    links = load_links(conn, {int(row["id"]) for row in rows})

    leaf_by_slug: Dict[str, Dict[str, Any]] = {}
    for group in catalog:
        for leaf in group["leaves"]:
            leaf_by_slug[leaf["slug"]] = leaf

    group_names = [group["name"] for group in catalog]
    fallback_group = "其他" if "其他" in group_names else group_names[-1]
    fallback_slug = "uncategorized"
    if fallback_slug not in leaf_by_slug:
        fallback_slug = catalog[-1]["leaves"][-1]["slug"] if catalog[-1]["leaves"] else ""

    items: List[Dict[str, Any]] = []
    slug_counts: Dict[str, int] = {}
    slug_links: Dict[str, int] = {}
    group_counts: Dict[str, int] = {}
    group_links: Dict[str, int] = {}
    provider_counts: Dict[str, int] = {}
    year_counts: Dict[str, int] = {}
    extra_leaves: Dict[str, Dict[str, Any]] = {}
    link_total = 0

    for row in rows:
        slug = clean_text(row["primary_slug"]) or fallback_slug
        leaf = leaf_by_slug.get(slug)
        if leaf is None:
            # 导航表里没有的新分类：落到「其他」组，节点动态补进去，不丢数据
            name = clean_text(row["primary_category"]) or slug or "未知分类"
            leaf = {"slug": slug, "name": name, "group": fallback_group, "order": 10 ** 6}
            leaf_by_slug[slug] = leaf
            if slug not in extra_leaves:
                extra_leaves[slug] = dict(leaf, extra=True)

        post_links = links.get(int(row["id"]), [])
        excerpt = excerpt_text(row["excerpt"])
        published = year_month(row["published"])
        item = {
            "id": int(row["id"]),
            "title": clean_text(row["title"]) or "（无标题）",
            "slug": leaf["slug"],
            "category": leaf["group"],
            "subcategory": leaf["name"],
            "published": published,
            "providers": post_links,
            "file_password": clean_text(row["file_password"]),
            "unzip_password": clean_text(row["unzip_password"]),
            "post_url": clean_text(row["url"]),
            "tags": split_tags(row["tags"]),
            "excerpt": excerpt,
        }
        items.append(item)

        slug_counts[slug] = slug_counts.get(slug, 0) + 1
        group_counts[leaf["group"]] = group_counts.get(leaf["group"], 0) + 1
        if published:
            year_counts[published[:4]] = year_counts.get(published[:4], 0) + 1
        if post_links:
            slug_links[slug] = slug_links.get(slug, 0) + 1
            group_links[leaf["group"]] = group_links.get(leaf["group"], 0) + 1
            link_total += len(post_links)
            for link in post_links:
                provider_counts[link["name"]] = provider_counts.get(link["name"], 0) + 1

    # 导航树：NAV_TREE 的全部节点都在（含 0 篇的分组/分类），再补动态发现的新分类
    nav: List[Dict[str, Any]] = []
    for group in catalog:
        children = []
        for leaf in group["leaves"]:
            children.append({
                "slug": leaf["slug"], "name": leaf["name"], "group": group["name"],
                "count": slug_counts.get(leaf["slug"], 0),
                "links": slug_links.get(leaf["slug"], 0),
                "extra": False,
            })
        for extra in extra_leaves.values():
            if extra["group"] == group["name"]:
                children.append({
                    "slug": extra["slug"], "name": extra["name"], "group": group["name"],
                    "count": slug_counts.get(extra["slug"], 0),
                    "links": slug_links.get(extra["slug"], 0),
                    "extra": True,
                })
        nav.append({
            "name": group["name"],
            "count": group_counts.get(group["name"], 0),
            "links": group_links.get(group["name"], 0),
            "children": children,
        })

    with_links = sum(1 for item in items if item["providers"])
    stats = {
        "total": len(items),
        "with_links": with_links,
        "without_links": len(items) - with_links,
        "link_total": link_total,
        "provider_count": len(provider_counts),
        "group_count": len(nav),
        "category_count": sum(len(node["children"]) for node in nav),
        "categories_with_posts": sum(1 for node in nav for child in node["children"]
                                     if child["count"] > 0),
    }

    return {
        "meta": stats,
        "nav": nav,
        "providers": [{"name": name, "count": count} for name, count in
                      sorted(provider_counts.items(), key=lambda kv: (-kv[1], kv[0]))],
        "years": sorted(year_counts, reverse=True),
        "items": items,
    }


# -------------------------------------------------------------------- 渲染 ----
def snapshot_text(db_path: Path) -> str:
    try:
        mtime = db_path.stat().st_mtime
    except OSError:
        return "未知"
    return datetime.fromtimestamp(mtime).strftime(SNAPSHOT_FMT)


def human_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def header_note(stats: Dict[str, int], snapshot: str) -> str:
    return (
        f"数据抓取快照：{snapshot}（索引库最近一次更新）｜ "
        f"收录 {stats['total']:,} 条资源｜ "
        f"{stats['with_links']:,} 条含网盘分享链接（覆盖 {stats['provider_count']} 类网盘，"
        f"共 {stats['link_total']:,} 条链接）｜ "
        f"{stats['without_links']:,} 条暂无网盘链接（标注「待补」）"
    )


HTML_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<meta name="description" content="gamers520 资源索引库离线浏览页：按站点分类翻查游戏资源与网盘分享链接">
<title>gamers520 资源索引库 · 离线浏览</title>
<style>
:root{
  --bg:#0d1117;--panel:#151c25;--panel2:#1a2330;--line:#232d3b;--text:#e6edf3;
  --muted:#8b97a6;--accent:#5aa9ff;--accent-bg:#172536;--ok:#7ee787;--warn:#e3b341;
  --radius:9px
}
*{box-sizing:border-box}
html,body{height:100%;max-width:100%;overflow-x:hidden}
body{
  margin:0;display:flex;flex-direction:column;height:100vh;overflow:hidden;
  background:#0d1117;color:var(--text);
  font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  -webkit-font-smoothing:antialiased
}
button{font:inherit;color:inherit}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
header.top{flex:0 0 auto;padding:10px 16px 10px;border-bottom:1px solid var(--line);background:var(--panel)}
.hrow{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
h1{margin:0;font-size:15px;font-weight:650;letter-spacing:.2px}
h1 .tag{font-size:11px;font-weight:500;color:var(--muted);border:1px solid var(--line);
  border-radius:999px;padding:1px 8px;margin-left:8px;vertical-align:2px}
.spacer{flex:1 1 auto}
.ghost{background:var(--panel2);border:1px solid var(--line);border-radius:8px;
  padding:6px 11px;font-size:12.5px;cursor:pointer;color:#c6d2e0}
.ghost:hover{border-color:#31405a;color:#fff}
.snapshot{margin:6px 0 0;font-size:12px;color:var(--muted);line-height:1.6}
.controls{display:flex;flex-wrap:wrap;gap:8px;margin-top:9px;align-items:center}
#q{flex:1 1 260px;min-width:180px}
select,input[type=search]{
  background:var(--panel2);border:1px solid var(--line);color:var(--text);border-radius:8px;
  padding:7px 10px;font-size:13px;min-height:34px
}
select{max-width:190px}
input[type=search]::placeholder{color:#6c7a8a}
select:focus,input[type=search]:focus{border-color:#3a5f8f;outline:none}
.toggle{display:inline-flex;align-items:center;gap:7px;padding:6px 11px;font-size:12.5px;
  border:1px solid var(--line);border-radius:8px;background:var(--panel2);cursor:pointer;
  user-select:none;white-space:nowrap}
.toggle input{accent-color:var(--accent);margin:0}
.result{margin-top:7px;font-size:12px;color:var(--muted);min-height:17px}
.result b{color:#cfe6ff;font-weight:600}
main{flex:1 1 auto;min-height:0;display:grid;grid-template-columns:250px minmax(0,1fr) 390px}
#nav{border-right:1px solid var(--line);padding:8px;overflow:auto;overscroll-behavior:contain}
.navbtn{display:flex;align-items:center;gap:8px;width:100%;padding:6px 8px;border:0;
  border-radius:7px;background:none;text-align:left;font-size:13px;cursor:pointer;color:var(--text)}
.navbtn:hover{background:var(--panel)}
.navbtn.active{background:var(--accent-bg);color:#dbeaff}
.grp > .navbtn .nm{font-weight:600}
.cats .navbtn .nm{font-weight:400}
.cats .navbtn .count{color:#66727f}
.navbtn .nm{flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.navbtn .count{font-size:11px;color:var(--muted);font-variant-numeric:tabular-nums}
.navbtn.active .count{color:#9fc4ee}
.navbtn.zero .nm{color:#66727f}
.navbtn .caret{width:12px;flex:0 0 12px;color:#6c7a8a;font-size:10px;transition:transform .15s}
.navbtn[aria-expanded="true"] .caret{transform:rotate(90deg)}
.cats{margin:0 0 4px 0;padding:0 0 0 12px;list-style:none}
.grp{margin-bottom:2px}
.hint{color:#66727f;font-size:11.5px;padding:8px 8px;margin:0;line-height:1.6}
#listcol{display:flex;flex-direction:column;min-height:0;min-width:0}
.list-head{flex:0 0 auto;display:flex;align-items:center;gap:10px;justify-content:space-between;
  padding:7px 12px;border-bottom:1px solid var(--line);font-size:12px;color:var(--muted);
  background:var(--bg)}
.list-head .info{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pager{display:flex;align-items:center;gap:6px;flex:0 0 auto}
.pager button{background:var(--panel2);border:1px solid var(--line);border-radius:7px;
  padding:3px 9px;font-size:12px;cursor:pointer}
.pager button:disabled{opacity:.4;cursor:default}
.pager .pinfo{font-variant-numeric:tabular-nums;min-width:84px;text-align:center}
#rows{list-style:none;margin:0;padding:6px;overflow:auto;flex:1 1 auto;overscroll-behavior:contain}
#rows .row{display:block;width:100%;text-align:left;padding:8px 10px;border:1px solid transparent;
  border-radius:var(--radius);background:none;cursor:pointer;color:inherit}
#rows .row:hover{background:var(--panel);border-color:var(--line)}
#rows .row[aria-current="true"]{background:var(--accent-bg);border-color:#2b4a70}
.row-title{display:block;font-size:13.5px;line-height:1.45;word-break:break-word}
.row-meta{display:flex;flex-wrap:wrap;gap:6px;margin-top:5px}
.chip{font-size:11px;line-height:1.6;padding:0 7px;border-radius:999px;white-space:nowrap;
  background:#1d2733;border:1px solid #253041;color:#a9b7c6}
.chip.ok{color:var(--ok);background:#12261a;border-color:#1f4531}
.chip.warn{color:var(--warn);background:#2a2210;border-color:#4a3a12}
.chip.dim{color:#8b97a6}
#rows .empty,#nav .empty{color:#6c7a8a;font-size:12.5px;padding:16px 12px;line-height:1.7}
aside#detail{border-left:1px solid var(--line);padding:12px;overflow:auto;overscroll-behavior:contain}
#detail .dh{display:flex;align-items:flex-start;gap:8px}
#detail h2{margin:0;font-size:14.5px;line-height:1.5;font-weight:650;word-break:break-word;flex:1 1 auto}
#detailClose{display:none}
.dmeta{margin:7px 0 10px;font-size:12px;color:var(--muted);line-height:1.7}
.dmeta .sep{margin:0 5px;color:#3d4c5c}
#detail h3{margin:14px 0 7px;font-size:12.5px;color:#b7c4d2;font-weight:600;
  display:flex;align-items:center;gap:7px}
.pan{border:1px solid var(--line);border-radius:var(--radius);padding:8px 9px;margin-bottom:8px;
  background:var(--panel)}
.pan-top{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px}
.pname{font-weight:600;color:#d6e2ef}
.pwd{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px;
  color:var(--ok);background:#12261a;border:1px solid #1f4531;border-radius:6px;padding:0 6px}
.pwd.none{color:#8b97a6;background:#1b2430;border-color:var(--line)}
button.copy{background:#1f3b5c;border:1px solid #2b5480;border-radius:6px;color:#cfe6ff;
  font-size:11px;padding:2px 8px;cursor:pointer}
button.copy:hover{background:#27496f}
a.plink{display:block;margin-top:6px;color:#79b8ff;font-size:12px;word-break:break-all;
  text-decoration:none}
a.plink:hover{text-decoration:underline}
.pwrow{display:flex;align-items:center;gap:8px;font-size:12.5px;margin:0 0 6px;flex-wrap:wrap}
.pwrow .lbl{color:var(--muted);min-width:64px}
.pwrow code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px;
  background:#12261a;border:1px solid #1f4531;border-radius:6px;padding:0 6px;color:var(--ok)}
.excerpt{margin:0;font-size:12.5px;color:#aab6c4;line-height:1.75;
  border-left:2px solid var(--line);padding-left:9px;word-break:break-word}
.tags{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}
a.origin{display:inline-block;margin-top:12px;font-size:12.5px;color:#79b8ff;text-decoration:none}
a.origin:hover{text-decoration:underline}
.nolink{margin:0;font-size:12.5px;color:#a1adbb;background:var(--panel);border:1px dashed #3a4658;
  border-radius:var(--radius);padding:9px 10px;line-height:1.7}
#toast{position:fixed;left:50%;bottom:34px;transform:translate(-50%,14px);z-index:90;
  background:#1f3b5c;border:1px solid #2b5480;color:#dbeaff;font-size:12.5px;
  padding:7px 14px;border-radius:999px;opacity:0;pointer-events:none;transition:opacity .16s,transform .16s}
#toast.show{opacity:1;transform:translate(-50%,0)}
#backdrop{display:none;position:fixed;inset:0;background:rgba(3,6,10,.62);z-index:35}
#navToggle{display:none}
@media (max-width:1040px){
  main{grid-template-columns:minmax(0,1fr)}
  #navToggle{display:inline-flex}
  h1{font-size:14px}
  h1 .tag{display:none}
  #nav{position:fixed;top:0;bottom:0;left:0;width:min(84vw,320px);z-index:40;
    background:var(--bg);transform:translateX(-102%);transition:transform .18s ease;
    box-shadow:0 0 28px rgba(0,0,0,.5)}
  body.nav-open #nav{transform:none}
  body.nav-open #backdrop{display:block}
  aside#detail{position:fixed;top:0;right:0;bottom:0;left:0;z-index:45;background:var(--bg);
    transform:translateY(100%);visibility:hidden;transition:transform .2s ease,visibility .2s}
  aside#detail.open{transform:none;visibility:visible}
  body.detail-open #backdrop{display:block}
  #detailClose{display:inline-flex}
  #q{flex:1 1 100%;min-width:0}
  select{max-width:none;flex:1 1 44%;min-width:0}
  .controls{gap:6px}
  .toggle,.ghost{flex:0 0 auto}
  .list-head{flex-wrap:wrap;row-gap:5px;gap:6px}
  .list-head .info{flex:1 1 100%}
  .pager{margin-left:auto}
  .snapshot{font-size:11.5px}
}
@media (prefers-reduced-motion:reduce){
  *,*::before,*::after{animation-duration:.001ms!important;animation-iteration-count:1!important;
    transition-duration:.001ms!important;scroll-behavior:auto!important}
}
</style>
</head>
<body>
<header class="top">
  <div class="hrow">
    <h1>gamers520 资源索引库<span class="tag">离线浏览 · 双击即用</span></h1>
    <span class="spacer"></span>
    <button id="navToggle" class="ghost" type="button" aria-controls="nav" aria-expanded="false">分类</button>
  </div>
  <p class="snapshot">@@NOTE@@</p>
  <div class="controls">
    <input id="q" type="search" placeholder="搜索标题关键词（中文可直接输入）" autocomplete="off"
           spellcheck="false" aria-label="搜索标题关键词">
    <select id="provider" aria-label="按网盘过滤"></select>
    <select id="year" aria-label="按年份过滤"></select>
    <label class="toggle"><input type="checkbox" id="onlyLinks"> 只看有网盘链接</label>
    <button id="reset" class="ghost" type="button">重置筛选</button>
  </div>
  <div class="result" id="result" aria-live="polite"></div>
</header>
<div id="backdrop"></div>
<main>
  <nav id="nav" aria-label="分类导航">
    <button class="navbtn" type="button" data-group="" data-slug="" aria-current="true">
      <span class="caret"></span><span class="nm">全部资源</span><span class="count">@@TOTAL@@</span>
    </button>
    <div id="tree"></div>
    <p class="hint">数字是「篇数」。灰色表示该分类暂无文章；「待补」表示原文页没有解析到网盘链接。</p>
  </nav>
  <section id="listcol" aria-label="资源列表">
    <div class="list-head">
      <span class="info" id="listinfo"></span>
      <span class="pager">
        <button id="prev" type="button">上一页</button>
        <span class="pinfo" id="pinfo"></span>
        <button id="next" type="button">下一页</button>
      </span>
    </div>
    <ol id="rows"></ol>
  </section>
  <aside id="detail" aria-label="资源详情" aria-live="polite">
    <div id="detailBody">
      <p class="hint">点选中间列表里的任意资源，这里会显示网盘链接、提取码、解压密码和原文链接。</p>
    </div>
  </aside>
</main>
<div id="toast" role="status" aria-live="polite"></div>
<noscript>
  <p style="padding:16px">这个页面用内联 JavaScript 渲染列表。请允许本地页面运行脚本后刷新（数据已内联，不会发起任何网络请求）。</p>
</noscript>
@@DATA@@
<script>
(function(){
'use strict';
var DATA = JSON.parse(document.getElementById('data').textContent);
var meta = DATA.meta || {};
var nav = DATA.nav || [];
var items = DATA.items || [];
var providers = DATA.providers || [];
var years = DATA.years || [];
var PAGE = 60;

var state = {q:'', group:'', slug:'', provider:'', year:'', onlyLinks:false, page:1};
var filtered = items;
var currentItem = null;

for (var i = 0; i < items.length; i++){
  var it = items[i];
  it.y = (it.published || '').slice(0, 4);
  it.hay = (it.title || '').toLowerCase();
  it.pnames = [];
  for (var k = 0; k < (it.providers || []).length; k++) it.pnames.push(it.providers[k].name);
}

function el(id){ return document.getElementById(id); }
function esc(value){
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function fmt(n){ return Number(n || 0).toLocaleString('en-US'); }
function reducedMotion(){
  return window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

/* ---------------------------------------------------------------- 导航树 -- */
function buildNav(){
  var hosts = el('tree');
  var out = '';
  for (var g = 0; g < nav.length; g++){
    var node = nav[g];
    var gid = 'grp-' + g;
    out += '<div class="grp">';
    out += '<button class="navbtn' + (node.count ? '' : ' zero') + '" type="button"'
        + ' data-group="' + esc(node.name) + '" data-slug=""'
        + ' aria-expanded="' + (node.count ? 'true' : 'false') + '" aria-controls="' + gid + '">'
        + '<span class="caret">▸</span><span class="nm">' + esc(node.name) + '</span>'
        + '<span class="count">' + fmt(node.count) + '</span></button>';
    out += '<ul class="cats" id="' + gid + '"' + (node.count ? '' : ' hidden') + '>';
    for (var c = 0; c < node.children.length; c++){
      var child = node.children[c];
      out += '<li><button class="navbtn' + (child.count ? '' : ' zero') + '" type="button"'
          + ' data-group="' + esc(node.name) + '" data-slug="' + esc(child.slug) + '"'
          + ' title="' + esc(child.name + '：' + child.count + ' 篇，' + child.links + ' 篇有网盘链接') + '">'
          + '<span class="caret"></span><span class="nm">' + esc(child.name) + '</span>'
          + '<span class="count">' + fmt(child.count) + '</span></button></li>';
    }
    out += '</ul></div>';
  }
  hosts.innerHTML = out;
}

function markNav(){
  var buttons = document.querySelectorAll('#nav .navbtn');
  for (var i = 0; i < buttons.length; i++){
    var b = buttons[i];
    var active = (b.getAttribute('data-group') || '') === state.group
        && (b.getAttribute('data-slug') || '') === state.slug;
    if (active) b.setAttribute('aria-current', 'true');
    else b.removeAttribute('aria-current');
    b.classList.toggle('active', active);
  }
}

/* ------------------------------------------------------------------ 筛选 -- */
function applyFilters(){
  var q = state.q.trim().toLowerCase();
  var out = [];
  for (var i = 0; i < items.length; i++){
    var it = items[i];
    if (state.group && it.category !== state.group) continue;
    if (state.slug && it.slug !== state.slug) continue;
    if (state.provider && it.pnames.indexOf(state.provider) < 0) continue;
    if (state.year && it.y !== state.year) continue;
    if (state.onlyLinks && !it.providers.length) continue;
    if (q && it.hay.indexOf(q) < 0) continue;
    out.push(it);
  }
  filtered = out;
  state.page = 1;
  refresh();
}

function navLabel(){
  if (state.slug) return state.group + ' › ' + subName(state.slug);
  if (state.group) return state.group;
  return '全部资源';
}
function subName(slug){
  for (var g = 0; g < nav.length; g++){
    for (var c = 0; c < nav[g].children.length; c++){
      if (nav[g].children[c].slug === slug) return nav[g].children[c].name;
    }
  }
  return slug;
}

/* ------------------------------------------------------------------ 列表 -- */
function refresh(){
  var total = filtered.length;
  var pages = Math.max(1, Math.ceil(total / PAGE));
  if (state.page > pages) state.page = pages;
  if (state.page < 1) state.page = 1;

  var start = (state.page - 1) * PAGE;
  var slice = filtered.slice(start, start + PAGE);
  var html = '';
  for (var i = 0; i < slice.length; i++){
    var it = slice[i];
    var chips = '<span class="chip">' + esc(it.subcategory) + '</span>';
    if (it.published) chips += '<span class="chip dim">' + esc(it.published) + '</span>';
    if (it.providers.length) chips += '<span class="chip ok">' + it.providers.length + ' 条网盘</span>';
    else chips += '<span class="chip warn">待补</span>';
    html += '<li><button type="button" class="row" data-idx="' + (start + i) + '"'
        + (currentItem && currentItem.id === it.id ? ' aria-current="true"' : '') + '>'
        + '<span class="row-title">' + esc(it.title) + '</span>'
        + '<span class="row-meta">' + chips + '</span></button></li>';
  }
  el('rows').innerHTML = html
      || '<li class="empty">没有匹配的资源。试试清空搜索关键词、切换分类，或取消「只看有网盘链接」。</li>';

  el('pinfo').textContent = '第 ' + fmt(state.page) + ' / ' + fmt(pages) + ' 页';
  el('prev').disabled = state.page <= 1;
  el('next').disabled = state.page >= pages;
  el('listinfo').textContent = '共 ' + fmt(total) + ' 条'
      + (total ? '（本页 ' + fmt(start + 1) + '–' + fmt(start + slice.length) + '）' : '');

  var bits = [];
  bits.push('筛出 <b>' + fmt(total) + '</b> / 共 <b>' + fmt(items.length) + '</b> 条');
  bits.push('范围：' + esc(navLabel()));
  if (state.q.trim()) bits.push('关键词「' + esc(state.q.trim()) + '」');
  if (state.provider) bits.push('网盘：' + esc(state.provider));
  if (state.year) bits.push('年份：' + esc(state.year));
  if (state.onlyLinks) bits.push('只看有网盘链接');
  el('result').innerHTML = bits.join(' ｜ ');
  markNav();
}

/* ------------------------------------------------------------------ 详情 -- */
function openDetail(it){
  currentItem = it;
  var panels = el('detailBody');
  var out = '';
  out += '<div class="dh"><h2>' + esc(it.title) + '</h2>'
      + '<button id="detailClose" class="ghost" type="button" aria-label="关闭详情">关闭</button></div>';
  var metaBits = [esc(it.category) + ' › ' + esc(it.subcategory)];
  if (it.published) metaBits.push(esc(it.published));
  if (it.providers.length) metaBits.push(it.providers.length + ' 条网盘链接');
  else metaBits.push('暂无网盘链接');
  out += '<div class="dmeta">' + metaBits.join('<span class="sep">·</span>') + '</div>';

  if (it.providers.length){
    out += '<h3>网盘链接</h3>';
    for (var i = 0; i < it.providers.length; i++){
      var p = it.providers[i];
      out += '<div class="pan"><div class="pan-top"><span class="pname">' + esc(p.name) + '</span>';
      if (p.pwd){
        out += '<span class="pwd">提取码 ' + esc(p.pwd) + '</span>'
            + '<button class="copy" type="button" data-copy="' + esc(p.pwd) + '">复制提取码</button>';
      } else {
        out += '<span class="pwd none">无提取码</span>';
      }
      out += '</div><a class="plink" href="' + esc(p.url) + '" target="_blank" rel="noopener noreferrer">'
          + esc(p.url) + '</a></div>';
    }
  } else {
    out += '<p class="nolink">这一篇暂时没有解析到网盘链接（索引库标注为「待补」）。'
        + '可以打开原文页看看，后台归档重跑后这个页面会更新。</p>';
  }

  if (it.file_password || it.unzip_password){
    out += '<h3>密码</h3>';
    if (it.file_password){
      out += '<div class="pwrow"><span class="lbl">文件密码</span><code>' + esc(it.file_password) + '</code>'
          + '<button class="copy" type="button" data-copy="' + esc(it.file_password) + '">复制</button></div>';
    }
    if (it.unzip_password){
      out += '<div class="pwrow"><span class="lbl">解压密码</span><code>' + esc(it.unzip_password) + '</code>'
          + '<button class="copy" type="button" data-copy="' + esc(it.unzip_password) + '">复制</button></div>';
    }
  }

  if (it.excerpt){
    out += '<h3>摘要</h3><p class="excerpt">' + esc(it.excerpt) + '</p>';
  }
  if (it.tags && it.tags.length){
    out += '<h3>标签</h3><div class="tags">';
    for (var t = 0; t < it.tags.length; t++) out += '<span class="chip">' + esc(it.tags[t]) + '</span>';
    out += '</div>';
  }
  if (it.post_url){
    out += '<a class="origin" href="' + esc(it.post_url) + '" target="_blank" rel="noopener noreferrer">'
        + '打开原文页 ↗</a>';
  }
  panels.innerHTML = out;
  el('detail').classList.add('open');
  el('detail').scrollTop = 0;
  document.body.classList.add('detail-open');
  refresh();
}

function closeDetail(){
  el('detail').classList.remove('open');
  document.body.classList.remove('detail-open');
}

/* ------------------------------------------------------------------ 复制 -- */
function toast(message){
  var node = el('toast');
  node.textContent = message;
  node.classList.add('show');
  window.clearTimeout(toast._timer);
  toast._timer = window.setTimeout(function(){ node.classList.remove('show'); }, 1500);
}

function copyText(text, button){
  var done = function(ok){
    if (ok){
      toast('已复制：' + text);
      if (button){
        var original = button.textContent;
        button.textContent = '已复制';
        window.setTimeout(function(){ button.textContent = original; }, 1200);
      }
    } else {
      toast('复制失败，请手动选中：' + text);
    }
  };
  var fallback = function(){
    try {
      var area = document.createElement('textarea');
      area.value = text;
      area.setAttribute('readonly', 'readonly');
      area.style.position = 'fixed';
      area.style.top = '-1000px';
      area.style.opacity = '0';
      document.body.appendChild(area);
      area.select();
      var ok = document.execCommand && document.execCommand('copy');
      document.body.removeChild(area);
      done(!!ok);
    } catch (err){
      done(false);
    }
  };
  if (navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(text).then(function(){ done(true); }, fallback);
  } else {
    fallback();
  }
}

/* ------------------------------------------------------------------ 事件 -- */
function bind(){
  var timer = null;
  el('q').addEventListener('input', function(){
    window.clearTimeout(timer);
    var value = this.value;
    timer = window.setTimeout(function(){ state.q = value; applyFilters(); }, 110);
  });

  el('provider').addEventListener('change', function(){ state.provider = this.value; applyFilters(); });
  el('year').addEventListener('change', function(){ state.year = this.value; applyFilters(); });
  el('onlyLinks').addEventListener('change', function(){ state.onlyLinks = this.checked; applyFilters(); });
  el('reset').addEventListener('click', function(){
    el('q').value = '';
    el('provider').value = '';
    el('year').value = '';
    el('onlyLinks').checked = false;
    state.q = ''; state.provider = ''; state.year = ''; state.onlyLinks = false;
    state.group = ''; state.slug = '';
    el('q').focus();
    applyFilters();
  });

  el('nav').addEventListener('click', function(event){
    var button = event.target.closest ? event.target.closest('.navbtn') : null;
    if (!button || !el('nav').contains(button)) return;
    var group = button.getAttribute('data-group') || '';
    var slug = button.getAttribute('data-slug') || '';
    if (slug){
      state.group = group; state.slug = slug; applyFilters(); closeNav();
      return;
    }
    // 一级分组：先折叠/展开，再作为筛选条件
    var list = button.nextElementSibling;
    var expanded = button.getAttribute('aria-expanded') === 'true';
    if (list && list.classList.contains('cats')){
      button.setAttribute('aria-expanded', expanded ? 'false' : 'true');
      if (button.getAttribute('data-group')) list.hidden = expanded;
    }
    state.group = group; state.slug = '';
    applyFilters();
    closeNav();
  });

  el('rows').addEventListener('click', function(event){
    var button = event.target.closest ? event.target.closest('.row') : null;
    if (!button) return;
    var idx = parseInt(button.getAttribute('data-idx'), 10);
    if (isNaN(idx) || !filtered[idx]) return;
    openDetail(filtered[idx]);
  });

  el('prev').addEventListener('click', function(){
    if (state.page > 1){ state.page--; refresh(); el('rows').scrollTop = 0; }
  });
  el('next').addEventListener('click', function(){
    state.page++; refresh(); el('rows').scrollTop = 0;
  });

  el('detail').addEventListener('click', function(event){
    var target = event.target;
    if (target.closest && target.closest('[data-copy]')){
      copyText(target.closest('[data-copy]').getAttribute('data-copy'), target.closest('[data-copy]'));
      return;
    }
    if (target.id === 'detailClose') closeDetail();
  });

  el('navToggle').addEventListener('click', function(){
    var open = document.body.classList.toggle('nav-open');
    this.setAttribute('aria-expanded', open ? 'true' : 'false');
  });
  el('backdrop').addEventListener('click', function(){ closeNav(); closeDetail(); });
  document.addEventListener('keydown', function(event){
    if (event.key === 'Escape'){ closeNav(); closeDetail(); }
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k'){
      event.preventDefault(); el('q').focus();
    }
  });
}

function closeNav(){
  document.body.classList.remove('nav-open');
  el('navToggle').setAttribute('aria-expanded', 'false');
}

function buildSelects(){
  var out = '<option value="">全部网盘（' + fmt(providers.length) + ' 类）</option>';
  for (var i = 0; i < providers.length; i++){
    out += '<option value="' + esc(providers[i].name) + '">'
        + esc(providers[i].name) + '（' + fmt(providers[i].count) + '）</option>';
  }
  el('provider').innerHTML = out;

  out = '<option value="">全部年份</option>';
  for (var y = 0; y < years.length; y++){
    out += '<option value="' + esc(years[y]) + '">' + esc(years[y]) + ' 年</option>';
  }
  el('year').innerHTML = out;
}

buildNav();
buildSelects();
bind();
refresh();
})();
</script>
</body>
</html>
"""


def render_html(payload: Dict[str, Any], db_path: Path) -> str:
    stats = payload["meta"]
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # 防止数据里出现 </script> 之类的序列把内联块截断
    data_json = (data_json.replace("<", "\\u003c")
                          .replace(">", "\\u003e")
                          .replace("&", "\\u0026"))
    note = header_note(stats, snapshot_text(db_path))
    total = f"{stats['total']:,}"
    html_text = (HTML_TEMPLATE
                 .replace("@@NOTE@@", html.escape(note, quote=False))
                 .replace("@@TOTAL@@", total)
                 .replace("@@DATA@@", f"{DATA_SCRIPT_OPEN}{data_json}</script>"))
    return html_text


# -------------------------------------------------------------------- 自检 ----
def run_self_check(text: str, payload: Dict[str, Any], catalog: List[Dict[str, Any]],
                   out_path: Path, db_path: Path) -> List[str]:
    """离线断言生成结果：结构、条数、导航节点、无外链 JS/CSS。返回通过项说明。"""
    failures: List[str] = []
    passed: List[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        if ok:
            passed.append(name if not detail else f"{name}（{detail}）")
        else:
            failures.append(name if not detail else f"{name}（{detail}）")

    # 1. 内联数据块可解析、条数一致
    match = re.search(r'<script id="data" type="application/json">(.*?)</script>', text, re.S)
    data: Dict[str, Any] = {}
    if match is None:
        check("内联数据块存在", False, '未找到 <script id="data" type="application/json">')
    else:
        try:
            data = json.loads(match.group(1))
            check("内联数据块可解析", True, f"{len(match.group(1)):,} 字符")
        except json.JSONDecodeError as exc:
            check("内联数据块可解析", False, str(exc))
            data = {}
    stats = payload["meta"]
    items = data.get("items") or []
    check("条目数与生成数据一致", len(items) == stats["total"],
          f"{len(items):,} / {stats['total']:,}")
    check("网盘链接总数与生成数据一致",
          sum(len(item.get("providers") or []) for item in items) == stats["link_total"],
          f"{stats['link_total']:,} 条")

    # 2. 字段完整性
    required = ("id", "title", "slug", "category", "subcategory", "published",
                "providers", "file_password", "unzip_password", "post_url", "tags", "excerpt")
    missing = 0
    bad_published = 0
    long_excerpt = 0
    bad_provider = 0
    for item in items:
        if any(key not in item for key in required):
            missing += 1
        published = item.get("published") or ""
        if published and not re.match(r"^\d{4}-\d{2}$", published):
            bad_published += 1
        if len(item.get("excerpt") or "") > EXCERPT_LIMIT:
            long_excerpt += 1
        for link in item.get("providers") or []:
            if not link.get("name") or not str(link.get("url") or "").startswith(("http://", "https://")):
                bad_provider += 1
    check("每条记录字段齐全", missing == 0, f"缺失 {missing} 条")
    check("published 为 YYYY-MM", bad_published == 0, f"异常 {bad_published} 条")
    check("excerpt 不超过 160 字", long_excerpt == 0, f"超长 {long_excerpt} 条")
    check("网盘条目含 name + http(s) url", bad_provider == 0, f"异常 {bad_provider} 条")

    # 3. 导航树：NAV_TREE 的每个一级分组 / 分类都有节点
    nav_nodes = data.get("nav") or []
    nav_groups = [node.get("name") for node in nav_nodes]
    expected_groups = [group["name"] for group in catalog]
    missing_groups = [name for name in expected_groups if name not in nav_groups]
    check("每个一级分组都有节点", not missing_groups,
          f"{len(nav_groups)} 个分组" + (f"，缺 {missing_groups}" if missing_groups else ""))
    nav_slugs = {child.get("slug") for node in nav_nodes for child in (node.get("children") or [])}
    expected_slugs = {leaf["slug"] for group in catalog for leaf in group["leaves"]}
    missing_slugs = sorted(expected_slugs - nav_slugs)
    check("NAV_TREE 的每个分类都有节点", not missing_slugs,
          f"{len(nav_slugs)} 个分类" + (f"，缺 {missing_slugs}" if missing_slugs else ""))
    group_names = set(nav_groups)
    stray = {item.get("category") for item in items} - group_names
    check("所有条目的分组都在导航树内", not stray, f"越界 {sorted(stray)}" if stray else "")
    group_sum = sum(int(node.get("count") or 0) for node in nav_nodes)
    check("分组计数合计等于条目数", group_sum == stats["total"], f"{group_sum:,} / {stats['total']:,}")
    child_sum = sum(int(child.get("count") or 0) for node in nav_nodes
                    for child in (node.get("children") or []))
    check("分类计数合计等于条目数", child_sum == stats["total"], f"{child_sum:,} / {stats['total']:,}")
    filter_names = {entry.get("name") for entry in (data.get("providers") or [])}
    used_names = {link.get("name") for item in items for link in (item.get("providers") or [])}
    check("网盘筛选项覆盖所有网盘", used_names <= filter_names,
          f"{len(used_names)} 类" + (f"，缺 {sorted(used_names - filter_names)}"
                                    if used_names - filter_names else ""))
    year_values = {item.get("published")[:4] for item in items if item.get("published")}
    missing_years = year_values - set(data.get("years") or [])
    check("年份筛选项覆盖所有年份", not missing_years,
          f"{len(data.get('years') or [])} 个年份" + (f"，缺 {sorted(missing_years)}"
                                                     if missing_years else ""))

    # 4. 无外链资源：脚本/样式全部内联
    script_tags = re.findall(r"<script\b[^>]*>", text, re.I)
    check("<script> 全部内联且只有 2 个", len(script_tags) == 2
          and not re.search(r"<script\b[^>]*\bsrc\s*=", text, re.I), f"{len(script_tags)} 个标签")
    check("没有 <link> 外部样式", not re.search(r"<link\b[^>]*\bhref\s*=", text, re.I))
    check("没有 @import / url(https:) 外链", not re.search(r"@import", text, re.I)
          and not re.search(r"url\(\s*[\"']?https?:", text, re.I))
    check("没有 <base>/<iframe>", not re.search(r"<\s*(base|iframe)\b", text, re.I))
    leaked = re.findall(r"</script", text, re.I)
    check("数据块未被 </script> 截断", len(leaked) == 2, f"{len(leaked)} 处 </script>")

    # 5. 顶部说明与产物信息
    note_fragment = header_note(stats, snapshot_text(db_path))
    check("顶部说明含抓取时间/条目数/网盘覆盖",
          "数据抓取快照" in text and f"{stats['total']:,}" in text
          and f"{stats['with_links']:,}" in text and "覆盖" in text)
    written = out_path.stat().st_size if out_path.exists() else -1
    check("文件落盘完整（大小与生成内容一致）", written == len(text.encode("utf-8")),
          human_size(written) if written >= 0 else "文件不存在")

    if failures:
        print("自检未通过：")
        for name in failures:
            print(f"  ✗ {name}")
        raise SystemExit(1)
    return passed


def check_js_syntax(text: str) -> Optional[str]:
    """可选的 JS 语法检查（有 node 才做，用 vm.Script 编译、不执行、不联网、不装依赖）。"""
    node = shutil.which("node")
    if not node:
        return None
    blocks = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", text, re.S)
    plain = [block for block in blocks if block.strip() and not block.strip().startswith("{")]
    if len(plain) != 1:
        return "inline script 数量异常，跳过"
    with tempfile.TemporaryDirectory() as tmp:
        script_path = Path(tmp) / "app.js"
        script_path.write_text(plain[0], encoding="utf-8")
        code = ("const fs=require('fs');const vm=require('vm');"
                "new vm.Script(fs.readFileSync(process.argv[1],'utf8'),{filename:'app.js'});")
        result = subprocess.run([node, "-e", code, str(script_path)],
                                capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        return (result.stderr or result.stdout).strip().splitlines()[-1][:200]
    return "OK"


# -------------------------------------------------------------------- CLI ----
def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="生成 gamers520 资源索引库的离线浏览页（单文件、只读 SQLite、不联网）")
    parser.add_argument("--db", default=str(DEFAULT_DB), help=f"SQLite 路径（默认 {DEFAULT_DB}）")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help=f"输出 HTML（默认 {DEFAULT_OUT}）")
    parser.add_argument("--limit", type=int, default=None, help="只取前 N 条（试跑用）")
    parser.add_argument("--no-check", action="store_true", help="跳过生成后的自检")
    return parser.parse_args(argv)


def display_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    db_path = Path(args.db).expanduser()
    out_path = Path(args.out).expanduser()
    if not db_path.exists():
        raise SystemExit(f"数据库不存在：{db_path}")
    if args.limit is not None and args.limit < 1:
        raise SystemExit("--limit 必须是正整数（不传则导出全部）")

    nav_tree = read_nav_tree()
    catalog = build_catalog(nav_tree)
    nav_leaf_count = count_nav_leaves(nav_tree)
    conn = open_readonly(db_path)
    try:
        payload = build_payload(conn, catalog, args.limit)
    finally:
        conn.close()

    if not payload["items"]:
        raise SystemExit("数据库里没有可用条目，未生成页面")

    text = render_html(payload, db_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.tmp")
    tmp_path.write_text(text, encoding="utf-8")
    os.replace(tmp_path, out_path)
    size = out_path.stat().st_size

    stats = payload["meta"]
    print(f"数据源：{display_path(db_path)}（只读，mode=ro）")
    print(f"条目：{stats['total']:,} 条 ｜ 含网盘链接 {stats['with_links']:,} 条"
          f"（{stats['with_links'] / stats['total']:.1%}）｜ 网盘链接 {stats['link_total']:,} 条"
          f" / {stats['provider_count']} 类网盘")
    print(f"导航：{stats['group_count']} 个一级分组 / {stats['category_count']} 个分类节点"
          f"（NAV_TREE {nav_leaf_count} 个分类 + 未分类兜底；"
          f"{stats['categories_with_posts']} 个有文章）")
    print(f"输出：{display_path(out_path)}（{human_size(size)}，{size:,} 字节）")

    if args.no_check:
        print("自检：已跳过（--no-check）")
        return 0

    passed = run_self_check(text, payload, catalog, out_path, db_path)
    print(f"自检：通过 {len(passed)} 项 —— " + "；".join(passed[:4]) + " …")
    js_result = check_js_syntax(text)
    if js_result is None:
        print("JS 语法：未找到 node，跳过（已用正则 + JSON 解析校验结构）")
    elif js_result == "OK":
        print("JS 语法：node vm.Script 编译通过（仅编译，不执行）")
    else:
        print(f"JS 语法：警告 —— {js_result}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
