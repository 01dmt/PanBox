import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

async function loadResourceLibrary(t) {
  const vite = await createServer({
    // Other test files start Vite concurrently and may rebuild its default cache.
    cacheDir: "node_modules/.vite-resource-library-test",
    server: { middlewareMode: true, hmr: false, ws: false, watch: null },
    optimizeDeps: { noDiscovery: true },
  });
  t.after(() => vite.close());
  return vite.ssrLoadModule("/src/components/ResourceLibrary.jsx");
}

test("failed resource details show a dismissible retry prompt instead of a spinner", async (t) => {
  const { ResourceDetail } = await loadResourceLibrary(t);
  const render = (props) => renderToStaticMarkup(createElement(ResourceDetail, { open: true, ...props }));
  assert.match(render({}), /正在载入来源详情/);
  const failed = render({ loadError: "请求超时" });
  assert.match(failed, /aria-label="关闭详情弹窗".*?role="alert".*?请求超时.*?重试/);
  assert.doesNotMatch(failed, /正在载入|复制链接|打开分享/);
  assert.equal(render({ loadError: "请求超时", open: false }), "");
});

test("resource rows and cards label only known movie and TV types", async (t) => {
  const { default: ResourceLibrary } = await loadResourceLibrary(t);
  const items = [
    { id: 1, title: "作品甲", media_type: "movie" },
    { id: 2, title: "作品乙", media_type: "tv" },
    { id: 3, title: "电影合集", media_type: "unknown", resource_class: "collection" },
    { id: 4, filename: "文件 S01E02" },
  ];
  for (const layoutMode of ["table", "grid"]) {
    const html = renderToStaticMarkup(createElement(ResourceLibrary, { items, layoutMode }));
    assert.equal(html.match(/class="resource-media-type"/g)?.length, 2);
    assert.match(html, /data-type="movie">电影<\/span>.*?title="作品甲"/);
    assert.match(html, /data-type="tv">剧集<\/span>.*?title="作品乙"/);
    assert.match(html, /aria-label="查看电影 作品甲 详情"/);
    assert.match(html, /aria-label="查看剧集 作品乙 详情"/);
    assert.match(html, /aria-label="查看 电影合集 详情"/);
    assert.match(html, /aria-label="查看 文件 S01E02 详情"/);
  }
});

test("resource names distinguish episodes of the same show across layouts and related sources", async (t) => {
  const { default: ResourceLibrary, ResourceDetail } = await loadResourceLibrary(t);
  const show = { title: "心诉", tmdb_title: "心诉", media_type: "tv", season: 1 };
  const items = [
    { ...show, id: 1, episode: 5 },
    { ...show, id: 2, episode: 6, summary: { episode_range: [6, 8] } },
    { ...show, id: 3, season: 2 },
    { ...show, id: 4, season_end: 3 },
    { ...show, id: 5, season: 0, episode: 101 },
    { ...show, id: 6, season: null },
    { ...show, id: 7, media_type: "movie" },
    { ...show, id: 8, title: "Show.S01E05.mkv", episode: 5 },
  ];
  const expected = ["S01E05", "S01E06-E08", "S02", "S01-S03", "S00E101"];
  const labels = (html) => Array.from(html.matchAll(/class="resource-episode">([^<]+)</g), (m) => m[1]);
  for (const layoutMode of ["table", "grid"]) {
    const html = renderToStaticMarkup(createElement(ResourceLibrary, { items, layoutMode }));
    assert.deepEqual(labels(html), expected);
    assert.match(html, /aria-label="查看剧集 心诉 S01E05 详情"/);
    assert.match(html, /aria-label="查看剧集 心诉 S01E06-E08 详情"/);
    assert.match(html, /aria-label="查看剧集 Show.S01E05.mkv 详情"/);
  }
  const item = { ...items[0], related_sources: items.slice(1) };
  const detail = renderToStaticMarkup(createElement(ResourceDetail, { open: true, item }));
  assert.deepEqual(labels(detail), expected);
});

test("size column reports the active direction and offers the reverse order", async (t) => {
  const { default: ResourceLibrary, PersonResources } = await loadResourceLibrary(t);
  const items = [{ id: 1, title: "示例", summary: { total_size: 1073741824 } }];
  const group = { ...items[0], resource_count: 1, resources: items };
  for (const [sort, state, action] of [
    ["updated_desc", "none", "从大到小"], ["size_desc", "descending", "从小到大"], ["size_asc", "ascending", "从大到小"],
  ]) {
    for (const component of [ResourceLibrary, PersonResources]) {
      const html = renderToStaticMarkup(createElement(component, { items, group, sort, layoutMode: "table" }));
      assert.ok(html.includes(`aria-sort="${state}"`));
      assert.ok(html.includes(`按体积${action}排序`));
      if (component === PersonResources) assert.match(html, /已知体积 1\.00 GB/);
    }
  }
});

test("resource table, cards and detail show the size of each share", async (t) => {
  const { default: ResourceLibrary, ResourceDetail } = await loadResourceLibrary(t);
  const items = [
    { id: 1, title: "心诉", media_type: "tv", season: 1, episode: 26, summary: { total_size: 2179695903 } },
    { id: 2, title: "心诉", media_type: "tv", season: 1, episode: 5, summary: { total_size: 1417339208 } },
    { id: 3, title: "短片", summary: { total_size: 768.25 * 1024 ** 2 } },
    { id: 4, title: "未标注", summary: { total_size: null } },
  ];
  for (const layoutMode of ["table", "grid"]) {
    const html = renderToStaticMarkup(createElement(ResourceLibrary, { items, layoutMode }));
    assert.match(html, /S01E26.*2\.03 GB.*S01E05.*1\.32 GB.*768\.25 MB/);
    assert.doesNotMatch(html, /NaN|\b0 B\b/);
  }
  const detail = renderToStaticMarkup(createElement(ResourceDetail, { open: true, item: items[0] }));
  assert.match(detail, /识别结果.*体积 2\.03 GB/);
});

test("resource detail opens on the original channel, times, recognition and redacted message", async (t) => {
  const { ResourceDetail } = await loadResourceLibrary(t);
  const item = {
    id: 68820, title: "心诉", media_type: "tv", season: 1, episode: 26,
    channel: "转发频道", tmdb_status: "matched", tmdb_id: 279405, tmdb_title: "心诉", year: 2026,
    summary: { quality_tags: ["2160p", "WEB-DL", "H.265", "HDR", "DDP5.1"] },
    url: "https://example.org/?pwd=secret", url_masked: "https://example.org/?pwd=****",
    last_checked_at: "2026-12-30T14:57:44Z", raw_text: "备用内容",
    original_messages: [{
      id: "first", service: "telegram", channel_name: "首发频道", channel_username: "@testchannel",
      published_at: "2026-12-30T14:39:39Z", received_at: "2026-12-30T14:57:34Z",
      message_url: "https://t.me/testchannel/20", raw_text: "心诉 S01E26\n<原文> 提取码：****",
    }],
    repeat_messages: [{ id: "second", channel_name: "转发频道", raw_text: "重复内容" }],
    related_sources: [{ id: 2, title: "其他集" }],
  };
  const html = renderToStaticMarkup(createElement(ResourceDetail, { open: true, item }));
  const first = html.slice(0, html.indexOf("<details"));
  assert.match(first, /消息来源.*Telegram.*首发频道.*>@testchannel</);
  assert.match(first, /发布时间.*dateTime="2026-12-30T14:39:39Z".*接收时间.*dateTime="2026-12-30T14:57:34Z"/);
  assert.match(first, /识别结果.*心诉 \(2026\).*TMDB #279405.*2160p.*WEB-DL.*H\.265.*HDR.*DDP5.1/);
  assert.match(first, /原始消息.*href="https:\/\/t.me\/testchannel\/20".*<pre>心诉 S01E26\n&lt;原文&gt; 提取码：\*{4}<\/pre>/);
  assert.doesNotMatch(first, /转发频道|其他集|备用内容|检查/);
  assert.doesNotMatch(html, /secret|<details[^>]* open/);
  assert.match(html, /重复投稿.*转发频道.*重复内容.*上次检查.*同作品的其他资源.*其他集/);
});

test("resource detail never substitutes a check time for publication or links to untrusted schemes", async (t) => {
  const { ResourceDetail } = await loadResourceLibrary(t);
  const render = (props) => renderToStaticMarkup(createElement(ResourceDetail, {
    open: true,
    item: { id: 9, title: "本地资源", created_at: "2026-10-03T12:00:00Z", ...props },
  }));
  const local = render({ raw_text: "本地原文", updated_at: "2026-12-01T01:23:00Z" });
  assert.match(local, /入库时间.*dateTime="2026-10-03T12:00:00Z".*<pre>本地原文<\/pre>/);
  assert.doesNotMatch(local, /发布时间|接收时间|Telegram|2026-12-01/);
  const partial = render({ original_messages: [{
    service: "webhook", message_url: "javascript:alert(1)", received_at: "2026-10-03T11:59:00Z",
  }] });
  assert.match(partial, /Webhook.*接收时间.*没有保存原始消息/);
  assert.doesNotMatch(partial, /查看原帖|javascript:|发布时间|入库时间/);
});
