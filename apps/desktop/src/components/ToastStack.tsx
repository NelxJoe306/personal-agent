"use client";

import React from "react";
import { AlertTriangle, CheckCircle2, Info, X, XCircle } from "lucide-react";

export type ToastTone = "success" | "info" | "warning" | "error";

export interface ToastMessage {
  id: string;
  tone: ToastTone;
  text: string;
}

interface ToastStackProps {
  toasts: ToastMessage[];
  onDismiss: (id: string) => void;
}

const TONE_STYLES: Record<ToastTone, string> = {
  success: "border-emerald-500/35 text-emerald-500",
  info: "border-[var(--accent-primary)]/35 text-[var(--accent-text)]",
  warning: "border-amber-500/40 text-amber-500",
  error: "border-rose-500/40 text-rose-500",
};

function ToastIcon({ tone }: { tone: ToastTone }) {
  switch (tone) {
    case "success":
      return <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-500" />;
    case "warning":
      return <AlertTriangle className="h-4 w-4 shrink-0 text-amber-500" />;
    case "error":
      return <XCircle className="h-4 w-4 shrink-0 text-rose-500" />;
    default:
      return <Info className="h-4 w-4 shrink-0 text-[var(--accent-text)]" />;
  }
}

export function ToastStack({ toasts, onDismiss }: ToastStackProps) {
  if (toasts.length === 0) return null;

  return (
    <div
      className="pointer-events-none fixed right-4 top-14 z-[70] flex w-full max-w-xs flex-col gap-2"
      aria-live="polite"
    >
      {toasts.map((toast) => (
        <div
          key={toast.id}
          className={`pa-popover-enter pointer-events-auto flex items-start gap-2.5 rounded-xl border bg-[var(--bg-surface-elevated)] px-3.5 py-2.5 text-xs shadow-[var(--shadow-popover)] backdrop-blur-md ${TONE_STYLES[toast.tone]}`}
        >
          <ToastIcon tone={toast.tone} />
          <span className="min-w-0 flex-1 break-words leading-relaxed text-[var(--text-primary)]">
            {toast.text}
          </span>
          <button
            type="button"
            onClick={() => onDismiss(toast.id)}
            className="shrink-0 rounded p-0.5 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
            aria-label="关闭提示"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      ))}
    </div>
  );
}
