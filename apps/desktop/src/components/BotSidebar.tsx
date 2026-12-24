"use client";

import React, { useState } from "react";
import {
  Archive,
  BarChart3,
  ChevronDown,
  ChevronRight,
  Cpu,
  Home,
  PanelLeftClose,
  PanelLeftOpen,
  Pencil,
  Plug,
  Settings2,
} from "lucide-react";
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
  onSelectHome: () => void;
  onSelectTasks: () => void;
  onSelectBot: (botId: string) => void;
  onEditBot: (bot: BotProfile) => void;
  onOpenSettings: (tab: "models" | "mcp" | "feeds" | "profile") => void;
}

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
      className={`flex h-full shrink-0 flex-col border-r transition-all duration-200 ${
        sidebarCollapsed ? "w-[74px]" : "w-64"
      }`}
      style={{
        backgroundColor: "var(--bg-sidebar)",
        borderColor: "var(--border-subtle)",
      }}
    >
      {/* Sidebar Top Controls */}
      <div
        className={`flex h-14 shrink-0 items-center border-b px-3 ${
          sidebarCollapsed ? "justify-center" : "justify-between gap-2"
        }`}
        style={{ borderColor: "var(--border-subtle)" }}
      >
        {!sidebarCollapsed && (
          <div className="min-w-0">
            <div className="truncate text-sm font-semibold tracking-tight" style={{ color: "var(--text-heading)" }}>
              {chiefBot?.name || "Piro Bot"}
            </div>
            <div className="truncate text-[10.5px]" style={{ color: "var(--text-muted)" }}>Router · Worker Hub</div>
          </div>
        )}
        <button
          type="button"
          onClick={onToggleCollapse}
          className="rounded-full p-1.5 text-[#8ea1b5] transition hover:bg-white/[0.06] hover:text-white"
          title={sidebarCollapsed ? "展开侧边栏" : "折叠侧边栏"}
        >
          {sidebarCollapsed ? (
            <PanelLeftOpen className="h-4 w-4" />
          ) : (
            <PanelLeftClose className="h-4 w-4" />
          )}
        </button>
      </div>

      {/* Streamlined Route-2 Single-Bot Navigation: Home + Piro-bot Chat + Background Tasks/Workers */}
      <div className="min-h-0 flex-1 overflow-y-auto px-2.5 py-3">
        {/* 1. Primary Piro-bot Hero Card */}
        {chiefBot && (
          <div className="mb-3">
            {sidebarCollapsed ? (
              <button
                type="button"
                onClick={() => onSelectBot(chiefBot.id)}
                className={`relative mx-auto flex h-12 w-12 items-center justify-center rounded-2xl transition ${
                  isChiefActive
                    ? "bg-[#2b5278]/75 ring-1 ring-[#6ab2f2]/60"
                    : "bg-[#1b2735] hover:bg-[#223244]"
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
                  <span className="absolute right-1 top-1 h-2.5 w-2.5 animate-pulse rounded-full bg-[#6ab2f2] ring-2 ring-[#141e28]" />
                ) : chiefUnread > 0 ? (
                  <span className="absolute right-1 top-1 h-2.5 w-2.5 rounded-full bg-rose-500 ring-2 ring-[#141e28]" />
                ) : null}
              </button>
            ) : (
              <div
                className={`group relative rounded-2xl border p-3 transition ${
                  isChiefActive
                    ? "border-[#5288c1] bg-[#223447] shadow-md"
                    : "border-[#22303c] bg-[#1a2634] hover:border-[#354c61] hover:bg-[#1f2d3d]"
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
                    size={46}
                    pinned
                    name={chiefBot.name}
                  />
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5">
                      <span className="truncate text-[14px] font-semibold text-white">
                        {chiefBot.name}
                      </span>
                      {chiefBusy ? (
                        <span className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-[#6ab2f2]" />
                      ) : chiefUnread > 0 ? (
                        <span className="flex h-4 min-w-4 items-center justify-center rounded-full bg-rose-500 px-1 text-[10px] font-bold text-white">
                          {chiefUnread}
                        </span>
                      ) : null}
                    </div>
                    <div className="mt-0.5 truncate text-[11px] text-[#8ea1b5]">
                      {chiefBusy
                        ? liveStatusByBot[chiefBot.id] || "思考中..."
                        : chiefBot.last_preview || "点击进入主对话"}
                    </div>
                  </div>
                </button>
                <button
                  type="button"
                  onClick={() => onEditBot(chiefBot)}
                  className="absolute right-2 top-2 rounded-lg p-1 text-[#8ea1b5] opacity-0 transition hover:bg-white/[0.1] hover:text-white group-hover:opacity-100"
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
                    ? "bg-[#2b5278] text-white"
                    : "text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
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
                    ? "bg-[#2b5278] text-white"
                    : "text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
                }`}
                title="后台任务 / Worker 面板"
              >
                <Cpu className="h-4 w-4" />
                {activeTasksBadgeCount > 0 && (
                  <span className="absolute right-1.5 top-1.5 h-2 w-2 rounded-full bg-[#6ab2f2] ring-2 ring-[#141e28]" />
                )}
              </button>
              <button
                type="button"
                onClick={() => {
                  if (typeof window !== "undefined" && window.paDesktop?.openEvalWorkbench) {
                    void window.paDesktop.openEvalWorkbench();
                  } else if (typeof window !== "undefined") {
                    window.open("http://127.0.0.1:8787", "_blank", "noopener,noreferrer");
                  }
                }}
                className="mx-auto flex h-11 w-11 items-center justify-center rounded-xl text-[#8ea1b5] transition hover:bg-white/[0.06] hover:text-white"
                title="用量统计与 Eval 评测中心（启动网页）"
              >
                <BarChart3 className="h-4 w-4" />
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                onClick={onSelectHome}
                className={`flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-xs font-medium transition ${
                  activeView === "home"
                    ? "bg-[#2b5278]/65 text-white ring-1 ring-[#5288c1]/50"
                    : "text-[#9ec4e6] hover:bg-white/[0.05] hover:text-white"
                }`}
              >
                <Home className="h-4 w-4 shrink-0" />
                <span className="flex-1 text-left">主页工作台</span>
              </button>

              <button
                type="button"
                onClick={onSelectTasks}
                className={`flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-xs font-medium transition ${
                  activeView === "tasks"
                    ? "bg-[#2b5278]/65 text-white ring-1 ring-[#5288c1]/50"
                    : "text-[#9ec4e6] hover:bg-white/[0.05] hover:text-white"
                }`}
              >
                <Cpu className="h-4 w-4 shrink-0" />
                <span className="flex-1 text-left">后台任务 / Worker</span>
                {activeTasksBadgeCount > 0 && (
                  <span className="rounded-full bg-[#5288c1]/30 px-1.5 py-0.5 text-[10px] font-semibold text-[#7cc2ff]">
                    {activeTasksBadgeCount}
                  </span>
                )}
              </button>

              <button
                type="button"
                onClick={() => {
                  if (typeof window !== "undefined" && window.paDesktop?.openEvalWorkbench) {
                    void window.paDesktop.openEvalWorkbench();
                  } else if (typeof window !== "undefined") {
                    window.open("http://127.0.0.1:8787", "_blank", "noopener,noreferrer");
                  }
                }}
                className="flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-xs font-medium text-[#9ec4e6] transition hover:bg-white/[0.05] hover:text-white"
                title="自动启动本地 Eval 评测与用量统计网页"
              >
                <BarChart3 className="h-4 w-4 shrink-0" />
                <span className="flex-1 text-left">用量与 Eval 中心</span>
              </button>
            </>
          )}
        </div>

        {/* Non-destructive Legacy Bot Archive Drawer (only shown if existing bots.json still has older secondary bots) */}
        {!sidebarCollapsed && legacyBots.length > 0 && (
          <div className="mt-5 border-t border-[#22303c]/80 pt-3">
            <button
              type="button"
              onClick={() => setLegacyOpen((v) => !v)}
              className="flex w-full items-center gap-1.5 rounded-lg px-2 py-1 text-[11px] text-[#6c7f92] transition hover:bg-white/[0.04] hover:text-[#9ec4e6]"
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
                          ? "bg-[#2b5278]/50 text-white"
                          : "text-[#8ea1b5] hover:bg-white/[0.04] hover:text-slate-200"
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
                        className="rounded p-1 text-[#6c7f92] opacity-0 transition hover:bg-white/[0.08] hover:text-white group-hover:opacity-100"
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

      {/* Bottom User Profile, MCP Connectors & Settings Footer */}
      <div className="border-t border-[#22303c] p-2.5">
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
              onClick={() => onOpenSettings("mcp")}
              className="rounded-lg p-1.5 text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
              title="MCP / 连接器设置"
            >
              <Plug className="h-4 w-4" />
            </button>
            <button
              type="button"
              onClick={() => onOpenSettings("models")}
              className="rounded-lg p-1.5 text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
              title="模型与权限设置"
            >
              <Settings2 className="h-4 w-4" />
            </button>
          </div>
        ) : (
          <div className="flex items-center justify-between gap-1">
            <button
              type="button"
              onClick={() => onOpenSettings("profile")}
              className="flex min-w-0 flex-1 items-center gap-2.5 rounded-xl px-1.5 py-1 text-left transition hover:bg-white/[0.05]"
              title="点击更换头像或昵称"
            >
              <UserAvatar
                conn={conn}
                name={userProfile.name}
                color={userProfile.avatar_color}
                artifactId={userProfile.avatar_artifact_id}
                size={32}
              />
              <div className="min-w-0 flex-1">
                <div className="truncate text-xs font-semibold text-white">
                  {userProfile.name}
                </div>
                <div className="truncate text-[10.5px] text-[#6c7f92]">
                  更换头像 / 资料
                </div>
              </div>
            </button>
            <button
              type="button"
              onClick={() => onOpenSettings("mcp")}
              className="rounded-xl p-2 text-[#8ea1b5] transition hover:bg-white/[0.06] hover:text-white"
              title="MCP / 连接器设置"
            >
              <Plug className="h-4 w-4" />
            </button>
            <button
              type="button"
              onClick={() => onOpenSettings("models")}
              className="rounded-xl p-2 text-[#8ea1b5] transition hover:bg-white/[0.06] hover:text-white"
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
