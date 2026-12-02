import test from "node:test";
import assert from "node:assert/strict";
import {
  defaultMediaFilters,
  readMediaFilters,
  readResourceFilters,
  withMediaFilters,
  withResourceFilters,
} from "../src/urlState.js";

test("media URL state accepts only supported page sizes and preserves non-filter params", () => {
  const params = new URLSearchParams("q=星&media=12&pageSize=25&page=0");
  const filters = readMediaFilters(params, "movies");
  assert.equal(filters.type, "movie");
  assert.equal(filters.pageSize, 36);
  assert.equal(filters.page, 1);
  const next = withMediaFilters(params, { ...filters, sort: "title_asc", page: 2 }, "movies");
  assert.equal(next.get("q"), "星");
  assert.equal(next.get("sort"), "title_asc");
  assert.equal(next.get("page"), "2");
  assert.equal(next.has("media"), false);
  assert.equal(next.has("pageSize"), false);
});

test("resource URL state drops stale group/detail selections when filters change", () => {
  const params = new URLSearchParams("resource=3&group_id=series-2&provider=115");
  const filters = readResourceFilters(params);
  assert.equal(filters.provider, "115");
  const next = withResourceFilters(params, filters);
  assert.equal(next.has("resource"), false);
  assert.equal(next.has("group_id"), false);
  assert.equal(next.get("provider"), "115");
  assert.deepEqual(defaultMediaFilters("tv").type, "tv");
});
