"use client";

import React, { useMemo, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Cpu,
  GitBranch,
  Loader2,
  MessageSquare,
  Play,
  RefreshCw,
  XCircle,
} from "lucide-react";
import type { BackgroundTaskSummary, WorkerActivityItem } from "@/lib/types";
import { WorkerActivityCards } from "./WorkerActivityCards";

interface TasksPanelProps {
  tasks: BackgroundTaskSummary[];
  loading: boolean;
  sessionWorkers: WorkerActivityItem[];
  onRefresh: () => Promise<void>;
  onResumeTask: (taskId: string, guidance: string, extraAttempts?: number) => Promise<void>;
  onOpenChiefChat: () => void;
}

const STATUS_BADGES: Record<string, { label: string; style: string }> = {
  pending: { label: "排队中", style: "border-[#22303c] bg-white/[0.06] text-[#8ea1b5]" },
  planning_done: { label: "待执行", style: "border-[#5288c1]/30 bg-[#2b5278]/30 text-[#9ec4e6]" },
  running: { label: "执行中", style: "border-[#5288c1]/40 bg-[#2b5278]/40 text-[#6ab2f2]" },
  verifying: { label: "独立验收中", style: "border-indigo-500/35 bg-indigo-500/15 text-indigo-200" },
  done: { label: "已完成", style: "border-emerald-500/30 bg-emerald-500/15 text-emerald-300" },
  needs_human: { label: "待人工介入", style: "border-amber-500/40 bg-amber-500/15 text-amber-200" },
  rejected: { label: "已拒绝", style: "border-rose-500/30 bg-rose-500/15 text-rose-300" },
};

export function TasksPanel({
  tasks,
  loading,
  sessionWorkers,
  onRefresh,
  onResumeTask,
  onOpenChiefChat,
}: TasksPanelProps) {
  const [filter, setFilter] = useState<"all" | "active" | "needs_human" | "done">("all");
  const [guidanceByTask, setGuidanceByTask] = useState<Record<string, string>>({});
  const [resumingId, setResumingId] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState("");
  const [actionErr, setActionErr] = useState("");

  const filteredTasks = useMemo(() => {
    if (filter === "all") return tasks;
    if (filter === "active") {
      return tasks.filter((t) =>
        ["pending", "planning_done", "running", "verifying"].includes(t.status)
      );
    }
    if (filter === "needs_human") {
      return tasks.filter((t) => t.status === "needs_human");
    }
    return tasks.filter((t) => t.status === "done");
  }, [tasks, filter]);

  const sortedWorkers = useMemo(() => {
    return [...sessionWorkers].sort((a, b) => {
      const aRun = a.status === "running" || a.status === "rework" ? 1 : 0;
      const bRun = b.status === "running" || b.status === "rework" ? 1 : 0;
      if (aRun !== bRun) return bRun - aRun;
      return b.index - a.index;
    });
  }, [sessionWorkers]);

  const handleResume = async (taskId: string) => {
    if (resumingId) return;
    setResumingId(taskId);
    setActionErr("");
    setActionMsg("");
    try {
      await onResumeTask(taskId, (guidanceByTask[taskId] || "").trim(), 1);
      setGuidanceByTask((prev) => ({ ...prev, [taskId]: "" }));
      setActionMsg(`已恢复后台任务 ${taskId}，正在重新调度执行。`);
    } catch (err) {
      setActionErr(err instanceof Error ? err.message : "恢复任务失败");
    } finally {
      setResumingId(null);
    }
  };

  return (
    <div className="pa-chat-canvas flex min-h-0 flex-1 flex-col overflow-y-auto px-6 py-6">
      <div className="mx-auto w-full max-w-3xl space-y-6">
        {/* Header */}
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="flex items-center gap-2 text-lg font-semibold text-white">
              <Cpu className="h-5 w-5 text-[#6ab2f2]" />
              <span>后台任务与 Worker 面板</span>
            </h1>
            <p className="mt-0.5 text-xs text-[#8ea1b5]">
              查看 Piro-bot 分派的实时隔离 Worker 与后台 Git Worktree 编码任务状态。
            </p>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={onOpenChiefChat}
              className="inline-flex items-center gap-1.5 rounded-xl border border-[#22303c] bg-[#17212b] px-3 py-1.5 text-xs text-slate-200 transition hover:border-[#354c61] hover:text-white"
            >
              <MessageSquare className="h-3.5 w-3.5" />
              <span>回到 Piro-bot 对话</span>
            </button>
            <button
              type="button"
              disabled={loading}
              onClick={() => void onRefresh()}
              className="inline-flex items-center gap-1.5 rounded-xl bg-[#2b5278] px-3 py-1.5 text-xs font-medium text-white transition hover:bg-[#386996] disabled:opacity-40"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
              <span>刷新</span>
            </button>
          </div>
        </div>

        {actionErr && (
          <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-3.5 py-2 text-xs text-rose-200">
            {actionErr}
          </div>
        )}
        {actionMsg && (
          <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-3.5 py-2 text-xs text-emerald-200">
            {actionMsg}
          </div>
        )}

        {/* Section 1: Live & Recent In-Session Workers */}
        <section className="rounded-2xl border border-[#22303c] bg-[#17212b]/85 p-4">
          <div className="mb-3 flex items-center justify-between">
            <div className="text-xs font-semibold text-white">
              本会话实时 Worker（run_worker / 子代理）
            </div>
            <span className="text-[11px] text-[#8ea1b5]">
              共 {sortedWorkers.length} 个 ·{" "}
              {sortedWorkers.filter((w) => w.status === "running" || w.status === "rework").length}{" "}
              个运行中
            </span>
          </div>
          {sortedWorkers.length === 0 ? (
            <div className="rounded-xl border border-dashed border-[#22303c] bg-[#0e1621]/50 px-4 py-5 text-center text-xs text-[#6c7f92]">
              当前对话还没有分派过 Worker。当你让 Piro-bot 做多页调研、脚本执行或 MCP 操作时，隔离 Worker 的实时进度会显示在这里和聊天气泡中。
            </div>
          ) : (
            <WorkerActivityCards workers={sortedWorkers} />
          )}
        </section>

        {/* Section 2: Persistent Background Coding Tasks (OrchestratorStore) */}
        <section className="rounded-2xl border border-[#22303c] bg-[#17212b]/85 p-4">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <div className="text-xs font-semibold text-white">
              后台编码任务（Git Worktree 独立验收）
            </div>
            <div className="flex items-center gap-1">
              {(
                [
                  ["all", "全部"],
                  ["active", "进行中"],
                  ["needs_human", "待介入"],
                  ["done", "已完成"],
                ] as const
              ).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  onClick={() => setFilter(key)}
                  className={`rounded-lg px-2.5 py-1 text-[11px] font-medium transition ${
                    filter === key
                      ? "bg-[#2b5278] text-white"
                      : "text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>

          {filteredTasks.length === 0 ? (
            <div className="rounded-xl border border-dashed border-[#22303c] bg-[#0e1621]/50 px-4 py-6 text-center text-xs text-[#6c7f92]">
              {loading ? "加载后台任务中..." : "当前筛选下暂无后台编码任务。"}
            </div>
          ) : (
            <div className="space-y-2.5">
              {filteredTasks.map((task) => {
                const badge = STATUS_BADGES[task.status] || {
                  label: task.status,
                  style: "border-[#22303c] bg-white/[0.06] text-slate-300",
                };
                const isRunning = ["running", "verifying"].includes(task.status);
                const isDone = task.status === "done";
                const needsHuman = task.status === "needs_human";

                return (
                  <div
                    key={task.task_id}
                    className="rounded-xl border border-[#22303c] bg-[#0e1621] p-3.5 text-xs"
                  >
                    <div className="flex flex-wrap items-start justify-between gap-2">
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          {isRunning ? (
                            <Loader2 className="h-3.5 w-3.5 animate-spin text-[#6ab2f2]" />
                          ) : isDone ? (
                            <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />
                          ) : needsHuman ? (
                            <AlertTriangle className="h-3.5 w-3.5 text-amber-400" />
                          ) : (
                            <XCircle className="h-3.5 w-3.5 text-[#8ea1b5]" />
                          )}
                          <span className="font-semibold text-white">{task.title}</span>
                          <span className={`rounded border px-1.5 py-0.5 text-[10px] ${badge.style}`}>
                            {badge.label}
                          </span>
                          <span className="font-mono text-[10px] text-[#6c7f92]">
                            尝试 {task.attempts}
                          </span>
                        </div>

                        {task.goal && (
                          <p className="mt-1 line-clamp-2 text-[11px] text-[#9ec4e6]/85">
                            {task.goal}
                          </p>
                        )}

                        <div className="mt-1.5 flex flex-wrap items-center gap-2 font-mono text-[10.5px] text-[#6c7f92]">
                          <span>{task.task_id}</span>
                          {task.latest_run?.branch && (
                            <span className="inline-flex items-center gap-1 text-[#8ea1b5]">
                              <GitBranch className="h-3 w-3" />
                              {task.latest_run.branch}
                            </span>
                          )}
                          {task.receipt?.ref && (
                            <span className="text-emerald-300/90">
                              交付: {task.receipt.kind} ({task.receipt.ref})
                            </span>
                          )}
                        </div>
                      </div>
                    </div>

                    {task.verdict?.summary && (
                      <div
                        className={`mt-2 rounded-lg border px-2.5 py-1.5 text-[11px] ${
                          task.verdict.passed
                            ? "border-emerald-500/20 bg-emerald-500/[0.06] text-emerald-200"
                            : "border-rose-500/25 bg-rose-500/[0.08] text-rose-200"
                        }`}
                      >
                        验收：{task.verdict.summary}
                      </div>
                    )}

                    {task.rework_feedback?.summary && !isDone && (
                      <div className="mt-2 rounded-lg border border-amber-500/25 bg-amber-500/[0.08] px-2.5 py-1.5 text-[11px] text-amber-200">
                        返工反馈：{task.rework_feedback.summary}
                      </div>
                    )}

                    {task.latest_run?.error && !isDone && (
                      <div className="mt-2 rounded-lg border border-rose-500/25 bg-rose-500/[0.08] px-2.5 py-1.5 text-[11px] text-rose-200">
                        错误：{task.latest_run.error}
                      </div>
                    )}

                    {needsHuman && (
                      <div className="mt-2.5 flex flex-wrap items-center gap-2 border-t border-white/[0.06] pt-2.5">
                        <input
                          value={guidanceByTask[task.task_id] || ""}
                          onChange={(e) =>
                            setGuidanceByTask((prev) => ({
                              ...prev,
                              [task.task_id]: e.target.value,
                            }))
                          }
                          placeholder="输入补充指引（可选），恢复继续执行..."
                          className="min-w-[180px] flex-1 rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1.5 text-[11px] text-white outline-none focus:border-[#5288c1]"
                        />
                        <button
                          type="button"
                          disabled={resumingId === task.task_id}
                          onClick={() => void handleResume(task.task_id)}
                          className="inline-flex items-center gap-1 rounded-lg bg-amber-500 px-3 py-1.5 text-[11px] font-semibold text-slate-950 transition hover:bg-amber-400 disabled:opacity-40"
                        >
                          <Play className="h-3 w-3" />
                          {resumingId === task.task_id ? "恢复中..." : "继续执行"}
                        </button>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
