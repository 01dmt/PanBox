import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { version } from "vite";

test("the installed Vite and all pnpm resolutions include the GHSA-p4f5-76q4-ffq7 fix", () => {
  const lock = readFileSync(new URL("../pnpm-lock.yaml", import.meta.url), "utf8");
  const versions = new Set(Array.from(lock.matchAll(/\bvite@(\d+\.\d+\.\d+)/g), (match) => match[1]));
  assert.deepEqual(versions, new Set([version]));
  const [major, minor, patch] = version.split(".").map(Number);
  assert.equal(major, 6);
  assert.ok(minor > 4 || (minor === 4 && patch >= 6), `Unpatched Vite ${version}`);
});
