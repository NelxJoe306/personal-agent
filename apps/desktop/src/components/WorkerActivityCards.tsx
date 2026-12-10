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
}

export function WorkerActivityCards({ workers }: WorkerActivityCardsProps) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});

  if (!workers || workers.length === 0) return null;

  return (
    <div className="mb-2.5 space-y-1.5">
      {workers.map((w) => {
        const isOpen = Boolean(expanded[w.key]);
        const isRunning = w.status === "running" || w.status === "rework";
        const isDone = w.status === "done";
        const borderTone = isRunning
          ? "border-[#5288c1]/40 bg-[#0e1621]/75"
          : isDone
            ? "border-emerald-500/25 bg-[#0e1621]/65"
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
              className="flex w-full items-center gap-2 px-2.5 py-2 text-left hover:bg-white/[0.03]"
            >
              {isRunning ? (
                <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-[#6ab2f2]" />
              ) : isDone ? (
                <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-400" />
              ) : w.status === "cancelled" ? (
                <AlertCircle className="h-3.5 w-3.5 shrink-0 text-amber-400" />
              ) : (
                <XCircle className="h-3.5 w-3.5 shrink-0 text-rose-400" />
              )}

              <span className="inline-flex shrink-0 items-center gap-1 rounded bg-white/[0.06] px-1.5 py-0.5 font-mono text-[10px] text-[#9ec4e6]">
                <Cpu className="h-2.5 w-2.5" />
                Worker #{w.index}
              </span>

              <span className="min-w-0 flex-1 truncate font-medium text-slate-100">
                {w.title}
              </span>

              {w.currentStep && isRunning && (
                <span className="hidden max-w-[180px] truncate font-mono text-[10px] text-[#6ab2f2] sm:inline">
                  {w.currentStep}
                </span>
              )}

              <div className="flex shrink-0 items-center gap-1.5 text-[10px] text-[#8ea1b5]">
                {w.toolCount > 0 && <span>{w.toolCount} 步</span>}
                {w.compactionCount > 0 && (
                  <span
                    className="inline-flex items-center gap-0.5 rounded bg-amber-500/15 px-1 py-0.5 text-amber-200"
                    title="Worker 上下文达到 200k 时自动压缩次数"
                  >
                    <Layers className="h-2.5 w-2.5" />
                    压缩 {w.compactionCount}
                  </span>
                )}
                {isOpen ? (
                  <ChevronDown className="h-3.5 w-3.5 text-[#6c7f92]" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5 text-[#6c7f92]" />
                )}
              </div>
            </button>

            {isOpen && (
              <div className="border-t border-white/[0.06] px-3 py-2 text-[11px] text-[#9ec4e6]">
                {w.steps.length > 0 ? (
                  <div className="max-h-44 space-y-1 overflow-y-auto font-mono text-[10.5px]">
                    {w.steps.slice(-20).map((step) => (
                      <div key={step.id} className="flex items-start gap-1.5">
                        <span
                          className={`mt-0.5 shrink-0 ${
                            step.status === "error"
                              ? "text-rose-400"
                              : step.status === "compacted"
                                ? "text-amber-300"
                                : step.status === "ok"
                                  ? "text-emerald-400"
                                  : "text-[#6ab2f2]"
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
                        <span className="min-w-0 flex-1 break-all text-slate-300">
                          {step.label}
                        </span>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="text-[11px] text-[#6c7f92]">
                    {isRunning ? "Worker 正在思考..." : "无工具调用步骤"}
                  </div>
                )}

                {w.summary && (
                  <div className="mt-2 rounded-lg border border-white/[0.06] bg-[#141e28]/80 px-2.5 py-1.5 text-[11px] text-slate-300">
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
