import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

test("pending selections use a side panel unless the mobile drawer is open", async (t) => {
  const vite = await createServer({
    cacheDir: "node_modules/.vite-pending-test",
    server: { middlewareMode: true, hmr: false, ws: false, watch: null },
    optimizeDeps: { noDiscovery: true },
  });
  t.after(() => vite.close());
  const { default: PendingView } = await vite.ssrLoadModule("/src/components/PendingView.jsx");
  const items = [{ id: 1, title: "作品甲" }, { id: 2, title: "作品乙" }];
  const render = (props) => renderToStaticMarkup(createElement(PendingView, {
    pageData: { items, total: 2 }, filters: {}, search: "",
    selectedId: 2, selectedItem: items[1], ...props,
  }));

  const desktop = render({ mobileInspectorOpen: false });
  assert.match(desktop, /class="pending-row selected" aria-pressed="true".*?作品乙/);
  assert.match(desktop, /class="inspector-head".*?作品乙/);
  assert.doesNotMatch(desktop, /role="dialog"|aria-modal|mobile-open|inspector-backdrop/);

  for (const props of [{ selectedItem: null, detailLoading: true }, { selectedItem: items[1] }]) {
    const mobile = render({ mobileInspectorOpen: true, ...props });
    // The backdrop must be inside the modal boundary so useDialogFocus leaves it clickable.
    assert.match(mobile, /class="inspector-backdrop"[^>]*data-modal-overlay[^>]*><aside[^>]*role="dialog" aria-modal="true"/);
  }
  const failed = render({ mobileInspectorOpen: true, selectedItem: null, detailLoading: false });
  assert.doesNotMatch(failed, /aria-modal|inspector-backdrop/);

  // The multi-source page mounts the inspector directly, without PendingView.
  const { default: Inspector } = await vite.ssrLoadModule("/src/components/Inspector.jsx");
  const drawer = (item) => renderToStaticMarkup(createElement(Inspector, { item, mobileOpen: true }));
  assert.match(drawer(items[0]), /inspector-backdrop.*?data-modal-overlay.*?aria-label="关闭详情"/);
  assert.doesNotMatch(drawer(null), /aria-modal|inspector-backdrop/);
});
