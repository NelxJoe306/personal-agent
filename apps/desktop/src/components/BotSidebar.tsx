"use client";

import React from "react";
import {
  Home,
  PanelLeftClose,
  PanelLeftOpen,
  Pencil,
  Plus,
  Search,
  Settings2,
} from "lucide-react";
import type { BotProfile, ConnectionInfo, UserProfile } from "@/lib/types";
import { BotAvatar, UserAvatar } from "./BotAvatar";

interface BotSidebarProps {
  conn: ConnectionInfo;
  sidebarCollapsed: boolean;
  onToggleCollapse: () => void;
  botSearchOpen: boolean;
  onToggleSearch: () => void;
  botSearchQuery: string;
  onSearchQueryChange: (q: string) => void;
  activeBotId: string | null;
  pinnedBot: BotProfile | null;
  showPinnedHero: boolean;
  filteredOtherBots: BotProfile[];
  busyByBot: Record<string, boolean>;
  unreadByBot: Record<string, number>;
  liveStatusByBot: Record<string, string>;
  userProfile: UserProfile;
  onSelectHome: () => void;
  onSelectBot: (botId: string) => void;
  onCreateBot: () => void;
  onEditBot: (bot: BotProfile) => void;
  onOpenSettings: (tab: "models" | "mcp" | "profile") => void;
}

export function BotSidebar({
  conn,
  sidebarCollapsed,
  onToggleCollapse,
  botSearchOpen,
  onToggleSearch,
  botSearchQuery,
  onSearchQueryChange,
  activeBotId,
  pinnedBot,
  showPinnedHero,
  filteredOtherBots,
  busyByBot,
  unreadByBot,
  liveStatusByBot,
  userProfile,
  onSelectHome,
  onSelectBot,
  onCreateBot,
  onEditBot,
  onOpenSettings,
}: BotSidebarProps) {
  return (
    <aside
      className={`flex h-full shrink-0 flex-col border-r border-[#22303c] bg-[#141e28] transition-all duration-200 ${
        sidebarCollapsed ? "w-[74px]" : "w-64"
      }`}
    >
      {/* Sidebar Top Controls */}
      <div
        className={`flex h-14 shrink-0 items-center border-b border-[#22303c] px-2.5 ${
          sidebarCollapsed ? "justify-center" : "justify-between gap-1"
        }`}
      >
        {!sidebarCollapsed && (
          <button
            type="button"
            onClick={onSelectHome}
            className={`inline-flex items-center gap-1.5 rounded-xl px-2.5 py-1.5 text-xs font-semibold transition ${
              activeBotId === null
                ? "bg-[#2b5278]/50 text-white"
                : "text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
            }`}
            title="回到主页工作台"
          >
            <Home className="h-4 w-4" />
            <span>主页</span>
          </button>
        )}

        <div className="flex items-center gap-1">
          {!sidebarCollapsed && (
            <>
              <button
                type="button"
                onClick={onToggleSearch}
                className={`rounded-full p-1.5 transition ${
                  botSearchOpen
                    ? "bg-[#2b5278] text-white"
                    : "text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
                }`}
                title="搜索 Bot (Ctrl+K)"
              >
                <Search className="h-4 w-4" />
              </button>
              <button
                type="button"
                onClick={onCreateBot}
                className="rounded-full p-1.5 text-[#8ea1b5] transition hover:bg-white/[0.06] hover:text-white"
                title="新建 Bot"
              >
                <Plus className="h-4 w-4" />
              </button>
            </>
          )}
          <button
            type="button"
            onClick={onToggleCollapse}
            className="rounded-full p-1.5 text-[#8ea1b5] transition hover:bg-white/[0.06] hover:text-white"
            title={sidebarCollapsed ? "展开 Bot 侧边栏" : "折叠 Bot 侧边栏"}
          >
            {sidebarCollapsed ? (
              <PanelLeftOpen className="h-4 w-4" />
            ) : (
              <PanelLeftClose className="h-4 w-4" />
            )}
          </button>
        </div>
      </div>

      {/* Optional Search Box */}
      {!sidebarCollapsed && botSearchOpen && (
        <div className="border-b border-[#22303c] px-3 py-2">
          <input
            autoFocus
            value={botSearchQuery}
            onChange={(e) => onSearchQueryChange(e.target.value)}
            placeholder="搜索 Bot 名字或定位..."
            className="w-full rounded-lg border border-[#22303c] bg-[#0e1621] px-2.5 py-1.5 text-xs text-white placeholder-[#6c7f92] outline-none focus:border-[#5288c1]"
          />
        </div>
      )}

      {/* Bot List Body */}
      <div className="min-h-0 flex-1 overflow-y-auto px-2 py-3">
        {sidebarCollapsed && (
          <button
            type="button"
            onClick={onSelectHome}
            className={`mx-auto mb-3 flex h-10 w-10 items-center justify-center rounded-xl transition ${
              activeBotId === null
                ? "bg-[#2b5278] text-white"
                : "text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
            }`}
            title="主页"
          >
            <Home className="h-4 w-4" />
          </button>
        )}

        {/* Pinned Hero Bot Card */}
        {showPinnedHero && pinnedBot && (
          <div className="mb-3">
            {sidebarCollapsed ? (
              <button
                type="button"
                onClick={() => onSelectBot(pinnedBot.id)}
                className={`relative mx-auto flex h-12 w-12 items-center justify-center rounded-2xl transition ${
                  activeBotId === pinnedBot.id
                    ? "bg-[#2b5278]/70 ring-1 ring-[#6ab2f2]/60"
                    : "bg-[#1b2735] hover:bg-[#223244]"
                }`}
                title={pinnedBot.name}
              >
                <BotAvatar
                  conn={conn}
                  shape={pinnedBot.avatar_shape}
                  color={pinnedBot.avatar_color}
                  artifactId={pinnedBot.avatar_artifact_id}
                  size={38}
                  pinned
                  name={pinnedBot.name}
                />
                {busyByBot[pinnedBot.id] ? (
                  <span className="absolute right-1 top-1 h-2.5 w-2.5 animate-pulse rounded-full bg-[#6ab2f2] ring-2 ring-[#141e28]" />
                ) : (unreadByBot[pinnedBot.id] || 0) > 0 ? (
                  <span className="absolute right-1 top-1 h-2.5 w-2.5 rounded-full bg-rose-500 ring-2 ring-[#141e28]" />
                ) : null}
              </button>
            ) : (
              <div
                className={`group relative mx-auto flex w-36 flex-col items-center rounded-2xl border p-3 transition ${
                  activeBotId === pinnedBot.id
                    ? "border-[#5288c1] bg-[#223447] shadow-md"
                    : "border-[#22303c] bg-[#1a2634] hover:border-[#354c61] hover:bg-[#1f2d3d]"
                }`}
              >
                <button
                  type="button"
                  onClick={() => onSelectBot(pinnedBot.id)}
                  className="flex w-full flex-col items-center"
                >
                  <BotAvatar
                    conn={conn}
                    shape={pinnedBot.avatar_shape}
                    color={pinnedBot.avatar_color}
                    artifactId={pinnedBot.avatar_artifact_id}
                    size={56}
                    pinned
                    name={pinnedBot.name}
                  />
                  <span className="mt-1.5 flex items-center gap-1 truncate text-xs font-semibold text-white">
                    {busyByBot[pinnedBot.id] && (
                      <span className="h-2 w-2 animate-pulse rounded-full bg-[#6ab2f2]" />
                    )}
                    {pinnedBot.name}
                  </span>
                </button>
                <button
                  type="button"
                  onClick={() => onEditBot(pinnedBot)}
                  className="absolute right-1.5 top-1.5 rounded-lg p-1 text-[#8ea1b5] opacity-0 transition hover:bg-white/[0.1] hover:text-white group-hover:opacity-100"
                  title="编辑置顶 Bot"
                >
                  <Pencil className="h-3 w-3" />
                </button>
              </div>
            )}
          </div>
        )}

        {/* Regular Bots Contact List */}
        <div className="space-y-1">
          {filteredOtherBots.map((bot) => {
            const isActive = activeBotId === bot.id;
            const unread = unreadByBot[bot.id] || 0;
            const isBotBusy = Boolean(busyByBot[bot.id]);
            if (sidebarCollapsed) {
              return (
                <button
                  key={bot.id}
                  type="button"
                  onClick={() => onSelectBot(bot.id)}
                  className={`relative mx-auto flex h-12 w-12 items-center justify-center rounded-2xl transition ${
                    isActive
                      ? "bg-[#2b5278]/70 ring-1 ring-[#6ab2f2]/60"
                      : "hover:bg-white/[0.06]"
                  }`}
                  title={`${bot.name}${bot.tagline ? ` · ${bot.tagline}` : ""}`}
                >
                  <BotAvatar
                    conn={conn}
                    shape={bot.avatar_shape}
                    color={bot.avatar_color}
                    artifactId={bot.avatar_artifact_id}
                    size={36}
                    name={bot.name}
                  />
                  {isBotBusy ? (
                    <span className="absolute right-1 top-1 h-2.5 w-2.5 animate-pulse rounded-full bg-[#6ab2f2] ring-2 ring-[#141e28]" />
                  ) : unread > 0 ? (
                    <span className="absolute right-1 top-1 h-2.5 w-2.5 rounded-full bg-emerald-400 ring-2 ring-[#141e28]" />
                  ) : null}
                </button>
              );
            }

            return (
              <div
                key={bot.id}
                className={`group flex items-center gap-2.5 rounded-2xl px-2.5 py-2 transition ${
                  isActive
                    ? "bg-[#2b5278]/65 text-white ring-1 ring-[#5288c1]/50"
                    : "text-slate-200 hover:bg-white/[0.05]"
                }`}
              >
                <button
                  type="button"
                  onClick={() => onSelectBot(bot.id)}
                  className="flex min-w-0 flex-1 items-center gap-2.5 text-left"
                >
                  <BotAvatar
                    conn={conn}
                    shape={bot.avatar_shape}
                    color={bot.avatar_color}
                    artifactId={bot.avatar_artifact_id}
                    size={38}
                    name={bot.name}
                  />
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center justify-between gap-1">
                      <span className="truncate text-[13.5px] font-semibold text-white">
                        {bot.name}
                      </span>
                      {isBotBusy ? (
                        <span className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-[#6ab2f2]" />
                      ) : unread > 0 ? (
                        <span className="flex h-4 min-w-4 items-center justify-center rounded-full bg-emerald-500 px-1 text-[10px] font-bold text-slate-950">
                          {unread}
                        </span>
                      ) : null}
                    </div>
                    <div className="mt-0.5 truncate text-[11.5px] text-[#8ea1b5]">
                      {isBotBusy
                        ? liveStatusByBot[bot.id] || "思考中..."
                        : bot.last_preview || bot.tagline || "点击开始聊天"}
                    </div>
                  </div>
                </button>
                <button
                  type="button"
                  onClick={() => onEditBot(bot)}
                  className="rounded-lg p-1 text-[#8ea1b5] opacity-0 transition hover:bg-white/[0.1] hover:text-white group-hover:opacity-100"
                  title="编辑 Bot"
                >
                  <Pencil className="h-3.5 w-3.5" />
                </button>
              </div>
            );
          })}
        </div>
      </div>

      {/* Bottom User Profile & Settings Footer */}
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
              onClick={() => onOpenSettings("models")}
              className="rounded-lg p-1.5 text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
              title="模型与权限设置"
            >
              <Settings2 className="h-4 w-4" />
            </button>
          </div>
        ) : (
          <div className="flex items-center justify-between gap-2">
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
