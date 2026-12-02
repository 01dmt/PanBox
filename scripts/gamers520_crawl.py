#!/usr/bin/env python3
"""gamers520.com 资源索引抓取器（只读元数据与网盘分享链接，不下载、不转存文件）。

用法：
    # 1) 生成全站文章 URL 清单（12 个 sitemap）
    python3 scripts/gamers520_crawl.py urls

    # 2) 抓取分片（可多进程/多机并行，各自写独立 jsonl，天然可断点续跑）
    python3 scripts/gamers520_crawl.py shard --shard 0 --shards 12 --workers 6

每条记录一个 JSON 行，包含：文章 id/URL/标题/分类/发布时间/更新时间/文件密码/
正文摘要/封面，以及落地页上解析到的百度、夸克、迅雷、115、123 等网盘分享链接和提取码。
"""
from __future__ import annotations

import argparse
import html
import json
import os
import random
import re
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

SITE = "https://vip.gamers520.com"
PAN_HOST = "520.gamers520.com"
DATA = Path(__file__).resolve().parent.parent / "data" / "gamers520"
URLS_FILE = DATA / "urls.jsonl"
SHARD_DIR = DATA / "shards"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
TIMEOUT = 25
MAX_RETRY = 3

_print_lock = threading.Lock()


def log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": SITE + "/",
        }
    )
    return s


def get(session: requests.Session, url: str) -> str | None:
    """带重试的 GET，返回文本；4xx 直接放弃，5xx/网络错误退避重试。"""
    delay = 1.0
    for attempt in range(MAX_RETRY):
        try:
            r = session.get(url, timeout=TIMEOUT)
            if r.status_code == 200:
                r.encoding = r.encoding or "utf-8"
                return r.text
            if r.status_code in (404, 410):
                return None
            if r.status_code in (429, 503):
                time.sleep(delay * (2 + attempt) + random.random())
            else:
                time.sleep(delay)
        except requests.RequestException:
            time.sleep(delay + random.random())
        delay *= 2
    return None


# ---------------------------------------------------------------- urls
def fetch_urLs() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    s = make_session()
    index = get(s, f"{SITE}/wp-sitemap.xml") or ""
    maps = re.findall(r"<loc>(https://[^<]*wp-sitemap-posts-post-\d+\.xml)</loc>", index)
    rows: list[dict] = []
    for m in sorted(maps, key=lambda u: int(re.search(r"post-(\d+)", u).group(1))):
        body = get(s, m) or ""
        for loc, lastmod in re.findall(r"<loc>([^<]+)</loc>\s*(?:<lastmod>([^<]*)</lastmod>)?", body):
            pm = re.search(r"/(\d+)\.html$", loc)
            if not pm:
                continue
            rows.append({"id": int(pm.group(1)), "url": loc, "lastmod": lastmod})
    rows.sort(key=lambda r: r["id"])
    with URLS_FILE.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    log(f"urls: {len(rows)} posts -> {URLS_FILE}")


# ---------------------------------------------------------------- parse post
RE_H1 = re.compile(r'<h1 class="entry-title"[^>]*>(.*?)</h1>', re.S)
RE_OGTITLE = re.compile(r'<meta property="og:title" content="([^"]*)"')
RE_RELDATE = re.compile(r'<time datetime="([^"]+)"')
RE_CAT = re.compile(
    r'<a href="([^"]*)"[^>]*rel="category"[^>]*>\s*(?:<i[^>]*></i>)?\s*([^<]+?)\s*</a>', re.S
)
RE_CRUMB = re.compile(r'当前位置：(.*?)(?:</div>|<h1)', re.S)
RE_PWD = re.compile(r'文件密码：\s*(?:<[^>]+>)*\s*([A-Za-z0-9]+)')
RE_UPDATED = re.compile(r"最近更新</span><span>([^<]*)</span>")
RE_COVER = re.compile(r'<meta property="og:image" content="([^"]+)"')
RE_GO = re.compile(r"window\.location='([^']+)'")
RE_CARD = re.compile(r'<div class="bdp-card bdp-([a-z0-9]+)">(.*?)</div></div>', re.S)
RE_QR = re.compile(r'data=([^"&]+)')
RE_PWD_STRONG = re.compile(r"提取码:\s*<strong>([^<]*)</strong>")
RE_ENTRY = re.compile(r'<div class="entry-content[^"]*">(.*?)<div class="article-(?:footer|meta)', re.S)
RE_TAG = re.compile(r'<a href="[^"]*"[^>]*rel="tag"[^>]*>([^<]+)</a>')

PAN_NAMES = {
    "baidu": "百度网盘",
    "quark": "夸克网盘",
    "xunlei": "迅雷网盘",
    "115": "115网盘",
    "aliyun": "阿里云盘",
    "123": "123网盘",
    "uc": "UC网盘",
    "tianyi": "天翼云盘",
    "weiyun": "腾讯微云",
    "caiyun": "移动云盘",
    "lanzou": "蓝奏云",
}

# 站点导航/广告位的分享链接，不属于任何一篇资源
AD_URLS = {"https://pan.baidu.com/s/1Vrpjt1Gmb1Tgg8T4XBHzxQ"}

HOST_PROVIDER = [
    ("pan.baidu.com", "baidu"),
    ("pan.quark.cn", "quark"),
    ("pan.xunlei.com", "xunlei"),
    ("cloud.189.cn", "tianyi"),
    ("115cdn.com", "115"),
    ("115.com", "115"),
    ("aliyundrive.com", "aliyun"),
    ("alipan.com", "aliyun"),
    ("123865.com", "123"),
    ("123684.com", "123"),
    ("123912.com", "123"),
    ("123pan.com", "123"),
    ("drive.uc.cn", "uc"),
    ("share.weiyun.com", "weiyun"),
    ("caiyun.139.com", "caiyun"),
    ("lanzou", "lanzou"),
]

PAN_URL_RE = re.compile(
    r"https?://(?:[a-z0-9-]+\.)*(?:pan\.baidu\.com|pan\.quark\.cn|pan\.xunlei\.com|cloud\.189\.cn|"
    r"115\.com|115cdn\.com|aliyundrive\.com|alipan\.com|www\.123pan\.com|123865\.com|123684\.com|"
    r"123912\.com|drive\.uc\.cn|share\.weiyun\.com|caiyun\.139\.com|lanzou[a-z]?\.com)"
    r"[^\s\"'<>，。、）)】]*",
    re.I,
)


def provider_of(url: str) -> tuple[str, str]:
    for host, key in HOST_PROVIDER:
        if host in url:
            return key, PAN_NAMES[key]
    return "other", "其他网盘"


def clean(text: str) -> str:
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_pan_page(body: str) -> list[dict]:
    """解析落地页（520.gamers520.com/<id>.html）上的网盘卡片。"""
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for provider, block in RE_CARD.findall(body):
        qr = RE_QR.search(block)
        if not qr:
            continue
        url = urllib.parse.unquote(html.unescape(qr.group(1)))
        if not url.startswith("http"):
            continue
        pwd = ""
        m = RE_PWD_STRONG.search(block)
        if m:
            pwd = clean(m.group(1))
        else:
            pm = re.search(r"[?&]pwd=([A-Za-z0-9]+)", url)
            if pm:
                pwd = pm.group(1)
        key = (provider, url)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "provider": provider,
                "provider_name": PAN_NAMES.get(provider, provider),
                "url": url,
                "pwd": pwd,
            }
        )
    # 卡片缺失时兜底：正文里往往是纯文本链接 + 提取码，由调用方传入正文解析
    return out


RE_CODE = re.compile(r"(?:提取码|访问码|密码|pwd|码)\s*[:：=]?\s*([A-Za-z0-9]{4,8})")
RE_UNZIP = re.compile(r"解压密码\s*[:：]?\s*([^\s，。；;、)）]{3,40})")


def entry_text(body: str) -> str:
    m = RE_ENTRY.search(body)
    if not m:
        return ""
    raw = re.sub(r"<br\s*/?>|</p>", "\n", m.group(1))
    raw = re.sub(r"<[^>]+>", " ", raw)
    return html.unescape(raw)


def parse_pan_from_text(text: str) -> list[dict]:
    """从正文纯文本里抓网盘链接及紧邻的提取码（老文章走这条路）。"""
    out: list[dict] = []
    seen: set[str] = set()
    for m in PAN_URL_RE.finditer(text):
        url = m.group(0).rstrip("\"'<>，。、）)】")
        base = url.split("?")[0].rstrip("/")
        if base in seen or base in AD_URLS:
            continue
        seen.add(base)
        key, name = provider_of(url)
        pwd = ""
        pm = re.search(r"[?&]pwd=([A-Za-z0-9]+)", url)
        if pm:
            pwd = pm.group(1)
        else:
            tail = text[m.end(): m.end() + 40]
            cm = RE_CODE.search(tail)
            if cm:
                pwd = cm.group(1)
        out.append({"provider": key, "provider_name": name, "url": url, "pwd": pwd})
    return out


def parse_post(body: str, post_id: int, url: str) -> dict:
    title = ""
    if m := RE_H1.search(body):
        title = clean(m.group(1))
    elif m := RE_OGTITLE.search(body):
        title = clean(m.group(1))

    cats = []
    for href, name in RE_CAT.findall(body):
        name = clean(name)
        slug = href.rstrip("/").rsplit("/", 1)[-1]
        if name and all(c["name"] != name for c in cats):
            cats.append({"name": name, "slug": slug})
    crumb_cats: list[str] = []
    if m := RE_CRUMB.search(body):
        crumbs = re.findall(r"<a[^>]*>([^<]+)</a>", m.group(1))
        crumbs = [clean(c) for c in crumbs if clean(c)]
        # 第一段是站点名，末段是文章标题
        for c in crumbs[1:-1]:
            if c and c not in crumb_cats:
                crumb_cats.append(c)

    excerpt = ""
    raw_entry = entry_text(body)
    if raw_entry:
        excerpt = clean(raw_entry)[:600]

    unzip = ""
    if m := RE_UNZIP.search(raw_entry):
        unzip = m.group(1)

    return {
        "id": post_id,
        "url": url,
        "title": title,
        "categories": [c["name"] for c in cats],
        "category_slugs": [c["slug"] for c in cats],
        "breadcrumb": crumb_cats,
        "published": (RE_RELDATE.search(body).group(1) if RE_RELDATE.search(body) else ""),
        "updated_text": (clean(RE_UPDATED.search(body).group(1)) if RE_UPDATED.search(body) else ""),
        "file_password": (RE_PWD.search(body).group(1) if RE_PWD.search(body) else ""),
        "unzip_password": unzip,
        "cover": (RE_COVER.search(body).group(1) if RE_COVER.search(body) else ""),
        "tags": [clean(t) for t in RE_TAG.findall(body)][:20],
        "excerpt": excerpt,
        "_entry_text": raw_entry,
    }


def crawl_one(session: requests.Session, item: dict, delay: float) -> dict | None:
    post_id, url = item["id"], item["url"]
    body = get(session, url)
    if body is None:
        return {"id": post_id, "url": url, "error": "post_fetch_failed"}
    rec = parse_post(body, post_id, url)

    landing = ""
    go_body = get(session, f"{SITE}/go?post_id={post_id}")
    if go_body:
        m = RE_GO.search(go_body)
        if m:
            landing = m.group(1)
    if not landing:
        land_body = None
    else:
        land_body = get(session, landing)
    rec["landing_url"] = landing
    pans = parse_pan_page(land_body) if land_body else []
    if not pans:
        pans = parse_pan_from_text(rec.pop("_entry_text", ""))
    else:
        rec.pop("_entry_text", None)
    rec["pans"] = pans
    if not pans:
        rec.setdefault("error", "no_pan_link")
    time.sleep(delay * (0.6 + random.random() * 0.8))
    return rec


# ---------------------------------------------------------------- shard
def run_shard(shard: int, shards: int, workers: int, delay: float, limit: int | None) -> None:
    SHARD_DIR.mkdir(parents=True, exist_ok=True)
    rows = [json.loads(l) for l in URLS_FILE.read_text(encoding="utf-8").splitlines() if l.strip()]
    mine = [r for i, r in enumerate(rows) if i % shards == shard]
    if limit:
        mine = mine[:limit]

    out = SHARD_DIR / f"shard-{shard:02d}.jsonl"
    done: set[int] = set()
    if out.exists():
        for line in out.read_text(encoding="utf-8").splitlines():
            try:
                done.add(json.loads(line)["id"])
            except Exception:
                continue
    todo = [r for r in mine if r["id"] not in done]
    log(f"shard {shard}: total={len(mine)} done={len(done)} todo={len(todo)}")
    if not todo:
        return

    local = threading.local()

    def task(item: dict) -> dict | None:
        if not hasattr(local, "s"):
            local.s = make_session()
        return crawl_one(local.s, item, delay)

    started = time.time()
    ok = 0
    lock = threading.Lock()
    with out.open("a", encoding="utf-8") as fh, ThreadPoolExecutor(max_workers=workers) as pool:
        for i, rec in enumerate(pool.map(task, todo), 1):
            if rec is None:
                continue
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            with lock:
                ok += 1
            if i % 100 == 0:
                fh.flush()
                rate = i / max(time.time() - started, 1e-6)
                log(f"shard {shard}: {i}/{len(todo)} ({rate:.1f}/s)")
    log(f"shard {shard}: finished {ok} in {time.time() - started:.0f}s")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["urls", "shard"])
    ap.add_argument("--shard", type=int, default=0)
    ap.add_argument("--shards", type=int, default=1)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--delay", type=float, default=0.2, help="每次请求后的基础间隔（秒）")
    ap.add_argument("--limit", type=int, default=None, help="仅用于抽样测试")
    args = ap.parse_args()

    if args.mode == "urls":
        fetch_urLs()
    else:
        if not URLS_FILE.exists():
            log("缺少 urls.jsonl，请先运行: gamers520_crawl.py urls")
            return 2
        run_shard(args.shard, args.shards, args.workers, args.delay, args.limit)
    return 0


if __name__ == "__main__":
    sys.exit(main())
