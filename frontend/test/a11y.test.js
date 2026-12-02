import test from "node:test";
import assert from "node:assert/strict";
import { handleTabListKeyDown } from "../src/lib/a11y.js";

test("tablist navigation wraps and activates the newly focused tab", () => {
  const focused = [];
  const clicked = [];
  const tabs = [0, 1, 2].map((id) => ({
    disabled: false,
    getAttribute: () => "false",
    focus: () => focused.push(id),
    click: () => clicked.push(id),
  }));
  const event = {
    key: "ArrowLeft",
    target: tabs[0],
    currentTarget: { querySelectorAll: () => tabs },
    preventDefault: () => { event.prevented = true; },
  };
  handleTabListKeyDown(event);
  assert.deepEqual(focused, [2]);
  assert.deepEqual(clicked, [2]);
  assert.equal(event.prevented, true);
});
