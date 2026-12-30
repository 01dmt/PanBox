import test from "node:test";
import assert from "node:assert/strict";
import {
  currentSearch,
  defaultMediaFilters,
  readMediaFilters,
  readResourceFilters,
  withMediaFilters,
  withResourceFilters,
} from "../src/urlState.js";

test("resource navigation uses the destination query without replaying a previous search", () => {
  const media = { view: "movies", search: "old" };
  assert.equal(currentSearch("resources", "", media), "");
  assert.equal(currentSearch("resources", "deep-link", media), "deep-link");
  const resources = { view: "resources", search: "first" };
  assert.equal(currentSearch("resources", "first abc", resources), "first");
  assert.equal(currentSearch("resources", "", resources), "");
});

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

test("resource media type survives reload and clears independently of group and provider", () => {
  const params = new URLSearchParams("group=media&provider=123&media_type=movie");
  const filters = readResourceFilters(params);
  assert.equal(filters.media_type, "movie");
  const tv = withResourceFilters(params, { ...filters, media_type: "tv" });
  assert.equal(readResourceFilters(tv).media_type, "tv");
  const reset = withResourceFilters(tv, { ...filters, media_type: "all" });
  assert.equal(reset.toString(), "group=media&provider=123");
  assert.equal(readResourceFilters(reset).media_type, "all");
  assert.equal(readResourceFilters(new URLSearchParams("media_type=series")).media_type, "all");
});

test("size sort survives reload and restarts pagination inside the active group", () => {
  const params = new URLSearchParams("group=series&group_id=series-2&group_page=3&page=4&provider=115&resource=7");
  for (const sort of ["size_desc", "size_asc"]) {
    const next = withResourceFilters(params, { ...readResourceFilters(params), sort, page: 1 }, { keepGroup: true });
    assert.equal(readResourceFilters(next).sort, sort);
    assert.equal(next.get("group_id"), "series-2");
    assert.equal(next.get("provider"), "115");
    for (const key of ["group_page", "page", "resource"]) assert.equal(next.has(key), false);
  }
});

test("resource URL state drops stale group/detail selections when filters change", () => {
  const params = new URLSearchParams("resource=3&group_id=series-2&group_page=2&provider=115");
  const filters = readResourceFilters(params);
  assert.equal(filters.provider, "115");
  const next = withResourceFilters(params, filters);
  assert.equal(next.has("resource"), false);
  assert.equal(next.has("group_id"), false);
  assert.equal(next.has("group_page"), false);
  assert.equal(next.get("provider"), "115");
  assert.deepEqual(defaultMediaFilters("tv").type, "tv");
});
