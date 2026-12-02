import test from "node:test";
import assert from "node:assert/strict";
import { isEd2k, openOrCopyLink } from "../src/lib/links.js";

test("ED2K links are identified without opening a browser URL", () => {
  assert.equal(isEd2k(" ed2k://|file|demo|1|hash|/ "), true);
  assert.equal(isEd2k("https://115.com/s/demo"), false);
});

test("link helper copies ED2K and rejects unsafe protocols", async () => {
  const opened = [];
  let copied = "";
  globalThis.window = {
    location: { origin: "http://localhost" },
    open: (...args) => opened.push(args),
  };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { clipboard: { writeText: async (value) => { copied = value; } } },
  });
  assert.equal(await openOrCopyLink("ed2k://|file|demo|1|hash|/"), "ed2k-copied");
  assert.equal(copied, "ed2k://|file|demo|1|hash|/");
  assert.equal(opened.length, 0);
  await assert.rejects(() => openOrCopyLink("javascript:alert(1)"), /HTTP\/HTTPS/);
});
