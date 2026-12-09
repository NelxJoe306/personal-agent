import test from "node:test";
import assert from "node:assert/strict";
import { applyWorkerEvent, formatWorkerLiveStatus } from "../workerEvents";
import type { WorkerActivityItem } from "../types";

test("applyWorkerEvent tracks parallel workers, tool steps, compaction, and completion", () => {
  let workers: WorkerActivityItem[] = [];

  workers = applyWorkerEvent(workers, {
    subagent_index: 1,
    task_id: "wrk_111",
    title: "查 Notion",
    attempt: 1,
    kind: "started",
    status: "running",
  });
  workers = applyWorkerEvent(workers, {
    subagent_index: 2,
    task_id: "wrk_222",
    title: "查 GitHub",
    attempt: 1,
    kind: "started",
    status: "running",
  });
  assert.equal(workers.length, 2);

  workers = applyWorkerEvent(workers, {
    subagent_index: 1,
    task_id: "wrk_111",
    title: "查 Notion",
    kind: "tool_start",
    text: "notion_search(2026)",
  });
  workers = applyWorkerEvent(workers, {
    subagent_index: 1,
    task_id: "wrk_111",
    title: "查 Notion",
    kind: "tool_end",
    text: "notion_search",
    status: "ok",
  });
  workers = applyWorkerEvent(workers, {
    subagent_index: 1,
    task_id: "wrk_111",
    title: "查 Notion",
    kind: "compacted",
    text: "上下文压缩 #1（204.0k → 15.0k tokens）",
    status: "compacted",
  });
  workers = applyWorkerEvent(workers, {
    subagent_index: 1,
    task_id: "wrk_111",
    title: "查 Notion",
    kind: "finished",
    text: "已完成 Notion 检索",
    status: "done",
  });

  const w1 = workers.find((w) => w.taskId === "wrk_111")!;
  assert.equal(w1.status, "done");
  assert.equal(w1.toolCount, 1);
  assert.equal(w1.compactionCount, 1);
  assert.equal(w1.steps.length, 2);
  assert.equal(w1.steps[0].status, "ok");
  assert.equal(w1.steps[1].kind, "compacted");
  assert.equal(w1.summary, "已完成 Notion 检索");

  const w2 = workers.find((w) => w.taskId === "wrk_222")!;
  assert.equal(w2.status, "running");
});

test("formatWorkerLiveStatus produces concise readable status labels", () => {
  assert.match(
    formatWorkerLiveStatus({
      subagent_index: 1,
      title: "调研",
      kind: "tool_start",
      text: "browser_run(script)",
    }),
    /Worker #1 · 调研 · browser_run/
  );
  assert.match(
    formatWorkerLiveStatus({
      subagent_index: 2,
      title: "长任务",
      kind: "compacted",
    }),
    /Worker #2 · 长任务 · 自动压缩上下文/
  );
  assert.equal(
    formatWorkerLiveStatus({
      subagent_index: 1,
      title: "调研",
      kind: "finished",
    }),
    "正在汇总 Worker 结果..."
  );
});
