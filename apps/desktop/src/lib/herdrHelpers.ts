import type { HerdrPaneSummary } from "./types";

export interface HerdrStateBadge {
  label: string;
  tone: "amber" | "accent" | "emerald" | "neutral";
  style: string;
}

const STATE_META: Record<string, HerdrStateBadge> = {
  blocked: {
    label: "等待介入",
    tone: "amber",
    style: "border-amber-500/40 bg-amber-500/15 text-amber-700 dark:text-amber-200",
  },
  working: {
    label: "运行中",
    tone: "accent",
    style: "border-[var(--accent-primary)]/40 bg-[var(--accent-soft)] text-[var(--accent-text)]",
  },
  idle: {
    label: "空闲",
    tone: "neutral",
    style: "border-[var(--border-subtle)] bg-[var(--bg-badge-subtle)] text-[var(--text-secondary)]",
  },
  done: {
    label: "已完成",
    tone: "emerald",
    style: "border-emerald-500/30 bg-emerald-500/15 text-emerald-700 dark:text-emerald-300",
  },
};

export function getHerdrStateBadge(state: string): HerdrStateBadge {
  const key = String(state || "").trim().toLowerCase();
  return (
    STATE_META[key] || {
      label: key || "未知",
      tone: "neutral",
      style: "border-[var(--border-subtle)] bg-[var(--bg-badge-subtle)] text-[var(--text-muted)]",
    }
  );
}

const STATE_SORT_PRIORITY: Record<string, number> = {
  blocked: 0,
  working: 1,
  idle: 2,
  done: 3,
  unknown: 4,
};

export function sortHerdrPanes(panes: HerdrPaneSummary[]): HerdrPaneSummary[] {
  return [...panes].sort((a, b) => {
    const pa = STATE_SORT_PRIORITY[a.state.toLowerCase()] ?? 4;
    const pb = STATE_SORT_PRIORITY[b.state.toLowerCase()] ?? 4;
    if (pa !== pb) return pa - pb;
    const aName = a.name || a.id;
    const bName = b.name || b.id;
    return aName.localeCompare(bName);
  });
}

export function buildHerdrAttachCommand(pane: Pick<HerdrPaneSummary, "name" | "id">): string {
  const target = (pane.name || pane.id || "").trim();
  return `hc attach ${target}`;
}
