"use client";

import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Check, ChevronDown, Settings2, Shield, Sparkles, Zap } from "lucide-react";
import { getPermissionModeInfo, PERMISSION_MODES_INFO } from "@/lib/permissionModes";
import type { ModelsResponse, ServerStatus } from "@/lib/types";

interface ChatHeaderQuickSwitchersProps {
  status: ServerStatus | null;
  models: ModelsResponse | null;
  busy: boolean;
  onSelectModel: (profile: string, model?: string, thinking?: string) => Promise<void>;
  onModeChange: (mode: "default" | "strict" | "plan" | "turbo") => Promise<void>;
  onOpenModelSettings: () => void;
  onError?: (msg: string) => void;
}

export function ChatHeaderQuickSwitchers({
  status,
  models,
  busy,
  onSelectModel,
  onModeChange,
  onOpenModelSettings,
  onError,
}: ChatHeaderQuickSwitchersProps) {
  const [openMenu, setOpenMenu] = useState<"model" | "mode" | null>(null);
  const [menuPos, setMenuPos] = useState<{ top: number; left: number }>({ top: 0, left: 0 });
  const [switching, setSwitching] = useState(false);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);
  const modelBtnRef = useRef<HTMLButtonElement | null>(null);
  const modeBtnRef = useRef<HTMLButtonElement | null>(null);

  const toggleMenu = (target: "model" | "mode") => {
    if (openMenu === target) {
      setOpenMenu(null);
      return;
    }
    const btn = target === "model" ? modelBtnRef.current : modeBtnRef.current;
    if (btn) {
      const rect = btn.getBoundingClientRect();
      setMenuPos({
        top: Math.round(rect.bottom + 8),
        left: Math.max(8, Math.min(Math.round(rect.left), window.innerWidth - 296)),
      });
    }
    setOpenMenu(target);
  };

  useEffect(() => {
    if (!openMenu) return;
    const onPointerDown = (e: MouseEvent) => {
      const node = e.target as Node;
      if (rootRef.current?.contains(node) || menuRef.current?.contains(node)) {
        return;
      }
      setOpenMenu(null);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setOpenMenu(null);
      }
    };
    const onResize = () => {
      setOpenMenu(null);
    };
    document.addEventListener("mousedown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("resize", onResize);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("resize", onResize);
    };
  }, [openMenu]);

  const activeMode = status?.permission_mode || "default";
  const activeModeInfo = getPermissionModeInfo(activeMode);
  const activeProfileName = models?.active_profile || "";
  const activeModelFull = status?.resolved_model || status?.model || models?.active_model || "未配置模型";
  const activeModelShort = activeModelFull.split("/").pop() || activeModelFull;
  const thinkingLevel = models?.thinking_level || status?.thinking_level || "";

  const handlePickProfile = async (profileName: string) => {
    if (busy || switching) return;
    setSwitching(true);
    try {
      await onSelectModel(profileName);
      setOpenMenu(null);
    } catch (err) {
      onError?.(err instanceof Error ? err.message : "切换模型失败");
    } finally {
      setSwitching(false);
    }
  };

  const handlePickThinking = async (level: string) => {
    if (busy || switching || !activeProfileName) return;
    setSwitching(true);
    try {
      await onSelectModel(activeProfileName, undefined, level);
    } catch (err) {
      onError?.(err instanceof Error ? err.message : "切换推理强度失败");
    } finally {
      setSwitching(false);
    }
  };

  const handlePickMode = async (mode: "default" | "strict" | "plan" | "turbo") => {
    if (busy || switching) return;
    setSwitching(true);
    try {
      await onModeChange(mode);
      setOpenMenu(null);
    } catch (err) {
      onError?.(err instanceof Error ? err.message : "切换权限模式失败");
    } finally {
      setSwitching(false);
    }
  };

  return (
    <div ref={rootRef} className="pa-no-drag flex items-center gap-1.5">
      {/* Model & Thinking Quick Switcher */}
      <div className="relative">
        <button
          ref={modelBtnRef}
          type="button"
          onClick={() => toggleMenu("model")}
          className="inline-flex max-w-[180px] items-center gap-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-input)] px-2 py-1 text-[11px] font-medium text-[var(--text-secondary)] transition hover:border-[var(--border-strong)] hover:text-[var(--text-primary)]"
          title={busy ? "当前回复中，暂不支持切换模型" : "快捷切换模型 Profile 与推理强度"}
        >
          <Sparkles className="h-3 w-3 shrink-0 text-[var(--accent-text)]" />
          <span className="truncate">{activeModelShort}</span>
          {thinkingLevel && thinkingLevel !== "off" && (
            <span className="hidden rounded bg-[var(--bg-badge-subtle)] px-1 text-[9.5px] uppercase text-[var(--text-muted)] md:inline">
              {thinkingLevel}
            </span>
          )}
          <ChevronDown className="h-3 w-3 shrink-0 opacity-60" />
        </button>

        {openMenu === "model" &&
          typeof document !== "undefined" &&
          createPortal(
            <div
              ref={menuRef}
              style={{ top: menuPos.top, left: menuPos.left }}
              className="pa-no-drag pa-popover-enter fixed z-[70] w-72 overflow-hidden rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface-elevated)] shadow-[var(--shadow-popover)]"
            >
              <div className="border-b border-[var(--border-subtle)] px-3 py-2 text-[11px] font-semibold text-[var(--text-secondary)]">
                切换模型 Profile
              </div>
              <div className="max-h-52 space-y-0.5 overflow-y-auto p-1.5">
                {Object.entries(models?.profiles || {}).map(([name, prof]) => {
                  const isActive = activeProfileName === name;
                  return (
                    <button
                      key={name}
                      type="button"
                      disabled={busy || switching}
                      onClick={() => void handlePickProfile(name)}
                      className={`flex w-full items-center gap-2 rounded-xl px-2.5 py-2 text-left transition disabled:opacity-50 ${
                        isActive
                          ? "bg-[var(--accent-soft)] text-[var(--text-primary)]"
                          : "text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                      }`}
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-1.5 text-xs font-medium">
                          <span className="truncate">{name}</span>
                          <span className="rounded bg-[var(--bg-badge-subtle)] px-1 py-0.5 text-[9.5px] text-[var(--text-muted)]">
                            {prof.provider}
                          </span>
                        </div>
                        <div className="truncate font-mono text-[10.5px] text-[var(--text-muted)]">
                          {prof.model}
                        </div>
                      </div>
                      {isActive && <Check className="h-3.5 w-3.5 shrink-0 text-[var(--accent-text)]" />}
                    </button>
                  );
                })}
              </div>

              {models && models.thinking_levels.length > 0 && (
                <div className="border-t border-[var(--border-subtle)] px-3 py-2.5">
                  <div className="mb-1.5 text-[10.5px] font-medium text-[var(--text-muted)]">
                    推理强度
                  </div>
                  <div className="grid grid-cols-5 gap-1">
                    {models.thinking_levels.map((lvl) => (
                      <button
                        key={lvl}
                        type="button"
                        disabled={busy || switching || !activeProfileName}
                        onClick={() => void handlePickThinking(lvl)}
                        className={`rounded-lg py-1 text-[10.5px] font-medium transition disabled:opacity-45 ${
                          models.thinking_level === lvl
                            ? "bg-[var(--accent-primary)] text-white"
                            : "bg-[var(--bg-input)] text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                        }`}
                      >
                        {lvl}
                      </button>
                    ))}
                  </div>
                </div>
              )}

              <button
                type="button"
                onClick={() => {
                  setOpenMenu(null);
                  onOpenModelSettings();
                }}
                className="flex w-full items-center gap-2 border-t border-[var(--border-subtle)] px-3 py-2 text-left text-[11.5px] text-[var(--accent-text)] transition hover:bg-[var(--bg-surface-hover)]"
              >
                <Settings2 className="h-3.5 w-3.5" />
                <span>更多模型设置…</span>
              </button>
            </div>,
            document.body
          )}
      </div>

      {/* Permission Mode Quick Switcher */}
      <div className="relative">
        <button
          ref={modeBtnRef}
          type="button"
          onClick={() => toggleMenu("mode")}
          className={`inline-flex items-center gap-1 rounded-lg border px-2 py-1 text-[10.5px] font-semibold transition ${
            activeMode === "turbo"
              ? "border-amber-500/35 bg-amber-500/15 text-amber-600 hover:bg-amber-500/22 dark:text-amber-300"
              : activeMode === "strict"
                ? "border-rose-500/30 bg-rose-500/12 text-rose-600 hover:bg-rose-500/20 dark:text-rose-300"
                : activeMode === "plan"
                  ? "border-emerald-500/30 bg-emerald-500/12 text-emerald-700 hover:bg-emerald-500/20 dark:text-emerald-300"
                  : "border-[var(--border-subtle)] bg-[var(--accent-soft)] text-[var(--accent-text)] hover:border-[var(--border-strong)]"
          }`}
          title={`当前：${activeModeInfo.label} (${activeModeInfo.id}) · 点击切换使用习惯`}
        >
          {activeMode === "turbo" ? (
            <Zap className="h-2.5 w-2.5" />
          ) : (
            <Shield className="h-2.5 w-2.5" />
          )}
          <span>{activeModeInfo.label}</span>
          <ChevronDown className="h-2.5 w-2.5 opacity-60" />
        </button>

        {openMenu === "mode" &&
          typeof document !== "undefined" &&
          createPortal(
            <div
              ref={menuRef}
              style={{ top: menuPos.top, left: menuPos.left }}
              className="pa-no-drag pa-popover-enter fixed z-[70] w-72 overflow-hidden rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface-elevated)] p-1.5 shadow-[var(--shadow-popover)]"
            >
              <div className="px-2.5 py-1.5 text-[11px] font-semibold text-[var(--text-secondary)]">
                切换使用习惯（权限模式）
              </div>
              {PERMISSION_MODES_INFO.map((item) => {
                const isActive = activeMode === item.id;
                return (
                  <button
                    key={item.id}
                    type="button"
                    disabled={busy || switching}
                    onClick={() => void handlePickMode(item.id)}
                    className={`flex w-full items-start gap-2 rounded-xl px-2.5 py-2 text-left transition disabled:opacity-50 ${
                      isActive
                        ? "bg-[var(--accent-soft)] text-[var(--text-primary)]"
                        : "text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                    }`}
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5 text-xs font-semibold">
                        <span>{item.label}</span>
                        {item.id === "turbo" && <Zap className="h-3 w-3 text-amber-500" />}
                        <span className="rounded bg-[var(--bg-badge-subtle)] px-1 font-mono text-[9.5px] font-normal text-[var(--text-muted)]">
                          {item.id}
                        </span>
                      </div>
                      <div className="mt-0.5 text-[10.5px] leading-snug text-[var(--text-muted)]">
                        {item.shortDesc}
                      </div>
                    </div>
                    {isActive && <Check className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--accent-text)]" />}
                  </button>
                );
              })}
            </div>,
            document.body
          )}
      </div>
    </div>
  );
}
