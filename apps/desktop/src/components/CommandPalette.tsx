"use client";

import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  Cpu,
  FolderOpen,
  Home,
  MessageSquare,
  Mic,
  Monitor,
  Moon,
  PanelLeft,
  Radio,
  RefreshCw,
  RotateCcw,
  Search,
  Settings2,
  Shield,
  Sparkles,
  Sun,
  Zap,
} from "lucide-react";
import { PERMISSION_MODES_INFO } from "@/lib/permissionModes";
import type { ModelsResponse, ServerStatus } from "@/lib/types";
import type { ThemePreference } from "@/lib/preferences";

export interface CommandPaletteItem {
  id: string;
  group: string;
  label: string;
  hint?: string;
  keywords: string;
  icon: React.ReactNode;
  active?: boolean;
  onSelect: () => void;
}

interface CommandPaletteProps {
  open: boolean;
  onClose: () => void;
  status: ServerStatus | null;
  models: ModelsResponse | null;
  themePreference: ThemePreference;
  sidebarCollapsed: boolean;
  canSwitchWorkspace?: boolean;
  onNavigateHome: () => void;
  onNavigateChat: () => void;
  onNavigateTasks: () => void;
  onOpenSettings: (tab: "models" | "voice" | "appearance" | "mcp" | "feeds" | "profile") => void;
  onToggleVoiceCapsule?: () => void;
  onOpenOnboarding?: () => void;
  onSwitchWorkspace?: () => void;
  onSelectModel: (profile: string) => void;
  onSelectMode: (mode: "default" | "turbo" | "strict" | "plan") => void;
  onSelectTheme: (theme: ThemePreference) => void;
  onNewChat: () => void;
  onOpenSearch: () => void;
  onToggleSidebar: () => void;
  onSyncMail: () => void;
}

export function CommandPalette({
  open,
  onClose,
  status,
  models,
  themePreference,
  sidebarCollapsed,
  canSwitchWorkspace = false,
  onNavigateHome,
  onNavigateChat,
  onNavigateTasks,
  onOpenSettings,
  onToggleVoiceCapsule,
  onOpenOnboarding,
  onSwitchWorkspace,
  onSelectModel,
  onSelectMode,
  onSelectTheme,
  onNewChat,
  onOpenSearch,
  onToggleSidebar,
  onSyncMail,
}: CommandPaletteProps) {
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);

  const items = useMemo<CommandPaletteItem[]>(() => {
    const out: CommandPaletteItem[] = [
      {
        id: "nav-home",
        group: "页面导航",
        label: "主页工作台",
        hint: "/home",
        keywords: "home dashboard 主页 首页",
        icon: <Home className="h-4 w-4" />,
        onSelect: onNavigateHome,
      },
      {
        id: "nav-chat",
        group: "页面导航",
        label: "回到主对话",
        hint: "Chat",
        keywords: "chat bot piro 主对话 聊天",
        icon: <MessageSquare className="h-4 w-4" />,
        onSelect: onNavigateChat,
      },
      {
        id: "nav-tasks",
        group: "页面导航",
        label: "后台任务 / Worker 面板",
        hint: "/tasks",
        keywords: "tasks worker background 任务 后台",
        icon: <Cpu className="h-4 w-4" />,
        onSelect: onNavigateTasks,
      },
      {
        id: "nav-settings",
        group: "页面导航",
        label: "打开设置",
        hint: "/settings",
        keywords: "settings config 设置 mcp 信息源",
        icon: <Settings2 className="h-4 w-4" />,
        onSelect: () => onOpenSettings("models"),
      },
      {
        id: "act-new",
        group: "快捷操作",
        label: "开启新对话",
        hint: "/new",
        keywords: "new reset clear 新对话 清空",
        icon: <RotateCcw className="h-4 w-4" />,
        onSelect: onNewChat,
      },
      {
        id: "act-search",
        group: "快捷操作",
        label: "搜索聊天记录",
        hint: "Ctrl+F",
        keywords: "search find 搜索 查找",
        icon: <Search className="h-4 w-4" />,
        onSelect: onOpenSearch,
      },
      {
        id: "act-sidebar",
        group: "快捷操作",
        label: sidebarCollapsed ? "展开侧边栏" : "折叠侧边栏",
        keywords: "sidebar collapse expand 侧边栏 折叠 展开",
        icon: <PanelLeft className="h-4 w-4" />,
        onSelect: onToggleSidebar,
      },
      {
        id: "act-sync-mail",
        group: "快捷操作",
        label: "立即同步邮箱",
        keywords: "mail sync 邮箱 同步",
        icon: <RefreshCw className="h-4 w-4" />,
        onSelect: onSyncMail,
      },
      {
        id: "nav-voice-settings",
        group: "快捷操作",
        label: "配置语音输入 / 语音 API",
        hint: "/voice",
        keywords: "voice mic stt asr api 语音 麦克风 转写 配置",
        icon: <Mic className="h-4 w-4" />,
        onSelect: () => onOpenSettings("voice"),
      },
    ];

    if (onToggleVoiceCapsule) {
      out.push({
        id: "act-voice-capsule",
        group: "快捷操作",
        label: "唤起全局语音胶囊",
        hint: "Ctrl+Shift+V",
        keywords: "voice capsule 语音 胶囊 浮窗 录音",
        icon: <Radio className="h-4 w-4" />,
        onSelect: onToggleVoiceCapsule,
      });
    }

    if (onOpenOnboarding) {
      out.push({
        id: "act-onboarding",
        group: "快捷操作",
        label: "打开新手引导向导",
        hint: "3步配置",
        keywords: "onboarding setup wizard 向导 引导 首次 配置",
        icon: <Sparkles className="h-4 w-4" />,
        onSelect: onOpenOnboarding,
      });
    }

    if (canSwitchWorkspace && onSwitchWorkspace) {
      out.push({
        id: "act-switch-workspace",
        group: "快捷操作",
        label: "切换工作文件夹",
        keywords: "workspace folder cwd 目录 工作区 文件夹",
        icon: <FolderOpen className="h-4 w-4" />,
        onSelect: onSwitchWorkspace,
      });
    }

    for (const [name, prof] of Object.entries(models?.profiles || {})) {
      const active = models?.active_profile === name;
      out.push({
        id: `model-${name}`,
        group: "切换模型 Profile",
        label: name,
        hint: prof.model,
        keywords: `model profile llm ${name} ${prof.provider} ${prof.model} 模型`,
        icon: <Sparkles className="h-4 w-4" />,
        active,
        onSelect: () => onSelectModel(name),
      });
    }

    const activeMode = status?.permission_mode || "default";
    for (const mode of PERMISSION_MODES_INFO) {
      out.push({
        id: `mode-${mode.id}`,
        group: "切换使用习惯（权限模式）",
        label: `${mode.label} (${mode.id})`,
        hint: `/mode ${mode.id}`,
        keywords: `mode permission 权限 习惯 ${mode.id} ${mode.label} ${mode.shortDesc}`,
        icon:
          mode.id === "turbo" ? (
            <Zap className="h-4 w-4 text-amber-500" />
          ) : (
            <Shield className="h-4 w-4" />
          ),
        active: activeMode === mode.id,
        onSelect: () => onSelectMode(mode.id),
      });
    }

    const themes: Array<{ id: ThemePreference; label: string; icon: React.ReactNode }> = [
      { id: "dark", label: "深色模式", icon: <Moon className="h-4 w-4" /> },
      { id: "light", label: "浅色模式", icon: <Sun className="h-4 w-4" /> },
      { id: "system", label: "跟随系统", icon: <Monitor className="h-4 w-4" /> },
    ];
    for (const t of themes) {
      out.push({
        id: `theme-${t.id}`,
        group: "外观主题",
        label: t.label,
        hint: `/theme ${t.id}`,
        keywords: `theme appearance 主题 外观 ${t.id} ${t.label}`,
        icon: t.icon,
        active: themePreference === t.id,
        onSelect: () => onSelectTheme(t.id),
      });
    }

    return out;
  }, [
    models,
    status?.permission_mode,
    themePreference,
    sidebarCollapsed,
    onNavigateHome,
    onNavigateChat,
    onNavigateTasks,
    onOpenSettings,
    onSelectModel,
    onSelectMode,
    onSelectTheme,
    onNewChat,
    onOpenSearch,
    onToggleSidebar,
    onSyncMail,
    onToggleVoiceCapsule,
    onOpenOnboarding,
    canSwitchWorkspace,
    onSwitchWorkspace,
  ]);

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return items;
    return items.filter(
      (it) =>
        it.label.toLowerCase().includes(needle) ||
        it.group.toLowerCase().includes(needle) ||
        (it.hint && it.hint.toLowerCase().includes(needle)) ||
        it.keywords.toLowerCase().includes(needle)
    );
  }, [items, query]);

  useEffect(() => {
    if (open) {
      setQuery("");
      setActiveIndex(0);
      requestAnimationFrame(() => inputRef.current?.focus());
    }
  }, [open]);

  useEffect(() => {
    setActiveIndex(0);
  }, [query]);

  useEffect(() => {
    if (!open) return;
    const activeEl = listRef.current?.querySelector(`[data-palette-idx="${activeIndex}"]`);
    if (activeEl instanceof HTMLElement) {
      activeEl.scrollIntoView({ block: "nearest" });
    }
  }, [activeIndex, open]);

  if (!open) return null;

  const grouped: Array<{ group: string; entries: Array<{ item: CommandPaletteItem; index: number }> }> = [];
  filtered.forEach((item, index) => {
    const last = grouped[grouped.length - 1];
    if (last && last.group === item.group) {
      last.entries.push({ item, index });
    } else {
      grouped.push({ group: item.group, entries: [{ item, index }] });
    }
  });

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "Escape") {
      e.preventDefault();
      onClose();
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      setActiveIndex((i) => (filtered.length > 0 ? (i + 1) % filtered.length : 0));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActiveIndex((i) => (filtered.length > 0 ? (i - 1 + filtered.length) % filtered.length : 0));
    } else if (e.key === "Enter" && !e.nativeEvent.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      const target = filtered[activeIndex];
      if (target) {
        onClose();
        target.onSelect();
      }
    }
  };

  return (
    <div
      className="fixed inset-0 z-[75] flex items-start justify-center bg-[var(--bg-overlay)] px-4 pt-[12vh] backdrop-blur-sm"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        onClick={(e) => e.stopPropagation()}
        onKeyDown={handleKeyDown}
        className="pa-modal-enter w-full max-w-lg overflow-hidden rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface-elevated)] shadow-[var(--shadow-popover)]"
      >
        <div className="flex items-center gap-2.5 border-b border-[var(--border-subtle)] px-4 py-3">
          <Search className="h-4 w-4 shrink-0 text-[var(--text-muted)]" />
          <input
            ref={inputRef}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="输入命令、页面、模型或主题…"
            className="flex-1 bg-transparent text-sm text-[var(--text-primary)] placeholder-[var(--text-muted)] outline-none"
          />
          <kbd className="rounded-md border border-[var(--border-subtle)] bg-[var(--bg-input)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-muted)]">
            Esc
          </kbd>
        </div>

        <div ref={listRef} className="max-h-[380px] overflow-y-auto p-2">
          {filtered.length === 0 ? (
            <div className="py-10 text-center text-xs text-[var(--text-muted)]">
              没有匹配的命令
            </div>
          ) : (
            grouped.map((sec) => (
              <div key={sec.group} className="mb-2 last:mb-0">
                <div className="px-2.5 py-1 text-[10.5px] font-semibold text-[var(--text-muted)]">
                  {sec.group}
                </div>
                <div className="space-y-0.5">
                  {sec.entries.map(({ item, index }) => {
                    const selected = index === activeIndex;
                    return (
                      <button
                        key={item.id}
                        type="button"
                        data-palette-idx={index}
                        onMouseEnter={() => setActiveIndex(index)}
                        onClick={() => {
                          onClose();
                          item.onSelect();
                        }}
                        className={`flex w-full items-center gap-2.5 rounded-xl px-2.5 py-2 text-left text-xs transition ${
                          selected
                            ? "bg-[var(--accent-soft)] text-[var(--text-primary)]"
                            : "text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)]"
                        }`}
                      >
                        <span className={selected ? "text-[var(--accent-text)]" : "text-[var(--text-muted)]"}>
                          {item.icon}
                        </span>
                        <span className="min-w-0 flex-1 truncate font-medium">
                          {item.label}
                        </span>
                        {item.active && (
                          <span className="rounded-full bg-[var(--accent-primary)]/15 px-1.5 py-0.5 text-[10px] font-semibold text-[var(--accent-text)]">
                            当前
                          </span>
                        )}
                        {item.hint && (
                          <span className="max-w-[160px] truncate font-mono text-[10.5px] text-[var(--text-muted)]">
                            {item.hint}
                          </span>
                        )}
                      </button>
                    );
                  })}
                </div>
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
