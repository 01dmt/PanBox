import test from "node:test";
import assert from "node:assert/strict";
import { getIngestionRecord, getMediaDetail } from "../src/api.js";

test("closing an ingestion detail cancels a slow response body", async (t) => {
  const controller = new AbortController();
  let started;
  const reading = new Promise((resolve) => { started = resolve; });
  t.mock.method(globalThis, "fetch", async (_path, { signal }) => ({
    ...jsonResponse({}),
    json: () => new Promise((_, reject) => {
      signal.addEventListener("abort", () => reject(signal.reason), { once: true });
      started();
    }),
  }));
  const pending = getIngestionRecord("test-record", controller.signal);
  await reading;
  controller.abort();
  await assert.rejects(pending, { name: "AbortError" });
});

function jsonResponse(payload, status = 200) {
  return {
    status,
    ok: status >= 200 && status < 300,
    headers: { get: () => "application/json" },
    json: async () => payload,
  };
}

test("detail API forwards AbortSignal and preserves AbortError identity", async () => {
  const originalFetch = globalThis.fetch;
  const originalNavigator = globalThis.navigator;
  const originalWindow = globalThis.window;
  try {
  const controller = new AbortController();
  let receivedSignal;
  globalThis.fetch = async (_path, options) => {
    receivedSignal = options.signal;
    return jsonResponse({ id: 7 });
  };
  assert.deepEqual(await getMediaDetail(7, controller.signal), { id: 7 });
  assert.notEqual(receivedSignal, controller.signal);

  let internalSignal;
  const abortController = new AbortController();
  globalThis.fetch = (_path, options) => new Promise((_resolve, reject) => {
    internalSignal = options.signal;
    options.signal.addEventListener("abort", () => {
      const error = new Error("aborted");
      error.name = "AbortError";
      reject(error);
    }, { once: true });
  });
  const pending = getMediaDetail(8, abortController.signal);
  abortController.abort();
  assert.equal(internalSignal.aborted, true);
  await assert.rejects(pending, (error) => error.name === "AbortError" && error.message === "请求已取消。");
  } finally {
    globalThis.fetch = originalFetch;
    if (originalNavigator) Object.defineProperty(globalThis, "navigator", { configurable: true, value: originalNavigator });
    if (originalWindow) globalThis.window = originalWindow;
  }
});

test("dashboard timeouts remain distinguishable from user cancellation, including body reads", async () => {
  const { getDashboardOverview } = await import("../src/api.js");
  const originalFetch = globalThis.fetch;
  const originalTimer = globalThis.setTimeout;
  try {
    for (const delayBody of [false, true]) {
      let expire;
      globalThis.setTimeout = (callback) => { expire = callback; return 0; };
      globalThis.fetch = async (_path, { signal }) => {
        const wait = () => new Promise((_, reject) => {
          signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")), { once: true });
        });
        return delayBody ? { ...jsonResponse({}), json: wait } : wait();
      };
      const controller = new AbortController();
      const pending = getDashboardOverview(7, controller.signal);
      await new Promise((resolve) => setImmediate(resolve));
      expire();
      await assert.rejects(pending, { name: "TimeoutError", message: "请求超时，请稍后重试。" });
      assert.equal(controller.signal.aborted, false);
    }
  } finally {
    globalThis.fetch = originalFetch;
    globalThis.setTimeout = originalTimer;
  }
});

test("group requests use their own page and keep source filters", async () => {
  const { getResourceGroup } = await import("../src/api.js");
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async (path) => jsonResponse(Object.fromEntries(new URL(path, "http://localhost").searchParams));
    const params = { aggregate: "person", q: "电影", media_type: "movie", page: 8, page_size: 30, include_resources: false };
    const result = await getResourceGroup("person-测试", params, undefined, 2);
    assert.deepEqual(result, { group_id: "person-测试", aggregate: "person", q: "电影", media_type: "movie", page: "2", page_size: "50" });
  } finally {
    globalThis.fetch = originalFetch;
  }
});
