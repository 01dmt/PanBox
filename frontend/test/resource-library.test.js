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
