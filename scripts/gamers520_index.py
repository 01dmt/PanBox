#!/usr/bin/env python3
"""把 gamers520 抓取分片合并成本地索引库。

站点是 WordPress：28 个真实分类被导航收敛成 8 个一级入口。产物按「一级分组 / 二级分类」
两级目录组织，并额外生成一棵层级总览树：

产物（默认 data/gamers520/）：
  gamers520.db             SQLite：posts / pan_links / post_categories
  export/posts.csv         每篇文章一行（按主分类归档）
  export/resources.csv     每篇文章 × 每个网盘一行（Excel 可直接开）
  export/resources.jsonl
  export/by_category.csv   文章 × 分类的多对多关系（slug + 分类名）
  export/missing.csv       还没拿到网盘链接的篇目清单（id/标题/分类/时间/原文链接/状态）
  export/duplicates.csv    同一作品重复投稿清单（标题归一化后相同）
  export/report.md         统计报告：覆盖率、一级分组/分类、网盘、年份、缺失链接、失效信号
  library/README.md        层级树总览（一级 → 二级）+ 分面汇总（网盘/年份/重复/缺链接）
  library/<NN-一级分组>/<slug-分类名>/<分类名>.md
                           每篇文章只出现在它的主分类目录里；超 CHUNK 条自动分批 -01/-02

用法：
  python3 scripts/gamers520_index.py                       # 全量：合并 + 导出 + 报告 + 目录
  python3 scripts/gamers520_index.py --group-by-provider   # 分类文件里再按网盘分组
  python3 scripts/gamers520_index.py --stats               # 只生成 DB + 报告（跳过 CSV/目录）
  python3 scripts/gamers520_index.py --limit 20 --db /tmp/x.db \\
      --export /tmp/export --library /tmp/library          # 小样本/临时目录试跑

只读本地 shards 文件，不发起任何网络请求。
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gamers520_report as report  # noqa: E402  标题归一化、查重与报告

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "gamers520"
DEFAULT_SHARDS = DATA / "shards"
DEFAULT_DB = DATA / "gamers520.db"
DEFAULT_EXPORT = DATA / "export"
DEFAULT_LIBRARY = DATA / "library"

# --------------------------------------------------------------- 站点导航 ----
# 站点是 WordPress，真实分类 28 个（data/gamers520/rest/vip-categories.json），
# 导航把它们收敛成 8 个一级入口。磁盘目录严格按「一级分组 / 二级分类」两层：
#   library/01-PC游戏/pcplay-PC_PLAY/PC_PLAY.md
# PC游戏里的「修改器」是导航上的三级小分组，只体现在目录树（README）和分类文件头里，
# 不做第三层目录，保证 22k 篇的路径可预测。
NAV_TREE = [
    {"name": "PC游戏", "children": [
        {"slug": "pcplay", "name": "PC PLAY"},
        {"slug": "pcsmall", "name": "PC小仓库[持续更新]"},
        {"name": "修改器", "children": [
            {"slug": "xgq", "name": "修改器"},
            {"slug": "offline-game-trainer", "name": "PC单机游戏修改器"},
        ]},
    ]},
    {"name": "PC移植游戏", "children": [
        {"slug": "yzb-2", "name": "移植P"},
        {"slug": "cmdw", "name": "转载CMDW"},
    ]},
    {"name": "Switch", "children": [
        {"slug": "gameswitch", "name": "Switch游戏下载"},
        {"slug": "yzb", "name": "移植N"},
        {"slug": "jinshouzhi", "name": "加藤之指（金手指）"},
        {"slug": "3ajuzuo", "name": "3A巨作"},
        {"slug": "switch2", "name": "Switch2"},
        {"slug": "switch2mn", "name": "Switch2模拟器整合版"},
        {"slug": "zhuti", "name": "switch主题"},
    ]},
    {"name": "模拟器与虚拟机", "children": [
        {"slug": "zhangji", "name": "掌机资源大全"},
        {"slug": "console-emulator", "name": "模拟器"},
        {"slug": "hypervisor-only-releases", "name": "虚拟机"},
    ]},
    {"name": "榜单与精选", "children": [
        {"slug": "ign-hot", "name": "IGN必玩推荐榜"},
        {"slug": "remen", "name": "热门"},
        {"slug": "sy", "name": "神隐"},
        {"slug": "cth", "name": "CTH"},
        {"slug": "shen", "name": "[神の贴]"},
    ]},
    {"name": "语言与补丁", "children": [
        {"slug": "zhongwen", "name": "中文"},
        {"slug": "yingwen", "name": "英文"},
        {"slug": "yrw", "name": "英-日文"},
        {"slug": "buding-dlc", "name": "更新"},
    ]},
    {"name": "其他", "children": [
        {"slug": "ting", "name": "听我所听"},
        {"slug": "pijiu", "name": "啤酒炸鸡系列"},
        {"slug": "gj", "name": "工具"},
    ]},
    {"name": "未分类", "children": []},  # 没有分类的文章
]
UNCATEGORIZED = ("uncategorized", "未分类")
UNKNOWN_ORDER = 900  # 导航表里没有的新分类排在最后
NO_LINK_GROUP = "无网盘链接"
CHUNK = 1000  # 每个 markdown 文件最多收录条数（超出自动分批）

# 站点把很多网盘的 provider 写成 other，按域名再归并一次，统计才不会被「其他网盘」吃掉
HOST_PROVIDERS = [
    ("pan.baidu.com", "baidu", "百度网盘"),
    ("cloud.189.cn", "tianyi", "天翼云盘"),
    ("pan.quark.cn", "quark", "夸克网盘"),
    ("pan.xunlei.com", "xunlei", "迅雷网盘"),
    ("aliyundrive.com", "aliyundrive", "阿里云盘"),
    ("alipan.com", "aliyundrive", "阿里云盘"),
    ("115cdn.com", "115", "115网盘"),
    ("115.com", "115", "115网盘"),
    ("123865.com", "123", "123网盘"),
    ("123pan.com", "123", "123网盘"),
    ("caiyun.139.com", "caiyun", "移动云盘"),
    ("share.weiyun.com", "weiyun", "腾讯微云"),
    ("lanzou", "lanzou", "蓝奏云"),
    ("guangyapan.com", "guangya", "光鸭云盘"),
    ("drive.google.com", "google", "Google Drive"),
    ("mega.nz", "mega", "MEGA"),
]
GENERIC_PROVIDERS = {"", "other", "unknown", "none"}
GENERIC_NAMES = {"", "其他网盘", "其它网盘", "其他", "未知", "未知网盘"}
SCALAR_FIELDS = ("url", "title", "published", "updated_text", "file_password",
                 "unzip_password", "cover", "excerpt", "landing_url", "error")
LIST_FIELDS = ("categories", "category_slugs", "tags")


def _build_nav() -> tuple[dict[str, dict], list[dict]]:
    """把 NAV_TREE 展开成 catalog（slug -> 位置信息）和供 README 渲染的节点树。"""
    catalog: dict[str, dict] = {}
    nodes: list[dict] = []
    order = 0

    def walk(group_name: str, group_order: int, children: list[dict],
             parent: dict, sub_name: str) -> None:
        nonlocal order
        for child in children:
            if "children" in child:
                sub_node = {"kind": "sub", "name": child["name"], "children": []}
                parent["children"].append(sub_node)
                walk(group_name, group_order, child["children"], sub_node, child["name"])
                continue
            order += 1
            slug = child["slug"]
            catalog[slug] = {
                "slug": slug, "name": child["name"],
                "group": group_name, "group_order": group_order,
                "sub": sub_name, "order": order,
            }
            parent["children"].append({"kind": "cat", "slug": slug})

    for index, group in enumerate(NAV_TREE, 1):
        group_node = {"kind": "group", "name": group["name"], "order": index,
                      "children": []}
        walk(group["name"], index, group["children"], group_node, "")
        nodes.append(group_node)

    slug, name = UNCATEGORIZED
    order += 1
    catalog[slug] = {"slug": slug, "name": name, "group": "未分类",
                     "group_order": len(NAV_TREE), "sub": "", "order": order}
    nodes[-1]["children"].append({"kind": "cat", "slug": slug})
    return catalog, nodes


CATALOG, NAV_NODES = _build_nav()
UNCATEGORIZED_SLUG = UNCATEGORIZED[0]
NAME_TO_SLUG = {info["name"]: slug for slug, info in CATALOG.items()}
OTHER_GROUP_ORDER = next(
    (node["order"] for node in NAV_NODES if node["name"] == "其他"), len(NAV_TREE) - 1
)


# ---------------------------------------------------------------- 记录读取 ----
def _as_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)[:200]
    return str(value)


def _as_list(value) -> list[str]:
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            text = _as_text(item).strip()
            if text and text not in out:
                out.append(text)
        return out
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    return []


def _coerce_id(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit() and int(text) > 0:
            return int(text)
    return None


def resolve_provider(provider, provider_name, url: str) -> tuple[str, str]:
    """把 provider / provider_name 规范化；`other` 这类笼统值按链接域名再猜一次。"""
    key = _as_text(provider).strip().lower()
    name = _as_text(provider_name).strip()
    if key in GENERIC_PROVIDERS or name in GENERIC_NAMES:
        host = urlparse(url).netloc.lower()
        if host:
            for needle, pkey, pname in HOST_PROVIDERS:
                if needle in host:
                    return pkey, pname
    return key or "other", name or "其他网盘"


def normalize_pans(raw_pans) -> tuple[list[dict], int]:
    """清洗 pans：丢掉非对象/无 URL 的条目、同一记录内的重复 URL。返回 (pans, 丢弃数)。"""
    pans: list[dict] = []
    seen: set[str] = set()
    dropped = 0
    for item in raw_pans if isinstance(raw_pans, (list, tuple)) else []:
        if not isinstance(item, dict):
            dropped += 1
            continue
        url = _as_text(item.get("url")).strip()
        if not url or url in seen:
            dropped += 1
            continue
        seen.add(url)
        key, name = resolve_provider(item.get("provider"), item.get("provider_name"), url)
        pans.append(
            {
                "provider": key,
                "provider_name": name,
                "provider_raw": _as_text(item.get("provider")).strip(),
                "url": url,
                "pwd": _as_text(item.get("pwd")).strip(),
            }
        )
    return pans, dropped


def normalize_record(raw: dict) -> tuple[dict, int]:
    rec = {field: _as_text(raw.get(field)).strip() for field in SCALAR_FIELDS}
    for field in LIST_FIELDS:
        rec[field] = _as_list(raw.get(field))
    rec["pans"], dropped = normalize_pans(raw.get("pans"))
    rec["title"] = re.sub(r"\s+", " ", rec["title"]).strip()
    return rec, dropped


def merge_records(left: dict, right: dict) -> dict:
    """同一个 id 出现在多个分片里：保留字段更全的一条，缺的字段和网盘链接互补。
    排序基准里 pans 数量权重最高，所以「pans 更多的记录」被优先保留。"""
    def richness(rec: dict) -> tuple:
        return (
            len(rec["pans"]),
            bool(rec["title"]),
            bool(rec["categories"]),
            not rec["error"],
            sum(1 for f in SCALAR_FIELDS if rec.get(f)),
        )

    base, other = (left, right) if richness(left) >= richness(right) else (right, left)
    merged = dict(base)
    merged["pans"] = [dict(p) for p in base["pans"]]
    for field in SCALAR_FIELDS:
        if not merged.get(field) and other.get(field):
            merged[field] = other[field]
    for field in LIST_FIELDS:
        merged[field] = list(base.get(field) or [])
        for value in other.get(field) or []:
            if value not in merged[field]:
                merged[field].append(value)
    by_url = {p["url"]: p for p in merged["pans"]}
    for pan in other["pans"]:
        current = by_url.get(pan["url"])
        if current is None:
            copy = dict(pan)
            merged["pans"].append(copy)
            by_url[copy["url"]] = copy
        elif not current.get("pwd") and pan.get("pwd"):
            current["pwd"] = pan["pwd"]
    return merged


def load_records(shards_dir: Path, limit: int | None = None) -> tuple[dict[int, dict], dict]:
    """读取全部分片（容错：空行、坏/半行 JSON、非对象、非法 id、id 重复互补）。"""
    counters: Counter = Counter()
    samples: list[str] = []
    best: dict[int, dict] = {}
    files = sorted(shards_dir.glob("*.jsonl"))
    counters["shard_files"] = len(files)
    for path in files:
        try:
            handle = path.open("r", encoding="utf-8", errors="replace")
        except OSError as exc:
            counters["unreadable_files"] += 1
            samples.append(f"{path.name}: 无法读取（{exc.__class__.__name__}）")
            continue
        with handle:
            for lineno, line in enumerate(handle, 1):
                counters["lines"] += 1
                line = line.strip().lstrip("\ufeff")
                if not line:
                    counters["blank"] += 1
                    continue
                try:
                    raw = json.loads(line)
                except (json.JSONDecodeError, ValueError) as exc:
                    counters["bad_json"] += 1
                    if len(samples) < 5:
                        msg = getattr(exc, "msg", str(exc))
                        samples.append(f"{path.name}:{lineno} JSON 损坏/半行（{msg}）")
                    continue
                if not isinstance(raw, dict):
                    counters["bad_record"] += 1
                    if len(samples) < 5:
                        samples.append(f"{path.name}:{lineno} 不是 JSON 对象")
                    continue
                post_id = _coerce_id(raw.get("id"))
                if post_id is None:
                    counters["bad_id"] += 1
                    if len(samples) < 5:
                        samples.append(f"{path.name}:{lineno} id 不可用")
                    continue
                rec, dropped = normalize_record(raw)
                counters["pans_dropped"] += dropped
                current = best.get(post_id)
                if current is None:
                    best[post_id] = rec
                else:
                    counters["id_merged"] += 1
                    best[post_id] = merge_records(current, rec)

    ordered = dict(sorted(best.items()))
    if limit is not None:
        if limit < 0:
            limit = 0
        ordered = dict(list(ordered.items())[:limit])
        counters["limited"] = limit
    counters["records"] = len(ordered)
    counters["empty_title"] = sum(1 for rec in ordered.values() if not rec["title"])
    counters["no_pans"] = sum(1 for rec in ordered.values() if not rec["pans"])
    counters["with_pans"] = counters["records"] - counters["no_pans"]
    counters["pan_links"] = sum(len(rec["pans"]) for rec in ordered.values())
    return ordered, {"counters": dict(counters), "samples": samples}


# ------------------------------------------------------------------ 分类 ----
def category_pairs(rec: dict) -> list[tuple[str, str]]:
    """把一条记录的 categories / category_slugs 对齐成 [(slug, 分类名)]，按导航名归一。"""
    slugs = rec.get("category_slugs") or []
    names = rec.get("categories") or []
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for index in range(max(len(slugs), len(names))):
        slug = slugs[index] if index < len(slugs) else ""
        name = names[index] if index < len(names) else ""
        if not slug and name:
            slug = NAME_TO_SLUG.get(name, "")
        if not slug and not name:
            continue
        info = CATALOG.get(slug)
        display = info["name"] if info else (name or slug)
        key = slug or display
        if key in seen:
            continue
        seen.add(key)
        pairs.append((slug, display))
    return pairs


def primary_category(rec: dict) -> tuple[str, str]:
    """主分类：沿用既有规则——按文章自身的分类顺序，取第一个能对上站点分类表的 slug。

    站点每篇文章常同时挂「平台分类 + 中文/英文 + 更新」等多个分类（如
    `IGN必玩推荐榜 / PC PLAY`），文章自身的顺序就是站点排序，主分类按它走，
    这样每篇文章只出现在一个目录里，且和改版前的归档一致。
    """
    pairs = category_pairs(rec)
    for slug, _ in pairs:
        if slug in CATALOG:
            return slug, CATALOG[slug]["name"]
    if pairs:
        slug, name = pairs[0]
        return (slug or "unknown"), name
    return UNCATEGORIZED


def category_location(slug: str, name: str) -> dict:
    """slug -> 目录位置信息；导航表里没有的新分类落到「其他」组。"""
    info = CATALOG.get(slug)
    if info:
        return info
    return {
        "slug": slug or "unknown",
        "name": name or slug or "未知分类",
        "group": "其他",
        "group_order": OTHER_GROUP_ORDER,
        "sub": "",
        "order": UNKNOWN_ORDER,
    }


# --------------------------------------------------------------------- DB ----
def build_db(records: dict[int, dict], db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        stale = Path(str(db_path) + suffix)
        if stale.exists():
            stale.unlink()
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        CREATE TABLE posts (
            id INTEGER PRIMARY KEY,
            url TEXT NOT NULL,
            title TEXT,
            title_key TEXT,
            primary_slug TEXT,
            primary_category TEXT,
            categories TEXT,
            published TEXT,
            updated_text TEXT,
            file_password TEXT,
            unzip_password TEXT,
            cover TEXT,
            tags TEXT,
            excerpt TEXT,
            landing_url TEXT,
            status TEXT,
            pan_count INTEGER
        );
        CREATE TABLE pan_links (
            post_id INTEGER NOT NULL REFERENCES posts(id),
            provider TEXT NOT NULL,
            provider_name TEXT NOT NULL,
            provider_raw TEXT,
            url TEXT NOT NULL,
            pwd TEXT,
            PRIMARY KEY (post_id, url)
        );
        CREATE TABLE post_categories (
            post_id INTEGER NOT NULL REFERENCES posts(id),
            slug TEXT NOT NULL,
            name TEXT NOT NULL,
            PRIMARY KEY (post_id, slug)
        );
        CREATE INDEX idx_posts_cat ON posts(primary_slug);
        CREATE INDEX idx_posts_title_key ON posts(title_key);
        CREATE INDEX idx_pan_provider ON pan_links(provider);
        CREATE INDEX idx_post_categories_slug ON post_categories(slug);
        """
    )
    for post_id, rec in records.items():
        slug, name = primary_category(rec)
        pairs = category_pairs(rec)
        pans = rec["pans"]
        status = "ok" if pans else (rec["error"] or "no_pan_link")
        conn.execute(
            "INSERT OR REPLACE INTO posts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                post_id,
                rec["url"] or f"https://vip.gamers520.com/{post_id}.html",
                rec["title"],
                report.title_key(rec["title"]),
                slug,
                name,
                " / ".join(display for _, display in pairs),
                rec["published"],
                rec["updated_text"],
                rec["file_password"],
                rec["unzip_password"],
                rec["cover"],
                ", ".join(rec["tags"]),
                rec["excerpt"],
                rec["landing_url"],
                status,
                len(pans),
            ),
        )
        for pan in pans:
            conn.execute(
                "INSERT OR REPLACE INTO pan_links VALUES (?,?,?,?,?,?)",
                (post_id, pan["provider"], pan["provider_name"], pan["provider_raw"],
                 pan["url"], pan["pwd"]),
            )
        if not pairs:
            pairs = [(UNCATEGORIZED_SLUG, UNCATEGORIZED[1])]
        for cat_slug, cat_name in pairs:
            conn.execute(
                "INSERT OR REPLACE INTO post_categories VALUES (?,?,?)",
                (post_id, cat_slug or "unknown", cat_name),
            )
    conn.commit()
    return conn


# ------------------------------------------------------------------ 导出 ----
def write_exports(conn: sqlite3.Connection, export_dir: Path) -> None:
    export_dir.mkdir(parents=True, exist_ok=True)
    flat_sql = """
        SELECT p.id, p.title, p.primary_category, p.categories, p.published, p.updated_text,
               p.file_password, p.unzip_password, l.provider_name, l.url, l.pwd,
               p.url AS post_url, p.status
        FROM posts p LEFT JOIN pan_links l ON l.post_id = p.id
        ORDER BY p.primary_slug, p.id
    """
    posts_sql = (
        "SELECT p.id,p.title,p.primary_category,p.categories,p.published,p.updated_text,"
        "p.file_password,p.unzip_password,p.url,p.status,COUNT(l.url) "
        "FROM posts p LEFT JOIN pan_links l ON l.post_id=p.id GROUP BY p.id ORDER BY p.id"
    )
    posts = conn.execute(posts_sql).fetchall()
    with (export_dir / "posts.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["文章ID", "标题", "主分类", "全部分类", "发布时间", "更新时间",
                         "文件密码", "解压密码", "原文链接", "状态", "网盘数"])
        writer.writerows(posts)

    cursor = conn.execute(flat_sql)
    columns = [d[0] for d in cursor.description]
    with (export_dir / "resources.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["文章ID", "标题", "主分类", "全部分类", "发布时间", "更新时间",
                         "文件密码", "解压密码", "网盘", "分享链接", "提取码", "原文链接", "状态"])
        for row in cursor:
            writer.writerow(row)

    with (export_dir / "resources.jsonl").open("w", encoding="utf-8") as fh:
        for row in conn.execute(flat_sql):
            fh.write(json.dumps(dict(zip(columns, row)), ensure_ascii=False) + "\n")

    # 待补清单：还没拿到网盘链接的文章（状态非 ok），方便人工核对或交给别的工具补抓
    missing = conn.execute(
        "SELECT p.id, p.title, p.primary_category, p.published, p.url, p.status,"
        " coalesce(p.landing_url,''), coalesce(p.title_key,'')"
        " FROM posts p WHERE p.status <> 'ok' ORDER BY p.published DESC"
    ).fetchall()
    # 同一款游戏的重复投稿里若已有拿到链接的，直接给出它的 id，省得再去抓
    sibling = {}
    for tid, pid in conn.execute(
        "SELECT p.title_key, p.id FROM posts p"
        " WHERE coalesce(p.title_key,'') <> ''"
        "   AND EXISTS (SELECT 1 FROM pan_links l WHERE l.post_id = p.id)"
    ):
        sibling.setdefault(tid, pid)
    with (export_dir / "missing.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["文章ID", "标题", "主分类", "发布时间", "原文链接", "状态", "落地页",
                         "同款已有链接的文章ID"])
        for row in missing:
            writer.writerow(list(row[:7]) + [sibling.get(row[7], "")])


# --------------------------------------------------------------- Markdown ----
def slugify(text: str) -> str:
    text = re.sub(r'[\\/:*?"<>|\s]+', "_", text or "")
    return text.strip("_")[:60] or "untitled"


def _pct(part: int, total: int) -> str:
    return f"{part / total:.1%}" if total else "—"


def _group_dir_name(location: dict) -> str:
    return f"{location['group_order']:02d}-{slugify(location['group'])}"


def _category_dir_name(location: dict) -> str:
    return f"{slugify(location['slug'])}-{slugify(location['name'])}"


def _category_dir(library_dir: Path, location: dict) -> Path:
    return library_dir / _group_dir_name(location) / _category_dir_name(location)


def _entry_block(post: dict, links: list[dict], level: int,
                 dup_map: dict[int, list[int]]) -> list[str]:
    """一条资源 = 一个标题 + 元信息（含全部分类）+ 各网盘链接 + 密码 + 原文链接。"""
    title = post["title"] or f"文章 {post['id']}"
    lines = [f"{'#' * level} {title}", ""]
    meta = [f"全部分类：{post['categories'] or '未分类'}"]
    if post["published"]:
        meta.append(f"发布 {post['published'][:10]}")
    if post["updated"]:
        meta.append(f"更新 {post['updated']}")
    meta.append(f"文章 #{post['id']}")
    lines.append("- " + " ｜ ".join(meta))
    lines.append(f"- 原文：{post['url']}")
    for link in links:
        pwd = report.link_pwd(link)
        tail = f"（提取码 `{pwd}`）" if pwd else "（无提取码）"
        lines.append(f"- {link['name']}：{link['url']}{tail}")
    if post["file_password"]:
        lines.append(f"- 文件密码：`{post['file_password']}`")
    if post["unzip_password"]:
        lines.append(f"- 解压密码：`{post['unzip_password']}`")
    siblings = dup_map.get(post["id"])
    if siblings:
        refs = "、".join(f"#{pid}" for pid in siblings)
        lines.append(f"- ⚠️ 疑似重复投稿：同作品另有 {len(siblings)} 篇（{refs}）")
    keyword = report.stale_keyword(post["title"])
    if keyword:
        lines.append(f"- ⚠️ 标题含失效信号：「{keyword}」")
    if not links:
        lines.append(f"- ⚠️ 未抓到网盘链接（{post['status']}）")
    lines.append("")
    return lines


def _chunk_name(name: str, index: int, total: int) -> str:
    suffix = "" if total == 1 else f"-{index:02d}"
    return f"{slugify(name)}{suffix}.md"


def _reset_library(library_dir: Path) -> None:
    """幂等清理：删掉上一轮生成的全部 markdown 与目录（含旧命名 00-…/900-…）。"""
    resolved = library_dir.resolve()
    if resolved == ROOT or resolved.parent == resolved:
        raise ValueError(f"拒绝清理可疑目录：{library_dir}")
    library_dir.mkdir(parents=True, exist_ok=True)
    for child in sorted(library_dir.iterdir()):
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        elif child.suffix == ".md":
            child.unlink()


def write_library(conn: sqlite3.Connection, library_dir: Path, stats: dict,
                  group_by_provider: bool = False) -> dict:
    _reset_library(library_dir)

    posts = report.load_posts(conn)
    links = report.load_links(conn)
    groups = report.group_duplicates(posts, links)
    dup_map: dict[int, list[int]] = {}
    for group in groups:
        ids = [p["id"] for p in group["posts"]]
        for pid in ids:
            dup_map[pid] = [other for other in ids if other != pid]

    posts.sort(key=lambda p: (p["published"] or "", p["id"]), reverse=True)
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for post in posts:
        by_cat[post["slug"]].append(post)

    relation_by_slug = dict(
        conn.execute("SELECT slug, COUNT(*) FROM post_categories GROUP BY slug").fetchall()
    )
    relations = sum(relation_by_slug.values())

    cat_stats: dict[str, dict] = {}
    dirs: list[str] = []
    for slug, items in by_cat.items():
        location = category_location(slug, items[0]["category"])
        cat_links = [link for item in items for link in links.get(item["id"], [])]
        with_links = sum(1 for item in items if links.get(item["id"]))
        missing_pwd = sum(1 for link in cat_links if not report.link_pwd(link))
        dup_posts = sum(1 for item in items if item["id"] in dup_map)
        provider_counts = Counter(link["name"] for link in cat_links)
        provider_posts: dict[str, set[int]] = defaultdict(set)
        for item in items:
            for link in links.get(item["id"], []):
                provider_posts[link["name"]].add(item["id"])

        folder = _category_dir(library_dir, location)
        folder.mkdir(parents=True, exist_ok=True)
        dirs.append(f"{_group_dir_name(location)}/{_category_dir_name(location)}")

        # 条目分组：默认按发布时间倒序；--group-by-provider 时按主网盘分组（组内仍按时间）
        def _primary_name(item: dict) -> str:
            item_links = links.get(item["id"]) or []
            return item_links[0]["name"] if item_links else NO_LINK_GROUP

        entries: list[tuple[str, dict]] = []
        group_totals: dict[str, int] = {}
        if group_by_provider:
            buckets: dict[str, list[dict]] = defaultdict(list)
            for item in items:
                buckets[_primary_name(item)].append(item)
            group_order = sorted(
                buckets, key=lambda g: (g == NO_LINK_GROUP, -len(buckets[g]), g)
            )
            group_totals = {name_: len(bucket) for name_, bucket in buckets.items()}
            entries = [(name_, item) for name_ in group_order for item in buckets[name_]]
        else:
            group_order = [""]
            entries = [("", item) for item in items]

        chunks = [entries[i: i + CHUNK] for i in range(0, len(entries), CHUNK)] or [[]]
        for chunk_index, chunk in enumerate(chunks, 1):
            part = "" if len(chunks) == 1 else f"（第 {chunk_index}/{len(chunks)} 批）"
            lines = [
                f"# {location['name']}{part}",
                "",
                f"> 自动生成，勿手工编辑。来源：`{stats['db_path'] or 'gamers520.db'}`，"
                f"生成于 {stats['generated_at']}。原始记录全部保留，"
                "重复投稿只在报告里标注。",
                "",
                f"- 一级分组：{location['group']}（`{_group_dir_name(location)}/`）",
                f"- 分类：`{location['slug']}` {location['name']}"
                + (f"（站内二级分组：{location['sub']}）" if location["sub"] else ""),
                f"- 本分类文章：**{len(items)}** 篇",
                f"- 有网盘链接：**{with_links}** 篇（{_pct(with_links, len(items))}）",
                f"- 网盘链接：**{len(cat_links)}** 条（其中 {missing_pwd} 条缺提取码）",
                f"- 疑似重复投稿：**{dup_posts}** 篇",
                f"- 本文件：第 {chunk_index}/{len(chunks)} 批，{len(chunk)} 篇",
                "",
                "## 网盘分布",
                "",
                "| 网盘 | 链接数 | 覆盖文章 |",
                "| --- | --- | --- |",
            ]
            for provider_name, count in sorted(provider_counts.items(),
                                               key=lambda kv: (-kv[1], kv[0])):
                lines.append(f"| {provider_name} | {count} | {len(provider_posts[provider_name])} |")
            if not provider_counts:
                lines.append("| （无） | 0 | 0 |")
            if group_by_provider:
                lines += [
                    "",
                    "## 网盘分组（二级目录）",
                    "",
                    "> 按每条资源的首个网盘分组；多网盘资源只出现在它的首个网盘分组里，"
                    "其余网盘链接仍列在该条目下。",
                    "",
                ]
                for group_name in group_order:
                    lines.append(f"- {group_name}：{group_totals[group_name]} 篇")
            lines += ["", "---", ""]

            current_group = None
            for group_name, item in chunk:
                item_links = links.get(item["id"], [])
                if group_by_provider:
                    if group_name != current_group:
                        current_group = group_name
                        in_chunk = sum(1 for gname, _ in chunk if gname == group_name)
                        in_all = group_totals.get(group_name, in_chunk)
                        note = (f"{in_chunk} 篇" if in_chunk == in_all
                                else f"本批 {in_chunk} 篇 / 共 {in_all} 篇")
                        lines += [f"## {group_name}（{note}）", ""]
                    lines.extend(_entry_block(item, item_links, 3, dup_map))
                else:
                    lines.extend(_entry_block(item, item_links, 2, dup_map))

            (folder / _chunk_name(location["name"], chunk_index, len(chunks))).write_text(
                "\n".join(lines), encoding="utf-8"
            )

        cat_stats[slug] = {
            "slug": slug,
            "name": location["name"],
            "group": location["group"],
            "group_order": location["group_order"],
            "sub": location["sub"],
            "order": location["order"],
            "total": len(items),
            "with_links": with_links,
            "links": len(cat_links),
            "dup_posts": dup_posts,
            "folder": f"{_group_dir_name(location)}/{_category_dir_name(location)}",
            "files": len(chunks),
        }

    # 0 篇主分类文章的分类也建目录，保证 library/ 与站点导航 1:1
    placeholders = _write_placeholders(library_dir, cat_stats, relation_by_slug, stats)
    dirs.extend(placeholders)
    _write_readme(library_dir, stats, cat_stats, relations, relation_by_slug)
    return {
        "categories": cat_stats,
        "placeholders": placeholders,
        "dirs": dirs,
        "groups": len(NAV_NODES),
        "files": len(list(library_dir.rglob("*.md"))),
    }


def _write_placeholders(library_dir: Path, cat_stats: dict[str, dict],
                        relation_by_slug: dict[str, int], stats: dict) -> list[str]:
    """给「0 篇主分类文章」的二级分类也建目录（内含 `_空目录说明.md`）。

    这样 library/ 的一级 + 二级目录结构和站点导航完全对应；文章本身仍只落在主分类目录里。
    """
    created: list[str] = []
    for slug, location in CATALOG.items():
        if slug in cat_stats:
            continue
        folder = _category_dir(library_dir, location)
        folder.mkdir(parents=True, exist_ok=True)
        linked = relation_by_slug.get(slug, 0)
        if linked:
            summary = (f"本分类当前 0 篇以它为主分类的文章，另有 {linked:,} 篇在别的目录"
                       "（见 `export/by_category.csv`）")
        else:
            summary = "本分类当前 0 篇主分类文章，也没有其它文章关联到它（本期站点没发这个分类的内容）"
        lines = [
            f"# {location['name']}（空目录）",
            "",
            f"> {summary}。",
            "",
            f"- 一级分组：{location['group']}（`{_group_dir_name(location)}/`）",
            f"- 分类：`{slug}` {location['name']}"
            + (f"（站内二级分组：{location['sub']}）" if location["sub"] else ""),
            "- 主分类文章：0 篇",
            f"- 关联文章：{linked:,} 篇（这些文章同时属于本分类，主分类在别的目录）",
            f"- 生成时间：{stats['generated_at']}；数据源：`{stats['db_path'] or 'gamers520.db'}`",
            "",
            "## 怎么查这些文章",
            "",
            "```sql",
            "SELECT p.id, p.title FROM post_categories c "
            f"JOIN posts p ON p.id = c.post_id WHERE c.slug = '{slug}' ORDER BY p.id;",
            "```",
            "",
            "也可以直接按「分类slug」筛 `export/by_category.csv`，或查上面的 SQLite。",
        ]
        (folder / "_空目录说明.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        created.append(f"{_group_dir_name(location)}/{_category_dir_name(location)}")
    return created


def _nav_totals(cat_stats: dict[str, dict]) -> tuple[dict[str, list[int]],
                                                     dict[tuple[str, str], list[int]]]:
    """按导航树累计一级分组 / 站内二级分组的（条数, 有链接数）。"""
    group_totals: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    sub_totals: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])

    def walk(nodes: list[dict], group: str, sub: str) -> None:
        for node in nodes:
            if node["kind"] == "sub":
                walk(node["children"], group, node["name"])
                continue
            if node["kind"] != "cat":
                continue
            stat = cat_stats.get(node["slug"])
            if not stat:
                continue
            group_totals[group][0] += stat["total"]
            group_totals[group][1] += stat["with_links"]
            if sub:
                sub_totals[(group, sub)][0] += stat["total"]
                sub_totals[(group, sub)][1] += stat["with_links"]

    for group_node in NAV_NODES:
        walk(group_node["children"], group_node["name"], "")
    return group_totals, sub_totals


def _write_readme(library_dir: Path, stats: dict, cat_stats: dict[str, dict],
                  relations: int, relations_by_slug: dict[str, int]) -> None:
    total = stats["total"]
    group_totals, sub_totals = _nav_totals(cat_stats)
    quality = stats.get("quality") or {}
    lines = [
        "# gamers520 资源索引库",
        "",
        f"- 生成时间：{stats['generated_at']}",
        f"- SQLite：`{stats['db_path'] or 'gamers520.db'}`（posts {stats['total']:,} / "
        f"pan_links {stats['links']:,} / 文章×分类关系 {relations:,}）",
        f"- 数据源分片：{quality.get('shard_files', 0)} 个，读取 {quality.get('lines', 0)} 行，"
        f"损坏/半行 JSON {quality.get('bad_json', 0)} 行",
        f"- 统计报告：[../export/report.md](../export/report.md)"
        f" ｜ 分类关系：[../export/by_category.csv](../export/by_category.csv)"
        f" ｜ 重复投稿：[../export/duplicates.csv](../export/duplicates.csv)",
        "",
        "## 总览",
        "",
        "| 指标 | 数值 |",
        "| --- | --- |",
        f"| 文章总数 | **{total}** |",
        f"| 有网盘链接 | **{stats['with_links']}**（{_pct(stats['with_links'], total)}） |",
        f"| 网盘链接 | **{stats['links']}** 条"
        f"（{stats['links'] - stats['links_with_pwd']} 条缺提取码） |",
        f"| 疑似重复投稿 | {stats['duplicates']['group_count']} 组 / "
        f"{stats['duplicates']['post_count']} 篇 |",
        f"| 标题含失效信号 | {len(stats['stale'])} 篇 |",
        f"| 未抓到网盘链接 | {len(stats['missing'])} 篇 |",
        f"| 一级分组 / 分类目录 / 文件 | {len(NAV_NODES)} / {len(CATALOG)} / "
        f"{len(list(library_dir.rglob('*.md')))} |",
        "",
        "## 导航树（一级分组 → 二级分类）",
        "",
        "> 每篇文章只出现在它的**主分类**目录里（多分类文章见 "
        "[by_category.csv](../export/by_category.csv)）；括号内是「篇数 ｜ 有网盘链接」。"
        "「0 篇」表示没有文章以该分类为主分类（这类分类也建了目录，里面有 `_空目录说明.md`，"
        "写了关联文章数与查询语句）。",
        "",
    ]

    def render(nodes: list[dict], depth: int, group: str) -> None:
        indent = "  " * depth
        for node in nodes:
            if node["kind"] == "group":
                counts = group_totals.get(node["name"], [0, 0])
                lines.append(
                    f"{indent}- **{node['name']}**（{counts[0]:,} 篇 ｜ "
                    f"有网盘链接 {counts[1]:,}）"
                )
                render(node["children"], depth + 1, node["name"])
            elif node["kind"] == "sub":
                counts = sub_totals.get((group, node["name"]), [0, 0])
                lines.append(
                    f"{indent}- **{node['name']}**（{counts[0]:,} 篇 ｜ "
                    f"有网盘链接 {counts[1]:,}）"
                )
                render(node["children"], depth + 1, group)
            else:
                location = CATALOG[node["slug"]]
                label = f"{location['slug']} {location['name']}"
                stat = cat_stats.get(node["slug"])
                if not stat:
                    location = CATALOG[node["slug"]]
                    folder = (f"{_group_dir_name(location)}/"
                              f"{_category_dir_name(location)}")
                    linked = relations_by_slug.get(node["slug"], 0)
                    note = f"关联 {linked:,} 篇在别的目录" if linked else "本期站点无内容"
                    lines.append(
                        f"{indent}- [{label}](./{folder}/) — 0 篇（空目录说明：{note}）"
                    )
                    continue
                extra = f"；{stat['files']} 个文件" if stat["files"] > 1 else ""
                lines.append(
                    f"{indent}- [{label}](./{stat['folder']}/) — {stat['total']:,} 篇"
                    f"（有链接 {stat['with_links']:,}{extra}）"
                )

    render(NAV_NODES, 0, "")

    lines += [
        "",
        "## 分面汇总",
        "",
        "### 网盘分布",
        "",
        "| 网盘 | 链接数 | 覆盖文章 | 缺提取码 |",
        "| --- | --- | --- | --- |",
    ]
    for prov in stats["providers"]:
        lines.append(
            f"| {prov['name']} | {prov['links']:,} | {prov['posts']:,} | {prov['missing_pwd']:,} |"
        )

    lines += ["", "### 发布年份", "", "| 年份 | 文章数 | 有网盘链接 |", "| --- | --- | --- |"]
    for year in stats["years"]:
        lines.append(f"| {year['year']} | {year['total']:,} | {year['with_links']:,} |")

    duplicate = stats["duplicates"]
    basis = duplicate.get("by_basis") or {}
    lines += [
        "",
        "### 重复投稿",
        "",
        f"- 判定出 {duplicate['group_count']:,} 组，涉及 {duplicate['post_count']:,} 篇"
        f"（{_pct(duplicate['post_count'], total)}）：归一化标题相同 "
        f"{basis.get('归一化标题相同', 0):,} 组 ｜ 主名称相同且标题互为子集 "
        f"{basis.get('主名称相同且标题互为子集', 0):,} 组。"
        f"汇总帖（`10.13号-PC更新5部作品` 这类）{duplicate.get('bulk_excluded', 0)} 篇不参与查重。",
        "- 每组为什么被合并、归一化口径是什么，见 "
        "[../export/duplicates.csv](../export/duplicates.csv) 的「归一化键」「判定依据」两列"
        "和 [../export/report.md](../export/report.md) 的口径说明。",
    ]
    if duplicate["groups"]:
        lines += ["", "| 作品归一化标题 | 条数 | 依据 | 文章 ID |",
                  "| --- | --- | --- | --- |"]
        for group in duplicate["groups"][:10]:
            ids = ", ".join(str(p["id"]) for p in group["posts"])
            lines.append(f"| {group['title']} | {len(group['posts'])} | "
                         f"{group.get('basis', '')} | {ids} |")
        if len(duplicate["groups"]) > 10:
            lines += ["", f"> 仅列前 10 组，其余 {len(duplicate['groups']) - 10:,} 组见 CSV。"]

    missing = stats["missing"]
    lines += [
        "",
        f"### 未抓到网盘链接（{len(missing):,} 篇，最多列出前 {report.MISSING_LIST_LIMIT} 篇）",
        "",
    ]
    if missing:
        for item in missing[:report.MISSING_LIST_LIMIT]:
            lines.append(f"- #{item['id']} {item['title'] or '（无标题）'} — "
                         f"状态 `{item['status'] or 'unknown'}` — {item['url']}")
        if len(missing) > report.MISSING_LIST_LIMIT:
            lines += ["", f"> 另有 {len(missing) - report.MISSING_LIST_LIMIT:,} 篇未列出"
                          "（多为等待补抓的 `pending_resolve`，见 `posts.csv` 状态列）。"]
    else:
        lines.append("- 无。")

    lines += ["", "### 疑似失效信号", ""]
    if stats["stale"]:
        for item in stats["stale"][:report.MISSING_LIST_LIMIT]:
            lines.append(f"- #{item['id']} {item['title'] or '（无标题）'}"
                         f"（命中「{item['keyword']}」）— {item['url']}")
    else:
        lines.append("- 无。")

    (library_dir / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


# ------------------------------------------------------------------ 入口 ----
def _display_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="合并 gamers520 分片并生成索引/导出/Markdown 目录")
    parser.add_argument("--shards", default=str(DEFAULT_SHARDS), help="分片目录（*.jsonl）")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite 输出路径")
    parser.add_argument("--export", default=str(DEFAULT_EXPORT), help="CSV/JSONL/报告输出目录")
    parser.add_argument("--library", default=str(DEFAULT_LIBRARY), help="Markdown 目录输出目录")
    parser.add_argument("--limit", type=int, default=None, help="只处理前 N 篇文章（调试用）")
    parser.add_argument("--group-by-provider", action="store_true",
                        help="分类文件里再按网盘分组（二级目录）")
    parser.add_argument("--stats", action="store_true",
                        help="只生成数据库 + report.md + duplicates.csv，跳过 CSV/Markdown 目录")
    args = parser.parse_args(argv)

    shards_dir = Path(args.shards)
    if not shards_dir.is_dir():
        print(f"分片目录不存在：{shards_dir}", file=sys.stderr)
        return 2

    records, quality = load_records(shards_dir, args.limit)
    if not records:
        if args.limit is not None and quality["counters"].get("lines"):
            print(f"--limit {args.limit} 让结果为空；去掉 --limit 或换更大的值重试", file=sys.stderr)
        else:
            print(f"没有可用的记录：{shards_dir}（先运行 scripts/gamers520_crawl.py）",
                  file=sys.stderr)
        return 2
    for sample in quality["samples"]:
        print(f"  ⚠️ 跳过 {sample}", file=sys.stderr)

    db_path = Path(args.db)
    export_dir = Path(args.export)
    library_dir = Path(args.library)
    conn = build_db(records, db_path)
    try:
        stats = report.build_report(conn, extra=quality, db_path=_display_path(db_path),
                                    nav=CATALOG)
        report.write_report_md(stats, export_dir / "report.md")
        report.write_duplicates_csv(stats["duplicates"]["groups"],
                                    export_dir / "duplicates.csv")
        report.write_by_category_csv(conn, export_dir / "by_category.csv")
        if not args.stats:
            write_exports(conn, export_dir)
            library = write_library(conn, library_dir, stats, args.group_by_provider)
    finally:
        conn.close()

    report.print_summary(stats)
    print(f"数据库：{_display_path(db_path)}")
    print(f"报告：{_display_path(export_dir / 'report.md')}"
          f" ｜ 重复投稿：{_display_path(export_dir / 'duplicates.csv')}")
    if args.stats:
        print("（--stats：已跳过 CSV/JSONL 与 Markdown 目录）")
    else:
        print(f"导出：{_display_path(export_dir)}/posts.csv, resources.csv, resources.jsonl, "
              "by_category.csv, missing.csv（待补清单）")
        print(f"目录：{_display_path(library_dir)}"
              f"（{library['groups']} 个一级分组，{len(CATALOG)} 个分类目录"
              f"（其中 {len(library['placeholders'])} 个空占位），{library['files']} 个 .md"
              f"{'，按网盘分组' if args.group_by_provider else ''}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
