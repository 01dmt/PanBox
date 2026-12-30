import test from "node:test";
import assert from "node:assert/strict";
import { applyResourceResponse, isCurrentResource } from "../src/lib/resourceDetail.js";

test("late check/save responses cannot replace a different or closed detail", async () => {
  const a = { id: 11, notes: "first" };
  const b = { id: 22, notes: "second" };
  let selected = a;
  let finish;
  const request = new Promise((resolve) => { finish = resolve; });
  const pending = request.then((item) => { selected = applyResourceResponse(selected, item); });
  selected = b;
  finish({ ...a, notes: "stale" });
  await pending;
  assert.equal(selected, b);
  assert.equal(isCurrentResource(a, b.id), false);
  assert.equal(isCurrentResource(b, b.id), true);
  assert.equal(applyResourceResponse(null, a), null);
  assert.equal(applyResourceResponse(b, { ...b, notes: "edited" }).notes, "edited");
});
