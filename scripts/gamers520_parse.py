#!/usr/bin/env python3
"""gamers520.com 页面的纯解析函数（只处理字符串，不联网、不读写文件）。

配合 `scripts/gamers520_crawl.py` 使用，抓取与解析分离后可以单独跑单元测试。
涉及的四种页面：

1. 文章页 `https://vip.gamers520.com/<id>.html`（WordPress）：标题、分类、发布时间、
   文件密码、封面、正文；老文章（2020–2021）把网盘链接直接写在正文纯文本里。
2. 跳转页 `https://vip.gamers520.com/go?post_id=<id>`：极短 JS 跳转到网盘落地页。
3. 落地页 `https://520.gamers520.com/<id>.html`：网盘链接藏在 `bdp-card` 卡片的二维码参数里。
4. 正文纯文本：`天翼高速：https://cloud.189.cn/t/xxx 百度网盘：https://pan.baidu.com/s/xxx 提取码：ejjx`

解析约定：
- 站点导航/广告位上的分享链接（「百度网盘限时特惠」）不属于任何一篇文章，一律过滤；
- 同一个分享按去掉 query 的 base URL 去重，提取码单独放在 `pwd` 字段；
- 页面里的 HTML 实体（`&#038;` 等）先还原再解析。
"""
from __future__ import annotations

import re
from html import unescape
from urllib.parse import parse_qs, unquote, urlsplit

# ---------------------------------------------------------------- 常量

#: 站点域名，仅用于拼默认 url / 文档说明，解析本身不联网
SITE = "https://vip.gamers520.com"
PAN_SITE = "https://520.gamers520.com"

#: provider key -> 中文名（落地页卡片、正文纯文本共用）
PROVIDER_NAMES: dict[str, str] = {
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
    "other": "其他网盘",
}

#: 站点导航/广告位上的分享链接，出现在页头菜单和部分落地页卡片里，不是文章资源
AD_URLS = frozenset(
    {
        "https://pan.baidu.com/s/1Vrpjt1Gmb1Tgg8T4XBHzxQ",  # 页头「百度网盘限时特惠」
        "https://pages.aliyundrive.com/mobile-page/web/beinvited.html",  # 阿里云盘邀新推广
    }
)

#: 卡片/链接标题里出现这些词时按广告处理
AD_KEYWORDS = ("限时特惠", "特惠", "广告", "推广", "赞助")

#: 域名后缀 -> provider key；按顺序匹配，长后缀放在前面
HOST_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("pan.baidu.com", "baidu"),
    ("pan.quark.cn", "quark"),
    ("pan.xunlei.com", "xunlei"),
    ("cloud.189.cn", "tianyi"),
    ("caiyun.139.com", "caiyun"),
    ("share.weiyun.com", "weiyun"),
    ("drive.uc.cn", "uc"),
    ("115cdn.com", "115"),
    ("115.com", "115"),
    ("aliyundrive.com", "aliyun"),
    ("alipan.com", "aliyun"),
    ("123pan.com", "123"),
    ("123865.com", "123"),
    ("123684.com", "123"),
    ("123912.com", "123"),
)

#: 蓝奏云域名一堆变体（lanzoua.com / lanzoui.com / lanzoux.com / pan.lanzouq.com …）
RE_LANZOU_HOST = re.compile(r"(?:^|\.)lanzou[a-z0-9]*\.[a-z]+$", re.I)

#: 正文里认作网盘分享的域名
PAN_HOST_PATTERN = (
    r"(?:pan\.baidu\.com|pan\.quark\.cn|pan\.xunlei\.com|cloud\.189\.cn|115\.com|115cdn\.com|"
    r"aliyundrive\.com|alipan\.com|123pan\.com|123865\.com|123684\.com|123912\.com|drive\.uc\.cn|"
    r"share\.weiyun\.com|caiyun\.139\.com|lanzou[a-z0-9]*\.(?:com|cn))"
)

#: URL 尾部的字符集：空白、引号、尖括号、中英文标点、CJK 汉字都不属于链接
_URL_TAIL = r"[^\s\"'<>\[\]()（）【】「」《》，。、；：！？…·\u3000-\u303f\uff00-\uffef\u4e00-\u9fff]*"
PAN_URL_RE = re.compile(r"https?://(?:[a-z0-9-]+\.)*" + PAN_HOST_PATTERN + _URL_TAIL, re.I)

#: 提取码/访问码：`提取码：ejjx`、`提取码: <strong>n6nt</strong>`、`pwd=n6nt`、`访问码 abcd`
RE_LABELED_CODE = re.compile(r"(?:提取码|访问码|取件码|解压码|密码|pwd)\s*[:：=]?\s*([A-Za-z0-9]{3,16})", re.I)
#: 纯字母数字的验证码（用于判定 <strong> 里是不是提取码）
RE_CODE_TOKEN = re.compile(r"[A-Za-z0-9]{3,16}")
#: 解压密码：`解压密码:switch520.com`、`统一解压密码:switch520.com或者解压码:642335`、`解压码257773`
RE_UNZIP_PWD = re.compile(r"解压(?:密码|码)\s*[:：]?\s*([^\s，。；;、,）)】<>|]{3,60})")

#: 标签、块级标签
RE_TAG = re.compile(r"<[^>]+>")
RE_BLOCK_TAG = re.compile(
    r"</?(?:p|div|br|li|ul|ol|tr|td|th|table|tbody|h[1-6]|section|article|blockquote|header|footer)\b[^>]*>",
    re.I,
)
RE_ANY_TAG = re.compile(r"<([a-zA-Z][a-zA-Z0-9]*)\b([^<>]*)>")
RE_ATTR = re.compile(r"""([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")
RE_ANCHOR = re.compile(r"<a\b([^<>]*)>(.*?)</a>", re.S | re.I)
#: style/script 整段（正文里内联 CSS 带「解压密码徽章」之类的注释，不能当密码）
RE_STYLE_SCRIPT = re.compile(r"<(script|style)\b.*?</\1\s*>", re.S | re.I)
RE_META = re.compile(r"<meta\b([^<>]*)>", re.S | re.I)
RE_STRONG = re.compile(r"<strong[^>]*>(.*?)</strong>", re.S | re.I)
RE_PWD_BOX = re.compile(r"<div\b[^<>]*\bbdp-pwd-box\b[^<>]*>(.*?)</div>", re.S | re.I)

#: 「最近更新」后面的日期文案
RE_UPDATED = re.compile(r"最近更新\s*</span>\s*<span[^>]*>(.*?)</span>", re.S | re.I)
#: 文件密码：`文件密码：<span …>A311561</span>`，标签里可能带 data-clipboard-text 等属性
RE_FILE_PWD = re.compile(r"文件密码\s*[:：]\s*(.{0,400}?)(?:</span>|</p>|</li>|</div>)", re.S)

#: JS 跳转（window.location='…' / location.href="…" / location.replace('…')）
RE_JS_REDIRECT = (
    re.compile(r"""window\.location(?:\.href)?\s*=\s*['"]([^'"]+)['"]""", re.I),
    re.compile(r"""location\.(?:replace|assign)\s*\(\s*['"]([^'"]+)['"]""", re.I),
    re.compile(r"""location\.href\s*=\s*['"]([^'"]+)['"]""", re.I),
)
#: meta refresh 兜底（有些 go 页把落地页写在 meta 里）
RE_META_REFRESH = re.compile(r"""<meta[^>]+http-equiv=['"]?refresh['"]?[^>]+content=['"][^'"]*url=([^'">\s]+)""", re.I)
#: 落地页地址（找不到 JS 跳转时按站点域名兜底）
RE_LANDING_HINT = re.compile(r"https?://[\w.-]*gamers520\.com/\d+\.html", re.I)

#: 卡片里不属于 provider 的 class 记号
BDP_RESERVED_CLASSES = frozenset(
    {
        "bdp-card",
        "bdp-cards",
        "bdp-container",
        "bdp-header",
        "bdp-grid",
        "bdp-card-title",
        "bdp-qrcode-box",
        "bdp-pwd-box",
        "bdp-title",
        "bdp-tip",
        "bdp-tips",
        "bdp-unzip-badge",
        "bdp-footer",
    }
)


# ---------------------------------------------------------------- 基础工具
def clean(text: str) -> str:
    """去标签、还原 HTML 实体、压缩空白，用于标题、分类名这类短字段。"""
    return re.sub(r"\s+", " ", unescape(RE_TAG.sub("", text or ""))).strip()


def _attrs(raw: str) -> dict[str, str]:
    """把 `<tag ...>` 的属性串解析成小写 key 的字典（兼容单引号/双引号/无引号）。"""
    attrs: dict[str, str] = {}
    for m in RE_ATTR.finditer(raw or ""):
        value = m.group(2)
        if value is None:
            value = m.group(3)
        if value is None:
            value = m.group(4) or ""
        attrs.setdefault(m.group(1).lower(), unescape(value))
    return attrs


def _classes(raw: str) -> list[str]:
    return (raw or "").split()


def _meta_content(html: str, prop: str) -> str:
    """取 `<meta property|name=prop content=…>` 的 content（兼容单引号、属性乱序）。"""
    prop = prop.lower()
    for m in RE_META.finditer(html or ""):
        attrs = _attrs(m.group(1))
        if attrs.get("property", "").lower() == prop or attrs.get("name", "").lower() == prop:
            return attrs.get("content", "").strip()
    return ""


def normalize_pwd(provider: str, url: str, pwd: str) -> str:
    """天翼云盘的分享码就写在 URL 里（`?code=xxx`），不能把它当成额外的提取码。

    2026-11-16 修：有 3 条天翼链接把 `code=` 的值当成了提取码存进索引，造成误导。
    """
    text = (pwd or "").strip()
    if not text:
        return ""
    if provider == "tianyi" or "cloud.189.cn" in (url or ""):
        if text.lower() in (url or "").lower():
            return ""
    return text


#: 只写到域名或 `/s` 就断掉的链接（正文换行、HTML 截断造成），没有任何分享码，属于废数据
RE_TRUNCATED_PAN = re.compile(
    r"^https?://(?:[a-z0-9-]+\.)*(?:pan\.baidu\.com|pan\.quark\.cn|pan\.xunlei\.com|cloud\.189\.cn|"
    r"(?:www\.)?aliyundrive\.com|(?:www\.)?alipan\.com|(?:www\.)?123pan\.com|123684\.com|lanzou[a-z]?\.com)"
    r"(?:/s|/share|/t|/web/share)?/?$",
    re.I,
)


def is_usable_pan(url: str) -> bool:
    """链接里必须真的带分享码，否则解析下来也用不了。"""
    base = url_base(_clean_url(url))
    if not base:
        return False
    if RE_TRUNCATED_PAN.match(base):
        return False
    return True


def url_base(url: str) -> str:
    """分享链接的 base：去掉 query、fragment 和结尾斜杠，用于去重/广告比对。"""
    text = (url or "").strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    if not parts.netloc:
        return text
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path.rstrip('/')}"


AD_BASES = frozenset(url_base(u) for u in AD_URLS)


def is_ad_url(url: str) -> bool:
    """是否站点广告位上的分享链接。"""
    return bool(url) and url_base(url) in AD_BASES


def provider_of(url: str) -> tuple[str, str]:
    """按域名判定 provider，返回 (key, 中文名)；认不出时归「其他网盘」。"""
    try:
        host = urlsplit(url or "").netloc.lower()
    except ValueError:
        host = ""
    host = host.rsplit("@", 1)[-1].split(":", 1)[0]
    if host:
        for suffix, key in HOST_PROVIDERS:
            if host == suffix or host.endswith("." + suffix):
                return key, PROVIDER_NAMES[key]
        if RE_LANZOU_HOST.search(host):
            return "lanzou", PROVIDER_NAMES["lanzou"]
    return "other", PROVIDER_NAMES["other"]


def url_pwd(url: str) -> str:
    """取链接自带的提取码：`?pwd=n6nt` / `?password=abcd` / `#pwd=xxxx`。"""
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return ""
    query = parts.query or (parts.fragment if "=" in parts.fragment else "")
    if not query:
        return ""
    params = parse_qs(query)
    for key in ("pwd", "password", "passcode", "code", "accesscode"):
        for value in params.get(key, []):
            value = value.strip()
            if value:
                return value
    return ""


def _clean_url(url: str) -> str:
    """去掉链接尾部可能粘上的标点，并把排版插件替换过的连字符还原。"""
    text = (url or "").strip()
    # wptexturize 会把分享码里的 `-` 排成 `–`/`—`，不还原就成死链
    text = text.replace("\u2013", "-").replace("\u2014", "-")
    return text.rstrip(".,;:!?，。、；：！？…”“”′″’‘\"'")


# ---------------------------------------------------------------- 正文
def entry_text(html: str) -> str:
    """取文章正文（`entry-content` 到 `article-footer`/`article-meta`/付款区之间）的纯文本。

    行内标签直接去掉、块级标签换成换行，保留 `提取码：ejjx` 这类紧邻链接的文本。
    """
    start = None
    for m in RE_ANY_TAG.finditer(html or ""):
        if m.group(1).lower() == "div" and "entry-content" in _classes(_attrs(m.group(2)).get("class", "")):
            start = m.end()
            break
    if start is None:
        return ""
    end = len(html)
    for m in RE_ANY_TAG.finditer(html, start):
        if m.group(1).lower() != "div":
            continue
        attrs = _attrs(m.group(2))
        classes = _classes(attrs.get("class", ""))
        if "article-footer" in classes or "article-meta" in classes or attrs.get("id") == "pay-single-box":
            end = m.start()
            break
    raw = html[start:end]
    raw = RE_BLOCK_TAG.sub("\n", raw)
    raw = RE_TAG.sub("", raw)
    raw = unescape(raw).replace("\xa0", " ")
    lines = (line.strip() for line in raw.splitlines())
    return "\n".join(line for line in lines if line)


# ---------------------------------------------------------------- 文章页
def _title(html: str) -> str:
    for m in RE_ANY_TAG.finditer(html or ""):
        if m.group(1).lower() != "h1":
            continue
        if "entry-title" not in _classes(_attrs(m.group(2)).get("class", "")):
            continue
        close = html.find("</h1>", m.end())
        if close > 0:
            title = clean(html[m.end(): close])
            if title:
                return title
    title = clean(_meta_content(html, "og:title"))
    if title:
        return title
    m = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.S | re.I)
    return clean(m.group(1)) if m else ""


def _categories(html: str) -> tuple[list[str], list[str]]:
    """取 `rel="category"` 的分类名和 slug（slug 取 href 最后一段）。"""
    names: list[str] = []
    slugs: list[str] = []
    for m in RE_ANCHOR.finditer(html or ""):
        attrs = _attrs(m.group(1))
        rel = attrs.get("rel", "").lower().split()
        if "category" not in rel:
            continue
        name = clean(m.group(2))
        href = attrs.get("href", "").strip()
        slug = href.rstrip("/").rsplit("/", 1)[-1] if href else ""
        if not name or name in names:
            continue
        names.append(name)
        slugs.append(slug)
    return names, slugs


def _tags(html: str, limit: int = 20) -> list[str]:
    out: list[str] = []
    for m in RE_ANCHOR.finditer(html or ""):
        attrs = _attrs(m.group(1))
        if "tag" not in attrs.get("rel", "").lower().split():
            continue
        name = clean(m.group(2))
        if name and name not in out:
            out.append(name)
    return out[:limit]


def _published(html: str) -> str:
    for m in RE_ANY_TAG.finditer(html or ""):
        if m.group(1).lower() != "time":
            continue
        value = _attrs(m.group(2)).get("datetime", "").strip()
        if value:
            return value
    return ""


def _file_password(html: str) -> str:
    m = RE_FILE_PWD.search(html or "")
    if not m:
        return ""
    return clean(m.group(1))



def merge_pans(*groups: list[dict]) -> list[dict]:
    """按 base URL 合并多路解析结果；同一链接优先保留带提取码的那份。

    用途：正文里除了可见文本，还常有二维码插件的隐藏 input
    （`<input type="hidden" id="wpkqcg_qrcode_outputimg_…" value="https://pan.baidu.com/s/…?pwd=…" />`），
    只解析「去标签后的文本」会把这类链接整条漏掉——实测全站 96 篇。
    """
    out: dict[str, dict] = {}
    for group in groups:
        for pan in group or []:
            url = (pan.get("url") or "").strip()
            if not url:
                continue
            key = url_base(url)
            cur = out.get(key)
            if cur is None or (not cur.get("pwd") and pan.get("pwd")):
                out[key] = pan
    return list(out.values())


def pans_from_html(html: str) -> list[dict]:
    """从**原始 HTML**（含属性值）里找网盘链接，用于兜住二维码插件隐藏域这类文本解析看不到的位置。"""
    text = unescape(html or "")
    out: list[dict] = []
    seen: set[str] = set()
    for m in PAN_URL_RE.finditer(text):
        url = m.group(0).rstrip(".,;)")
        base = url_base(url)
        if not base or base in seen or is_ad_url(url):
            continue
        seen.add(base)
        provider, provider_name = provider_of(url)
        out.append({"provider": provider, "provider_name": provider_name, "url": url,
                    "pwd": normalize_pwd(provider, url, url_pwd(url))})
    return out

def _unobfuscate(text: str) -> str:
    """还原被排版插件转义的提取码：`提取码: 5&#215;31` 渲染成 `5×31`，真码是 `5x31`。

    WordPress 的 wptexturize 会把数字之间的 `x` 排成乘号 `×`，
    实测全站 6 例（如文章 4687 的 `5×31`、9560 的 `98×9`），不还原就整条提取码丢失。
    """
    return unescape(text or "").replace("×", "x").replace("✕", "x").replace("╳", "x")


#: 站方在解压密码前面塞的说明书式前缀，如「-记得把后面的中文也复制进去：xxxxx520.com」
RE_PWD_PREAMBLE = re.compile(r"^[-—–·、:：\s]*(?:记得把后面的中文也复制进去|后面还有中文|中文也要复制)[:：]?\s*")


def _unzip_password(text: str) -> str:
    """从一段纯文本里找解压密码；跳过只有中文（如 CSS 注释「解压密码徽章」）的假值。

    站方常写成「解压密码：-记得把后面的中文也复制进去：xxxxx520.com勿信盗卖盗链」，
    真正要输入的是最后那段；这里把说明性前缀剥掉，避免用户照着复制错。
    """
    for m in RE_UNZIP_PWD.finditer(text or ""):
        value = clean(m.group(1))
        value = clean(RE_PWD_PREAMBLE.sub("", value))
        if value and len(value) > 1 and re.search(r"[A-Za-z0-9]", value):
            return value
    return ""


def unzip_password_of(html_or_text: str) -> str:
    """从正文 HTML 或纯文本里取「解压密码」，取不到返回 ""。

    入参可能是文章页 HTML、REST 的 `content.rendered` 片段（没有 entry-content 外壳），
    也可能已经是纯文本；前两种先剥标签（style/script 整段丢弃），再找解压密码。
    """
    body = html_or_text or ""
    text = entry_text(body) if "entry-content" in body else ""
    if not text:
        stripped = RE_STYLE_SCRIPT.sub(" ", body)
        stripped = RE_BLOCK_TAG.sub("\n", stripped)
        text = unescape(RE_TAG.sub("", stripped))
    return _unzip_password(text)


def parse_post_html(html: str, post_id: int, url: str) -> dict:
    """解析文章页，返回 id/url/title/categories/category_slugs/published/updated_text/
    file_password/unzip_password/cover/tags/excerpt。"""
    body = html or ""
    text = entry_text(body)
    excerpt = clean(text)[:600]
    categories, slugs = _categories(body)
    updated = RE_UPDATED.search(body)
    cover = _meta_content(body, "og:image").strip()
    if cover and not cover.lower().startswith(("http://", "https://")):
        cover = ""  # 个别页面 og:image 是脏值（如纯数字），不当封面
    return {
        "id": post_id,
        "url": url,
        "title": _title(body),
        "categories": categories,
        "category_slugs": slugs,
        "published": _published(body),
        "updated_text": clean(updated.group(1)) if updated else "",
        "file_password": _file_password(body),
        "unzip_password": unzip_password_of(body),
        "cover": cover,
        "tags": _tags(body),
        "excerpt": excerpt,
    }


# ---------------------------------------------------------------- 跳转页
def parse_go_redirect(html: str) -> str:
    """从 `/go?post_id=<id>` 的 JS 跳转里取落地页 URL；取不到返回 ""。"""
    body = html or ""
    for pattern in RE_JS_REDIRECT:
        m = pattern.search(body)
        if m:
            target = _clean_url(unescape(m.group(1)))
            if target.startswith(("http://", "https://")):
                return target
    m = RE_META_REFRESH.search(body)
    if m:
        target = _clean_url(unescape(m.group(1)))
        if target.startswith(("http://", "https://")):
            return target
    m = RE_LANDING_HINT.search(body)
    return _clean_url(unescape(m.group(0))) if m else ""


# ---------------------------------------------------------------- 落地页
def _card_provider(class_attr: str) -> str:
    """`bdp-card bdp-baidu` -> `baidu`。"""
    for token in _classes(class_attr):
        if token.lower() in BDP_RESERVED_CLASSES:
            continue
        if token.lower().startswith("bdp-"):
            return token[4:].lower()
    return "other"


def _card_url(block: str) -> str:
    """卡片里的分享链接：二维码 img 的 `data=` 参数 URL 解码，兜底找正文/锚点里的链接。"""
    text = unescape(block or "")
    for raw in re.findall(r"[?&](?:amp;)?data=([^\"'&\s<>]+)", text):
        candidate = unquote(raw).strip()
        if candidate.lower().startswith(("http://", "https://")):
            return _clean_url(candidate)
    m = PAN_URL_RE.search(text)
    if m:
        return _clean_url(unquote(m.group(0)))
    m = re.search(r"""href=['"](https?://[^'"]+)['"]""", text, re.I)
    if m:
        return _clean_url(unquote(unescape(m.group(1))))
    return ""


def _card_pwd(block: str) -> str:
    """卡片里的提取码：优先 `提取码: <strong>n6nt</strong>`，其次 `bdp-pwd-box` 里的标签文本。"""
    m = RE_PWD_BOX.search(block or "")
    if not m:
        return ""
    box = m.group(1)
    strong = RE_STRONG.search(box)
    if strong:
        code = clean(strong.group(1))
        if RE_CODE_TOKEN.fullmatch(code):
            return code
    labeled = RE_LABELED_CODE.search(_unobfuscate(clean(box)))
    return labeled.group(1) if labeled else ""


def _card_label(block: str) -> str:
    m = re.search(r"""bdp-card-title[^<>]*>(.*?)</""", block or "", re.S | re.I)
    return clean(m.group(1)) if m else ""


def parse_landing_html(html: str) -> list[dict]:
    """解析落地页的 bdp-card 卡片，返回 `[{provider, provider_name, url, pwd}]`。

    按 base URL 去重；站点广告卡片（「百度网盘限时特惠」）直接丢弃。

    另有一批落地页**没有 `<a href>` 形式的卡片**，链接只写在二维码插件的隐藏 input 里
    （`value="https://pan.baidu.com/s/…?pwd=…"`），所以最后要和 `pans_from_html` 合并，
    否则这类页面会被误判成「没有网盘链接」——实测占已解析落地页的三成。
    """
    body = html or ""
    cards: list[tuple[int, str, str]] = []  # (起点, provider, class 原文)
    for m in RE_ANY_TAG.finditer(body):
        if m.group(1).lower() != "div":
            continue
        class_attr = _attrs(m.group(2)).get("class", "")
        if "bdp-card" not in _classes(class_attr):
            continue
        cards.append((m.start(), m.end(), _card_provider(class_attr)))

    out: list[dict] = []
    seen: set[str] = set()
    for index, (_, content_start, provider) in enumerate(cards):
        block_end = cards[index + 1][0] if index + 1 < len(cards) else len(body)
        block = body[content_start:block_end]
        label = _card_label(block)
        url = _card_url(block)
        if not url:
            continue
        if is_ad_url(url) or any(word in label for word in AD_KEYWORDS):
            continue
        base = url_base(url)
        if base in seen:
            continue
        seen.add(base)
        pwd = normalize_pwd(provider, url, _card_pwd(block) or url_pwd(url))
        out.append(
            {
                "provider": provider,
                "provider_name": PROVIDER_NAMES.get(provider, PROVIDER_NAMES["other"]),
                "url": url,
                "pwd": pwd,
            }
        )
    return merge_pans(out, pans_from_html(body))


# ---------------------------------------------------------------- 正文纯文本里的网盘链接
def parse_text_pans(text: str) -> list[dict]:
    """从正文纯文本里抓网盘链接和提取码（老文章走这条路）。

    提取码优先取链接自带的 `pwd=`，否则取紧随其后的 `提取码/访问码/密码/pwd：xxxx`；
    广告链接丢弃，同一 base URL 只保留第一次出现。
    """
    body = unescape(text or "")
    out: list[dict] = []
    seen: set[str] = set()
    for m in PAN_URL_RE.finditer(body):
        url = _clean_url(m.group(0))
        if not url:
            continue
        base = url_base(url)
        if not base or base in seen or is_ad_url(url):
            continue
        seen.add(base)
        provider, provider_name = provider_of(url)
        pwd = url_pwd(url)
        if not pwd:
            # 只看链接后面一小段，并在下一个分享链接处截断，避免把别人的提取码算过来
            tail = body[m.end(): m.end() + 60]
            nxt = PAN_URL_RE.search(tail)
            if nxt:
                tail = tail[: nxt.start()]
            code = RE_LABELED_CODE.search(_unobfuscate(tail))
            if code:
                pwd = code.group(1)
        out.append({"provider": provider, "provider_name": provider_name, "url": url,
                    "pwd": normalize_pwd(provider, url, pwd)})
    return out
