#!/usr/bin/env python3
"""gamers520 资源归档：基于 WordPress REST API 的低请求量管线。

请求预算（全站 22,632 篇文章）：
  meta    227 次  vip REST 文章元数据（标题/分类/时间/正文，老文章的网盘链接就在正文里）
  pwdmap  164 次  520 落地站 REST（落地页 id ↔ 密码，落地页标题就是「文件密码」）
  links   ~1.6 万次  仍需逐篇解析：/go?post_id=<id>（138 字节）→ 落地页（约 35KB）→ 网盘卡片
  build    0 次   合并成统一记录，交给 gamers520_index.py 生成 SQLite/CSV/Markdown

用法：
  python3 scripts/gamers520_rest.py meta
  python3 scripts/gamers520_rest.py pwdmap
  python3 scripts/gamers520_rest.py links --workers 8 --rate 8
  python3 scripts/gamers520_rest.py build
  python3 scripts/gamers520_rest.py all --workers 8 --rate 8     # 全流程
所有阶段都可断点续跑：已下载的 REST 页、已解析的文章 id 会被跳过。
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gamers520_net as net  # noqa: E402
def _parse():
    """解析函数来自 scripts/gamers520_parse.py（纯函数模块，独立可测）。"""
    from gamers520_parse import parse_go_redirect, parse_landing_html, parse_text_pans
    from gamers520_parse import _clean_url, _unzip_password, is_usable_pan, normalize_pwd

    return (parse_go_redirect, parse_landing_html, parse_text_pans,
            _unzip_password, normalize_pwd, is_usable_pan, _clean_url)

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "gamers520"
REST = DATA / "rest"
LINKS = DATA / "links"
LANDMAP = DATA / "landing_map"
BULK = DATA / "landing_bulk"
SHARD = DATA / "shards" / "rest.jsonl"
SHARDS = DATA / "shards"
VIP = "https://vip.gamers520.com"
#: www.gamer520.com（主站镜像）与 vip 同一套文章与 /go 接口，但走 Cloudflare，
#: 与源站不是同一个 IP —— vip 被限流封禁时它通常仍可访问，用来白捡一跳映射。
MIRROR = "https://www.gamer520.com"
PAN = "https://520.gamers520.com"
PER_PAGE = 100

_print_lock = threading.Lock()


def log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


# ------------------------------------------------------------------ REST 抓取
def fetch_rest_pages(host: str, outdir: Path, fields: str, workers: int,
                     throttle: net.Throttle) -> None:
    outdir.mkdir(parents=True, exist_ok=True)
    session = net.make_session()
    url = f"{host}/wp-json/wp/v2/posts?per_page={PER_PAGE}&_fields={fields}&page=1"
    r = net.get(session, url, throttle, log=log)
    if r is None or r.status_code != 200:
        log(f"{host}: 首页请求失败 {getattr(r, 'status_code', 'ERR')}")
        return
    total_pages = int(r.headers.get("X-WP-TotalPages") or 1)
    total = r.headers.get("X-WP-Total")
    log(f"{host}: {total} 篇 / {total_pages} 页")

    start_page = 1
    if (outdir / "page-001.json").exists():  # 首页已存在则复用
        pass
    (outdir / "page-001.json").write_text(r.text, encoding="utf-8")

    local = threading.local()

    def one(page: int) -> str:
        dst = outdir / f"page-{page:03d}.json"
        if dst.exists() and dst.stat().st_size > 2:
            return "skip"
        if not hasattr(local, "s"):
            local.s = net.make_session()
        u = f"{host}/wp-json/wp/v2/posts?per_page={PER_PAGE}&_fields={fields}&page={page}"
        resp = net.get(local.s, u, throttle, log=log)
        if resp is None or resp.status_code != 200:
            return f"fail {page}"
        dst.write_text(resp.text, encoding="utf-8")
        return "ok"

    counts = {"ok": 0, "skip": 0, "fail": 0}
    pages = list(range(start_page + 1, total_pages + 1))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for i, res in enumerate(pool.map(one, pages), 1):
            counts[res.split()[0]] = counts.get(res.split()[0], 0) + 1
            if i % 20 == 0:
                log(f"{host}: {i}/{len(pages)} 页（ok={counts['ok']} skip={counts['skip']} fail={counts['fail']}）")
    log(f"{host}: 完成 ok={counts['ok']} skip={counts['skip']} fail={counts['fail']}")


def load_pages(outdir: Path) -> list[dict]:
    rows: list[dict] = []
    for f in sorted(outdir.glob("page-*.json")):
        try:
            rows.extend(json.loads(f.read_text(encoding="utf-8")))
        except Exception:
            continue
    return rows


def phase_meta(workers: int, throttle: net.Throttle) -> None:
    fields = "id,title,date,modified,link,categories,tags,excerpt,content,featured_media,slug"
    fetch_rest_pages(VIP, REST / "vip", fields, workers, throttle)
    cats = net.get(net.make_session(), f"{VIP}/wp-json/wp/v2/categories?per_page=100&_fields=id,name,slug", throttle, log=log)
    if cats is not None and cats.status_code == 200:
        (REST / "vip-categories.json").write_text(cats.text, encoding="utf-8")
        log(f"分类表: {len(cats.json())} 条")


def phase_pwdmap(workers: int, throttle: net.Throttle) -> None:
    fields = "id,title,slug,link,modified"
    fetch_rest_pages(PAN, REST / "pan", fields, workers, throttle)


# ------------------------------------------------------------------ 逐篇解析
RE_TAG = re.compile(r"<[^>]+>")


def clean(text: str) -> str:
    """去标签 + 还原 HTML 实体 + 压缩空白（REST 正文里常见 &#8217; 之类）。"""
    import html as _html

    plain = _html.unescape(re.sub(RE_TAG, "", text or ""))
    return re.sub(r"\s+", " ", _html.unescape(plain)).strip()


def load_meta() -> dict[int, dict]:
    """vip 文章：id -> 记录。"""
    cat_map: dict[int, dict] = {}
    cf = REST / "vip-categories.json"
    if cf.exists():
        for c in json.loads(cf.read_text(encoding="utf-8")):
            cat_map[c["id"]] = c
    posts: dict[int, dict] = {}
    for p in load_pages(REST / "vip"):
        cats = [cat_map[i] for i in (p.get("categories") or []) if i in cat_map]
        content = (p.get("content") or {}).get("rendered", "") or ""
        posts[p["id"]] = {
            "id": p["id"],
            "url": p.get("link") or f"{VIP}/{p['id']}.html",
            "title": clean_title(clean((p.get("title") or {}).get("rendered", ""))),
            "categories": [c["name"] for c in cats],
            "category_slugs": [c["slug"] for c in cats],
            "published": p.get("date") or "",
            "updated_text": (p.get("modified") or "")[:10],
            "excerpt": clean((p.get("excerpt") or {}).get("rendered", ""))[:600],
            "tags": [],
            "content": content,
            "unzip_password": _parse()[3](clean(content)),
            "cover": first_image(content),
            "file_password": "",
            "landing_url": "",
            "pans": [],
        }
    return posts


RE_TITLE_SUFFIX = re.compile(r"\s*[-–—|/_·]*\s*Switch\s*520(?:\s*\.?\s*com)?\s*$", re.I)


def clean_title(title: str) -> str:
    prev = None
    out = (title or "").strip()
    while out != prev:  # 少数标题带多层后缀
        prev = out
        out = RE_TITLE_SUFFIX.sub("", out).strip()
    return out


RE_UNZIP_JUNK = re.compile(r"^(?:[-—–\s]+|记得.*?[:：])")
RE_UNZIP_NOISE = re.compile(r"(勿信.{0,12}盗.{0,4}|盗卖盗链|请勿.{0,6}|复制进去[:：]?)")
RE_UNZIP_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{2,59}")


def clean_unzip(value: str) -> str:
    """解压密码常见脏值：前导破折号、站点防盗卖提示语、尾部悬空标点。"""
    v = (value or "").strip()
    v = RE_UNZIP_JUNK.sub("", v)
    v = RE_UNZIP_NOISE.sub("", v)
    v = re.sub(r"^[^A-Za-z0-9\u4e00-\u9fff]+", "", v).strip("—-– \t")
    if "或者解压码" in v or "或者" in v:  # 站点给多个候选密码，原文保留
        return v[:60]
    m = RE_UNZIP_TOKEN.search(v)
    if m:
        v = m.group(0).rstrip(".-_")
    if len(v) < 3 or len(v) > 60:
        return ""
    return v


def first_image(html: str) -> str:
    """取正文第一张图；早期文章常是相对路径，补全成站点绝对地址。"""
    m = re.search(r'<img[^>]+src="([^"]+)"', html or "")
    if not m:
        return ""
    url = m.group(1).strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        return VIP + url
    return url if url.startswith("http") else ""


def load_pwdmap() -> dict[int, str]:
    """落地页 id -> 密码（落地页标题）。"""
    out: dict[int, str] = {}
    for p in load_pages(REST / "pan"):
        title = clean((p.get("title") or {}).get("rendered", ""))
        if title:
            out[p["id"]] = title
    return out


def landing_id_of(url: str) -> int:
    m = re.search(r"/(\d+)\.html", url or "")
    return int(m.group(1)) if m else 0


def load_landbulk() -> dict[int, list[dict]]:
    """落地页批量缓存：landing_id -> pans。命中就不必再逐篇拉落地页（省一半请求）。"""
    out: dict[int, list[dict]] = {}
    if not BULK.exists():
        return out
    for f in sorted(BULK.glob("part-*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                out[int(rec["landing_id"])] = rec.get("pans") or []
            except Exception:
                continue
    return out


def phase_landbulk(workers: int, throttle: net.Throttle, pages: int | None = None,
                   host: str = "https://520.gamers520.com", per_page: int = 100) -> None:
    """批量抓落地页内容：REST 一次拿 100 篇的 content，164 次请求即可覆盖全部落地页。

    比逐篇拉落地页（1.6 万次请求）省两个数量级；结果写入 landing_bulk/，
    links 阶段会优先命中这里，从而把珍贵的解封窗口全用在 /go 这一跳上。
    """
    BULK.mkdir(parents=True, exist_ok=True)
    done_pages: set[int] = set()
    state = BULK / "pages.done"
    if state.exists():
        done_pages = {int(x) for x in state.read_text(encoding="utf-8").split() if x.strip().isdigit()}
    batch_idx = max([int(m.group(1)) for f in BULK.glob("part-*.jsonl")
                     if (m := re.search(r"part-(\d+)\.jsonl", f.name))] or [0])
    session = net.make_session()
    first_new = True
    ok = 0
    total_pans = 0
    started = time.time()
    page_no = 1
    empty_streak = 0
    while True:
        if pages and len(done_pages) >= pages:
            break
        if page_no in done_pages:
            page_no += 1
            continue
        url = (f"{host}/wp-json/wp/v2/posts?per_page={per_page}&page={page_no}"
               f"&orderby=id&order=desc&_fields=id,link,content")
        r = net.get(session, url, throttle, log=log)
        if r is None:
            log(f"landbulk: 第 {page_no} 页拉取失败，结束本轮")
            break
        if r.status_code == 400 or r.status_code == 404:
            log(f"landbulk: 第 {page_no} 页超出范围（HTTP {r.status_code}），全量完成")
            break
        try:
            rows = r.json()
        except Exception:
            log(f"landbulk: 第 {page_no} 页不是 JSON，结束本轮")
            break
        if not isinstance(rows, list) or not rows:
            empty_streak += 1
            if empty_streak >= 3:
                log("landbulk: 连续空页，判定到末尾")
                break
            page_no += 1
            continue
        empty_streak = 0
        recs = []
        for row in rows:
            lid = int(row.get("id") or 0)
            if not lid:
                continue
            pans = _parse()[1](html.unescape(row.get("content", {}).get("rendered", "")))
            recs.append({"landing_id": lid, "link": row.get("link", ""), "pans": pans})
            total_pans += len(pans)
        if first_new:
            batch_idx += 1
            first_new = False
        path = BULK / f"part-{batch_idx:04d}.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            for rec in recs:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        done_pages.add(page_no)
        state.write_text(" ".join(str(x) for x in sorted(done_pages)), encoding="utf-8")
        ok += 1
        if ok % 10 == 0:
            rate = ok / max(time.time() - started, 1e-6)
            log(f"landbulk: 已抓 {len(done_pages)} 页（{len(done_pages) * per_page} 篇落地页，"
                f"{total_pans} 条链接，{rate:.1f} 页/s）")
        page_no += 1
    log(f"landbulk: 本轮 {ok} 页，总进度 {len(done_pages)} 页，用时 {time.time() - started:.0f}s")


def resolve_link(session, post_id: int, throttle: net.Throttle,
                 known_landing: str = "", bulk: dict[int, list[dict]] | None = None) -> tuple[str, list[dict]]:
    landing = known_landing
    if not landing:
        r = net.get(session, f"{VIP}/go?post_id={post_id}", throttle, log=log)
        if r is None:
            return "", []
        landing = _parse()[0](r.text or "")
        if not landing:
            return "", []
    if bulk:
        lid = landing_id_of(landing)
        if lid in bulk:
            return landing, dict(bulk[lid]) if False else bulk[lid]
    lr = net.get(session, landing, throttle, log=log)
    if lr is None or lr.status_code != 200:
        return landing, []
    return landing, _parse()[1](lr.text)


SENTINEL_ID = int(os.environ.get("SENTINEL_ID", "23904"))


def check_sentinel(throttle: net.Throttle, session=None) -> bool:
    """用一篇「确定有落地页」的老文章做哨兵：/go 必须返回可解析的跳转。

    站点被限流时并不总是断连，常见的是**返回 200 但空响应体**，
    这时逐篇去试只会把宝贵的额度浪费在假失败上，所以每轮开头先问哨兵。
    """
    s = session or net.make_session()
    r = net.get(s, f"{VIP}/go?post_id={SENTINEL_ID}", throttle, log=log)
    if r is None:
        log("哨兵：请求失败（连接被拒/断开）")
        return False
    landing = _parse()[0](r.text or "")
    if not landing:
        log(f"哨兵：/go 返回 {r.status_code} 但内容为空（{len(r.text or '')} 字节），判定被拦截")
        return False
    log(f"哨兵：放行（/go → {landing}）")
    return True


def load_covered() -> set[int]:
    """已拿到网盘链接的篇目（正文自带或两跳抓到），这些不需要再解析落地页。"""
    out: set[int] = set()
    if not SHARD.exists():
        return out
    for line in SHARD.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("pans"):
            out.add(int(rec["id"]))
    return out


MIRROR_MAP = DATA / "landmap_mirror.jsonl"
WAYBACK_MAP = DATA / "landmap_wayback.jsonl"


def load_landmap() -> dict[int, str]:
    """读已抓到的 post_id -> 落地页 URL 映射（断点续跑用）。

    除自抓的 `landing_map/` 外，还并入两路白捡的映射：
    `landmap_mirror.jsonl`（Cloudflare 镜像缓存）与 `landmap_wayback.jsonl`（Internet Archive 快照），
    命中这些篇目就能省掉 /go 一跳。
    """
    out: dict[int, str] = {}
    for extra in (MIRROR_MAP, WAYBACK_MAP):
        if not extra.exists():
            continue
        for line in extra.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                out[int(rec["post_id"])] = f"https://520.gamers520.com/{int(rec['landing_id'])}.html"
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue
    if not LANDMAP.exists():
        return out
    for f in sorted(LANDMAP.glob("part-*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                pid, landing = int(rec["id"]), rec["landing"]
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue
            if landing:
                out[pid] = landing
    return out


def phase_landmap(workers: int, throttle: net.Throttle, host: str = MIRROR,
                  limit: int | None = None, streak_limit: int = 20) -> None:
    """只做第一跳：/go?post_id=N -> 落地页 URL，落地内容留到解封后再抓。

    vip 与 520 同机同 IP，被封时整机不可用；主站镜像 www.gamer520.com 走
    Cloudflare，/go 返回的跳转目标与 vip 完全一致，因此可以先把映射攒下来。
    """
    covered = load_covered()
    done = load_landmap()
    todo = [pid for pid in sorted(load_meta()) if pid not in covered and pid not in done]
    if limit:
        todo = todo[:limit]
    log(f"待解析落地页  {len(todo)} 篇（已有映射 {len(done)} 篇），第一跳走 {host}")
    if not todo:
        return

    LANDMAP.mkdir(parents=True, exist_ok=True)
    batch_idx = max([int(f.stem.split("-")[1]) for f in LANDMAP.glob("part-*.jsonl")] or [0]) + 1
    batch: list[dict] = []
    started = time.time()
    processed = ok = failed = streak = 0
    breaker = max(10, streak_limit)
    local = threading.local()

    def flush() -> None:
        nonlocal batch, batch_idx
        if not batch:
            return
        path = LANDMAP / f"part-{batch_idx:04d}.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for rec in batch:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        batch_idx += 1
        batch = []

    def work(pid: int) -> dict | None:
        if not hasattr(local, "s"):
            local.s = net.make_session()
        r = net.get(local.s, f"{host}/go?post_id={pid}", throttle, log=log)
        if r is None or r.status_code != 200:
            return None
        landing = _parse()[0](r.text or "")
        return {"id": pid, "landing": landing, "host": host} if landing else None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, pid): pid for pid in todo}
        try:
            for fut in as_completed(futures):
                rec = fut.result()
                processed += 1
                if rec is None:
                    failed += 1
                    streak += 1
                    if streak >= breaker:
                        log(f"landmap: 连续 {streak} 篇失败，提前结束本轮")
                        break
                    continue
                streak = 0
                ok += 1
                batch.append(rec)
                if len(batch) >= 500:
                    flush()
                if processed % 500 == 0:
                    rate = processed / max(time.time() - started, 1e-6)
                    log(f"landmap: {processed}/{len(todo)} 成功 {ok} 失败 {failed} ({rate:.1f}/s)")
        finally:
            flush()
    cost = time.time() - started
    log(f"landmap: 处理 {processed} 篇（成功 {ok} 失败 {failed}），用时 {cost:.0f}s")


def phase_links(workers: int, throttle: net.Throttle, limit: int | None = None,
                streak_limit: int = 20) -> None:
    LINKS.mkdir(parents=True, exist_ok=True)
    posts = load_meta()
    if not posts:
        log("缺少 REST 元数据，请先运行 meta")
        return
    pwdmap = load_pwdmap()
    log(f"元数据 {len(posts)} 篇，落地页密码表 {len(pwdmap)} 条")
    if check_sentinel(throttle):
        pass
    else:
        log("links: 哨兵未放行，本轮直接放弃（不消耗任何篇目）")
        return

    done: set[int] = set()
    for f in LINKS.glob("part-*.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                done.add(json.loads(line)["id"])
            except Exception:
                continue

    todo = []
    for pid, rec in posts.items():
        if pid in done:
            continue
        # 老文章：正文里就有网盘链接，无需两跳
        inline = _parse()[2](clean(rec["content"]))
        if inline:
            rec["pans"] = inline
            rec["source"] = "content"
            todo.append(rec)
            continue
        todo.append(rec)
    # 正文已带链接的免费先落盘；其余按 id 倒序（新文章优先，通常最新最多也最可能还在分享）
    todo.sort(key=lambda r: (0 if r.get("source") == "content" else 1, -r["id"]))
    if limit:
        todo = todo[:limit]
    log(f"待解析 {len(todo)} 篇（其中正文已带链接 {sum(1 for r in todo if 'source' in r)} 篇）")

    part_size = 100
    breaker_limit = max(10, streak_limit)
    streak = 0
    tripped = False
    batch: list[dict] = []
    failed = 0
    batch_idx = max([int(m.group(1)) for f in LINKS.glob("part-*.jsonl")
                     if (m := re.search(r"part-(\d+)\.jsonl", f.name))] or [0])
    local = threading.local()
    started = time.time()
    processed = 0

    bulk = load_landbulk()
    if bulk:
        log(f"links: 命中落地页批量缓存 {len(bulk)} 条，这些篇目只花 /go 一次请求")
    landmap = load_landmap()
    if landmap:
        log(f"links: 命中 {len(landmap)} 条已知落地页映射，这些篇目省掉 /go 一跳")
    cache: dict[str, list[dict]] = {}
    cache_lock = threading.Lock()

    def work(rec: dict) -> dict | None:
        if rec.get("source") == "content":
            return rec
        if not hasattr(local, "s"):
            local.s = net.make_session()
        known = landmap.get(rec["id"])
        landing, pans = resolve_link(local.s, rec["id"], throttle, known_landing=known, bulk=bulk)
        if not landing:
            return None  # /go 拉取失败：不落盘，留待下一轮重试
        # 重复投稿常指向同一个落地页：命中缓存就不再拉第二遍
        with cache_lock:
            cached = cache.get(landing)
        if cached is not None:
            pans = cached
        elif pans:
            with cache_lock:
                cache[landing] = pans
        rec["landing_url"] = landing
        rec["pans"] = pans
        rec["source"] = "landing" if pans else "none"
        if landing:
            lid = int(re.search(r"/(\d+)\.html", landing).group(1)) if re.search(r"/(\d+)\.html", landing) else 0
            if lid and lid in pwdmap:
                rec["file_password"] = pwdmap[lid]
        if not pans:
            rec["error"] = "no_pan_link"
        return rec

    def flush() -> None:
        nonlocal batch, batch_idx
        if not batch:
            return
        batch_idx += 1
        out = LINKS / f"part-{batch_idx:04d}.jsonl"
        with out.open("w", encoding="utf-8") as fh:
            for r in batch:
                r.pop("content", None)
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        batch = []

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, rec): rec["id"] for rec in todo}
        try:
            for fut in as_completed(futures):
                rec = fut.result()
                processed += 1
                if rec is None:
                    failed += 1
                    streak += 1
                    if streak >= breaker_limit:
                        tripped = True
                        log(f"links: 连续 {streak} 篇失败，判定再次被限流，提前结束本轮")
                        break
                    continue
                streak = 0
                batch.append(rec)
                if len(batch) >= part_size:
                    flush()
                if processed % 100 == 0:
                    rate = processed / max(time.time() - started, 1e-6)
                    log(f"links: {processed}/{len(todo)} ({rate:.1f}/s)")
        finally:
            if tripped:
                for f in futures:
                    f.cancel()
    flush()
    log(f"links: 处理 {processed} 篇（失败 {failed} 篇待重试），用时 {time.time() - started:.0f}s")


# ------------------------------------------------------------------ 合并
def phase_build() -> None:
    """合并 REST 元数据 + 逐篇解析结果，产出 index 可消费的统一分片。

    幂等：元数据覆盖全部文章；links/part-*.jsonl 里的网盘链接与落地页信息按 id 覆盖合并。
    因此在逐篇解析尚未跑完时也能先生成一份「元数据 + 正文自带链接」的可用索引。
    """
    SHARDS.mkdir(parents=True, exist_ok=True)
    posts = load_meta()
    if not posts:
        log("缺少 REST 元数据，请先运行 meta")
        return

    resolved: dict[int, dict] = {}
    for f in sorted(LINKS.glob("part-*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(r.get("id"), int):
                resolved[r["id"]] = r

    out = SHARDS / "rest.jsonl"
    written = with_pans = 0
    with out.open("w", encoding="utf-8") as fh:
        for pid in sorted(posts):
            rec = dict(posts[pid])
            content = rec.pop("content", "")
            # 正文自带链接（老文章）：纯文本 + 原始 HTML 两路合并，
            # 后者能兜住二维码插件写在隐藏 input 的 value 里的链接。
            from gamers520_parse import merge_pans, pans_from_html  # noqa: PLC0415
            rec["pans"] = merge_pans(_parse()[2](clean(content)), pans_from_html(content))
            rec["source"] = "content" if rec["pans"] else "none"
            hit = resolved.get(pid)
            if hit:
                # 正文自带的链接每次都从 REST 原文重新解析（解析器升级后能自动吃到修正），
                # 只有「落地页」来源的记录才覆盖。
                if hit.get("pans") and (hit.get("source") or "landing") != "content":
                    rec["pans"] = hit["pans"]
                    rec["source"] = hit.get("source") or "landing"
                rec["landing_url"] = hit.get("landing_url") or ""
                rec["file_password"] = hit.get("file_password") or rec.get("file_password", "")
                if not rec["pans"] and hit.get("error"):
                    rec["error"] = hit["error"]
            if rec["pans"]:
                # 历史数据里天翼云盘的分享码曾被误存成提取码，这里统一纠偏（幂等）
                fixed = []
                for pan in rec["pans"]:
                    if not isinstance(pan, dict):
                        continue
                    pan = dict(pan)
                    # 尾巴粘上的引号/标点清掉；只写到 `/s` 就断掉的（正文换行截断）直接剔除
                    pan["url"] = _parse()[6](pan.get("url", ""))
                    if not _parse()[5](pan["url"]):
                        continue
                    pan["pwd"] = _parse()[4](pan.get("provider", ""), pan.get("url", ""), pan.get("pwd", ""))
                    fixed.append(pan)
                rec["pans"] = fixed
                with_pans += 1
            elif not rec.get("error"):
                rec["error"] = "pending_resolve"
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            written += 1
    log(f"合并 {written} 篇（已有网盘链接 {with_pans} 篇）-> {out}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", choices=["meta", "pwdmap", "landmap", "landbulk", "links", "build", "probe", "routes", "all"])
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--rate", type=float, default=6.0, help="全站每秒请求数上限")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--no-pin", action="store_true",
                    help="不钉扎 DNS，改走本机代理链路（出口 IP 不同，可在直连被封时试探）")
    ap.add_argument("--bulk-host", default="https://520.gamers520.com",
                    help="批量抓落地页内容的站点（REST 接口）")
    ap.add_argument("--go-host", default=MIRROR,
                    help="landmap 阶段抓 /go 的站点（默认主站镜像 www.gamer520.com）")
    ap.add_argument("--max-fail-streak", type=int, default=20,
                    help="连续失败多少篇就判定被限流并提前结束本轮")
    args = ap.parse_args()

    pin = {} if args.no_pin else net.setup_pinning()
    log("DNS 钉扎: " + (str(pin) if pin else "关闭（走本机代理链路）"))
    throttle = net.Throttle(rate=args.rate)

    if args.phase == "landbulk":
        phase_landbulk(args.workers, throttle, args.limit, host=args.bulk_host)
        return 0
    if args.phase == "landmap":
        phase_landmap(args.workers, throttle, args.go_host, args.limit, args.max_fail_streak)
        return 0
    if args.phase == "routes":
        out = {}
        for host in (VIP, PAN):
            r = net.get(net.make_session(), f"{host}/wp-json/", throttle, log=log, retries=2)
            out[host] = sorted((r.json().get("routes") or {}).keys()) if r is not None and r.status_code == 200 else []
            log(f"{host}: {len(out[host])} 条路由")
        (DATA / "rest" / "routes.json").parent.mkdir(parents=True, exist_ok=True)
        (DATA / "rest" / "routes.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        for host, rs in out.items():
            for route in rs:
                if any(k in route.lower() for k in ("pan", "link", "down", "bdp", "meta")):
                    log(f"  {host} 可疑路由: {route}")
        return 0
    if args.phase == "probe":
        r = net.get(net.make_session(), f"{VIP}/wp-json/wp/v2/posts?per_page=1", throttle, log=log, retries=1)
        ok = r is not None and r.status_code == 200
        log("probe: " + ("OK（已解封）" if ok else "BLOCKED（仍被拦截）"))
        return 0 if ok else 1
    if args.phase in ("meta", "all"):
        phase_meta(max(1, min(args.workers, 4)), throttle)
    if args.phase in ("pwdmap", "all"):
        phase_pwdmap(max(1, min(args.workers, 4)), throttle)
    if args.phase in ("links", "all"):
        phase_links(args.workers, throttle, args.limit, args.max_fail_streak)
    if args.phase in ("build", "all"):
        phase_build()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
