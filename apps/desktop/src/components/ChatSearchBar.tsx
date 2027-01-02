"use client";

import React, { useEffect, useRef } from "react";
import { ChevronDown, ChevronUp, Search, X } from "lucide-react";

interface ChatSearchBarProps {
  open: boolean;
  query: string;
  onQueryChange: (q: string) => void;
  matchCount: number;
  activeMatchIndex: number;
  onPrev: () => void;
  onNext: () => void;
  onClose: () => void;
}

export function ChatSearchBar({
  open,
  query,
  onQueryChange,
  matchCount,
  activeMatchIndex,
  onPrev,
  onNext,
  onClose,
}: ChatSearchBarProps) {
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (open) {
      requestAnimationFrame(() => {
        inputRef.current?.focus();
        inputRef.current?.select();
      });
    }
  }, [open]);

  if (!open) return null;

  return (
    <div className="pa-popover-enter absolute right-4 top-3 z-30 flex items-center gap-1.5 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface-elevated)]/95 px-2.5 py-1.5 shadow-[var(--shadow-popover)] backdrop-blur-md">
      <Search className="h-3.5 w-3.5 shrink-0 text-[var(--text-muted)]" />
      <input
        ref={inputRef}
        value={query}
        onChange={(e) => onQueryChange(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Escape") {
            e.preventDefault();
            onClose();
          } else if (e.key === "Enter") {
            e.preventDefault();
            if (e.shiftKey) onPrev();
            else onNext();
          }
        }}
        placeholder="搜索当前对话…"
        className="w-44 bg-transparent text-xs text-[var(--text-primary)] placeholder-[var(--text-muted)] outline-none sm:w-52"
      />
      <span className="min-w-[44px] text-center font-mono text-[10.5px] text-[var(--text-muted)]">
        {query.trim()
          ? matchCount > 0
            ? `${activeMatchIndex + 1} / ${matchCount}`
            : "0 结果"
          : ""}
      </span>
      <button
        type="button"
        disabled={matchCount === 0}
        onClick={onPrev}
        className="rounded-md p-1 text-[var(--text-secondary)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)] disabled:opacity-30"
        title="上一条 (Shift+Enter)"
      >
        <ChevronUp className="h-3.5 w-3.5" />
      </button>
      <button
        type="button"
        disabled={matchCount === 0}
        onClick={onNext}
        className="rounded-md p-1 text-[var(--text-secondary)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)] disabled:opacity-30"
        title="下一条 (Enter)"
      >
        <ChevronDown className="h-3.5 w-3.5" />
      </button>
      <button
        type="button"
        onClick={onClose}
        className="rounded-md p-1 text-[var(--text-secondary)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
        title="关闭搜索 (Esc)"
      >
        <X className="h-3.5 w-3.5" />
      </button>
    </div>
  );
}
