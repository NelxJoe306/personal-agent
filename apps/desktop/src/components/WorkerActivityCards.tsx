"use client";

import React, { useState } from "react";
import {
  AlertCircle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Cpu,
  Layers,
  Loader2,
  XCircle,
} from "lucide-react";
import type { WorkerActivityItem } from "@/lib/types";

interface WorkerActivityCardsProps {
  workers: WorkerActivityItem[];
  compact?: boolean;
}

export function WorkerActivityCards({ workers, compact = false }: WorkerActivityCardsProps) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});

  if (!workers || workers.length === 0) return null;

  return (
    <div className={compact ? "space-y-1" : "mb-2.5 space-y-1.5"}>
      {workers.map((w) => {
        const isOpen = Boolean(expanded[w.key]);
        const isRunning = w.status === "running" || w.status === "rework";
        const isDone = w.status === "done";
        const borderTone = isRunning
          ? "border-[var(--accent-primary)]/40 bg-[var(--accent-soft)]/50"
          : isDone
            ? "border-emerald-500/25 bg-[var(--bg-input)]"
            : "border-rose-500/30 bg-rose-500/[0.06]";

        return (
          <div
            key={w.key}
            className={`overflow-hidden rounded-xl border text-xs transition ${borderTone}`}
          >
            <button
              type="button"
              onClick={() =>
                setExpanded((prev) => ({ ...prev, [w.key]: !prev[w.key] }))
              }
              className={`flex w-full items-center gap-2 text-left transition hover:bg-[var(--bg-surface-hover)] ${
                compact ? "px-2.5 py-1.5" : "px-2.5 py-2"
              }`}
            >
              {isRunning ? (
                <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-[var(--accent-text)]" />
              ) : isDone ? (
                <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-500" />
              ) : w.status === "cancelled" ? (
                <AlertCircle className="h-3.5 w-3.5 shrink-0 text-amber-500" />
              ) : (
                <XCircle className="h-3.5 w-3.5 shrink-0 text-rose-500" />
              )}

              <span className="inline-flex shrink-0 items-center gap-1 rounded-md bg-[var(--bg-badge-subtle)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-secondary)]">
                <Cpu className="h-2.5 w-2.5" />
                #{w.index}
              </span>

              <span className="min-w-0 flex-1 truncate font-medium text-[var(--text-primary)]">
                {w.title}
              </span>

              {w.currentStep && isRunning && (
                <span className="hidden max-w-[180px] truncate font-mono text-[10px] text-[var(--accent-text)] sm:inline">
                  {w.currentStep}
                </span>
              )}

              <div className="flex shrink-0 items-center gap-1.5 text-[10px] text-[var(--text-muted)]">
                {w.toolCount > 0 && <span>{w.toolCount} 步</span>}
                {w.compactionCount > 0 && (
                  <span
                    className="inline-flex items-center gap-0.5 rounded bg-amber-500/15 px-1 py-0.5 text-amber-600 dark:text-amber-200"
                    title="Worker 上下文达到 200k 时自动压缩次数"
                  >
                    <Layers className="h-2.5 w-2.5" />
                    压缩 {w.compactionCount}
                  </span>
                )}
                {isOpen ? (
                  <ChevronDown className="h-3.5 w-3.5 text-[var(--text-muted)]" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5 text-[var(--text-muted)]" />
                )}
              </div>
            </button>

            {isOpen && (
              <div className="border-t border-[var(--border-subtle)] px-3 py-2 text-[11px] text-[var(--text-secondary)]">
                {w.steps.length > 0 ? (
                  <div className="max-h-44 space-y-1 overflow-y-auto font-mono text-[10.5px]">
                    {w.steps.slice(-20).map((step) => (
                      <div key={step.id} className="flex items-start gap-1.5">
                        <span
                          className={`mt-0.5 shrink-0 ${
                            step.status === "error"
                              ? "text-rose-500"
                              : step.status === "compacted"
                                ? "text-amber-500"
                                : step.status === "ok"
                                  ? "text-emerald-500"
                                  : "text-[var(--accent-text)]"
                          }`}
                        >
                          {step.status === "error"
                            ? "✖"
                            : step.status === "compacted"
                              ? "⟳"
                              : step.status === "ok"
                                ? "✔"
                                : "•"}
                        </span>
                        <span className="min-w-0 flex-1 break-all text-[var(--text-secondary)]">
                          {step.label}
                        </span>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="text-[11px] text-[var(--text-muted)]">
                    {isRunning ? "Worker 正在思考..." : "无工具调用步骤"}
                  </div>
                )}

                {w.summary && (
                  <div className="mt-2 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[11px] text-[var(--text-secondary)]">
                    {w.summary}
                  </div>
                )}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
