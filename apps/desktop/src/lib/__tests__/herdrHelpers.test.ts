import test from "node:test";
import assert from "node:assert/strict";
import {
  buildHerdrAttachCommand,
  getHerdrStateBadge,
  sortHerdrPanes,
} from "../herdrHelpers";

test("getHerdrStateBadge maps Herdr states to Chinese badges", () => {
  assert.equal(getHerdrStateBadge("blocked").label, "等待介入");
  assert.equal(getHerdrStateBadge("blocked").tone, "amber");
  assert.equal(getHerdrStateBadge("working").label, "运行中");
  assert.equal(getHerdrStateBadge("idle").label, "空闲");
  assert.equal(getHerdrStateBadge("done").label, "已完成");
  assert.equal(getHerdrStateBadge("custom").label, "custom");
});

test("sortHerdrPanes prioritizes blocked then working then idle then done", () => {
  const sorted = sortHerdrPanes([
    { id: "1", name: "done-task", address: "", agent: "", state: "done", cwd: "", turn: "", alive: false },
    { id: "2", name: "idle-shell", address: "", agent: "", state: "idle", cwd: "", turn: "", alive: true },
    { id: "3", name: "b-worker", address: "", agent: "claude", state: "working", cwd: "", turn: "", alive: true },
    { id: "4", name: "a-blocked", address: "", agent: "codex", state: "blocked", cwd: "", turn: "", alive: true },
    { id: "5", name: "a-worker", address: "", agent: "claude", state: "working", cwd: "", turn: "", alive: true },
  ]);
  assert.deepEqual(
    sorted.map((p) => p.name),
    ["a-blocked", "a-worker", "b-worker", "idle-shell", "done-task"]
  );
});

test("buildHerdrAttachCommand prefers pane name and falls back to id", () => {
  assert.equal(buildHerdrAttachCommand({ name: "web", id: "p1" }), "hc attach web");
  assert.equal(buildHerdrAttachCommand({ name: "", id: "p2" }), "hc attach p2");
});
