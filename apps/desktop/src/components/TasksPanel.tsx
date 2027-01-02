"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Cpu,
  ExternalLink,
  GitBranch,
  Loader2,
  MessageSquare,
  Play,
  RefreshCw,
  Send,
  Square,
  Terminal,
  XCircle,
} from "lucide-react";
import {
  fetchHerdrPanes,
  fetchHerdrStatus,
  killHerdrPane,
  readHerdrPaneOutput,
  sendHerdrPaneInput,
} from "@/lib/api";
import {
  buildHerdrAttachCommand,
  getHerdrStateBadge,
  sortHerdrPanes,
} from "@/lib/herdrHelpers";
import type {
  BackgroundTaskSummary,
  ConnectionInfo,
  HerdrPaneSummary,
  HerdrStatus,
  WorkerActivityItem,
} from "@/lib/types";
import { WorkerActivityCards } from "./WorkerActivityCards";

interface TasksPanelProps {
  conn?: ConnectionInfo | null;
  tasks: BackgroundTaskSummary[];
  loading: boolean;
  sessionWorkers: WorkerActivityItem[];
  hasCustomTitleBar?: boolean;
  onRefresh: () => Promise<void>;
  onResumeTask: (taskId: string, guidance: string, extraAttempts?: number) => Promise<void>;
  onOpenChiefChat: () => void;
}

const STATUS_BADGES: Record<string, { label: string; style: string }> = {
  pending: {
    label: "排队中",
    style: "border-[var(--border-subtle)] bg-[var(--bg-badge-subtle)] text-[var(--text-secondary)]",
  },
  planning_done: {
    label: "待执行",
    style: "border-[var(--accent-primary)]/30 bg-[var(--accent-soft)] text-[var(--accent-text)]",
  },
  running: {
    label: "执行中",
    style: "border-[var(--accent-primary)]/40 bg-[var(--accent-soft)] text-[var(--accent-text)]",
  },
  verifying: {
    label: "独立验收中",
    style: "border-indigo-500/35 bg-indigo-500/15 text-indigo-700 dark:text-indigo-200",
  },
  done: {
    label: "已完成",
    style: "border-emerald-500/30 bg-emerald-500/15 text-emerald-700 dark:text-emerald-300",
  },
  needs_human: {
    label: "待人工介入",
    style: "border-amber-500/40 bg-amber-500/15 text-amber-700 dark:text-amber-200",
  },
  rejected: {
    label: "已拒绝",
    style: "border-rose-500/30 bg-rose-500/15 text-rose-700 dark:text-rose-300",
  },
};

export function TasksPanel({
  conn = null,
  tasks,
  loading,
  sessionWorkers,
  hasCustomTitleBar = false,
  onRefresh,
  onResumeTask,
  onOpenChiefChat,
}: TasksPanelProps) {
  const [filter, setFilter] = useState<"all" | "active" | "needs_human" | "done">("all");
  const [guidanceByTask, setGuidanceByTask] = useState<Record<string, string>>({});
  const [resumingId, setResumingId] = useState<string | null>(null);
  const [actionMsg, setActionMsg] = useState("");
  const [actionErr, setActionErr] = useState("");

  // Optional Herdr state (strictly silent / renders nothing when disconnected)
  const [herdrStatus, setHerdrStatus] = useState<HerdrStatus | null>(null);
  const [herdrPanes, setHerdrPanes] = useState<HerdrPaneSummary[]>([]);
  const [herdrDaemonRunning, setHerdrDaemonRunning] = useState(false);
  const [herdrError, setHerdrError] = useState("");
  const [herdrOutputByPane, setHerdrOutputByPane] = useState<Record<string, string>>({});
  const [herdrOpenPane, setHerdrOpenPane] = useState<string | null>(null);
  const [herdrInputByPane, setHerdrInputByPane] = useState<Record<string, string>>({});
  const [herdrConfirmKill, setHerdrConfirmKill] = useState<string | null>(null);
  const [herdrBusyPane, setHerdrBusyPane] = useState<string | null>(null);

  const loadHerdr = useCallback(async () => {
    if (!conn) return;
    try {
      const st = await fetchHerdrStatus(conn, false);
      setHerdrStatus(st);
      if (!st.connected) {
        setHerdrPanes([]);
        setHerdrDaemonRunning(false);
        setHerdrError("");
        return;
      }
      const res = await fetchHerdrPanes(conn, false);
      setHerdrDaemonRunning(res.daemon_running);
      setHerdrPanes(sortHerdrPanes(res.panes || []));
      setHerdrError(res.error || "");
    } catch {
      // Remain silent when Herdr endpoint is unreachable
    }
  }, [conn]);

  useEffect(() => {
    void loadHerdr();
  }, [loadHerdr]);

  const handleRefreshAll = async () => {
    await Promise.all([onRefresh(), loadHerdr()]);
  };

  const handleToggleHerdrOutput = async (target: string) => {
    if (!conn) return;
    if (herdrOpenPane === target) {
      setHerdrOpenPane(null);
      return;
    }
    setHerdrOpenPane(target);
    setHerdrBusyPane(target);
    setActionErr("");
    try {
      const res = await readHerdrPaneOutput(conn, target, 120);
      setHerdrOutputByPane((prev) => ({ ...prev, [target]: res.output || "(暂无输出)" }));
    } catch (err) {
      setActionErr(err instanceof Error ? err.message : "读取 Herdr 输出失败");
    } finally {
      setHerdrBusyPane(null);
    }
  };

  const handleSendHerdr = async (target: string) => {
    if (!conn || herdrBusyPane) return;
    const text = (herdrInputByPane[target] || "").trim();
    if (!text) return;
    setHerdrBusyPane(target);
    setActionErr("");
    setActionMsg("");
    try {
      await sendHerdrPaneInput(conn, target, text);
      setHerdrInputByPane((prev) => ({ ...prev, [target]: "" }));
      setActionMsg(`已向 Herdr 终端 ${target} 发送指令。`);
    } catch (err) {
      setActionErr(err instanceof Error ? err.message : "发送 Herdr 指令失败");
    } finally {
      setHerdrBusyPane(null);
    }
  };

  const handleAttachHerdr = async (pane: HerdrPaneSummary) => {
    const target = pane.name || pane.id;
    const cmd = buildHerdrAttachCommand(pane);
    setActionErr("");
    if (window.paDesktop?.openHerdrAttach) {
      const res = await window.paDesktop.openHerdrAttach(target, herdrStatus?.hc_path || "");
      if (res.ok) {
        setActionMsg(`已在新终端中打开 ${cmd}`);
        return;
      }
      if (res.error) {
        setActionErr(res.error);
      }
    }
    try {
      await navigator.clipboard.writeText(cmd);
      setActionMsg(`已复制接管命令：${cmd}`);
    } catch {
      setActionErr(`请在终端运行：${cmd}`);
    }
  };

  const handleKillHerdr = async (target: string) => {
    if (!conn || herdrBusyPane) return;
    setHerdrBusyPane(target);
    setHerdrConfirmKill(null);
    setActionErr("");
    setActionMsg("");
    try {
      await killHerdrPane(conn, target);
      setActionMsg(`已结束 Herdr 终端 ${target}。`);
      await loadHerdr();
    } catch (err) {
      setActionErr(err instanceof Error ? err.message : "结束 Herdr 终端失败");
    } finally {
      setHerdrBusyPane(null);
    }
  };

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
    <div className="pa-chat-canvas flex min-h-0 flex-1 flex-col">
      {/* Top Integrated Header (clears Windows titleBarOverlay buttons) */}
      <header
        className={`pa-drag-region flex h-14 shrink-0 items-center justify-between gap-3 border-b border-[var(--border-subtle)] bg-[var(--bg-surface)]/85 px-5 backdrop-blur-md ${
          hasCustomTitleBar ? "pr-[152px]" : ""
        }`}
      >
        <div className="flex min-w-0 items-center gap-2">
          <Cpu className="h-4.5 w-4.5 shrink-0 text-[var(--accent-text)]" />
          <h1 className="truncate text-sm font-semibold text-[var(--text-primary)]">
            后台任务与 Worker 面板
          </h1>
        </div>
        <div className="pa-no-drag flex items-center gap-2">
          <button
            type="button"
            onClick={onOpenChiefChat}
            className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-input)] px-2.5 py-1.5 text-xs text-[var(--text-secondary)] transition hover:border-[var(--border-strong)] hover:text-[var(--text-primary)]"
          >
            <MessageSquare className="h-3.5 w-3.5" />
            <span className="hidden sm:inline">回到对话</span>
          </button>
          <button
            type="button"
            disabled={loading}
            onClick={() => void handleRefreshAll()}
            className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent-primary)] px-2.5 py-1.5 text-xs font-medium text-white transition hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
            <span>刷新</span>
          </button>
        </div>
      </header>

      <div className="min-h-0 flex-1 overflow-y-auto px-6 py-6">
        <div className="mx-auto w-full max-w-3xl space-y-5">
          {actionErr && (
            <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-3.5 py-2 text-xs text-rose-600 dark:text-rose-200">
              {actionErr}
            </div>
          )}
          {actionMsg && (
            <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-3.5 py-2 text-xs text-emerald-700 dark:text-emerald-200">
              {actionMsg}
            </div>
          )}

          {/* Section 1: Live & Recent In-Session Workers */}
          <section className="rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4 shadow-[var(--shadow-card)]">
            <div className="mb-3 flex items-center justify-between">
              <div className="text-xs font-semibold text-[var(--text-primary)]">
                本会话实时 Worker（run_worker / 子代理）
              </div>
              <span className="text-[11px] text-[var(--text-muted)]">
                共 {sortedWorkers.length} 个 ·{" "}
                {sortedWorkers.filter((w) => w.status === "running" || w.status === "rework").length}{" "}
                个运行中
              </span>
            </div>
            {sortedWorkers.length === 0 ? (
              <div className="rounded-xl border border-dashed border-[var(--border-default)] bg-[var(--bg-input)] px-4 py-5 text-center text-xs text-[var(--text-muted)]">
                当前对话还没有分派过 Worker。当你让 Piro-bot 做多页调研、脚本执行或 MCP 操作时，隔离 Worker 的实时进度会统一汇总显示在这里。
              </div>
            ) : (
              <WorkerActivityCards workers={sortedWorkers} />
            )}
          </section>

          {/* Section 2: Persistent Background Coding Tasks */}
          <section className="rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4 shadow-[var(--shadow-card)]">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <div className="text-xs font-semibold text-[var(--text-primary)]">
                后台编码任务（Git Worktree 独立验收）
              </div>
              <div className="flex items-center gap-1 rounded-xl bg-[var(--bg-input)] p-0.5">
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
                        ? "bg-[var(--accent-primary)] text-white shadow-sm"
                        : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>

            {filteredTasks.length === 0 ? (
              <div className="rounded-xl border border-dashed border-[var(--border-default)] bg-[var(--bg-input)] px-4 py-6 text-center text-xs text-[var(--text-muted)]">
                {loading ? "加载后台任务中..." : "当前筛选下暂无后台编码任务。"}
              </div>
            ) : (
              <div className="space-y-2.5">
                {filteredTasks.map((task) => {
                  const badge = STATUS_BADGES[task.status] || {
                    label: task.status,
                    style: "border-[var(--border-subtle)] bg-[var(--bg-badge-subtle)] text-[var(--text-secondary)]",
                  };
                  const isRunning = ["running", "verifying"].includes(task.status);
                  const isDone = task.status === "done";
                  const needsHuman = task.status === "needs_human";

                  return (
                    <div
                      key={task.task_id}
                      className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-3.5 text-xs"
                    >
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            {isRunning ? (
                              <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent-text)]" />
                            ) : isDone ? (
                              <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500" />
                            ) : needsHuman ? (
                              <AlertTriangle className="h-3.5 w-3.5 text-amber-500" />
                            ) : (
                              <XCircle className="h-3.5 w-3.5 text-[var(--text-muted)]" />
                            )}
                            <span className="font-semibold text-[var(--text-primary)]">
                              {task.title}
                            </span>
                            <span className={`rounded border px-1.5 py-0.5 text-[10px] ${badge.style}`}>
                              {badge.label}
                            </span>
                            <span className="font-mono text-[10px] text-[var(--text-muted)]">
                              尝试 {task.attempts}
                            </span>
                          </div>

                          {task.goal && (
                            <p className="mt-1 line-clamp-2 text-[11px] text-[var(--text-secondary)]">
                              {task.goal}
                            </p>
                          )}

                          <div className="mt-1.5 flex flex-wrap items-center gap-2 font-mono text-[10.5px] text-[var(--text-muted)]">
                            <span>{task.task_id}</span>
                            {task.latest_run?.branch && (
                              <span className="inline-flex items-center gap-1 text-[var(--text-secondary)]">
                                <GitBranch className="h-3 w-3" />
                                {task.latest_run.branch}
                              </span>
                            )}
                            {task.receipt?.ref && (
                              <span className="text-emerald-600 dark:text-emerald-300">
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
                              ? "border-emerald-500/25 bg-emerald-500/[0.08] text-emerald-700 dark:text-emerald-200"
                              : "border-rose-500/25 bg-rose-500/[0.08] text-rose-700 dark:text-rose-200"
                          }`}
                        >
                          验收：{task.verdict.summary}
                        </div>
                      )}

                      {task.rework_feedback?.summary && !isDone && (
                        <div className="mt-2 rounded-lg border border-amber-500/25 bg-amber-500/[0.08] px-2.5 py-1.5 text-[11px] text-amber-700 dark:text-amber-200">
                          返工反馈：{task.rework_feedback.summary}
                        </div>
                      )}

                      {task.latest_run?.error && !isDone && (
                        <div className="mt-2 rounded-lg border border-rose-500/25 bg-rose-500/[0.08] px-2.5 py-1.5 text-[11px] text-rose-700 dark:text-rose-200">
                          错误：{task.latest_run.error}
                        </div>
                      )}

                      {needsHuman && (
                        <div className="mt-2.5 flex flex-wrap items-center gap-2 border-t border-[var(--border-subtle)] pt-2.5">
                          <input
                            value={guidanceByTask[task.task_id] || ""}
                            onChange={(e) =>
                              setGuidanceByTask((prev) => ({
                                ...prev,
                                [task.task_id]: e.target.value,
                              }))
                            }
                            placeholder="输入补充指引（可选），恢复继续执行..."
                            className="min-w-[180px] flex-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[11px] text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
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

          {/* Section 3: Optional Herdr Persistent Terminals & External Agents (strictly hidden when disconnected) */}
          {herdrStatus?.connected && (
            <section className="rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4 shadow-[var(--shadow-card)]">
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-xs font-semibold text-[var(--text-primary)]">
                  <Terminal className="h-4 w-4 text-emerald-500" />
                  <span>Herdr 常驻终端与外部 Agent</span>
                </div>
                <span className="text-[11px] text-[var(--text-muted)]">
                  {herdrDaemonRunning ? `共 ${herdrPanes.length} 个活动终端` : "后台服务待机中"}
                </span>
              </div>

              {herdrError && (
                <div className="mb-3 rounded-xl border border-amber-500/25 bg-amber-500/[0.08] px-3 py-2 text-[11px] text-amber-700 dark:text-amber-200">
                  {herdrError}
                </div>
              )}

              {herdrPanes.length === 0 ? (
                <div className="rounded-xl border border-dashed border-[var(--border-default)] bg-[var(--bg-input)] px-4 py-5 text-center text-xs text-[var(--text-muted)]">
                  Herdr 已连接，当前暂无运行中的后台终端。
                </div>
              ) : (
                <div className="space-y-2.5">
                  {herdrPanes.map((pane) => {
                    const target = pane.name || pane.id;
                    const badge = getHerdrStateBadge(pane.state);
                    const isOpen = herdrOpenPane === target;
                    const isBusy = herdrBusyPane === target;
                    return (
                      <div
                        key={pane.id || target}
                        className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-3 text-xs"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                            <span className="truncate font-mono font-semibold text-[var(--text-primary)]">
                              {target}
                            </span>
                            <span className={`rounded border px-1.5 py-0.5 text-[10px] ${badge.style}`}>
                              {badge.label}
                            </span>
                            {pane.agent && (
                              <span className="rounded bg-[var(--bg-surface)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-secondary)]">
                                {pane.agent}
                              </span>
                            )}
                          </div>
                          <div className="flex flex-wrap items-center gap-1.5">
                            <button
                              type="button"
                              onClick={() => void handleToggleHerdrOutput(target)}
                              className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                            >
                              {isOpen ? "收起输出" : "查看输出"}
                            </button>
                            <button
                              type="button"
                              onClick={() => void handleAttachHerdr(pane)}
                              className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                            >
                              <ExternalLink className="h-3 w-3" />
                              <span>终端接管</span>
                            </button>
                            {herdrConfirmKill === target ? (
                              <span className="inline-flex items-center gap-1">
                                <button
                                  type="button"
                                  disabled={isBusy}
                                  onClick={() => void handleKillHerdr(target)}
                                  className="rounded-lg bg-rose-500 px-2 py-1 text-[11px] font-medium text-white hover:bg-rose-400 disabled:opacity-40"
                                >
                                  确认结束
                                </button>
                                <button
                                  type="button"
                                  onClick={() => setHerdrConfirmKill(null)}
                                  className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] text-[var(--text-secondary)]"
                                >
                                  取消
                                </button>
                              </span>
                            ) : (
                              <button
                                type="button"
                                onClick={() => setHerdrConfirmKill(target)}
                                className="inline-flex items-center gap-1 rounded-lg border border-rose-500/25 bg-rose-500/10 px-2 py-1 text-[11px] text-rose-600 hover:bg-rose-500/20 dark:text-rose-300"
                              >
                                <Square className="h-2.5 w-2.5" />
                                <span>结束</span>
                              </button>
                            )}
                          </div>
                        </div>

                        {pane.cwd && (
                          <div className="mt-1 truncate font-mono text-[10.5px] text-[var(--text-muted)]">
                            {pane.cwd}
                          </div>
                        )}

                        {isOpen && (
                          <pre className="mt-2 max-h-56 overflow-auto rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-2.5 font-mono text-[10.5px] whitespace-pre-wrap text-[var(--text-secondary)]">
                            {isBusy ? "读取中..." : herdrOutputByPane[target] || "(暂无输出)"}
                          </pre>
                        )}

                        <div className="mt-2 flex items-center gap-2">
                          <input
                            value={herdrInputByPane[target] || ""}
                            onChange={(e) =>
                              setHerdrInputByPane((prev) => ({ ...prev, [target]: e.target.value }))
                            }
                            onKeyDown={(e) => {
                              if (
                                e.key === "Enter" &&
                                !e.shiftKey &&
                                !e.nativeEvent.isComposing &&
                                e.keyCode !== 229
                              ) {
                                e.preventDefault();
                                void handleSendHerdr(target);
                              }
                            }}
                            placeholder="向该终端发送指令或回复..."
                            className="min-w-0 flex-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[11px] text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                          />
                          <button
                            type="button"
                            disabled={isBusy || !(herdrInputByPane[target] || "").trim()}
                            onClick={() => void handleSendHerdr(target)}
                            className="inline-flex shrink-0 items-center gap-1 rounded-lg bg-[var(--accent-primary)] px-2.5 py-1.5 text-[11px] font-medium text-white hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
                          >
                            <Send className="h-3 w-3" />
                            <span>发送</span>
                          </button>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </section>
          )}
        </div>
      </div>
    </div>
  );
}
