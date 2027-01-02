"use client";

import React, { useState } from "react";
import {
  Archive,
  ChevronDown,
  ChevronRight,
  Cpu,
  FolderOpen,
  Home,
  Monitor,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
  Pencil,
  Plug,
  Search,
  Settings2,
  Sun,
} from "lucide-react";
import type { ThemePreference } from "@/lib/preferences";
import type { BotProfile, ConnectionInfo, UserProfile } from "@/lib/types";
import { BotAvatar, UserAvatar } from "./BotAvatar";

export type ActiveSidebarView = "home" | "chat" | "tasks";

interface BotSidebarProps {
  conn: ConnectionInfo;
  sidebarCollapsed: boolean;
  onToggleCollapse: () => void;
  activeView: ActiveSidebarView;
  activeBotId: string | null;
  chiefBot: BotProfile | null;
  legacyBots: BotProfile[];
  busyByBot: Record<string, boolean>;
  unreadByBot: Record<string, number>;
  liveStatusByBot: Record<string, string>;
  activeTasksBadgeCount: number;
  userProfile: UserProfile;
  workspacePath?: string;
  canSwitchWorkspace?: boolean;
  switchingWorkspace?: boolean;
  themePreference: ThemePreference;
  onCycleTheme: () => void;
  onOpenCommandPalette: () => void;
  onPickAndSwitchWorkspace?: () => void;
  onOpenWorkspaceSettings?: () => void;
  onSelectHome: () => void;
  onSelectTasks: () => void;
  onSelectBot: (botId: string) => void;
  onEditBot: (bot: BotProfile) => void;
  onOpenSettings: (tab: "models" | "appearance" | "mcp" | "feeds" | "profile") => void;
}

function ThemeIcon({ pref }: { pref: ThemePreference }) {
  if (pref === "light") return <Sun className="h-4 w-4" />;
  if (pref === "system") return <Monitor className="h-4 w-4" />;
  return <Moon className="h-4 w-4" />;
}

const THEME_LABELS: Record<ThemePreference, string> = {
  dark: "深色",
  light: "浅色",
  system: "跟随系统",
};

export function BotSidebar({
  conn,
  sidebarCollapsed,
  onToggleCollapse,
  activeView,
  activeBotId,
  chiefBot,
  legacyBots,
  busyByBot,
  unreadByBot,
  liveStatusByBot,
  activeTasksBadgeCount,
  userProfile,
  workspacePath = "",
  canSwitchWorkspace = false,
  switchingWorkspace = false,
  themePreference,
  onCycleTheme,
  onOpenCommandPalette,
  onPickAndSwitchWorkspace,
  onOpenWorkspaceSettings,
  onSelectHome,
  onSelectTasks,
  onSelectBot,
  onEditBot,
  onOpenSettings,
}: BotSidebarProps) {
  const [legacyOpen, setLegacyOpen] = useState(false);

  const isChiefActive = activeView === "chat" && chiefBot !== null && activeBotId === chiefBot.id;
  const chiefBusy = chiefBot ? Boolean(busyByBot[chiefBot.id]) : false;
  const chiefUnread = chiefBot ? unreadByBot[chiefBot.id] || 0 : 0;

  return (
    <aside
      className={`flex h-full shrink-0 flex-col border-r border-[var(--border-subtle)] bg-[var(--bg-sidebar)] transition-all duration-200 ${
        sidebarCollapsed ? "w-[72px]" : "w-64"
      }`}
    >
      {/* Sidebar Top Controls (draggable window region) */}
      <div
        className={`pa-drag-region flex h-14 shrink-0 items-center border-b border-[var(--border-subtle)] px-3 ${
          sidebarCollapsed ? "justify-center" : "justify-between gap-2"
        }`}
      >
        {!sidebarCollapsed && (
          <div className="min-w-0">
            <div className="truncate text-sm font-semibold tracking-tight text-[var(--text-primary)]">
              {chiefBot?.name || "Piro-bot"}
            </div>
            <div className="truncate text-[10.5px] text-[var(--text-muted)]">
              Router · Worker Hub
            </div>
          </div>
        )}
        <button
          type="button"
          onClick={onToggleCollapse}
          className="pa-no-drag rounded-lg p-1.5 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
          title={sidebarCollapsed ? "展开侧边栏" : "折叠侧边栏"}
        >
          {sidebarCollapsed ? (
            <PanelLeftOpen className="h-4 w-4" />
          ) : (
            <PanelLeftClose className="h-4 w-4" />
          )}
        </button>
      </div>

      {/* Streamlined Navigation */}
      <div className="min-h-0 flex-1 overflow-y-auto px-2.5 py-3">
        {/* Quick Command Palette Trigger */}
        <div className="mb-3">
          {sidebarCollapsed ? (
            <button
              type="button"
              onClick={onOpenCommandPalette}
              className="mx-auto flex h-9 w-11 items-center justify-center rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] text-[var(--text-muted)] transition hover:border-[var(--border-strong)] hover:text-[var(--text-primary)]"
              title="命令面板 (Ctrl+K)"
            >
              <Search className="h-3.5 w-3.5" />
            </button>
          ) : (
            <button
              type="button"
              onClick={onOpenCommandPalette}
              className="flex w-full items-center gap-2 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--text-muted)] transition hover:border-[var(--border-strong)] hover:text-[var(--text-primary)]"
            >
              <Search className="h-3.5 w-3.5 shrink-0" />
              <span className="flex-1 text-left">快速跳转…</span>
              <kbd className="rounded border border-[var(--border-subtle)] bg-[var(--bg-input)] px-1 py-0.5 font-mono text-[10px]">
                Ctrl+K
              </kbd>
            </button>
          )}
        </div>

        {/* 1. Primary Piro-bot Hero Card */}
        {chiefBot && (
          <div className="mb-3">
            {sidebarCollapsed ? (
              <button
                type="button"
                onClick={() => onSelectBot(chiefBot.id)}
                className={`relative mx-auto flex h-12 w-12 items-center justify-center rounded-2xl border transition ${
                  isChiefActive
                    ? "border-[var(--accent-primary)]/60 bg-[var(--accent-soft)] shadow-sm"
                    : "border-[var(--border-subtle)] bg-[var(--bg-surface)] hover:border-[var(--border-strong)]"
                }`}
                title={`${chiefBot.name} · 主对话`}
              >
                <BotAvatar
                  conn={conn}
                  shape={chiefBot.avatar_shape}
                  color={chiefBot.avatar_color}
                  artifactId={chiefBot.avatar_artifact_id}
                  size={38}
                  pinned
                  name={chiefBot.name}
                />
                {chiefBusy ? (
                  <span className="absolute right-1 top-1 h-2.5 w-2.5 animate-pulse rounded-full bg-[var(--accent-primary)] ring-2 ring-[var(--bg-sidebar)]" />
                ) : chiefUnread > 0 ? (
                  <span className="absolute right-1 top-1 h-2.5 w-2.5 rounded-full bg-rose-500 ring-2 ring-[var(--bg-sidebar)]" />
                ) : null}
              </button>
            ) : (
              <div
                className={`group relative rounded-2xl border p-3 transition ${
                  isChiefActive
                    ? "border-[var(--accent-primary)]/60 bg-[var(--accent-soft)] shadow-[var(--shadow-card)]"
                    : "border-[var(--border-subtle)] bg-[var(--bg-surface)] hover:border-[var(--border-strong)]"
                }`}
              >
                <button
                  type="button"
                  onClick={() => onSelectBot(chiefBot.id)}
                  className="flex w-full items-center gap-3 text-left"
                >
                  <BotAvatar
                    conn={conn}
                    shape={chiefBot.avatar_shape}
                    color={chiefBot.avatar_color}
                    artifactId={chiefBot.avatar_artifact_id}
                    size={44}
                    pinned
                    name={chiefBot.name}
                  />
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5">
                      <span className="truncate text-[14px] font-semibold text-[var(--text-primary)]">
                        {chiefBot.name}
                      </span>
                      {chiefBusy ? (
                        <span className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-[var(--accent-primary)]" />
                      ) : chiefUnread > 0 ? (
                        <span className="flex h-4 min-w-4 items-center justify-center rounded-full bg-rose-500 px-1 text-[10px] font-bold text-white">
                          {chiefUnread}
                        </span>
                      ) : null}
                    </div>
                    <div className="mt-0.5 truncate text-[11px] text-[var(--text-secondary)]">
                      {chiefBusy
                        ? liveStatusByBot[chiefBot.id] || "思考中..."
                        : chiefBot.last_preview || "点击进入主对话"}
                    </div>
                  </div>
                </button>
                <button
                  type="button"
                  onClick={() => onEditBot(chiefBot)}
                  className="absolute right-2 top-2 rounded-lg p-1 text-[var(--text-muted)] opacity-0 transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)] group-hover:opacity-100"
                  title="编辑 Piro-bot 名称、头像与人设"
                >
                  <Pencil className="h-3 w-3" />
                </button>
              </div>
            )}
          </div>
        )}

        {/* 2. Home Dashboard & 3. Background Tasks / Workers */}
        <div className="space-y-1">
          {sidebarCollapsed ? (
            <>
              <button
                type="button"
                onClick={onSelectHome}
                className={`mx-auto flex h-11 w-11 items-center justify-center rounded-xl transition ${
                  activeView === "home"
                    ? "bg-[var(--accent-soft)] text-[var(--accent-text)] ring-1 ring-[var(--accent-primary)]/40"
                    : "text-[var(--text-muted)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                }`}
                title="主页工作台"
              >
                <Home className="h-4 w-4" />
              </button>
              <button
                type="button"
                onClick={onSelectTasks}
                className={`relative mx-auto flex h-11 w-11 items-center justify-center rounded-xl transition ${
                  activeView === "tasks"
                    ? "bg-[var(--accent-soft)] text-[var(--accent-text)] ring-1 ring-[var(--accent-primary)]/40"
                    : "text-[var(--text-muted)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                }`}
                title="后台任务 / Worker 面板"
              >
                <Cpu className="h-4 w-4" />
                {activeTasksBadgeCount > 0 && (
                  <span className="absolute right-1.5 top-1.5 h-2 w-2 rounded-full bg-[var(--accent-primary)] ring-2 ring-[var(--bg-sidebar)]" />
                )}
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                onClick={onSelectHome}
                className={`flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-xs font-medium transition ${
                  activeView === "home"
                    ? "bg-[var(--accent-soft)] text-[var(--text-primary)] ring-1 ring-[var(--accent-primary)]/35"
                    : "text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                }`}
              >
                <Home className={`h-4 w-4 shrink-0 ${activeView === "home" ? "text-[var(--accent-text)]" : ""}`} />
                <span className="flex-1 text-left">主页工作台</span>
              </button>

              <button
                type="button"
                onClick={onSelectTasks}
                className={`flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-xs font-medium transition ${
                  activeView === "tasks"
                    ? "bg-[var(--accent-soft)] text-[var(--text-primary)] ring-1 ring-[var(--accent-primary)]/35"
                    : "text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                }`}
              >
                <Cpu className={`h-4 w-4 shrink-0 ${activeView === "tasks" ? "text-[var(--accent-text)]" : ""}`} />
                <span className="flex-1 text-left">后台任务 / Worker</span>
                {activeTasksBadgeCount > 0 && (
                  <span className="rounded-full bg-[var(--accent-primary)]/20 px-1.5 py-0.5 text-[10px] font-semibold text-[var(--accent-text)]">
                    {activeTasksBadgeCount}
                  </span>
                )}
              </button>
            </>
          )}
        </div>

        {/* Legacy Bot Archive Drawer */}
        {!sidebarCollapsed && legacyBots.length > 0 && (
          <div className="mt-5 border-t border-[var(--border-subtle)] pt-3">
            <button
              type="button"
              onClick={() => setLegacyOpen((v) => !v)}
              className="flex w-full items-center gap-1.5 rounded-lg px-2 py-1 text-[11px] text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
            >
              {legacyOpen ? (
                <ChevronDown className="h-3.5 w-3.5 shrink-0" />
              ) : (
                <ChevronRight className="h-3.5 w-3.5 shrink-0" />
              )}
              <Archive className="h-3 w-3 shrink-0" />
              <span className="flex-1 text-left">历史分身存档 ({legacyBots.length})</span>
            </button>
            {legacyOpen && (
              <div className="mt-1.5 space-y-1">
                {legacyBots.map((bot) => {
                  const isActive = activeView === "chat" && activeBotId === bot.id;
                  return (
                    <div
                      key={bot.id}
                      className={`group flex items-center gap-2 rounded-xl px-2 py-1.5 transition ${
                        isActive
                          ? "bg-[var(--accent-soft)] text-[var(--text-primary)]"
                          : "text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                      }`}
                    >
                      <button
                        type="button"
                        onClick={() => onSelectBot(bot.id)}
                        className="flex min-w-0 flex-1 items-center gap-2 text-left"
                      >
                        <BotAvatar
                          conn={conn}
                          shape={bot.avatar_shape}
                          color={bot.avatar_color}
                          artifactId={bot.avatar_artifact_id}
                          size={26}
                          name={bot.name}
                        />
                        <span className="truncate text-xs">{bot.name}</span>
                      </button>
                      <button
                        type="button"
                        onClick={() => onEditBot(bot)}
                        className="rounded p-1 text-[var(--text-muted)] opacity-0 transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)] group-hover:opacity-100"
                        title="管理此历史分身（可删除）"
                      >
                        <Pencil className="h-3 w-3" />
                      </button>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        )}
      </div>

      {/* Compact Workspace Folder Bar */}
      {workspacePath && (
        <div className="px-2.5 pb-1.5">
          <button
            type="button"
            disabled={switchingWorkspace}
            onClick={() => {
              if (canSwitchWorkspace && onPickAndSwitchWorkspace) {
                onPickAndSwitchWorkspace();
              } else {
                onOpenWorkspaceSettings?.();
              }
            }}
            title={`当前工作文件夹：${workspacePath}${canSwitchWorkspace ? "\n点击切换文件夹" : ""}`}
            className={`flex w-full items-center gap-2 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] text-[11px] text-[var(--text-secondary)] transition hover:border-[var(--border-strong)] hover:text-[var(--text-primary)] disabled:opacity-50 ${
              sidebarCollapsed ? "mx-auto h-9 w-11 justify-center px-0" : "px-2.5 py-1.5"
            }`}
          >
            <FolderOpen className="h-3.5 w-3.5 shrink-0 text-[var(--accent-text)]" />
            {!sidebarCollapsed && (
              <span className="min-w-0 flex-1 truncate text-left">
                {workspacePath.replace(/[\\/]+$/, "").split(/[\\/]/).pop() || workspacePath}
              </span>
            )}
          </button>
        </div>
      )}

      {/* Bottom User Profile, Theme Toggle, MCP & Settings Footer */}
      <div className="border-t border-[var(--border-subtle)] p-2.5">
        {sidebarCollapsed ? (
          <div className="flex flex-col items-center gap-2">
            <button
              type="button"
              onClick={() => onOpenSettings("profile")}
              title={`${userProfile.name} · 更换头像与资料`}
            >
              <UserAvatar
                conn={conn}
                name={userProfile.name}
                color={userProfile.avatar_color}
                artifactId={userProfile.avatar_artifact_id}
                size={34}
              />
            </button>
            <button
              type="button"
              onClick={onCycleTheme}
              className="rounded-lg p-1.5 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
              title={`切换外观主题（当前：${THEME_LABELS[themePreference]}）`}
            >
              <ThemeIcon pref={themePreference} />
            </button>
            <button
              type="button"
              onClick={() => onOpenSettings("mcp")}
              className="rounded-lg p-1.5 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
              title="MCP / 连接器设置"
            >
              <Plug className="h-4 w-4" />
            </button>
            <button
              type="button"
              onClick={() => onOpenSettings("models")}
              className="rounded-lg p-1.5 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
              title="模型与权限设置"
            >
              <Settings2 className="h-4 w-4" />
            </button>
          </div>
        ) : (
          <div className="flex items-center justify-between gap-0.5">
            <button
              type="button"
              onClick={() => onOpenSettings("profile")}
              className="flex min-w-0 flex-1 items-center gap-2 rounded-xl px-1.5 py-1 text-left transition hover:bg-[var(--bg-surface-hover)]"
              title="点击更换头像或昵称"
            >
              <UserAvatar
                conn={conn}
                name={userProfile.name}
                color={userProfile.avatar_color}
                artifactId={userProfile.avatar_artifact_id}
                size={30}
              />
              <div className="min-w-0 flex-1">
                <div className="truncate text-xs font-semibold text-[var(--text-primary)]">
                  {userProfile.name}
                </div>
                <div className="truncate text-[10px] text-[var(--text-muted)]">
                  头像 / 资料
                </div>
              </div>
            </button>
            <button
              type="button"
              onClick={onCycleTheme}
              className="rounded-lg p-1.5 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
              title={`切换外观主题（当前：${THEME_LABELS[themePreference]}）`}
            >
              <ThemeIcon pref={themePreference} />
            </button>
            <button
              type="button"
              onClick={() => onOpenSettings("mcp")}
              className="rounded-lg p-1.5 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
              title="MCP / 连接器设置"
            >
              <Plug className="h-4 w-4" />
            </button>
            <button
              type="button"
              onClick={() => onOpenSettings("models")}
              className="rounded-lg p-1.5 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
              title="模型与权限设置"
            >
              <Settings2 className="h-4 w-4" />
            </button>
          </div>
        )}
      </div>
    </aside>
  );
}
