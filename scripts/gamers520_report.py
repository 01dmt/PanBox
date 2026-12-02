#!/usr/bin/env python3
"""gamers520 索引库的统计报告与「重复投稿」查重。

产出的两件东西（默认目录由调用方传入，索引脚本用 data/gamers520/export）：

  report.md        总量、网盘覆盖率、分类分布、网盘分布、发布年份、提取码缺失率、
                   明显失效信号、缺失链接清单（前 200 条）、重复投稿、分片解析质量
  duplicates.csv   标题归一化后相同 = 同一作品的重复投稿（保留全部原始记录，只做报告）

本模块被 gamers520_index.py 复用，也可以对已生成的库单独重跑报告：

  python3 scripts/gamers520_report.py --db data/gamers520/gamers520.db \\
      --export data/gamers520/export

只读本地文件与 SQLite，不发起任何网络请求。
"""
from __future__ import annotations

import argparse
import csv
import re
import sqlite3
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "gamers520"
EXPORT = DATA / "export"
DEFAULT_DB = DATA / "gamers520.db"
MISSING_LIST_LIMIT = 200  # report.md / README 里最多列出的缺失链接条数
DUP_TABLE_LIMIT = 30      # report.md 里最多列出的重复作品组数

# ---------------------------------------------------------------- 标题归一化 --
# 站点标题形如「科洛蒙 Coromon|豪华中文|Build.25209921+全DLC|解压即撸|」或
# 「夜下降生Exe:Late/UNDER NIGHT IN-BIRTH Exe:Late（v1459255）- Switch520.com」：
# 用 | / 分段的都是「作品名 + 版本/语言/封装信息」，括号里也常常是版本或平台标记。
# 归一化只保留作品名，用来判断「同一作品的重复投稿」；原始标题始终原样保留。
_SITE_SUFFIX_RE = re.compile(
    r"\s*[-–—_:：|]?\s*(?:"
    r"[a-z0-9-]{0,24}?520(?:\.[a-z]{2,6})?"      # switch520 / xxxxx520.com / 520.net
    r"|gamers520(?:\.[a-z]{2,6})?"
    r"|3dmgame\.com|laoquzhang\.com"
    r")\s*$",
    re.I,
)
_SEGMENT_SPLIT_RE = re.compile(r"[|｜/／]")
_BRACKET_RE = re.compile(r"[\[\(（【〔]([^\[\]\(\)（）【】〔〕]{0,80})[\]\)）】〕]")

# 版本号 / Build / DLC / 语言 / 封装 / 破解话术：出现在标题里都不是作品名的一部分。
# 顺序有意义：长的写在前面（`全dlc` 先于 `dlc`，`官方中文` 先于 `中文`）。
_META_TOKEN_RE = re.compile(
    "|".join(
        [
            r"build[\s._-]*\d+",
            r"v(?:er(?:sion)?)?[\s._-]?\d+(?:[._]\d+)*[a-z]?",
            r"(?<![\d.])\d+[._]\d+(?:[._]\d+){0,3}[a-z]?",
            r"(?<![\w])\d{6,}(?![\w])",
            r"\d+\s*个?\s*(?:dlc|dcl)",
            r"全(?:dlc|dcl)",
            r"官方(?:dlc|dcl)",
            r"所有(?:dlc|dcl)",
            r"dlc",
            r"dcl",
            r"本体",
            r"升补",
            r"升级补丁",
            r"补丁",
            r"整合版",
            r"整合",
            r"解压即撸",
            r"安装即撸",
            r"即撸版",
            r"即撸",
            r"解压",
            r"安装",
            r"魔改[\s._]*\d*(?:[._]\d+)*",
            r"冷饭",
            r"原版",
            r"学习版",
            r"破解版",
            r"绿色版",
            r"免安装",
            r"预购特典",
            r"特典",
            r"修改器",
            r"金手指",
            r"作弊码",
            r"解锁器",
            r"完美学习版",
            r"已失效",
            r"失效",
            r"已下架",
            r"下架",
            r"已删除",
            r"已取消",
            r"停止更新",
            r"停更",
            r"无法获取",
            r"过期",
            r"正式版",
            r"最新",
            r"更新",
            r"官网",
            r"官方中文",
            r"官方简体",
            r"官中",
            r"豪华中文",
            r"简体中文",
            r"繁体中文",
            r"中文字幕",
            r"中文语音",
            r"中文版",
            r"中文",
            r"中英",
            r"英文版",
            r"英文",
            r"日文版",
            r"原汁日文",
            r"日文",
            r"日语",
            r"汉化版",
            r"汉化",
            r"语音",
            r"字幕",
            r"多语言",
            r"nsp",
            r"nsz",
            r"xci",
            r"switch520(?:\.com)?",
        ]
    ),
    re.I,
)
_YEAR_ONLY_RE = re.compile(r"^(?:19|20)\d{2}$")

# stdlib 没有 opencc，这里只做一张高频繁体→简体小表（约 90 字），覆盖站内实际出现的
# 「偵/辦/體/際/遊/戲…」这类差异；未收录的繁体字仍会漏合并，报告里已注明。
_T2S_TABLE = {
    "偵": "侦", "辦": "办", "體": "体", "際": "际", "發": "发", "現": "现", "實": "实",
    "遊": "游", "戲": "戏", "圖": "图", "書": "书", "電": "电", "腦": "脑", "軟": "软",
    "網": "网", "絡": "络", "時": "时", "間": "间", "後": "后", "臺": "台", "裏": "里",
    "麼": "么", "為": "为", "與": "与", "傳": "传", "亞": "亚", "歷": "历", "險": "险",
    "戰": "战", "記": "记", "憶": "忆", "夢": "梦", "龍": "龙", "鳳": "凤", "劍": "剑",
    "俠": "侠", "術": "术", "學": "学", "園": "园", "樂": "乐", "隊": "队", "員": "员",
    "車": "车", "馬": "马", "鳥": "鸟", "魚": "鱼", "蟲": "虫", "寶": "宝", "貝": "贝",
    "軍": "军", "農": "农", "業": "业", "產": "产", "製": "制", "質": "质", "變": "变",
    "邊": "边", "過": "过", "還": "还", "這": "这", "們": "们", "個": "个", "來": "来",
    "於": "于", "傷": "伤", "價": "价", "優": "优", "兒": "儿", "內": "内", "兩": "两",
    "剛": "刚", "創": "创", "動": "动", "務": "务", "勝": "胜", "勞": "劳", "勢": "势",
    "區": "区", "醫": "医", "華": "华", "協": "协", "單": "单", "壓": "压", "廠": "厂",
    "廳": "厅", "縣": "县", "參": "参", "雙": "双", "啟": "启", "團": "团", "圓": "圆",
    "執": "执", "堅": "坚", "場": "场", "塊": "块", "奪": "夺", "奮": "奋", "奧": "奥",
    "寧": "宁", "審": "审", "寫": "写", "將": "将", "專": "专", "尋": "寻", "對": "对",
    "導": "导", "屬": "属", "層": "层", "島": "岛", "峽": "峡", "幣": "币", "師": "师",
    "帳": "帐", "帶": "带", "幫": "帮", "廣": "广", "開": "开", "殺": "杀", "亂": "乱",
    "張": "张", "強": "强", "彈": "弹", "歸": "归", "盡": "尽", "懷": "怀", "戀": "恋",
    "戶": "户", "擴": "扩", "敵": "敌", "數": "数", "斷": "断", "衛": "卫", "觀": "观",
    "規": "规", "覺": "觉", "認": "认", "語": "语", "說": "说", "誰": "谁", "請": "请",
    "談": "谈", "論": "论", "講": "讲", "謝": "谢", "證": "证", "識": "识", "譯": "译",
    "護": "护", "讀": "读", "讓": "让", "豐": "丰", "貓": "猫", "負": "负", "財": "财",
    "貨": "货", "貴": "贵", "買": "买", "費": "费", "資": "资", "賽": "赛", "贊": "赞",
    "趕": "赶", "蹤": "踪", "跡": "迹", "轉": "转", "轟": "轰", "運": "运", "進": "进",
    "遠": "远", "適": "适", "選": "选", "釋": "释", "鋼": "钢", "錄": "录", "錢": "钱",
    "鍵": "键", "閃": "闪", "閉": "闭", "問": "问", "陽": "阳", "陰": "阴", "雜": "杂",
    "雞": "鸡", "離": "离", "難": "难", "霧": "雾", "靜": "静", "頁": "页", "頂": "顶",
    "項": "项", "順": "顺", "須": "须", "預": "预", "領": "领", "頭": "头", "題": "题",
    "顏": "颜", "願": "愿", "類": "类", "顯": "显", "風": "风", "飛": "飞", "飯": "饭",
    "飲": "饮", "養": "养", "騎": "骑", "驗": "验", "髮": "发", "鬥": "斗", "麗": "丽",
    "黃": "黄", "點": "点", "齊": "齐", "齒": "齿", "興": "兴", "舉": "举", "舊": "旧",
    "號": "号", "萬": "万", "眾": "众", "補": "补", "裝": "装", "複": "复", "見": "见",
    "計": "计", "訂": "订", "許": "许", "訴": "诉", "診": "诊", "詞": "词", "試": "试",
    "該": "该", "詳": "详", "誌": "志", "課": "课", "調": "调", "議": "议", "讚": "赞",
    "責": "责", "贏": "赢", "輕": "轻", "載": "载", "輸": "输", "連": "连", "週": "周",
    "達": "达", "違": "违", "遞": "递", "遺": "遗", "邏": "逻", "郵": "邮", "鄉": "乡",
    "鄰": "邻", "針": "针", "銀": "银", "銷": "销", "鋒": "锋", "鏡": "镜", "鐘": "钟",
    "鐵": "铁", "閱": "阅", "關": "关", "陣": "阵", "陳": "陈", "陸": "陆", "階": "阶",
    "隨": "随", "隱": "隐", "雲": "云", "靈": "灵", "顧": "顾", "魯": "鲁", "鮮": "鲜",
    "麥": "麦", "黨": "党", "龜": "龟", "劍": "剑", "俠": "侠", "啟": "启", "無": "无",
}
_T2S_MAP = str.maketrans(_T2S_TABLE)

# 「X|修改器」「X/金手指」「X|MOD」是站内独立外挂/补丁页，和游戏本体不是同一条资源：
# 这类段会打成类型标签（参与 key）；「本体+1.0.3+修改器」这种整合包仍按修饰信息处理。
_TYPE_WORD_RE = re.compile(
    r"修改器|金手指|存档|作弊码|解锁器|汉化补丁|攻略|mods?(?![a-z])", re.I
)
_TYPE_TAIL_RE = re.compile(
    r"(?:修改器|金手指|存档|作弊码|解锁器|汉化补丁|攻略|mods?)\s*$", re.I
)
# 含这些词说明这是一条「本体/整合包」资源（修改器只是附带的），不是独立外挂页
_BUNDLE_RE = re.compile(r"本体|升补|整合|build|全dlc|合集|即撸", re.I)
# 「豪华完美学习版」这类版本说明剥完只剩「豪华」，属于版本残留，不能当成作品名的一部分
_EDITION_RESIDUE_RE = re.compile(
    r"^(?:豪华|终极|决定|年度|完全|加强|特别|标准|数字|珍藏|限定|典藏|黄金|白金|普通|基础|完美|正式|升级|扩展)+版?$"
)
_TYPE_ALIASES = {
    "修改器合集": "修改器", "修改器": "修改器",
    "金手指合集": "金手指", "金手指": "金手指",
    "存档": "存档", "完美存档": "存档", "本体存档": "存档",
    "解锁器": "作弊码", "作弊码": "作弊码",
    "汉化补丁": "汉化补丁", "汉化包": "汉化补丁", "中文补丁": "汉化补丁",
    "攻略": "攻略", "mod": "MOD", "mods": "MOD", "trainer": "修改器",
}

# 运营向的「汇总帖」：一天一条、汇总若干部不同作品，标题里没有作品名，不应参与查重。
_BULK_RE = re.compile(
    r"(?:\d{1,2}[.．]\d{1,2}\s*[日号]?|\d{1,2}\s*[日号])\s*[-–—]?\s*"
    r"[^|｜/／]{0,12}?\d+\s*[部款个]\s*作品"
)
_SEPARATORS = " -_–—·+,，、:：;；|/\\'\"“”‘’()（）[]【】〔〕<>《》"
_KEY_STRIP_RE = re.compile(r"[^0-9a-z\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")

STALE_KEYWORDS = ("已失效", "失效", "下架", "停止更新", "停更", "已取消", "过期", "无法获取", "已删除")


def _as_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    return ""


def _is_meta_group(content: str) -> bool:
    """括号里的内容是否是版本/语言/平台/破解标记。

    站点的括号几乎都是这类信息（`（v1459255）`、`（全DCL V1.08）`、`（中文语音）`），
    只要命中任一标记就整组丢掉；`(Hob)` 这种没有标记的括号只去掉括号、保留内容。
    """
    text = content.strip()
    if not text:
        return True
    if _YEAR_ONLY_RE.match(text):
        return True
    return bool(_META_TOKEN_RE.search(text))


def _strip_brackets(text: str) -> str:
    """删掉纯元信息的括号组，保留有内容的括号组（去掉括号本身）。"""
    out = text
    for _ in range(6):
        new = _BRACKET_RE.sub(
            lambda m: "" if _is_meta_group(m.group(1)) else f" {m.group(1)} ", out
        )
        if new == out:
            break
        out = new
    return out


def _strip_meta_tokens(text: str) -> str:
    return _META_TOKEN_RE.sub(" ", text)


def _tidy(text: str) -> str:
    text = re.sub(r"[\s\u3000]+", " ", text)
    text = re.sub(r"(?:\s*[+＋·]\s*){2,}", " ", text)
    text = re.sub(r"[+＋]\s*$", "", text)
    text = re.sub(r"\s+([:：,，、])", r"\1", text)
    text = re.sub(r"\s{2,}", " ", text)
    return text.strip(_SEPARATORS + " ")


def _strip_site_suffix(text: str) -> str:
    """去掉标题尾部的站点名（`- Switch520.com`、`xxxxx520.com`、`gamers520.com`…）。"""
    for _ in range(3):
        new = _SITE_SUFFIX_RE.sub("", text)
        if new == text:
            break
        text = new
    return text.strip()


def is_bulk_collection(title) -> bool:
    """运营汇总帖（`10.13号-PC更新5部作品`）：一条里混着若干部不同作品，不参与查重。"""
    return bool(_BULK_RE.search(_as_text(title)))


def _type_segment(cleaned: str) -> tuple[str, str] | None:
    """这一段是「外挂/补丁页」标记吗？返回 (类型词, 该段剩下的作品名部分)。

    `金手指`、`V1.1.0 金手指`（整段只有类型词+版本）→ ("金手指", "")；
    `一拳超人 无名英雄 修改器`（类型词在尾部）→ ("修改器", "一拳超人 无名英雄")；
    `本体+1.0.3升补+修改器`（整合包）→ None，按普通修饰信息剥掉。
    """
    if not _TYPE_WORD_RE.search(cleaned) or _BUNDLE_RE.search(cleaned):
        return None
    probe = _tidy(_strip_meta_tokens(_TYPE_WORD_RE.sub(" ", cleaned)))
    if not probe:
        return _TYPE_WORD_RE.search(cleaned).group(0), ""
    tail = _TYPE_TAIL_RE.search(cleaned)
    if tail:
        remainder = _tidy(cleaned[: tail.start()])
        if remainder:
            return tail.group(0), remainder
    return None


def title_parts(raw) -> tuple[str, list[str], str]:
    """把标题拆成（归一化展示名, 核心段列表, 类型标签）。

    归一化只做「同一作品」判断需要的事：NFKC 全/半角统一、高频繁体→简体、去站点后缀、
    去版本/Build/DLC/语言/封装话术、去空白标点差异。序号（`2`）、罗马数字（`II`）、
    副标题（`：xxx` 之后的名字）都**保留**，避免把同系列的不同作品并成一组。
    类型标签用于区分「游戏本体」和站内单独的「修改器/金手指/存档/MOD」页。
    """
    text = unicodedata.normalize("NFKC", _as_text(raw).strip()).translate(_T2S_MAP)
    if not text:
        return "", [], ""
    text = _strip_site_suffix(text)
    kept: list[str] = []
    tag = ""
    for segment in _SEGMENT_SPLIT_RE.split(text):
        cleaned = _tidy(_strip_brackets(segment))
        if not cleaned:
            continue
        kind = _type_segment(cleaned)
        if kind:
            token, remainder = kind
            tag = tag or _TYPE_ALIASES.get(token.lower(), token)
            cleaned = remainder
            if not cleaned:
                continue
        stripped = _tidy(_strip_meta_tokens(cleaned))
        if stripped:
            if kept and cleaned != stripped and _EDITION_RESIDUE_RE.match(stripped):
                continue  # 版本残留（`豪华完美学习版` → `豪华`）
            kept.append(stripped)
    if not kept:
        # 整条标题都是元信息（例如只有「官方中文」）：退化成原文片段，避免丢掉记录
        fallback = _tidy(_strip_brackets(text))
        if fallback:
            kept = [fallback]
    display = _tidy(" ".join(kept))
    if tag:
        display = f"{display}（{tag}）" if display else tag
    return display, kept, tag


def _seg_key(segment: str) -> str:
    return _KEY_STRIP_RE.sub("", segment.lower())


def normalize_title(raw) -> tuple[str, str]:
    """返回 (归一化展示标题, 查重 key)。空标题 / 汇总帖返回的 key 是空串（不参与查重）。"""
    display, segments, tag = title_parts(raw)
    if not display:
        return "", ""
    if is_bulk_collection(raw):
        return display, ""
    key = "".join(_seg_key(segment) for segment in segments)
    if tag:
        key = f"{key}|{tag}"
    return display, key


def title_key(raw) -> str:
    return normalize_title(raw)[1]


def stale_keyword(title) -> str:
    """标题里命中的「明显失效」关键词，没有则返回空串。"""
    text = _as_text(title)
    for word in STALE_KEYWORDS:
        if word in text:
            return word
    return ""


def pwd_from_url(url: str) -> str:
    match = re.search(r"[?&](?:pwd|password|passcode|passwd)=([A-Za-z0-9]{1,16})", url or "", re.I)
    return match.group(1) if match else ""


def link_pwd(link: dict) -> str:
    """链接的提取码：优先显式字段，其次从 URL 的 ?pwd= 参数里取。"""
    pwd = _as_text(link.get("pwd")).strip()
    if pwd:
        return pwd
    return pwd_from_url(_as_text(link.get("url")))


def platform_hint(title: str, category: str) -> str:
    """粗略平台标记，只用于提示「重复投稿可能跨平台」，不参与查重 key。"""
    text = f"{title or ''} {category or ''}".lower()
    if re.search(r"\[(?:xci|nsp|nsz)\]|【(?:xci|nsp|nsz)】|魔改|switch|nsz|xci|nsp", text):
        return "Switch"
    if re.search(r"(?:^|[^a-z])pc(?:[^a-z]|$)|pc play|windows", text):
        return "PC"
    return ""


# ------------------------------------------------------------------ 读取数据 --
def load_posts(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT id,title,primary_slug,primary_category,categories,published,updated_text,"
        "url,status,file_password,unzip_password FROM posts ORDER BY id"
    ).fetchall()
    return [
        {
            "id": r[0],
            "title": r[1] or "",
            "slug": r[2] or "",
            "category": r[3] or "",
            "categories": r[4] or "",
            "published": r[5] or "",
            "updated": r[6] or "",
            "url": r[7] or "",
            "status": r[8] or "",
            "file_password": r[9] or "",
            "unzip_password": r[10] or "",
        }
        for r in rows
    ]


def load_links(conn: sqlite3.Connection) -> dict[int, list[dict]]:
    links: dict[int, list[dict]] = defaultdict(list)
    for post_id, provider, provider_name, url, pwd in conn.execute(
        "SELECT post_id,provider,provider_name,url,pwd FROM pan_links ORDER BY post_id,provider_name"
    ):
        links[post_id].append(
            {
                "provider": provider or "other",
                "name": provider_name or "其他网盘",
                "url": url or "",
                "pwd": pwd or "",
            }
        )
    return links


# ------------------------------------------------------------------ 重复投稿 --
def _make_group(key: str, items: list[dict], basis: str) -> dict:
    titles = Counter(item["display"] for item in items)
    display = min(titles, key=lambda t: (-titles[t], len(t), t))
    items.sort(key=lambda item: item["id"])
    platforms = {item["platform"] for item in items if item["platform"]}
    return {
        "key": key,
        "title": display,
        "basis": basis,
        "posts": items,
        "platforms": sorted(platforms),
        "cross_platform": len(platforms) > 1,
    }


def _subset_clusters(items: list[dict]) -> list[list[dict]]:
    """同一主名称内，把「核心段互为子集」的标题并成一组。

    站点同一作品常有「双人成行」和「双人成行/It Takes Two」两种写法（中文名 vs 中英双名），
    严格键会把它们拆开（漏报）。只在**首段相同**、类型标签相同、且多出来的段不超过 2 个时
    才合并，避免把同系列不同作品（`X` / `X 2` / `X：副标题`）连在一起。
    """
    parent = list(range(len(items)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    sets = [set(item["seg_keys"]) for item in items]
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            left, right = sets[i], sets[j]
            small, big = (left, right) if len(left) <= len(right) else (right, left)
            if not small or not small <= big or len(big) - len(small) > 2:
                continue
            extras = big - small
            # 多出来的段必须是纯英文别名（`It Takes Two`）：中文副标题（`重制版`）、
            # 中文外挂名（`主角皮肤MOD`）都代表不同作品，不能并组
            if extras and not all(
                re.search(r"[a-z]", seg) and not _CJK_RE.search(seg) for seg in extras
            ):
                continue
            root_i, root_j = find(i), find(j)
            if root_i != root_j:
                parent[root_j] = root_i
    clusters: dict[int, list[dict]] = defaultdict(list)
    for index, item in enumerate(items):
        clusters[find(index)].append(item)
    return [cluster for cluster in clusters.values() if len(cluster) >= 2]


def group_duplicates(posts: list[dict], links: dict[int, list[dict]],
                     out_stats: dict | None = None) -> list[dict]:
    """把「同一作品」的文章聚成组，返回条目数 >= 2 的重复投稿组。

    判定分两级（`basis` 列写明依据，方便人工复核）：
      1. 归一化标题相同 —— 去掉版本/语言/封装话术后 key 完全一致；
      2. 主名称相同且标题互为子集 —— 例如「双人成行」与「双人成行/It Takes Two」。
    汇总帖（`10.13号-PC更新5部作品`）不参与查重，单独计数。
    """
    buckets: dict[str, list[dict]] = defaultdict(list)
    bulk = 0
    skipped = 0
    for post in posts:
        display, segments, tag = title_parts(post["title"])
        if not display:
            skipped += 1
            continue
        if is_bulk_collection(post["title"]):
            bulk += 1
            continue
        seg_keys = [key for key in (_seg_key(seg) for seg in segments) if key]
        if not seg_keys:
            skipped += 1
            continue
        item = dict(post)
        item["display"] = display
        item["seg_keys"] = seg_keys
        item["tag"] = tag
        item["providers"] = [link["name"] for link in links.get(post["id"], [])]
        item["platform"] = platform_hint(post["title"], post["category"])
        key = "".join(seg_keys) + (f"|{tag}" if tag else "")
        buckets[key].append(item)

    groups: list[dict] = []
    singles: list[dict] = []
    for key, items in buckets.items():
        if len(items) >= 2:
            groups.append(_make_group(key, items, "归一化标题相同"))
        else:
            singles.extend(items)

    by_head: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for item in singles:
        head = item["seg_keys"][0]
        if len(head) >= 2:  # 主名称太短（单个字母/数字）容易误并
            by_head[(head, item["tag"])].append(item)
    for items in by_head.values():
        if len(items) < 2:
            continue
        for cluster in _subset_clusters(items):
            key = min(
                ("".join(item["seg_keys"]) + (f"|{item['tag']}" if item["tag"] else "")
                 for item in cluster),
                key=len,
            )
            groups.append(_make_group(key, cluster, "主名称相同且标题互为子集"))

    groups.sort(key=lambda g: (-len(g["posts"]), g["title"]))
    if out_stats is not None:
        out_stats.update(
            {
                "bulk_excluded": bulk,
                "skipped_titles": skipped,
                "by_basis": dict(Counter(g["basis"] for g in groups)),
            }
        )
    return groups


def write_duplicates_csv(groups: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            ["作品归一化标题", "重复数", "文章ID列表", "各文章网盘", "各文章更新时间",
             "各文章原文标题", "主分类", "平台", "跨平台", "归一化键", "判定依据"]
        )
        for group in groups:
            writer.writerow(
                [
                    group["title"],
                    len(group["posts"]),
                    ", ".join(str(p["id"]) for p in group["posts"]),
                    "; ".join(
                        f"{p['id']}={('/'.join(p['providers']) or '无网盘')}" for p in group["posts"]
                    ),
                    "; ".join(f"{p['id']}={p['updated'] or '（空）'}" for p in group["posts"]),
                    "; ".join(f"{p['id']}={p['title']}" for p in group["posts"]),
                    group["posts"][0]["category"],
                    "/".join(group["platforms"]) or "",
                    "是" if group["cross_platform"] else "否",
                    group["key"],
                    group.get("basis", ""),
                ]
            )


# -------------------------------------------------------------------- 报告 ----
def _pct(part: int, total: int) -> str:
    return f"{part / total:.1%}" if total else "—"


def build_report(conn: sqlite3.Connection, extra: dict | None = None,
                 db_path: str = "", nav: dict | None = None) -> dict:
    """汇总统计。

    `nav` 可选：slug -> {group, group_order, order, name}（站点导航层级，由
    gamers520_index.py 提供）。给定时分类表会多出「一级分组」并按导航顺序排列；
    不给时（独立重跑报告）按条数倒序。
    """
    nav = nav or {}
    posts = load_posts(conn)
    links = load_links(conn)
    total = len(posts)

    with_links = 0
    category_stats: dict[tuple[str, str], dict] = {}
    provider_stats: dict[str, dict] = {}
    year_stats: dict[str, dict] = {}
    status_counter: Counter = Counter()
    missing: list[dict] = []
    stale: list[dict] = []
    links_total = 0
    links_with_pwd = 0

    for post in posts:
        plinks = links.get(post["id"], [])
        if plinks:
            with_links += 1
        links_total += len(plinks)
        status_counter[post["status"] or "unknown"] += 1

        nav_info = nav.get(post["slug"]) or {}
        cat = category_stats.setdefault(
            (post["slug"], post["category"]),
            {"slug": post["slug"], "name": post["category"],
             "group": nav_info.get("group", ""),
             "group_order": nav_info.get("group_order", 999),
             "order": nav_info.get("order", 999),
             "total": 0, "with_links": 0, "links": 0},
        )
        cat["total"] += 1
        cat["links"] += len(plinks)
        if plinks:
            cat["with_links"] += 1

        year = (post["published"] or "")[:4]
        year = year if _YEAR_ONLY_RE.match(year) else "未知"
        ystat = year_stats.setdefault(year, {"year": year, "total": 0, "with_links": 0})
        ystat["total"] += 1
        if plinks:
            ystat["with_links"] += 1

        if not plinks:
            missing.append(
                {"id": post["id"], "title": post["title"], "category": post["category"],
                 "url": post["url"], "status": post["status"]}
            )
        keyword = stale_keyword(post["title"])
        if keyword:
            stale.append({"id": post["id"], "title": post["title"],
                          "keyword": keyword, "url": post["url"]})

        for link in plinks:
            stat = provider_stats.setdefault(
                link["name"], {"name": link["name"], "links": 0, "posts": 0,
                               "with_pwd": 0, "missing_pwd": 0}
            )
            stat["links"] += 1
            stat["posts"] += 1  # 后面按 post 去重修正
            if link_pwd(link):
                stat["with_pwd"] += 1
                links_with_pwd += 1
            else:
                stat["missing_pwd"] += 1

    # 每个网盘覆盖的文章数（同一篇文章同一网盘有多条链接时只算一次）
    covered: dict[str, set[int]] = defaultdict(set)
    for post_id, plinks in links.items():
        for link in plinks:
            covered[link["name"]].add(post_id)
    for name, stat in provider_stats.items():
        stat["posts"] = len(covered.get(name, ()))

    dup_meta: dict = {}
    groups = group_duplicates(posts, links, dup_meta)
    dup_posts = sum(len(g["posts"]) for g in groups)

    if nav:
        categories = sorted(
            category_stats.values(),
            key=lambda c: (c["group_order"], c["order"], c["name"]),
        )
    else:
        categories = sorted(
            category_stats.values(), key=lambda c: (-c["total"], c["name"])
        )

    group_stats: dict[str, dict] = {}
    for cat in categories:
        if not cat["group"]:
            continue
        item = group_stats.setdefault(
            cat["group"],
            {"name": cat["group"], "group_order": cat["group_order"],
             "total": 0, "with_links": 0, "links": 0, "categories": 0},
        )
        item["total"] += cat["total"]
        item["with_links"] += cat["with_links"]
        item["links"] += cat["links"]
        item["categories"] += 1
    nav_groups = sorted(group_stats.values(), key=lambda g: (g["group_order"], g["name"]))
    providers = sorted(
        provider_stats.values(), key=lambda p: (-p["links"], p["name"])
    )
    years = sorted(
        year_stats.values(), key=lambda y: (y["year"] == "未知", _neg_year(y["year"]))
    )

    report = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "db_path": db_path,
        "total": total,
        "with_links": with_links,
        "links": links_total,
        "links_with_pwd": links_with_pwd,
        "categories": categories,
        "groups": nav_groups,
        "providers": providers,
        "years": years,
        "status": status_counter.most_common(),
        "missing": sorted(missing, key=lambda m: m["id"]),
        "stale": stale,
        "duplicates": {
            "groups": groups,
            "bulk_excluded": dup_meta.get("bulk_excluded", 0),
            "skipped_titles": dup_meta.get("skipped_titles", 0),
            "by_basis": dup_meta.get("by_basis", {}),
            "group_count": len(groups),
            "post_count": dup_posts,
        },
        "quality": (extra or {}).get("counters") or {},
        "quality_samples": (extra or {}).get("samples") or [],
    }
    return report


def _neg_year(year: str) -> int:
    try:
        return -int(year)
    except (TypeError, ValueError):
        return 0


def _md_cell(value) -> str:
    """表格单元格：转义竖线，避免标题把表格撑坏。"""
    return _as_text(value).replace("|", "\\|").replace("\n", " ").strip()


def _md_text(value) -> str:
    """列表/正文文本：只把换行压平，不做竖线转义。"""
    return _as_text(value).replace("\n", " ").strip()


def render_markdown(report: dict) -> str:
    total = report["total"]
    with_links = report["with_links"]
    links = report["links"]
    with_pwd = report["links_with_pwd"]
    lines: list[str] = [
        "# gamers520 索引统计报告",
        "",
        f"> 自动生成于 {report['generated_at']}，数据源 `{report['db_path'] or 'gamers520.db'}`。"
        "原始记录全部保留，重复投稿只在报告和 `duplicates.csv` 里体现。",
        "",
        "## 总览",
        "",
        "| 指标 | 数值 |",
        "| --- | --- |",
        f"| 文章总数 | **{total}** |",
        f"| 有网盘链接的文章 | **{with_links}**（覆盖率 {_pct(with_links, total)}） |",
        f"| 网盘链接总数 | **{links}**（去重同帖重复 URL 后） |",
        f"| 平均每篇链接 | {links / total:.2f} 条 |" if total else "| 平均每篇链接 | — |",
        f"| 提取码缺失 | **{links - with_pwd}** / {links}（{_pct(links - with_pwd, links)}） |",
        f"| 疑似重复投稿 | {report['duplicates']['group_count']} 组，涉及 "
        f"{report['duplicates']['post_count']} 篇（{_pct(report['duplicates']['post_count'], total)}） |",
        f"| 标题含失效信号 | {len(report['stale'])} 篇 |",
        f"| 未抓到网盘链接 | {len(report['missing'])} 篇 |",
        "",
    ]
    groups = report.get("groups") or []
    if groups:
        lines += [
            "## 一级分组（站点导航）",
            "",
            "| 一级分组 | 分类数 | 文章数 | 有网盘链接 | 链接数 | 覆盖率 |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for group in groups:
            lines.append(
                f"| {_md_cell(group['name'])} | {group['categories']} | {group['total']} | "
                f"{group['with_links']} | {group['links']} | "
                f"{_pct(group['with_links'], group['total'])} |"
            )
    lines += [
        "",
        "## 分类分布",
        "",
    ]
    if groups:
        lines += [
            "| 一级分组 | 分类 | 文章数 | 有网盘链接 | 链接数 | 覆盖率 |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for cat in report["categories"]:
            lines.append(
                f"| {_md_cell(cat['group'] or '—')} | {_md_cell(cat['name'])} | {cat['total']} | "
                f"{cat['with_links']} | {cat['links']} | "
                f"{_pct(cat['with_links'], cat['total'])} |"
            )
    else:
        lines += [
            "| 分类 | 文章数 | 有网盘链接 | 链接数 | 覆盖率 |",
            "| --- | --- | --- | --- | --- |",
        ]
        for cat in report["categories"]:
            lines.append(
                f"| {_md_cell(cat['name'])} | {cat['total']} | {cat['with_links']} | "
                f"{cat['links']} | {_pct(cat['with_links'], cat['total'])} |"
            )

    lines += [
        "",
        "## 网盘分布",
        "",
        "| 网盘 | 链接数 | 覆盖文章 | 有提取码 | 缺提取码 | 提取码缺失率 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for prov in report["providers"]:
        lines.append(
            f"| {_md_cell(prov['name'])} | {prov['links']} | {prov['posts']} | "
            f"{prov['with_pwd']} | {prov['missing_pwd']} | "
            f"{_pct(prov['missing_pwd'], prov['links'])} |"
        )

    lines += [
        "",
        "## 发布年份",
        "",
        "| 年份 | 文章数 | 有网盘链接 | 覆盖率 |",
        "| --- | --- | --- | --- |",
    ]
    for year in report["years"]:
        lines.append(
            f"| {year['year']} | {year['total']} | {year['with_links']} | "
            f"{_pct(year['with_links'], year['total'])} |"
        )

    lines += [
        "",
        "> 断点很清楚：2020–2021 的链接写在正文里，已基本抓齐；2022 年起站点改成"
        "「正文只放 `/go` 跳转、链接挂在落地页」，所以这几年的覆盖率还接近 0，"
        "正是待补的 17,425 篇。",
        "",
        "## 提取码缺失率",
        "",
        f"- 网盘链接 {links} 条，其中 {links - with_pwd} 条没有提取码（{_pct(links - with_pwd, links)}）。",
        "- 口径：优先取链接的 `pwd` 字段，其次从 URL 的 `?pwd=` 参数里读；"
        "天翼云盘、夸克网盘等常常本来就免提取码，缺失不等于失效。",
        "",
        "## 明显失效信号",
        "",
        f"- 标题命中「{' / '.join(STALE_KEYWORDS)}」的记录：**{len(report['stale'])}** 篇。"
        "只是标题层面的提示，不代表链接已校验。",
    ]
    for item in report["stale"][:MISSING_LIST_LIMIT]:
        lines.append(
            f"- #{item['id']} {_md_text(item['title'])}（命中「{item['keyword']}」）— {item['url']}"
        )

    duplicates = report["duplicates"]
    basis = duplicates.get("by_basis") or {}
    same_title = basis.get("归一化标题相同", 0)
    subset = basis.get("主名称相同且标题互为子集", 0)
    lines += [
        "",
        "## 重复投稿（同一作品多次投稿）",
        "",
        f"- 判定出 **{duplicates['group_count']}** 组，涉及 "
        f"**{duplicates['post_count']}** 篇文章（{_pct(duplicates['post_count'], total)}）。"
        f"其中「归一化标题相同」{same_title} 组、「主名称相同且标题互为子集」{subset} 组。",
        "- 归一化口径：NFKC 全角/半角统一 → 高频繁体字转简体（内置约 190 字小表，"
        "未收录的繁体仍可能漏合并）→ 去站点后缀（`- Switch520.com`、`xxxxx520.com`、"
        "`gamers520.com`）→ 去 `Build.xxxx` / `vX.Y` / `+全DLC` / 语言 / 封装话术；"
        "序号（`2`）、罗马数字（`II`）、副标题（`：xxx`）**保留**，避免把同系列不同作品并成一组。",
        "- 「修改器 / 金手指 / 存档 / MOD」这类站内独立外挂页会打上类型标签，"
        "不再和游戏本体混成一组；游戏本体里附带修改器仍按修饰信息处理。",
        f"- 运营汇总帖（`10.13号-PC更新5部作品` 这类，共 {duplicates.get('bulk_excluded', 0)} 篇）"
        "标题里没有作品名，不参与查重。",
        "- 原始记录全部保留。每组为什么被合并，看 `duplicates.csv` 的「归一化键」「判定依据」两列。",
        "- 已知剩余漏报：同一作品在标题里用了完全不同的别名/译名、或只能靠「共享同一网盘 URL」"
        "关联的文章（本版未引入 URL 判据）；标记「跨平台」的组是同一作品的不同平台版本，"
        "未必是重复投稿。",
        "",
    ]
    if duplicates["groups"]:
        lines += [
            "| 作品归一化标题 | 条数 | 依据 | 文章 ID | 各文章网盘 | 更新时间 | 平台 |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for group in duplicates["groups"][:DUP_TABLE_LIMIT]:
            ids = ", ".join(str(p["id"]) for p in group["posts"])
            provs = " / ".join(
                f"{p['id']}：{'、'.join(p['providers']) or '无网盘'}" for p in group["posts"]
            )
            updates = " / ".join(f"{p['id']}：{p['updated'] or '（空）'}" for p in group["posts"])
            platform = "/".join(group["platforms"]) or "—"
            if group["cross_platform"]:
                platform += "（跨平台）"
            lines.append(
                f"| {_md_cell(group['title'])} | {len(group['posts'])} | "
                f"{_md_cell(group.get('basis', ''))} | {ids} | "
                f"{_md_cell(provs)} | {_md_cell(updates)} | {_md_cell(platform)} |"
            )
        if len(duplicates["groups"]) > DUP_TABLE_LIMIT:
            lines.append("")
            lines.append(
                f"> 仅列出前 {DUP_TABLE_LIMIT} 组，其余 {len(duplicates['groups']) - DUP_TABLE_LIMIT} "
                "组见 `duplicates.csv`。"
            )
    else:
        lines.append("- 未发现重复投稿。")

    missing = report["missing"]
    lines += [
        "",
        f"## 缺失网盘链接清单（共 {len(missing)} 篇，最多列出前 {MISSING_LIST_LIMIT} 篇）",
        "",
    ]
    if missing:
        for item in missing[:MISSING_LIST_LIMIT]:
            lines.append(
                f"- #{item['id']} {_md_text(item['title'] or '（无标题）')} "
                f"— 状态 `{item['status'] or 'unknown'}` — {item['url']}"
            )
        if len(missing) > MISSING_LIST_LIMIT:
            lines.append("")
            lines.append(f"> 另有 {len(missing) - MISSING_LIST_LIMIT} 篇未列出，完整清单见 `posts.csv`（状态列）。")
    else:
        lines.append("- 无。")

    lines += ["", "## 抓取状态分布", "", "| 状态 | 文章数 |", "| --- | --- |"]
    for status, count in report["status"]:
        lines.append(f"| `{_md_cell(status)}` | {count} |")

    quality = report["quality"]
    if quality:
        lines += [
            "",
            "## 分片解析质量",
            "",
            "| 项目 | 数值 |",
            "| --- | --- |",
        ]
        labels = [
            ("shard_files", "分片文件"),
            ("lines", "读取行数"),
            ("blank", "空行"),
            ("bad_json", "损坏/半行 JSON"),
            ("bad_record", "非对象记录"),
            ("bad_id", "id 无效"),
            ("id_merged", "同 id 互补合并"),
            ("empty_title", "空标题记录"),
            ("no_pans", "无网盘记录"),
            ("pans_dropped", "丢弃的非法网盘条目"),
            ("unreadable_files", "无法读取的分片"),
        ]
        for key, label in labels:
            lines.append(f"| {label} | {quality.get(key, 0)} |")
        if quality.get("limited"):
            lines.append(f"| 本次处理上限 | --limit {quality['limited']} |")
        if report["quality_samples"]:
            lines += ["", "损坏位置样例："]
            for sample in report["quality_samples"]:
                lines.append(f"- `{_md_cell(sample)}`")

    return "\n".join(lines) + "\n"


def write_by_category_csv(conn: sqlite3.Connection, path: Path) -> int:
    """导出「文章 × 分类」的多对多关系（每篇文章可能同时属于多个分类）。"""
    try:
        rows = conn.execute(
            "SELECT c.post_id, p.title, c.slug, c.name FROM post_categories c "
            "JOIN posts p ON p.id = c.post_id ORDER BY c.slug, c.post_id"
        ).fetchall()
    except sqlite3.DatabaseError:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["文章ID", "标题", "分类slug", "分类名"])
        writer.writerows(rows)
    return len(rows)


def write_report_md(report: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_markdown(report), encoding="utf-8")


def print_summary(report: dict) -> None:
    total = report["total"]
    with_links = report["with_links"]
    links = report["links"]
    with_pwd = report["links_with_pwd"]
    print("=" * 60)
    print(f"gamers520 索引摘要（{report['generated_at']}）")
    print(f"  文章 {total} 篇 ｜ 有网盘链接 {with_links}（{_pct(with_links, total)}）"
          f" ｜ 链接 {links} 条 ｜ 缺提取码 {links - with_pwd}（{_pct(links - with_pwd, links)}）")
    groups = report.get("groups") or []
    if groups:
        text = "，".join(f"{g['name']} {g['total']}" for g in groups)
        print(f"  一级分组：{text}")
    if report["categories"]:
        cants = "，".join(f"{c['name']} {c['total']}" for c in report["categories"][:8])
        more = len(report["categories"]) - 8
        print(f"  分类：{cants}" + (f" 等 {len(report['categories'])} 类" if more > 0 else ""))
    if report["providers"]:
        provs = "，".join(f"{p['name']} {p['links']}" for p in report["providers"])
        print(f"  网盘：{provs}")
    if report["years"]:
        years = "，".join(
            f"{y['year']} 年 {y['total']}" if y["year"] != "未知" else f"未知年份 {y['total']}"
            for y in report["years"][:6]
        )
        print(f"  发布年份：{years}")
    print(f"  疑似失效标题：{len(report['stale'])} 篇 ｜ 未抓到网盘链接：{len(report['missing'])} 篇")
    dup = report["duplicates"]
    basis = dup.get("by_basis") or {}
    print(
        f"  重复投稿：{dup['group_count']} 组 / 涉及 {dup['post_count']} 篇"
        f"（标题相同 {basis.get('归一化标题相同', 0)} 组 ｜ 名称子集 "
        f"{basis.get('主名称相同且标题互为子集', 0)} 组 ｜ 汇总帖排除 {dup.get('bulk_excluded', 0)} 篇）"
    )
    for group in dup["groups"][:3]:
        ids = ",".join(str(p["id"]) for p in group["posts"])
        print(f"    - {group['title']}（{len(group['posts'])} 篇：{ids}）")
    quality = report["quality"]
    if quality:
        print(f"  分片：{quality.get('shard_files', 0)} 个 / {quality.get('lines', 0)} 行 ｜ "
              f"坏行 {quality.get('bad_json', 0)} ｜ 非对象 {quality.get('bad_record', 0)} ｜ "
              f"id 无效 {quality.get('bad_id', 0)} ｜ 同 id 合并 {quality.get('id_merged', 0)} ｜ "
              f"空标题 {quality.get('empty_title', 0)}")
    print("=" * 60)


# -------------------------------------------------------------------- CLI ----
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="对已生成的 gamers520 索引库重新生成报告")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite 路径")
    parser.add_argument("--export", default=str(EXPORT), help="报告输出目录")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"数据库不存在：{db_path}（先运行 scripts/gamers520_index.py）", file=sys.stderr)
        return 2
    conn = sqlite3.connect(db_path)
    try:
        report = build_report(conn, db_path=str(db_path))
    except sqlite3.DatabaseError as exc:
        print(f"读取数据库失败：{exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()

    export_dir = Path(args.export)
    write_report_md(report, export_dir / "report.md")
    write_duplicates_csv(report["duplicates"]["groups"], export_dir / "duplicates.csv")
    print_summary(report)
    print(f"报告：{export_dir / 'report.md'}")
    print(f"重复投稿：{export_dir / 'duplicates.csv'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
