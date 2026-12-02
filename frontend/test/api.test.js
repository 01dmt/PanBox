import test from "node:test";
import assert from "node:assert/strict";
import { getMediaDetail } from "../src/api.js";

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
