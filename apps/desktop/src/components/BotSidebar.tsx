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
          className="pa-icon-btn rounded-full p-1.5"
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
                className={`relative mx-auto flex h-12 w-12 items-center justify-center rounded-2xl ${
                  isChiefActive ? "pa-chief-card-active" : "pa-chief-card"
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
                className={`group relative rounded-2xl p-3 ${
                  isChiefActive ? "pa-chief-card-active" : "pa-chief-card"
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
                      <span
                        className="truncate text-[14px] font-semibold"
                        style={{ color: "var(--text-heading)" }}
                      >
                        {chiefBot.name}
                      </span>
                      {chiefBusy ? (
                        <span className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-sky-500" />
                      ) : chiefUnread > 0 ? (
                        <span className="flex h-4 min-w-4 items-center justify-center rounded-full bg-rose-500 px-1 text-[10px] font-bold text-white">
                          {chiefUnread}
                        </span>
                      ) : null}
                    </div>
                    <div className="mt-0.5 truncate text-[11px]" style={{ color: "var(--text-muted)" }}>
                      {chiefBusy
                        ? liveStatusByBot[chiefBot.id] || "思考中..."
                        : chiefBot.last_preview || "点击进入主对话"}
                    </div>
                  </div>
                </button>
                <button
                  type="button"
                  onClick={() => onEditBot(chiefBot)}
                  className="pa-icon-btn absolute right-2 top-2 rounded-lg p-1 opacity-0 group-hover:opacity-100"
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
                className={`mx-auto flex h-11 w-11 items-center justify-center rounded-xl ${
                  activeView === "home" ? "pa-nav-item-active" : "pa-nav-item"
                }`}
                title="主页工作台"
              >
                <Home className="h-4 w-4" />
              </button>
              <button
                type="button"
                onClick={onSelectTasks}
                className={`relative mx-auto flex h-11 w-11 items-center justify-center rounded-xl ${
                  activeView === "tasks" ? "pa-nav-item-active" : "pa-nav-item"
                }`}
                title="后台任务 / Worker 面板"
              >
                <Cpu className="h-4 w-4" />
                {activeTasksBadgeCount > 0 && (
                  <span className="absolute right-1.5 top-1.5 h-2 w-2 rounded-full bg-blue-500" />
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
                className="pa-nav-item mx-auto flex h-11 w-11 items-center justify-center rounded-xl"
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
                className={`flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-[13px] font-medium ${
                  activeView === "home" ? "pa-nav-item-active" : "pa-nav-item"
                }`}
              >
                <Home className="h-4 w-4 shrink-0" />
                <span className="flex-1 text-left">主页工作台</span>
              </button>

              <button
                type="button"
                onClick={onSelectTasks}
                className={`flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-[13px] font-medium ${
                  activeView === "tasks" ? "pa-nav-item-active" : "pa-nav-item"
                }`}
              >
                <Cpu className="h-4 w-4 shrink-0" />
                <span className="flex-1 text-left">后台任务 / Worker</span>
                {activeTasksBadgeCount > 0 && (
                  <span className="pa-badge-mode rounded-full px-1.5 py-0.5 text-[10px] font-semibold">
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
                className="pa-nav-item flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-[13px] font-medium"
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
          <div className="mt-5 border-t pt-3" style={{ borderColor: "var(--border-subtle)" }}>
            <button
              type="button"
              onClick={() => setLegacyOpen((v) => !v)}
              className="pa-nav-item flex w-full items-center gap-1.5 rounded-lg px-2 py-1 text-[11.5px]"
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
                      className={`group flex items-center gap-2 rounded-xl px-2 py-1.5 ${
                        isActive ? "pa-nav-item-active" : "pa-nav-item"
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
                        className="pa-icon-btn rounded p-1 opacity-0 group-hover:opacity-100"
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
      <div className="border-t p-2.5" style={{ borderColor: "var(--border-subtle)" }}>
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
              className="pa-icon-btn rounded-lg p-1.5"
              title="MCP / 连接器设置"
            >
              <Plug className="h-4 w-4" />
            </button>
            <button
              type="button"
              onClick={() => onOpenSettings("models")}
              className="pa-icon-btn rounded-lg p-1.5"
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
              className="pa-nav-item flex min-w-0 flex-1 items-center gap-2.5 rounded-xl px-1.5 py-1 text-left"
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
                <div
                  className="truncate text-xs font-semibold"
                  style={{ color: "var(--text-heading)" }}
                >
                  {userProfile.name}
                </div>
                <div className="truncate text-[10.5px]" style={{ color: "var(--text-muted)" }}>
                  更换头像 / 资料
                </div>
              </div>
            </button>
            <button
              type="button"
              onClick={() => onOpenSettings("mcp")}
              className="pa-icon-btn rounded-xl p-2"
              title="MCP / 连接器设置"
            >
              <Plug className="h-4 w-4" />
            </button>
            <button
              type="button"
              onClick={() => onOpenSettings("models")}
              className="pa-icon-btn rounded-xl p-2"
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
