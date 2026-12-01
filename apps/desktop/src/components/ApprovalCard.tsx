"use client";

import React, { useState } from "react";
import { Check, ChevronDown, ChevronRight, ShieldAlert, X } from "lucide-react";
import {
  getAvailableApprovalActions,
  resolveApprovalClick,
  type ApprovalDecision,
} from "@/lib/approvalPolicy";
import type { ApprovalPayload } from "@/lib/types";

interface ApprovalCardProps {
  approval: ApprovalPayload;
  onDecide: (approvalId: string, decision: ApprovalDecision) => Promise<void>;
}

export function ApprovalCard({ approval, onDecide }: ApprovalCardProps) {
  const [expanded, setExpanded] = useState(false);

  const handleAction = (requested: ApprovalDecision) => {
    const decision = resolveApprovalClick(approval, requested);
    if (!decision) return;
    void onDecide(approval.approval_id, decision);
  };

  if (approval.decision) {
    const approved = approval.decision !== "deny";
    return (
      <div
        className={`mt-2 flex items-center gap-2 rounded-lg border px-3 py-1.5 text-xs ${
          approved
            ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-300"
            : "border-rose-500/30 bg-rose-500/10 text-rose-300"
        }`}
      >
        {approved ? <Check className="h-3.5 w-3.5" /> : <X className="h-3.5 w-3.5" />}
        <span className="font-medium">{approval.tool_name}</span>
        <span className="text-slate-400">·</span>
        <span>
          {approval.decision === "allow_session"
            ? "已批准（本会话放行）"
            : approval.decision === "allow_once"
              ? "已批准一次"
              : "已拒绝"}
        </span>
      </div>
    );
  }

  return (
    <div className="mt-2.5 rounded-xl border border-amber-500/40 bg-[#1d2733] p-3 text-sm shadow-md">
      <div className="flex items-start gap-2">
        <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-amber-400" />
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <span className="font-semibold text-amber-300">
              {approval.detail_title || `需要确认：${approval.tool_name}`}
            </span>
            <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] uppercase tracking-wide text-amber-200">
              {approval.tier}
            </span>
          </div>
          {approval.summary && (
            <p className="mt-1 break-all text-xs text-slate-300">{approval.summary}</p>
          )}
        </div>
      </div>

      {approval.detail_body && (
        <div className="mt-2">
          <button
            type="button"
            onClick={() => setExpanded((v) => !v)}
            className="inline-flex items-center gap-1 text-xs text-[#6ab2f2] hover:underline"
          >
            {expanded ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
            <span>{expanded ? "收起完整内容" : "查看完整内容"}</span>
          </button>
          {expanded && (
            <pre className="mt-1.5 max-h-60 overflow-auto whitespace-pre-wrap break-words rounded-lg border border-[#22303c] bg-[#0f1923] p-2.5 font-mono text-xs text-slate-200">
              {approval.detail_body}
            </pre>
          )}
        </div>
      )}

      <div className="mt-3 flex flex-wrap items-center gap-2">
        {getAvailableApprovalActions(approval).map((action) => {
          if (action.decision === "allow_once") {
            return (
              <button
                key={action.decision}
                type="button"
                disabled={approval.submitting}
                onClick={() => handleAction("allow_once")}
                className="inline-flex items-center gap-1 rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-medium text-white transition hover:bg-emerald-500 disabled:opacity-50"
              >
                <Check className="h-3.5 w-3.5" />
                {action.label}
              </button>
            );
          }
          if (action.decision === "allow_session") {
            return (
              <button
                key={action.decision}
                type="button"
                disabled={approval.submitting}
                onClick={() => handleAction("allow_session")}
                className="inline-flex items-center gap-1 rounded-lg bg-[#2b5278] px-3 py-1.5 text-xs font-medium text-white transition hover:bg-[#35638f] disabled:opacity-50"
              >
                {action.label}
              </button>
            );
          }
          return (
            <button
              key={action.decision}
              type="button"
              disabled={approval.submitting}
              onClick={() => handleAction("deny")}
              className="inline-flex items-center gap-1 rounded-lg border border-rose-500/40 bg-rose-500/15 px-3 py-1.5 text-xs font-medium text-rose-200 transition hover:bg-rose-500/25 disabled:opacity-50"
            >
              <X className="h-3.5 w-3.5" />
              {action.label}
            </button>
          );
        })}
      </div>
    </div>
  );
}
