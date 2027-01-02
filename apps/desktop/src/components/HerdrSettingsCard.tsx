"use client";

import React, { useCallback, useEffect, useState } from "react";
import {
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  RefreshCw,
  Terminal,
  Unplug,
} from "lucide-react";
import { connectHerdr, disconnectHerdr, fetchHerdrStatus } from "@/lib/api";
import type { ConnectionInfo, HerdrStatus } from "@/lib/types";

interface HerdrSettingsCardProps {
  conn: ConnectionInfo;
  onError: (msg: string) => void;
  onInfo: (msg: string) => void;
}

export function HerdrSettingsCard({ conn, onError, onInfo }: HerdrSettingsCardProps) {
  const [status, setStatus] = useState<HerdrStatus | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [manualPath, setManualPath] = useState("");
  const [copied, setCopied] = useState(false);

  const loadStatus = useCallback(
    async (checkDaemon = false) => {
      setLoading(true);
      try {
        const res = await fetchHerdrStatus(conn, checkDaemon);
        setStatus(res);
      } catch {
        // Stay completely unobtrusive if backend route is unavailable
      } finally {
        setLoading(false);
      }
    },
    [conn]
  );

  useEffect(() => {
    void loadStatus(false);
  }, [loadStatus]);

  if (!status) return null;

  const isExpanded = expanded || status.installed || status.connected;

  const handleCopyCmd = async () => {
    try {
      await navigator.clipboard.writeText(status.install_command);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      onError("复制安装命令失败，请手动选中复制。");
    }
  };

  const handleConnect = async (pathOverride?: string) => {
    if (busy) return;
    setBusy(true);
    onError("");
    onInfo("");
    try {
      const next = await connectHerdr(conn, (pathOverride ?? "").trim());
      setStatus(next);
      setManualPath("");
      onInfo("已连接 Herdr：后台终端与外部 Agent 控制工具已自动启用。");
    } catch (err) {
      onError(err instanceof Error ? err.message : "连接 Herdr 失败");
    } finally {
      setBusy(false);
    }
  };

  const handleDisconnect = async () => {
    if (busy) return;
    setBusy(true);
    onError("");
    onInfo("");
    try {
      const next = await disconnectHerdr(conn);
      setStatus(next);
      onInfo("已断开 Herdr（不会删除本机 Herdr 或已运行的后台终端）。");
    } catch (err) {
      onError(err instanceof Error ? err.message : "断开 Herdr 失败");
    } finally {
      setBusy(false);
    }
  };

  // Compact silent-by-default single row when neither installed nor connected
  if (!isExpanded) {
    return (
      <div className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-input)]/70">
        <button
          type="button"
          onClick={() => setExpanded(true)}
          className="flex w-full items-center justify-between gap-2 px-3.5 py-2.5 text-left text-xs transition hover:bg-[var(--bg-surface-hover)]"
        >
          <span className="flex min-w-0 items-center gap-2 text-[var(--text-secondary)]">
            <Terminal className="h-3.5 w-3.5 shrink-0 text-[var(--text-muted)]" />
            <span className="truncate font-medium">Herdr 常驻终端与外部 Agent</span>
            <span className="shrink-0 rounded bg-[var(--bg-badge-subtle)] px-1.5 py-0.5 text-[10px] text-[var(--text-muted)]">
              可选进阶 · 未安装
            </span>
          </span>
          <ChevronRight className="h-3.5 w-3.5 shrink-0 text-[var(--text-muted)]" />
        </button>
      </div>
    );
  }

  return (
    <div className="rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-4 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <Terminal
            className={`h-4 w-4 shrink-0 ${
              status.connected ? "text-emerald-500" : "text-[var(--accent-text)]"
            }`}
          />
          <span className="font-semibold text-[var(--text-primary)]">
            Herdr 常驻终端与外部 Agent（可选进阶）
          </span>
          {status.connected ? (
            <span className="rounded border border-emerald-500/30 bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300">
              已连接
            </span>
          ) : status.installed ? (
            <span className="rounded border border-[var(--accent-primary)]/30 bg-[var(--accent-soft)] px-1.5 py-0.5 text-[10px] font-medium text-[var(--accent-text)]">
              已检测到本机 Herdr
            </span>
          ) : (
            <span className="rounded bg-[var(--bg-badge-subtle)] px-1.5 py-0.5 text-[10px] text-[var(--text-muted)]">
              未安装
            </span>
          )}
        </div>

        <div className="flex items-center gap-1.5">
          <button
            type="button"
            disabled={loading || busy}
            onClick={() => void loadStatus(true)}
            className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] text-[var(--text-secondary)] hover:text-[var(--text-primary)] disabled:opacity-40"
            title="重新检测本机 Herdr 安装状态"
          >
            <RefreshCw className={`h-3 w-3 ${loading ? "animate-spin" : ""}`} />
            <span>重新检测</span>
          </button>
          {!status.installed && !status.connected && (
            <button
              type="button"
              onClick={() => setExpanded(false)}
              className="rounded-lg p-1 text-[var(--text-muted)] hover:text-[var(--text-primary)]"
              title="收起"
            >
              <ChevronDown className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
      </div>

      <p className="mt-1.5 text-[11px] text-[var(--text-secondary)]">{status.detail}</p>

      {status.connected ? (
        <div className="mt-3 space-y-2">
          <div className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-[10.5px] text-[var(--text-secondary)]">
            <div className="truncate">hc: {status.hc_path || "(PATH)"}</div>
            {status.herdr_path && <div className="mt-0.5 truncate">herdr: {status.herdr_path}</div>}
            {status.skill_path && <div className="mt-0.5 truncate">skill: {status.skill_path}</div>}
          </div>
          <div className="flex items-center justify-between gap-2">
            <span className="text-[11px] text-[var(--text-muted)]">
              已启用后台终端监控（任务面板）与隔离 Worker 的 Herdr 工具。
            </span>
            <button
              type="button"
              disabled={busy}
              onClick={() => void handleDisconnect()}
              className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-rose-500/30 bg-rose-500/10 px-2.5 py-1.5 text-[11px] font-medium text-rose-600 transition hover:bg-rose-500/20 disabled:opacity-40 dark:text-rose-300"
            >
              <Unplug className="h-3 w-3" />
              <span>断开连接</span>
            </button>
          </div>
        </div>
      ) : status.installed ? (
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-2.5">
          <div className="min-w-0 flex-1 font-mono text-[10.5px] text-[var(--text-secondary)]">
            <div className="truncate">{status.hc_path || status.herdr_path}</div>
          </div>
          <button
            type="button"
            disabled={busy}
            onClick={() => void handleConnect()}
            className="shrink-0 rounded-lg bg-[var(--accent-primary)] px-3 py-1.5 text-[11px] font-semibold text-white transition hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
          >
            {busy ? "连接中..." : "立即连接"}
          </button>
        </div>
      ) : (
        <div className="mt-3 space-y-2.5">
          <div className="text-[11px] text-[var(--text-secondary)]">
            适合开发者用户：安装后可托管不掉线的后台终端，并调度本机 Claude Code / Codex 等外部 Agent。普通用户无需安装。
          </div>
          <div className="flex items-center gap-2 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-2">
            <code className="min-w-0 flex-1 truncate font-mono text-[10.5px] text-[var(--text-primary)]">
              {status.install_command}
            </code>
            <button
              type="button"
              onClick={() => void handleCopyCmd()}
              className="inline-flex shrink-0 items-center gap-1 rounded-md border border-[var(--border-subtle)] bg-[var(--bg-input)] px-2 py-1 text-[10.5px] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
            >
              {copied ? <Check className="h-3 w-3 text-emerald-500" /> : <Copy className="h-3 w-3" />}
              <span>{copied ? "已复制" : "复制"}</span>
            </button>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <input
              value={manualPath}
              onChange={(e) => setManualPath(e.target.value)}
              placeholder="已手动安装？粘贴安装目录或 hc.exe 路径..."
              className="min-w-[200px] flex-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-[11px] text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
            />
            <button
              type="button"
              disabled={busy || !manualPath.trim()}
              onClick={() => void handleConnect(manualPath)}
              className="rounded-lg bg-[var(--accent-primary)] px-3 py-1.5 text-[11px] font-medium text-white transition hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
            >
              {busy ? "连接中..." : "绑定并连接"}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
