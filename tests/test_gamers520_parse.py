from __future__ import annotations

import unittest
from pathlib import Path

from scripts.gamers520_parse import (
    PROVIDER_NAMES,
    AD_URLS,
    entry_text,
    is_ad_url,
    parse_go_redirect,
    parse_landing_html,
    parse_post_html,
    _clean_url,
    is_usable_pan,
    parse_text_pans,
    pans_from_html,
    merge_pans,
    provider_of,
    unzip_password_of,
    url_base,
    url_pwd,
)

FIXTURES = Path(__file__).resolve().parents[1] / "data" / "gamers520" / "fixtures"

# 老文章正文的真实样例（post 14547 的 excerpt 原文片段）：正文纯文本里直接写网盘链接 + 提取码。
# 说明：夹具 post-4708-old.html 这一篇只有百度一条链接（提取码 gw4k），
# 「天翼高速 + 百度网盘 + 提取码：ejjx + 统一解压密码」是同期别的文章的写法，单独用这段真实文本覆盖。
OLD_POST_TEXT = (
    "游戏名称：夜下降生Exe:Late/UNDER NIGHT IN-BIRTH Exe:Late（v1459255） 获取地址 "
    "统一解压密码:switch520.com或者解压码:642335 天翼高速：https://cloud.189.cn/t/NjMvUvEjEvQ3 "
    "百度网盘：https://pan.baidu.com/s/1MeX-TopF38XiVR79zn54yw 提取码：ejjx PC游戏仓库"
)

# 站点页头菜单里的广告位链接（「百度网盘限时特惠」），任何一篇文章都不应该采到它
AD_URL = "https://pan.baidu.com/s/1Vrpjt1Gmb1Tgg8T4XBHzxQ"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _card(provider: str, data_url: str, pwd_box_html: str, title: str = "") -> str:
    """按落地页结构拼一张 bdp 卡片。"""
    return (
        f'<div class="bdp-card bdp-{provider}">'
        f'<div class="bdp-card-title">{title or provider + "扫码"}</div>'
        f'<div class="bdp-qrcode-box"><img src="https://api.qrserver.com/v1/create-qr-code/'
        f'?size=150x150&#038;data={data_url}" alt="{provider}" /></div>'
        f'<div class="bdp-pwd-box">{pwd_box_html}</div></div>'
    )


class PostFixtureTests(unittest.TestCase):
    """三个真实夹具上的字段断言。"""

    def test_new_post_fields(self) -> None:
        post = parse_post_html(_fixture("post-126016.html"), 126016, "https://vip.gamers520.com/126016.html")
        self.assertEqual(post["id"], 126016)
        self.assertEqual(post["url"], "https://vip.gamers520.com/126016.html")
        self.assertTrue(post["title"].startswith("火焰纹章 结合"))
        self.assertEqual(post["categories"], ["PC PLAY"])
        self.assertEqual(post["category_slugs"], ["pcplay"])
        self.assertEqual(post["published"], "2026-11-15T13:00:26+08:00")
        self.assertEqual(post["updated_text"], "2026年11月15日")
        self.assertEqual(post["file_password"], "A311561")
        self.assertEqual(post["cover"], "https://img.odbgo.com/i/2026/11/15/6af958295cf30.jpg")
        self.assertEqual(post["tags"], [])
        # 这篇文章的网盘链接在落地页卡片里，正文和页面导航都不该被当成资源链接
        self.assertIn("Fire Emblem Engage", post["excerpt"])
        self.assertNotIn("pan.baidu.com", post["excerpt"])
        self.assertEqual(parse_text_pans(entry_text(_fixture("post-126016.html"))), [])

    def test_old_post_fields_and_text_links(self) -> None:
        body = _fixture("post-4708-old.html")
        post = parse_post_html(body, 4708, "https://vip.gamers520.com/4708.html")
        self.assertEqual(post["title"], "魂斗罗：流氓军团 中文版 本体+v1.01补丁+5DLC 【xci】")
        self.assertEqual(post["categories"], ["Switch游戏下载"])
        self.assertEqual(post["category_slugs"], ["gameswitch"])
        self.assertEqual(post["published"], "2020-12-23T02:36:07+08:00")
        self.assertEqual(post["file_password"], "")  # 老文章没有「文件密码」字段
        self.assertEqual(post["unzip_password"], "")  # 这一篇正文里没写解压密码
        # 老文章把链接写在正文纯文本（锚点文字就是 URL）里，提取码在下一行
        pans = parse_text_pans(entry_text(body))
        self.assertEqual(len(pans), 1)
        self.assertEqual(pans[0]["provider"], "baidu")
        self.assertEqual(pans[0]["provider_name"], "百度网盘")
        self.assertEqual(pans[0]["url"], "https://pan.baidu.com/s/1XbODxROZK8KQHVr8bsfhIw")
        self.assertEqual(pans[0]["pwd"], "gw4k")

    def test_landing_page_cards(self) -> None:
        body = _fixture("landing-42440.html")
        pans = parse_landing_html(body)
        self.assertEqual([p["provider"] for p in pans], ["baidu", "quark", "xunlei"])
        self.assertEqual(
            [p["provider_name"] for p in pans], ["百度网盘", "夸克网盘", "迅雷网盘"]
        )
        # 二维码 img 的 data= 参数是 percent-encoded，要解码还原并保留 pwd 查询参数
        self.assertEqual(pans[0]["url"], "https://pan.baidu.com/s/17OiQk8VWK7nKV08EdXqkDA?pwd=n6nt")
        self.assertEqual(pans[0]["pwd"], "n6nt")  # 优先取「提取码: <strong>」
        self.assertEqual(pans[1]["url"], "https://pan.quark.cn/s/b863c1088b2d")
        self.assertEqual(pans[1]["pwd"], "")  # 「手机夸克App扫码」不是提取码
        self.assertEqual(pans[2]["url"], "https://pan.xunlei.com/s/VP6TBpBepShsD-CZr1SqG7AhA1?pwd=fpd3")
        self.assertEqual(pans[2]["pwd"], "fpd3")  # 卡片没写提取码时回退到链接里的 pwd=
        # 落地页本身也是 WordPress 文章页，解压密码写在 bdp-header 里
        landing = parse_post_html(body, 42440, "https://520.gamers520.com/42440.html")
        self.assertEqual(landing["unzip_password"], "laoquzhang.com")
        self.assertEqual(landing["file_password"], "")
        # 页头菜单的「百度网盘限时特惠」不能进资源列表
        self.assertEqual(parse_text_pans(entry_text(body)), [])


class OldPostTextTests(unittest.TestCase):
    """老文章正文纯文本（天翼 + 百度 + 提取码 + 统一解压密码）的解析。"""

    def test_tianyi_and_baidu_with_codes(self) -> None:
        pans = parse_text_pans(OLD_POST_TEXT)
        self.assertEqual([p["provider"] for p in pans], ["tianyi", "baidu"])
        self.assertEqual(pans[0]["provider_name"], "天翼云盘")
        self.assertEqual(pans[0]["url"], "https://cloud.189.cn/t/NjMvUvEjEvQ3")
        self.assertEqual(pans[0]["pwd"], "")  # 天翼链接本身不带提取码
        self.assertEqual(pans[1]["provider_name"], "百度网盘")
        self.assertEqual(pans[1]["url"], "https://pan.baidu.com/s/1MeX-TopF38XiVR79zn54yw")
        self.assertEqual(pans[1]["pwd"], "ejjx")

    def test_unzip_password_from_entry_text(self) -> None:
        body = (
            '<div class="entry-content u-text-format u-clearfix">'
            f"<p>{OLD_POST_TEXT}</p></div><div class=\"article-footer\"></div>"
        )
        post = parse_post_html(body, 14547, "https://vip.gamers520.com/14547.html")
        # 统一解压密码的原文形如「switch520.com或者解压码:642335」，两个密码都保留
        self.assertEqual(post["unzip_password"], "switch520.com或者解压码:642335")

    def test_extraction_code_does_not_leak_to_previous_link(self) -> None:
        # 天翼链接后面的「提取码：ejjx」属于百度那一条，不能算到天翼头上
        pans = parse_text_pans(
            "天翼：https://cloud.189.cn/t/auaiaiBZzmyu 百度：https://pan.baidu.com/s/1WkPfStMD3i2GUH4bbOUpiQ "
            "提取码：zyji"
        )
        self.assertEqual([p["pwd"] for p in pans], ["", "zyji"])

    def test_url_glued_to_chinese_text_is_truncated(self) -> None:
        pans = parse_text_pans("百度：https://pan.baidu.com/s/1-O_6GlVBdUv5提取码：v8v5")
        self.assertEqual(len(pans), 1)
        self.assertEqual(pans[0]["url"], "https://pan.baidu.com/s/1-O_6GlVBdUv5")
        self.assertEqual(pans[0]["pwd"], "v8v5")


class GoRedirectTests(unittest.TestCase):
    """/go?post_id=<id> 的 JS 跳转解析。"""

    def test_window_location_single_quote(self) -> None:
        body = (
            "<script type='text/javascript'>"
            "window.location='https://520.gamers520.com/42440.html';"
            "</script>"
        )
        self.assertEqual(parse_go_redirect(body), "https://520.gamers520.com/42440.html")

    def test_variants(self) -> None:
        self.assertEqual(
            parse_go_redirect('<script>window.location.href="https://520.gamers520.com/1.html";</script>'),
            "https://520.gamers520.com/1.html",
        )
        self.assertEqual(
            parse_go_redirect("<script>location.replace('https://520.gamers520.com/2.html')</script>"),
            "https://520.gamers520.com/2.html",
        )
        self.assertEqual(
            parse_go_redirect('<meta http-equiv="refresh" content="0;url=https://520.gamers520.com/3.html">'),
            "https://520.gamers520.com/3.html",
        )

    def test_no_redirect_returns_empty(self) -> None:
        self.assertEqual(parse_go_redirect("<html><body>页面不存在</body></html>"), "")
        self.assertEqual(parse_go_redirect(""), "")


class LandingCardTests(unittest.TestCase):
    """落地页卡片的构造用例。"""

    def test_amp_entity_and_dedup_by_base_url(self) -> None:
        html = (
            _card("baidu", "https%3A%2F%2Fpan.baidu.com%2Fs%2FAAA", "提取码: <strong>1234</strong>")
            + _card("baidu", "https%3A%2F%2Fpan.baidu.com%2Fs%2FAAA%3Fpwd%3Dzzzz", "提取码: <strong>1234</strong>")
            + _card("quark", "https%3A%2F%2Fpan.quark.cn%2Fs%2FBBB", "手机夸克App扫码")
        )
        pans = parse_landing_html(html)
        self.assertEqual([p["provider"] for p in pans], ["baidu", "quark"])
        self.assertEqual(pans[0]["url"], "https://pan.baidu.com/s/AAA")
        self.assertEqual(pans[0]["pwd"], "1234")

    def test_ad_card_is_filtered(self) -> None:
        html = (
            _card("baidu", "https%3A%2F%2Fpan.baidu.com%2Fs%2F1Vrpjt1Gmb1Tgg8T4XBHzxQ%3Fpwd%3Ddysb",
                  "提取码: <strong>dysb</strong>", title="百度网盘限时特惠")
            + _card("xunlei", "https%3A%2F%2Fpan.xunlei.com%2Fs%2FCCC%3Fpwd%3Da1b2", "手机迅雷App扫码")
        )
        pans = parse_landing_html(html)
        self.assertEqual([p["provider"] for p in pans], ["xunlei"])
        self.assertEqual(pans[0]["pwd"], "a1b2")
        self.assertTrue(is_ad_url(AD_URL + "?pwd=dysb"))

    def test_unknown_provider_falls_back_to_other(self) -> None:
        html = _card("mystery", "https%3A%2F%2Fexample.com%2Fs%2FDDD", "提取码: <strong>abcd</strong>")
        pans = parse_landing_html(html)
        self.assertEqual(len(pans), 1)
        self.assertEqual(pans[0]["provider"], "mystery")
        self.assertEqual(pans[0]["provider_name"], "其他网盘")
        self.assertEqual(pans[0]["pwd"], "abcd")

    def test_empty_page(self) -> None:
        self.assertEqual(parse_landing_html(""), [])
        self.assertEqual(parse_landing_html("<div class='entry-content'>没有网盘</div>"), [])


class TextPanTests(unittest.TestCase):
    """正文纯文本抓链接的构造用例。"""

    def test_no_links(self) -> None:
        self.assertEqual(parse_text_pans("这一篇只有游戏简介，没有网盘链接。"), [])
        self.assertEqual(parse_text_pans(""), [])

    def test_html_entity_in_link(self) -> None:
        pans = parse_text_pans("链接：https://pan.baidu.com/s/1abc&#038;pwd=9z9z 提取码: 9z9z")
        self.assertEqual(len(pans), 1)
        self.assertEqual(pans[0]["url"], "https://pan.baidu.com/s/1abc&pwd=9z9z")
        self.assertEqual(pans[0]["pwd"], "9z9z")

    def test_ad_link_is_filtered(self) -> None:
        self.assertEqual(parse_text_pans(f"百度网盘限时特惠 {AD_URL}?pwd=dysb"), [])
        self.assertEqual(parse_text_pans(f"{AD_URL}"), [])
        self.assertIn(AD_URL, AD_URLS)
        # 站点页头广告位 + 阿里云盘邀新推广页都必须被过滤
        self.assertEqual(
            parse_text_pans("阿里云盘：https://pages.aliyundrive.com/mobile-page/web/beinvited.html?code=abc123"),
            [],
        )

    def test_pwd_from_url_wins(self) -> None:
        pans = parse_text_pans("夸克：https://pan.quark.cn/s/b863c1088b2d?pwd=kq12 提取码: zzzz")
        self.assertEqual(pans[0]["pwd"], "kq12")
        self.assertEqual(url_pwd("https://115.com/s/abc?password=xyz9#"), "xyz9")

    def test_multiple_providers_in_one_line(self) -> None:
        pans = parse_text_pans(
            "115:https://115.com/s/abc?password=p1 123:https://www.123865.com/s/def 阿里:"
            "https://www.alipan.com/s/ghi 天翼:https://cloud.189.cn/t/jkl UC:https://drive.uc.cn/s/mno "
            "微云:https://share.weiyun.com/pqr 移动:https://caiyun.139.com/m/i?stu 蓝奏:https://pan.lanzouq.com/buv"
        )
        self.assertEqual(
            [p["provider"] for p in pans],
            ["115", "123", "aliyun", "tianyi", "uc", "weiyun", "caiyun", "lanzou"],
        )


class PostStructureTests(unittest.TestCase):
    """文章页结构上的构造用例（多分类、脏封面、标签等）。"""

    def test_multiple_categories(self) -> None:
        body = (
            "<h1 class='entry-title'>示例游戏|中文|</h1>"
            '<a href="https://vip.gamers520.com/pcplay" rel="category"><i class="dot"></i>PC PLAY</a>'
            '<a rel="category" href="https://vip.gamers520.com/hanhua/">汉化</a>'
            '<a href="https://vip.gamers520.com/pcplay" rel="category">PC PLAY</a>'
            '<a href="https://vip.gamers520.com/tag/x" rel="tag">PC游戏仓库</a>'
            "<time datetime='2026-01-02T03:04:05+08:00'>2026-01-02</time>"
        )
        post = parse_post_html(body, 1, "https://vip.gamers520.com/1.html")
        self.assertEqual(post["title"], "示例游戏|中文|")
        self.assertEqual(post["categories"], ["PC PLAY", "汉化"])
        self.assertEqual(post["category_slugs"], ["pcplay", "hanhua"])
        self.assertEqual(post["tags"], ["PC游戏仓库"])
        self.assertEqual(post["published"], "2026-01-02T03:04:05+08:00")
        self.assertEqual(post["excerpt"], "")
        self.assertEqual(post["cover"], "")

    def test_dirty_og_image_is_ignored(self) -> None:
        body = '<meta property="og:image" content="108241" /><h1 class="entry-title">标题</h1>'
        self.assertEqual(parse_post_html(body, 2, "u")["cover"], "")

    def test_meta_fallbacks_and_file_password(self) -> None:
        body = (
            "<title>站点兜底标题 - Switch520</title>"
            "<meta property='og:title' content='单引号标题' />"
            '<meta property="og:image" content="https://img.example.com/a.jpg" />'
            '<span class="pwd">文件密码：<span title="点击一键复制密码" id="refurl" '
            'class="copypaw" data-clipboard-text="B99887">B99887</span></span>'
            "最近更新</span>\n<span>2026年11月15日</span>"
        )
        post = parse_post_html(body, 3, "u")
        self.assertEqual(post["title"], "单引号标题")
        self.assertEqual(post["cover"], "https://img.example.com/a.jpg")
        self.assertEqual(post["file_password"], "B99887")
        self.assertEqual(post["updated_text"], "2026年11月15日")

    def test_entry_text_stops_at_footer(self) -> None:
        body = (
            '<div class="entry-content u-text-format"><p>正文第一段</p><p>正文第二段</p></div>'
            '<div class="article-footer"><p>页脚不该出现</p></div>'
            '<div class="entry-content">第二块正文</div>'
        )
        text = entry_text(body)
        self.assertIn("正文第一段", text)
        self.assertIn("正文第二段", text)
        self.assertNotIn("页脚不该出现", text)
        self.assertNotIn("第二块正文", text)

    def test_entry_text_without_entry_content(self) -> None:
        self.assertEqual(entry_text("<html><body>没有正文容器</body></html>"), "")


class UnzipPasswordTests(unittest.TestCase):
    """`unzip_password_of` 要能吃整页 HTML、REST content 片段和纯文本。"""

    def test_rest_content_fragment(self) -> None:
        # gamers520_rest.py 传入的是 REST 的 content.rendered，没有 entry-content 外壳
        fragment = f"<p>{OLD_POST_TEXT}</p>"
        self.assertEqual(unzip_password_of(fragment), "switch520.com或者解压码:642335")

    def test_plain_text_and_variants(self) -> None:
        self.assertEqual(unzip_password_of("解压密码:laoquzhang.com"), "laoquzhang.com")
        self.assertEqual(unzip_password_of("解压码257773 天翼：https://cloud.189.cn/t/x"), "257773")
        self.assertEqual(unzip_password_of("如需解压密码：switch520.com"), "switch520.com")

    def test_missing_password(self) -> None:
        self.assertEqual(unzip_password_of(""), "")
        self.assertEqual(unzip_password_of("<p>本作不提供解压密码</p>"), "")

    def test_css_comment_is_not_a_password(self) -> None:
        html = "<style>/* 解压密码徽章：微光金边 */ .bdp-unzip-badge{color:red}</style><p>正文</p>"
        self.assertEqual(unzip_password_of(html), "")


class ProviderTests(unittest.TestCase):
    """provider 判定与中文名映射。"""

    def test_host_mapping(self) -> None:
        cases = {
            "https://pan.baidu.com/s/1abc": "baidu",
            "https://pan.quark.cn/s/abc": "quark",
            "https://pan.xunlei.com/s/abc?pwd=1": "xunlei",
            "https://cloud.189.cn/t/abc": "tianyi",
            "https://115.com/s/abc": "115",
            "https://115cdn.com/s/abc": "115",
            "https://www.115.com/s/abc": "115",
            "https://www.aliyundrive.com/s/abc": "aliyun",
            "https://www.alipan.com/s/abc": "aliyun",
            "https://www.123pan.com/s/abc": "123",
            "https://www.123865.com/s/abc": "123",
            "https://123684.com/s/abc": "123",
            "https://123912.com/s/abc": "123",
            "https://drive.uc.cn/s/abc": "uc",
            "https://share.weiyun.com/abc": "weiyun",
            "https://caiyun.139.com/m/i?1": "caiyun",
            "https://pan.lanzouq.com/babc": "lanzou",
            "https://example.com/s/abc": "other",
            "不是链接": "other",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(provider_of(url)[0], expected)

    def test_chinese_names(self) -> None:
        self.assertEqual(PROVIDER_NAMES["baidu"], "百度网盘")
        self.assertEqual(PROVIDER_NAMES["quark"], "夸克网盘")
        self.assertEqual(PROVIDER_NAMES["xunlei"], "迅雷网盘")
        self.assertEqual(PROVIDER_NAMES["tianyi"], "天翼云盘")
        self.assertEqual(PROVIDER_NAMES["other"], "其他网盘")
        self.assertEqual(len(PROVIDER_NAMES), 12)

    def test_url_base_normalisation(self) -> None:
        self.assertEqual(url_base("https://Pan.Baidu.com/s/abc/?pwd=1#x"), "https://pan.baidu.com/s/abc")

    def test_pwd_obfuscated_by_typography(self) -> None:
        """排版插件把提取码里的 x 变成 ×，仍应还原成 4 位提取码。"""
        text = "获取地址： 链接: https://pan.baidu.com/s/1JjxXl0A5Jf0-mz5KszbJKw 提取码: 5×31"
        pans = parse_text_pans(text)
        self.assertEqual([p["pwd"] for p in pans], ["5x31"])

    def test_unzip_password_strips_preamble(self) -> None:
        """站方的前缀说明不该混进解压密码。"""
        text = "解压密码：-记得把后面的中文也复制进去：xxxxx520.com勿信盗卖盗链"
        self.assertEqual(unzip_password_of(text), "xxxxx520.com勿信盗卖盗链")

    def test_pans_from_html_hidden_input(self) -> None:
        """二维码插件把链接写在隐藏 input 的 value 里，去标签就看不见了。"""
        html = ('<input type="hidden" id="wpkqcg_qrcode_outputimg_1" '
                'value="https://pan.baidu.com/s/1wrgorqdAPkkEYzvpdufUXw?pwd=f3t8" />')
        pans = pans_from_html(html)
        self.assertEqual([(p["provider"], p["pwd"]) for p in pans], [("baidu", "f3t8")])

    def test_merge_pans_prefers_with_pwd(self) -> None:
        """同一链接两路解析，保留带提取码的那份。"""
        a = [{"provider": "baidu", "provider_name": "百度网盘",
              "url": "https://pan.baidu.com/s/abc", "pwd": ""}]
        b = [{"provider": "baidu", "provider_name": "百度网盘",
              "url": "https://pan.baidu.com/s/abc?pwd=xy12", "pwd": "xy12"}]
        merged = merge_pans(a, b)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["pwd"], "xy12")

    def test_landing_qr_only_page(self) -> None:
        """有一批落地页没有 a[href] 卡片，链接只在二维码隐藏域里。"""
        html = (
            '<div class="bdp-grid">'
            '<div class="bdp-card bdp-baidu">百度网盘扫码:'
            '<input type="hidden" id="wpkqcg_qrcode_outputimg_1" '
            'value="https://pan.baidu.com/s/1ZrOHnDYGo7inPq2jygtBxg?pwd=mmk2" />'
            '</div></div>'
        )
        pans = parse_landing_html(html)
        self.assertEqual([(p["provider"], p["pwd"]) for p in pans], [("baidu", "mmk2")])

    def test_clean_url_restores_typographic_dash(self) -> None:
        """wptexturize 会把分享码里的 `-` 排成 `–`，不还原就是死链。"""
        self.assertEqual(
            _clean_url("https://pan.baidu.com/s/1d\u2013TgJJq7luWB8Bj8gRFEQ"),
            "https://pan.baidu.com/s/1d-TgJJq7luWB8Bj8gRFEQ",
        )

    def test_clean_url_strips_curly_quote(self) -> None:
        self.assertEqual(_clean_url("https://pan.quark.cn/s/abc\u201d"),
                         "https://pan.quark.cn/s/abc")

    def test_is_usable_pan_rejects_truncated(self) -> None:
        """只写到域名或 /s 的链接没有任何分享码，属于废数据。"""
        self.assertFalse(is_usable_pan("https://pan.baidu.com/s"))
        self.assertFalse(is_usable_pan("https://cloud.189.cn"))
        self.assertTrue(is_usable_pan("https://pan.baidu.com/s/1abc"))


if __name__ == "__main__":
    unittest.main()
