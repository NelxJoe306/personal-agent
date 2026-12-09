import type { WorkerActivityItem, WorkerStepEntry } from "./types";

const MAX_WORKER_STEPS = 40;

function normalizeWorkerStatus(
  raw: string
): "running" | "done" | "failed" | "cancelled" | "rework" {
  const s = raw.trim().toLowerCase();
  if (s === "done" || s === "completed") return "done";
  if (s === "cancelled" || s === "canceled") return "cancelled";
  if (s === "rework") return "rework";
  if (s === "failed" || s === "error" || s === "needs_human") return "failed";
  return "running";
}

export function formatWorkerLiveStatus(raw: Record<string, unknown>): string {
  const idx = Number(raw.subagent_index || 0);
  const title = String(raw.title || "").trim();
  const kind = String(raw.kind || "").trim();
  const text = String(raw.text || "").trim();
  const prefix = idx > 0 ? `Worker #${idx}` : "Worker";
  const label = title ? `${prefix} · ${title.slice(0, 22)}` : prefix;
  if (kind === "tool_start" && text) {
    return `${label} · ${text.slice(0, 34)}`;
  }
  if (kind === "compacted") {
    return `${label} · 自动压缩上下文...`;
  }
  if (kind === "verifying") {
    return `${label} · 独立验收中...`;
  }
  if (kind === "finished") {
    return "正在汇总 Worker 结果...";
  }
  return `${label} 处理中...`;
}

export function applyWorkerEvent(
  existing: WorkerActivityItem[] | undefined,
  raw: Record<string, unknown>
): WorkerActivityItem[] {
  const list = existing ? existing.slice() : [];
  const index = Number(raw.subagent_index || 0);
  const taskId = String(raw.task_id || raw.run_id || "").trim();
  const title = String(raw.title || (index > 0 ? `Worker #${index}` : "Worker")).trim();
  const attempt = Math.max(1, Number(raw.attempt || 1));
  const kind = String(raw.kind || "").trim();
  const text = String(raw.text || "").trim();
  const statusStr = String(raw.status || "").trim();
  const key = taskId ? `${index}:${taskId}` : `idx:${index || list.length + 1}`;

  let pos = list.findIndex((item) => item.key === key);
  if (pos === -1 && index > 0) {
    pos = list.findIndex((item) => item.index === index && (!taskId || item.taskId === taskId));
  }

  const prev: WorkerActivityItem =
    pos >= 0
      ? list[pos]
      : {
          key,
          index: index || list.length + 1,
          taskId,
          title,
          attempt,
          status: "running",
          currentStep: "",
          toolCount: 0,
          compactionCount: 0,
          steps: [],
        };

  let next: WorkerActivityItem = {
    ...prev,
    title: title || prev.title,
    attempt: Math.max(prev.attempt, attempt),
    steps: prev.steps.slice(),
  };

  if (kind === "started") {
    next.status = "running";
    next.currentStep = attempt > 1 ? `续跑第 ${attempt} 轮...` : "已启动...";
  } else if (kind === "tool_start") {
    next.status = "running";
    next.toolCount += 1;
    const stepLabel = text || "tool";
    next.currentStep = stepLabel;
    const step: WorkerStepEntry = {
      id: `${key}:t:${next.toolCount}`,
      kind: "tool",
      label: stepLabel,
      status: "running",
    };
    next.steps.push(step);
    if (next.steps.length > MAX_WORKER_STEPS) {
      next.steps = next.steps.slice(-MAX_WORKER_STEPS);
    }
  } else if (kind === "tool_end") {
    const endStatus: "ok" | "error" = statusStr === "error" ? "error" : "ok";
    let matched = false;
    for (let i = next.steps.length - 1; i >= 0; i -= 1) {
      const s = next.steps[i];
      if (s.kind === "tool" && s.status === "running" && (!text || s.label.startsWith(text))) {
        next.steps[i] = { ...s, status: endStatus };
        matched = true;
        break;
      }
    }
    if (!matched && text) {
      next.steps.push({
        id: `${key}:te:${next.steps.length + 1}`,
        kind: "tool",
        label: text,
        status: endStatus,
      });
      if (next.steps.length > MAX_WORKER_STEPS) {
        next.steps = next.steps.slice(-MAX_WORKER_STEPS);
      }
    }
    next.currentStep = "";
  } else if (kind === "compacted") {
    next.compactionCount += 1;
    const compactLabel = text || `上下文压缩 #${next.compactionCount}`;
    next.currentStep = compactLabel;
    next.steps.push({
      id: `${key}:cmp:${next.compactionCount}`,
      kind: "compacted",
      label: compactLabel,
      status: "compacted",
    });
    if (next.steps.length > MAX_WORKER_STEPS) {
      next.steps = next.steps.slice(-MAX_WORKER_STEPS);
    }
  } else if (kind === "verifying") {
    next.currentStep = "独立验收校验中...";
    next.steps.push({
      id: `${key}:ver:${next.steps.length + 1}`,
      kind: "verifying",
      label: text || "独立验收校验中...",
      status: "running",
    });
  } else if (kind === "finished") {
    next.status = normalizeWorkerStatus(statusStr || "done");
    next.currentStep = "";
    if (text) {
      next.summary = text;
    }
    // Close any lingering running tool badges cleanly
    next.steps = next.steps.map((s) =>
      s.status === "running"
        ? { ...s, status: next.status === "done" ? "ok" : "error" }
        : s
    );
  }

  if (pos >= 0) {
    list[pos] = next;
  } else {
    list.push(next);
  }
  return list;
}
