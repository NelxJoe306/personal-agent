"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowDown,
  Bot,
  Copy,
  Loader2,
  Pencil,
  Quote,
  RotateCcw,
  Search,
  Settings2,
  Sparkles,
  Upload,
  X,
} from "lucide-react";
import {
  abortChat,
  activateBot,
  attachFile,
  createBot,
  deleteBot,
  fetchHome,
  fetchStatus,
  fetchVoiceConfig,
  fetchWeather,
  listBackgroundTasks,
  listBots,
  listFiles,
  listModels,
  markInboxRead,
  resetBot,
  resolveApproval,
  resumeBackgroundTask,
  revokeFile,
  saveVoiceConfig,
  selectModel,
  sendChatMessage,
  setNetworkSettings,
  setPermissionMode,
  subscribeGlobalEvents,
  syncMailNow,
  triggerLifecycleWakeup,
  updateBot,
  updateUserProfile,
  updateWeatherCities,
  uploadAvatar,
  uploadFile,
} from "@/lib/api";
import {
  formatUserMessagePayload,
  friendlyToolStatus,
  storedMessagesToTurns,
} from "@/lib/chatHistory";
import { findMatchingTurnIds } from "@/lib/chatSearch";
import { fileToBase64 } from "@/lib/files";
import { requestDeviceLocation } from "@/lib/location";
import {
  applyPreferencesToDocument,
  DEFAULT_PREFERENCES,
  loadPreferences,
  nextThemePreference,
  savePreferences,
  type DesktopPreferences,
  type ThemePreference,
} from "@/lib/preferences";
import type { SlashCommandItem } from "@/lib/slashCommands";
import { extractArtifactIds, isLoopbackHttpUrl } from "@/lib/sse";
import { applyWorkerEvent, formatWorkerLiveStatus } from "@/lib/workerEvents";
import type {
  ApprovalPayload,
  AttachedFile,
  BackgroundTaskSummary,
  BotProfile,
  ChatTurn,
  ConnectionInfo,
  HomeDashboardData,
  ModelsResponse,
  PendingAttachment,
  ServerStatus,
  TurnTelemetry,
  UserAttachmentRef,
  UserProfile,
  VoiceConfigResponse,
  WorkerActivityItem,
  WorkspaceInfoResult,
} from "@/lib/types";
import { BotAvatar } from "./BotAvatar";
import { BotEditorModal } from "./BotEditorModal";
import { type ActiveSidebarView, BotSidebar } from "./BotSidebar";
import { ChatComposer } from "./ChatComposer";
import { ChatHeaderQuickSwitchers } from "./ChatHeaderQuickSwitchers";
import { ChatSearchBar } from "./ChatSearchBar";
import { CommandPalette } from "./CommandPalette";
import { ConfirmDialog } from "./ConfirmDialog";
import { HomeDashboard } from "./HomeDashboard";
import { MessageTurn } from "./MessageTurn";
import { OnboardingWizard } from "./OnboardingWizard";
import { SettingsModal, type SettingsTabId } from "./SettingsModal";
import { TasksPanel } from "./TasksPanel";
import { ToastStack, type ToastMessage, type ToastTone } from "./ToastStack";

const STORAGE_KEY = "pa_desktop_connection_v1";
const MAX_UPLOAD_BYTES = 10 * 1024 * 1024;

export function ChatWorkspace() {
  const [conn, setConn] = useState<ConnectionInfo | null>(null);
  const [connUrlInput, setConnUrlInput] = useState("http://127.0.0.1:8765");
  const [connTokenInput, setConnTokenInput] = useState("");
  const [connError, setConnError] = useState("");

  const [status, setStatus] = useState<ServerStatus | null>(null);
  const [models, setModels] = useState<ModelsResponse | null>(null);
  const [attachedFiles, setAttachedFiles] = useState<AttachedFile[]>([]);

  // Single-Bot Route-2 navigation state ("home" | "chat" | "tasks")
  const [bots, setBots] = useState<BotProfile[]>([]);
  const [userProfile, setUserProfile] = useState<UserProfile>({
    name: "你",
    avatar_artifact_id: "",
    avatar_color: "#2b5278",
  });
  const [activeView, setActiveView] = useState<ActiveSidebarView>("home");
  const [activeBotId, setActiveBotId] = useState<string | null>(null);
  const [unreadByBot, setUnreadByBot] = useState<Record<string, number>>({});
  const [homeData, setHomeData] = useState<HomeDashboardData | null>(null);
  const [homeLoading, setHomeLoading] = useState(false);
  const [bgTasks, setBgTasks] = useState<BackgroundTaskSummary[]>([]);
  const [bgTasksLoading, setBgTasksLoading] = useState(false);
  const [bgTasksBadgeCount, setBgTasksBadgeCount] = useState(0);
  const [detachedWorkersByBot, setDetachedWorkersByBot] = useState<
    Record<string, WorkerActivityItem[]>
  >({});

  // Preferences, Window Chrome, Palette, Search, Confirm & Toasts
  const [preferences, setPreferences] = useState<DesktopPreferences>(DEFAULT_PREFERENCES);
  const [prefsLoaded, setPrefsLoaded] = useState(false);
  const [hasCustomTitleBar, setHasCustomTitleBar] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsTab, setSettingsTab] = useState<SettingsTabId>("models");
  const [botEditorOpen, setBotEditorOpen] = useState(false);
  const [editingBot, setEditingBot] = useState<BotProfile | null>(null);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [searchMatchIdx, setSearchMatchIdx] = useState(0);
  const [toasts, setToasts] = useState<ToastMessage[]>([]);
  const [confirmState, setConfirmState] = useState<{
    title: string;
    description: string;
    confirmLabel: string;
    tone?: "default" | "danger";
    onConfirm: () => void;
  } | null>(null);
  const [onboardingOpen, setOnboardingOpen] = useState(false);
  const [onboardingDismissed, setOnboardingDismissed] = useState(false);
  const [workspaceInfo, setWorkspaceInfo] = useState<WorkspaceInfoResult>({
    currentWorkspace: "",
    suggestedDefaultWorkspace: "",
  });
  const [switchingWorkspace, setSwitchingWorkspace] = useState(false);
  const [voiceStatus, setVoiceStatus] = useState<VoiceConfigResponse | null>(null);

  const sidebarCollapsed = preferences.sidebarCollapsed;
  const canSwitchWorkspace = Boolean(
    typeof window !== "undefined" &&
      window.paDesktop?.pickWorkspace &&
      window.paDesktop?.switchWorkspace
  );

  // Per-Bot Chat state (supports concurrent Bots, instant switching without abort, and mid-turn steering)
  const [turnsByBot, setTurnsByBot] = useState<Record<string, ChatTurn[]>>({});
  const [busyByBot, setBusyByBot] = useState<Record<string, boolean>>({});
  const [liveStatusByBot, setLiveStatusByBot] = useState<Record<string, string>>({});
  const [pendingAttachmentsByBot, setPendingAttachmentsByBot] = useState<
    Record<string, PendingAttachment[]>
  >({});
  const [input, setInput] = useState("");
  const [quotedDraft, setQuotedDraft] = useState("");
  const [attachOpen, setAttachOpen] = useState(false);
  const [attachPathInput, setAttachPathInput] = useState("");
  const [attachSubmitting, setAttachSubmitting] = useState(false);
  const [dragActive, setDragActive] = useState(false);
  const [actionError, setActionError] = useState("");
  const [showScrollBtn, setShowScrollBtn] = useState(false);

  // Floating mouse-selection quote popover
  const [selectionPopup, setSelectionPopup] = useState<{
    text: string;
    x: number;
    y: number;
  } | null>(null);

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const filePickerRef = useRef<HTMLInputElement | null>(null);
  const pinnedRef = useRef<boolean>(true);
  const uploadingRef = useRef<boolean>(false);
  const activeBotIdRef = useRef<string | null>(null);
  const activeViewRef = useRef<ActiveSidebarView>("home");
  const busyByBotRef = useRef<Record<string, boolean>>({});
  const needBreakAfterToolRef = useRef<Record<string, boolean>>({});
  activeBotIdRef.current = activeBotId;
  activeViewRef.current = activeView;
  busyByBotRef.current = busyByBot;

  const activeBot = useMemo(
    () => bots.find((b) => b.id === activeBotId) || null,
    [bots, activeBotId]
  );
  const turns = useMemo(
    () => (activeBotId ? turnsByBot[activeBotId] || [] : []),
    [activeBotId, turnsByBot]
  );
  const activeBotBusy = activeBotId ? Boolean(busyByBot[activeBotId]) : false;
  const liveHeaderStatus = activeBotId ? liveStatusByBot[activeBotId] || "" : "";
  const pendingAttachments = useMemo(
    () => (activeBotId ? pendingAttachmentsByBot[activeBotId] || [] : []),
    [activeBotId, pendingAttachmentsByBot]
  );
  // Aggregate live/recent Workers scoped to the active Bot (or all Bots when viewing Tasks without an active chat)
  const sessionWorkers = useMemo(() => {
    const map = new Map<string, WorkerActivityItem>();
    const targetBotIds = activeBotId
      ? [activeBotId]
      : Array.from(
          new Set([...Object.keys(turnsByBot), ...Object.keys(detachedWorkersByBot)])
        );
    for (const bid of targetBotIds) {
      for (const turn of turnsByBot[bid] || []) {
        for (const w of turn.workers || []) {
          map.set(w.key, w);
        }
      }
      for (const w of detachedWorkersByBot[bid] || []) {
        map.set(w.key, w);
      }
    }
    return Array.from(map.values());
  }, [activeBotId, turnsByBot, detachedWorkersByBot]);
  // Drafts are kept purely client-side until send, so attachedFiles strictly reflects already-sent session files
  const sessionFiles = attachedFiles;

  const pushToast = useCallback((tone: ToastTone, text: string) => {
    const id = `toast-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    setToasts((prev) => [...prev.slice(-3), { id, tone, text }]);
    setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
    }, 3200);
  }, []);

  const dismissToast = useCallback((id: string) => {
    setToasts((prev) => prev.filter((t) => t.id !== id));
  }, []);

  // Load persisted desktop preferences & detect Electron custom titlebar
  useEffect(() => {
    const loaded = loadPreferences();
    setPreferences(loaded);
    setPrefsLoaded(true);
    setHasCustomTitleBar(Boolean(window.paDesktop?.hasCustomTitleBar));
    window.paDesktop
      ?.getWorkspaceInfo?.()
      .then((info) => {
        if (info?.currentWorkspace || info?.suggestedDefaultWorkspace) {
          setWorkspaceInfo(info);
        }
      })
      .catch(() => {});

    const unsubInsert = window.paDesktop?.onVoiceInsertText?.((text) => {
      const clean = (text || "").trim();
      if (!clean) return;
      setInput((prev) => (prev.trim() ? `${prev} ${clean}` : clean));
      setActiveView("chat");
      setTimeout(() => textareaRef.current?.focus(), 60);
    });
    const unsubOpenTab = window.paDesktop?.onOpenSettingsTab?.((tabId) => {
      if (["models", "voice", "appearance", "mcp", "feeds", "profile"].includes(tabId)) {
        setSettingsTab(tabId as SettingsTabId);
        setSettingsOpen(true);
      }
    });
    return () => {
      unsubInsert?.();
      unsubOpenTab?.();
    };
  }, []);

  // Auto-open the 3-step onboarding wizard when no model is configured yet
  useEffect(() => {
    if (conn && status && !status.is_ready && !onboardingDismissed) {
      setOnboardingOpen(true);
    }
  }, [conn, status, onboardingDismissed]);

  const refreshVoiceStatus = useCallback(async (activeConn: ConnectionInfo) => {
    try {
      const res = await fetchVoiceConfig(activeConn);
      setVoiceStatus(res);
    } catch {
      // ignore transient voice config fetch errors
    }
  }, []);

  // Fetch voice input readiness so mic buttons know whether to open quick-config
  useEffect(() => {
    if (!conn) return;
    void refreshVoiceStatus(conn);
  }, [conn, refreshVoiceStatus]);

  const handleQuickEnableVoice = useCallback(async () => {
    if (!conn || !voiceStatus?.suggestion) return;
    const sug = voiceStatus.suggestion;
    try {
      const next = await saveVoiceConfig(conn, {
        enabled: true,
        preset: sug.preset,
        base_url: sug.base_url,
        model: sug.model,
        reuse_profile_key: true,
        polish_enabled: true,
        post_action: "fill",
        capsule_action: "chief_send",
      });
      setVoiceStatus(next);
      pushToast("success", `已复用「${sug.profile_name}」Key 并开启语音输入`);
    } catch (err) {
      pushToast("error", err instanceof Error ? err.message : "一键启用语音失败");
    }
  }, [conn, pushToast, voiceStatus]);

  // Sync theme / font-scale changes to DOM + Electron titlebarOverlay + localStorage
  useEffect(() => {
    if (!prefsLoaded) return;
    savePreferences(preferences);
    const mq = window.matchMedia?.("(prefers-color-scheme: dark)");
    const sync = () => {
      applyPreferencesToDocument(preferences, mq ? mq.matches : true);
    };
    sync();
    if (preferences.theme === "system" && mq) {
      mq.addEventListener("change", sync);
      return () => mq.removeEventListener("change", sync);
    }
  }, [preferences, prefsLoaded]);

  const updatePreferences = useCallback((patch: Partial<DesktopPreferences>) => {
    setPreferences((prev) => ({ ...prev, ...patch }));
  }, []);

  const handleCycleTheme = useCallback(() => {
    setPreferences((prev) => {
      const next = nextThemePreference(prev.theme);
      const label = next === "dark" ? "深色模式" : next === "light" ? "浅色模式" : "跟随系统";
      pushToast("info", `外观已切换为${label}`);
      return { ...prev, theme: next };
    });
  }, [pushToast]);

  const handleSetTheme = useCallback(
    (theme: ThemePreference) => {
      setPreferences((prev) => ({ ...prev, theme }));
      const label = theme === "dark" ? "深色模式" : theme === "light" ? "浅色模式" : "跟随系统";
      pushToast("info", `外观已切换为${label}`);
    },
    [pushToast]
  );

  const searchMatches = useMemo(
    () => (searchOpen ? findMatchingTurnIds(turns, searchQuery) : []),
    [searchOpen, turns, searchQuery]
  );
  const activeSearchTurnId =
    searchMatches.length > 0
      ? searchMatches[Math.min(searchMatchIdx, searchMatches.length - 1)]
      : null;

  useEffect(() => {
    setSearchMatchIdx(0);
  }, [searchQuery, activeBotId]);

  useEffect(() => {
    if (!activeSearchTurnId || !scrollRef.current) return;
    const escaped = activeSearchTurnId.replace(/"/g, '\\"');
    const el = scrollRef.current.querySelector(`[data-turn-id="${escaped}"]`);
    if (el instanceof HTMLElement) {
      el.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }, [activeSearchTurnId]);

  // Revoke any draft object URLs on unmount
  const pendingUrlsRef = useRef<Set<string>>(new Set());
  const selectSeqRef = useRef<number>(0);
  useEffect(() => {
    const urls = pendingUrlsRef.current;
    return () => {
      for (const u of urls) URL.revokeObjectURL(u);
      urls.clear();
    };
  }, []);

  const updateBotTurn = useCallback(
    (botId: string, turnId: string, fn: (t: ChatTurn) => ChatTurn) => {
      setTurnsByBot((prev) => {
        const list = prev[botId] || [];
        let targetIdx = turnId ? list.findIndex((item) => item.id === turnId) : -1;
        if (targetIdx === -1) {
          for (let i = list.length - 1; i >= 0; i -= 1) {
            if (list[i].status === "streaming") {
              targetIdx = i;
              break;
            }
          }
        }
        if (targetIdx === -1) return prev;
        const nextList = list.slice();
        nextList[targetIdx] = fn(nextList[targetIdx]);
        return { ...prev, [botId]: nextList };
      });
    },
    []
  );

  const isNearBottom = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return true;
    return el.scrollHeight - el.scrollTop - el.clientHeight <= 48;
  }, []);

  const scrollToBottom = useCallback((force = false) => {
    const el = scrollRef.current;
    if (!el) return;
    if (force || pinnedRef.current) {
      el.scrollTop = el.scrollHeight;
      pinnedRef.current = true;
      setShowScrollBtn(false);
    }
  }, []);

  const handleScroll = useCallback(() => {
    const near = isNearBottom();
    pinnedRef.current = near;
    setShowScrollBtn(!near);
    setSelectionPopup(null);
  }, [isNearBottom]);

  // Discover connection: Electron IPC preload -> URL query params -> localStorage
  useEffect(() => {
    let mounted = true;
    async function initConnection() {
      if (typeof window !== "undefined" && window.paDesktop) {
        try {
          const info = await window.paDesktop.getConnection();
          if (mounted && info.url && info.token) {
            setConn(info);
            return;
          }
        } catch {
          // fall through
        }
      }
      if (typeof window !== "undefined") {
        const params = new URLSearchParams(window.location.search);
        const qUrl = params.get("url");
        const qToken = params.get("token");
        if (qUrl || qToken) {
          window.history.replaceState(
            null,
            "",
            `${window.location.pathname}${window.location.hash}`
          );
        }
        if (qUrl && qToken) {
          const normalized = qUrl.trim().replace(/\/+$/, "");
          if (isLoopbackHttpUrl(normalized)) {
            const nextConn = { url: normalized, token: qToken.trim() };
            // Persist query-derived connections too; otherwise a plain F5 loses the
            // connection (the ?url=/?token= params are stripped below) and the UI
            // falls back to the connect screen even though history is still on disk.
            try {
              window.localStorage.setItem(STORAGE_KEY, JSON.stringify(nextConn));
            } catch {
              // ignore private-mode / quota failures
            }
            setConn(nextConn);
            return;
          }
          setConnError("仅允许连接本机回环地址（http://127.0.0.1 / localhost / [::1]）。");
        }
        try {
          const saved = window.localStorage.getItem(STORAGE_KEY);
          if (saved) {
            const parsed = JSON.parse(saved) as ConnectionInfo;
            if (parsed.url && parsed.token && isLoopbackHttpUrl(parsed.url)) {
              setConnUrlInput(parsed.url);
              setConnTokenInput(parsed.token);
              setConn(parsed);
            }
          }
        } catch {
          // ignore
        }
      }
    }
    initConnection();
    return () => {
      mounted = false;
    };
  }, []);

  const refreshTasks = useCallback(async (activeConn: ConnectionInfo) => {
    setBgTasksLoading(true);
    try {
      const res = await listBackgroundTasks(activeConn);
      setBgTasks(res.tasks);
      setBgTasksBadgeCount(res.active_count + res.needs_human_count);
    } catch {
      // Ignore transient task fetch errors
    } finally {
      setBgTasksLoading(false);
    }
  }, []);

  const refreshCore = useCallback(async (activeConn: ConnectionInfo) => {
    setHomeLoading(true);
    try {
      const [st, botsRes, mdls, files, home, tasksRes] = await Promise.all([
        fetchStatus(activeConn),
        listBots(activeConn),
        listModels(activeConn),
        listFiles(activeConn),
        fetchHome(activeConn),
        listBackgroundTasks(activeConn).catch(() => ({
          tasks: [] as BackgroundTaskSummary[],
          active_count: 0,
          needs_human_count: 0,
        })),
      ]);
      setStatus(st);
      setBots(botsRes.bots);
      setBusyByBot((prev) => {
        const next = { ...prev };
        for (const b of botsRes.bots) {
          if (typeof b.busy === "boolean") next[b.id] = b.busy;
        }
        return next;
      });
      setLiveStatusByBot((prev) => {
        const next = { ...prev };
        for (const b of botsRes.bots) {
          if (b.busy && b.live_status) next[b.id] = b.live_status;
        }
        return next;
      });
      setUserProfile(botsRes.user_profile);
      setModels(mdls);
      setAttachedFiles(files.files);
      setHomeData(home);
      setBgTasks(tasksRes.tasks);
      setBgTasksBadgeCount(tasksRes.active_count + tasksRes.needs_human_count);
    } finally {
      setHomeLoading(false);
    }
  }, []);

  const handleSelectBot = useCallback(
    async (botId: string) => {
      if (!conn) return;
      const reqSeq = ++selectSeqRef.current;
      try {
        setActionError("");
        setSelectionPopup(null);
        setQuotedDraft("");
        const res = await activateBot(conn, botId);
        if (selectSeqRef.current !== reqSeq) return;
        setActiveBotId(botId);
        setActiveView("chat");
        setUnreadByBot((prev) => {
          if (!prev[botId]) return prev;
          const next = { ...prev };
          delete next[botId];
          return next;
        });
        const isServerBusy = Boolean(res.busy);
        const isLocalBusy = Boolean(busyByBotRef.current[botId]);
        if (isServerBusy) {
          setBusyByBot((prev) => ({ ...prev, [botId]: true }));
          if (res.live_status) {
            setLiveStatusByBot((prev) => ({ ...prev, [botId]: res.live_status || "思考中..." }));
          }
        }
        // Keep live in-memory streaming turns intact if this Bot is actively running
        if (!isLocalBusy) {
          const histTurns = storedMessagesToTurns(res.messages, res.context_window || 1_000_000);
          setTurnsByBot((prev) => {
            if (isServerBusy && (prev[botId] || []).some((t) => t.status === "streaming")) {
              return prev;
            }
            if (isServerBusy && res.active_turn_id) {
              return {
                ...prev,
                [botId]: [
                  ...histTurns,
                  {
                    id: res.active_turn_id,
                    userText: "",
                    userTimestamp: Date.now(),
                    assistantText: "",
                    assistantTimestamp: Date.now(),
                    liveStatus: res.live_status || "思考中...",
                    approvals: [],
                    artifactIds: [],
                    status: "streaming",
                  },
                ],
              };
            }
            return { ...prev, [botId]: histTurns };
          });
        }
        const [st, mdls, files] = await Promise.all([
          fetchStatus(conn, botId),
          listModels(conn),
          listFiles(conn, botId),
        ]);
        setStatus(st);
        setModels(mdls);
        setAttachedFiles(files.files);
        requestAnimationFrame(() => scrollToBottom(true));
      } catch (err) {
        setActionError(err instanceof Error ? err.message : "切换 Bot 失败");
      }
    },
    [conn, scrollToBottom]
  );

  // Auto-select the pinned/default Bot once the list is known, so a refresh lands
  // straight back on the previous conversation instead of an empty pane.
  useEffect(() => {
    if (!conn || activeBotId || bots.length === 0) return;
    const preferred = bots.find((b) => b.pinned) || bots[0];
    if (preferred) void handleSelectBot(preferred.id);
  }, [conn, activeBotId, bots, handleSelectBot]);

  // Initial load & global SSE events (notifications + per-Bot live streaming)
  useEffect(() => {
    if (!conn) return;
    setConnError("");
    refreshCore(conn).catch((err) => {
      setConnError(err instanceof Error ? err.message : String(err));
    });

    const globalAbort = new AbortController();
    void subscribeGlobalEvents(
      conn,
      (frame) => {
        const d = frame.data;
        if (frame.event === "ready") {
          listBots(conn)
            .then((bRes) => {
              setBots(bRes.bots);
              const nextBusy: Record<string, boolean> = {};
              const nextStatus: Record<string, string> = {};
              for (const b of bRes.bots) {
                nextBusy[b.id] = Boolean(b.busy);
                nextStatus[b.id] = b.busy ? b.live_status || "思考中..." : "";
              }
              setBusyByBot(nextBusy);
              setLiveStatusByBot(nextStatus);
            })
            .catch(() => {});
          return;
        }
        if (frame.event === "webhook_delivery" || frame.event === "notification") {
          const title = String(d.title || "新消息推送");
          const body = String(d.body || d.event_type || "");
          const targetBotId = typeof d.bot_id === "string" ? d.bot_id : "";
          const sessionId = typeof d.session_id === "string" ? d.session_id : "";
          const isProactiveChat = Boolean(d.proactive_chat);
          window.paDesktop?.notify(title, body, targetBotId || sessionId);

          if (!isProactiveChat) {
            if (targetBotId && activeBotIdRef.current !== targetBotId) {
              setUnreadByBot((prev) => ({
                ...prev,
                [targetBotId]: (prev[targetBotId] || 0) + 1,
              }));
            } else if (
              targetBotId &&
              activeBotIdRef.current === targetBotId &&
              !busyByBotRef.current[targetBotId]
            ) {
              activateBot(conn, targetBotId)
                .then((res) =>
                  setTurnsByBot((prev) => ({
                    ...prev,
                    [targetBotId]: storedMessagesToTurns(
                      res.messages,
                      res.context_window || 1_000_000
                    ),
                  }))
                )
                .catch(() => {});
            }
          }

          listBots(conn)
            .then((r) => setBots(r.bots))
            .catch(() => {});
          fetchHome(conn)
            .then((h) => setHomeData(h))
            .catch(() => {});
          return;
        }

        // Per-Bot live streaming events (keep running even when user switches to another Bot!)
        const botId = typeof d.bot_id === "string" ? d.bot_id : "";
        const turnId = typeof d.turn_id === "string" ? d.turn_id : "";
        if (!botId) return;

        if (frame.event === "bot_turn_start") {
          const isSystemFollowup = Boolean(d.is_system_followup);
          const initStatus = String(d.live_status || (isSystemFollowup ? "后台任务回传..." : "思考中..."));
          setBusyByBot((prev) => ({ ...prev, [botId]: true }));
          setLiveStatusByBot((prev) => ({ ...prev, [botId]: initStatus }));
          needBreakAfterToolRef.current[botId] = false;
          setTurnsByBot((prev) => {
            const list = prev[botId] || [];
            let targetIdx = turnId ? list.findIndex((item) => item.id === turnId) : -1;
            if (targetIdx === -1) {
              for (let i = list.length - 1; i >= 0; i -= 1) {
                if (list[i].status === "streaming") {
                  targetIdx = i;
                  break;
                }
              }
            }
            if (targetIdx !== -1) {
              const nextList = list.slice();
              nextList[targetIdx] = {
                ...nextList[targetIdx],
                id: turnId || nextList[targetIdx].id,
                liveStatus: initStatus,
              };
              return { ...prev, [botId]: nextList };
            }
            const now = Date.now();
            return {
              ...prev,
              [botId]: [
                ...list,
                {
                  id: turnId || `sys-${now}`,
                  userText: isSystemFollowup ? "" : String(d.user_message || ""),
                  userTimestamp: now,
                  assistantText: "",
                  assistantTimestamp: now,
                  isPush: isSystemFollowup,
                  liveStatus: initStatus,
                  approvals: [],
                  artifactIds: [],
                  status: "streaming",
                },
              ],
            };
          });
        } else if (frame.event === "bot_thinking_delta") {
          setLiveStatusByBot((prev) => ({ ...prev, [botId]: "思考中..." }));
          updateBotTurn(botId, turnId, (t) => ({ ...t, liveStatus: "思考中..." }));
        } else if (frame.event === "bot_text_delta") {
          const delta = String(d.delta || "");
          const insertBreak = Boolean(needBreakAfterToolRef.current[botId]);
          needBreakAfterToolRef.current[botId] = false;
          setLiveStatusByBot((prev) => ({ ...prev, [botId]: "正在输入..." }));
          updateBotTurn(botId, turnId, (t) => {
            const prefix =
              insertBreak && t.assistantText && !t.assistantText.endsWith("\n") ? "\n\n" : "";
            const nextText = t.assistantText + prefix + delta;
            const arts = new Set(t.artifactIds);
            for (const id of extractArtifactIds(nextText)) arts.add(id);
            return {
              ...t,
              assistantText: nextText,
              liveStatus: "正在输入...",
              artifactIds: Array.from(arts),
            };
          });
        } else if (frame.event === "bot_tool_start") {
          const tName = String(d.tool_name || "tool");
          const sArg = String(d.short_arg || "");
          const friendly = friendlyToolStatus(tName, sArg);
          needBreakAfterToolRef.current[botId] = true;
          setLiveStatusByBot((prev) => ({ ...prev, [botId]: friendly }));
          updateBotTurn(botId, turnId, (t) => ({ ...t, liveStatus: friendly }));
        } else if (frame.event === "bot_tool_end") {
          const tName = String(d.tool_name || "");
          const preview = String(d.preview || "");
          const explicitArtIds = Array.isArray(d.artifact_ids)
            ? d.artifact_ids.filter((x): x is string => typeof x === "string")
            : [];
          setLiveStatusByBot((prev) => ({ ...prev, [botId]: "思考中..." }));
          updateBotTurn(botId, turnId, (t) => {
            const arts = new Set(t.artifactIds);
            for (const id of explicitArtIds) arts.add(id);
            if (tName !== "run_worker") {
              for (const id of extractArtifactIds(preview)) arts.add(id);
            }
            return { ...t, liveStatus: "思考中...", artifactIds: Array.from(arts) };
          });
        } else if (frame.event === "bot_subagent_event") {
          const workerStatus = formatWorkerLiveStatus(d);
          setDetachedWorkersByBot((prev) => ({
            ...prev,
            [botId]: applyWorkerEvent(prev[botId], d),
          }));
          if (turnId) {
            setLiveStatusByBot((prev) => ({ ...prev, [botId]: workerStatus }));
            updateBotTurn(botId, turnId, (t) => ({
              ...t,
              liveStatus: workerStatus,
              workers: applyWorkerEvent(t.workers, d),
            }));
          }
        } else if (frame.event === "bot_steered") {
          needBreakAfterToolRef.current[botId] = true;
        } else if (frame.event === "bot_approval_required") {
          setLiveStatusByBot((prev) => ({ ...prev, [botId]: "等待你确认..." }));
          const apr: ApprovalPayload = {
            approval_id: String(d.approval_id || ""),
            tool_name: String(d.tool_name || "tool"),
            tier: String(d.tier || "standard"),
            summary: String(d.summary || ""),
            allow_session: Boolean(d.allow_session),
            detail_title: String(d.detail_title || ""),
            detail_body: String(d.detail_body || ""),
          };
          updateBotTurn(botId, turnId, (t) => {
            if (t.approvals.some((a) => a.approval_id === apr.approval_id)) return t;
            return { ...t, liveStatus: "等待你确认...", approvals: [...t.approvals, apr] };
          });
        } else if (frame.event === "bot_approval_resolved") {
          const aprId = String(d.approval_id || "");
          const dec = String(d.decision || "deny") as ApprovalPayload["decision"];
          updateBotTurn(botId, turnId, (t) => ({
            ...t,
            approvals: t.approvals.map((a) =>
              a.approval_id === aprId ? { ...a, decision: dec, submitting: false } : a
            ),
          }));
        } else if (frame.event === "bot_telemetry") {
          const tel: TurnTelemetry = {
            duration_ms: Number(d.duration_ms || 0),
            ttft_ms: Number(d.ttft_ms || 0),
            model_calls: Number(d.model_calls || 0),
            estimated_tokens: Number(d.estimated_tokens || 0),
            context_window: Number(d.context_window || 0),
            tool_calls: Number(d.tool_calls || 0),
            input_tokens: Number(d.input_tokens || 0),
            output_tokens: Number(d.output_tokens || 0),
            cache_read_tokens: Number(d.cache_read_tokens || 0),
            cache_write_tokens: Number(d.cache_write_tokens || 0),
            cache_hit_rate:
              typeof d.cache_hit_rate === "number" ? d.cache_hit_rate : undefined,
            provider: String(d.provider || ""),
            model: String(d.model || ""),
            thinking_level: String(d.thinking_level || ""),
          };
          updateBotTurn(botId, turnId, (t) => ({ ...t, telemetry: tel }));
        } else if (frame.event === "bot_turn_end") {
          const finalText = String(d.final_text || "");
          const statusStr = String(d.status || "completed");
          const turnErrors = Array.isArray(d.errors)
            ? d.errors.map((e) => String(e || "").trim()).filter(Boolean)
            : [];
          needBreakAfterToolRef.current[botId] = false;
          setBusyByBot((prev) => ({ ...prev, [botId]: false }));
          setLiveStatusByBot((prev) => ({ ...prev, [botId]: "" }));
          updateBotTurn(botId, turnId, (t) => {
            const mergedText = t.assistantText || finalText;
            const arts = new Set(t.artifactIds);
            for (const id of extractArtifactIds(mergedText)) arts.add(id);
            const isFailed =
              statusStr === "failed" ||
              statusStr === "error" ||
              (turnErrors.length > 0 && !mergedText);
            const nextStatus: ChatTurn["status"] =
              statusStr === "aborted" ? "aborted" : isFailed ? "error" : "completed";
            return {
              ...t,
              assistantText: mergedText,
              assistantTimestamp: Date.now(),
              artifactIds: Array.from(arts),
              status: nextStatus,
              errorMessage: isFailed
                ? turnErrors.join("\n") || t.errorMessage || "模型请求失败，未返回内容。"
                : t.errorMessage,
            };
          });
          if (activeBotIdRef.current !== botId || activeViewRef.current !== "chat") {
            setUnreadByBot((prev) => ({
              ...prev,
              [botId]: (prev[botId] || 0) + 1,
            }));
            listBots(conn)
              .then((bRes) => setBots(bRes.bots))
              .catch(() => {});
          } else {
            Promise.all([fetchStatus(conn), listBots(conn)])
              .then(([st, bRes]) => {
                setStatus(st);
                setBots(bRes.bots);
              })
              .catch(() => {});
          }
        } else if (frame.event === "bot_error") {
          needBreakAfterToolRef.current[botId] = false;
          setBusyByBot((prev) => ({ ...prev, [botId]: false }));
          setLiveStatusByBot((prev) => ({ ...prev, [botId]: "" }));
          updateBotTurn(botId, turnId, (t) => ({
            ...t,
            status: "error",
            errorMessage: String(d.message || "请求出错"),
          }));
        }
      },
      globalAbort.signal
    );

    const unsubFocus = window.paDesktop?.onFocusSession?.((idOrBot) => {
      if (!idOrBot) return;
      if (idOrBot.startsWith("bot_")) {
        void handleSelectBot(idOrBot);
      } else {
        listBots(conn)
          .then((r) => {
            const matched =
              r.bots.find((b) => b.session_id === idOrBot) ||
              r.bots.find((b) => b.receives_push) ||
              r.bots[0];
            if (matched) void handleSelectBot(matched.id);
          })
          .catch(() => {});
      }
    });

    let onlineWakeTimer: ReturnType<typeof setTimeout> | null = null;
    const handleNetworkOnline = () => {
      if (onlineWakeTimer) clearTimeout(onlineWakeTimer);
      onlineWakeTimer = setTimeout(() => {
        onlineWakeTimer = null;
        void triggerLifecycleWakeup(conn, "online", false).catch(() => {});
      }, 4000);
    };
    window.addEventListener("online", handleNetworkOnline);

    return () => {
      globalAbort.abort();
      unsubFocus?.();
      window.removeEventListener("online", handleNetworkOnline);
      if (onlineWakeTimer) clearTimeout(onlineWakeTimer);
    };
  }, [conn, refreshCore, handleSelectBot, updateBotTurn]);

  // Sticky auto-scroll
  useEffect(() => {
    if (pinnedRef.current) {
      const el = scrollRef.current;
      if (el) el.scrollTop = el.scrollHeight;
    }
  }, [turns]);

  // Auto-grow composer textarea
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
  }, [input]);

  // Global keyboard shortcuts (Ctrl+K command palette, Ctrl+F in-chat search, Esc dismiss)
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const mod = e.ctrlKey || e.metaKey;
      const key = e.key.toLowerCase();
      if (mod && key === "k") {
        e.preventDefault();
        setPaletteOpen((v) => !v);
        return;
      }
      if (mod && key === "f" && activeViewRef.current === "chat" && activeBotIdRef.current) {
        e.preventDefault();
        setSearchOpen(true);
        return;
      }
      if (e.key === "Escape") {
        setSelectionPopup(null);
        setAttachOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  // Mouse text selection inside chat messages -> floating Quote button
  const handleStreamMouseUp = () => {
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed) {
      setSelectionPopup(null);
      return;
    }
    const text = sel.toString().trim();
    if (!text || text.length < 2) {
      setSelectionPopup(null);
      return;
    }
    const anchorEl =
      sel.anchorNode instanceof Element ? sel.anchorNode : sel.anchorNode?.parentElement;
    if (!anchorEl?.closest("[data-selectable-message='true']")) {
      setSelectionPopup(null);
      return;
    }
    try {
      const range = sel.getRangeAt(0);
      const rect = range.getBoundingClientRect();
      if (rect.width === 0 && rect.height === 0) {
        setSelectionPopup(null);
        return;
      }
      const x = Math.min(window.innerWidth - 110, Math.max(80, rect.left + rect.width / 2));
      const y = Math.max(56, rect.top - 10);
      setSelectionPopup({ text: text.slice(0, 600), x, y });
    } catch {
      setSelectionPopup(null);
    }
  };

  const handleApplyQuote = () => {
    if (!selectionPopup) return;
    setQuotedDraft(selectionPopup.text);
    setSelectionPopup(null);
    window.getSelection()?.removeAllRanges();
    textareaRef.current?.focus();
  };

  const handleQuoteImage = useCallback((artifactId: string, filename: string) => {
    setQuotedDraft(`[图片 ${filename} (${artifactId})]`);
    setSelectionPopup(null);
    textareaRef.current?.focus();
  }, []);

  const handleQuoteText = useCallback((text: string) => {
    const trimmed = text.trim();
    if (!trimmed) return;
    setQuotedDraft(trimmed.slice(0, 600));
    setSelectionPopup(null);
    textareaRef.current?.focus();
  }, []);

  const handleManualConnect = async (e: React.FormEvent) => {
    e.preventDefault();
    const candidate: ConnectionInfo = {
      url: connUrlInput.trim().replace(/\/+$/, ""),
      token: connTokenInput.trim(),
    };
    if (!candidate.url || !candidate.token) {
      setConnError("请填写本机服务地址与 Bearer Token。");
      return;
    }
    if (!isLoopbackHttpUrl(candidate.url)) {
      setConnError("仅允许连接本机回环地址（http://127.0.0.1 / localhost / [::1]）。");
      return;
    }
    try {
      await fetchStatus(candidate);
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(candidate));
      setConn(candidate);
      setConnError("");
    } catch (err) {
      setConnError(err instanceof Error ? err.message : "连接失败");
    }
  };

  const handleSend = async (overrideText?: string, explicitBot?: BotProfile) => {
    const targetBot = explicitBot || activeBot;
    if (!conn || !targetBot || uploadingRef.current) return;
    const rawText = (overrideText ?? input).trim();
    const targetBotId = targetBot.id;
    const draftAttachments =
      overrideText === undefined ? pendingAttachmentsByBot[targetBotId] || [] : [];
    if (!rawText && draftAttachments.length === 0) return;

    setActionError("");
    const userAttachments: UserAttachmentRef[] = [];
    if (draftAttachments.length > 0) {
      uploadingRef.current = true;
      setAttachSubmitting(true);
      try {
        for (const draft of draftAttachments) {
          if (draft.kind === "file" && draft.file) {
            const b64 = await fileToBase64(draft.file);
            const bound = await uploadFile(
              conn,
              draft.filename,
              b64,
              draft.mime || draft.file.type || "",
              targetBotId
            );
            userAttachments.push({
              filename: bound.filename,
              artifact_id: bound.artifact_id,
              mime: bound.mime || draft.mime,
            });
          } else if (draft.kind === "path" && draft.relPath) {
            const bound = await attachFile(conn, draft.relPath, targetBotId);
            userAttachments.push({
              filename: bound.filename,
              artifact_id: bound.artifact_id,
              mime: bound.mime,
            });
          }
        }
        const refreshed = await listFiles(conn, targetBotId);
        setAttachedFiles(refreshed.files);
      } catch (err) {
        setActionError(err instanceof Error ? err.message : "上传附件失败，请检查后重试");
        return;
      } finally {
        uploadingRef.current = false;
        setAttachSubmitting(false);
      }
    }

    const quote = quotedDraft.trim();
    const wireMessage = formatUserMessagePayload(quote, userAttachments, rawText);
    const nowMs = Date.now();
    const wasBusy = Boolean(busyByBotRef.current[targetBotId]);

    if (overrideText === undefined) {
      setInput("");
      if (draftAttachments.length > 0) {
        for (const att of draftAttachments) {
          if (att.previewUrl) {
            URL.revokeObjectURL(att.previewUrl);
            pendingUrlsRef.current.delete(att.previewUrl);
          }
        }
        setPendingAttachmentsByBot((prev) => ({ ...prev, [targetBotId]: [] }));
      }
    }
    setQuotedDraft("");
    setSelectionPopup(null);
    pinnedRef.current = true;

    if (wasBusy) {
      // Mid-turn steering: keep strict chronological order!
      // If the active streaming turn already emitted assistant text, seal that partial reply above
      // the new user message so subsequent deltas stream cleanly below the user's new message.
      const steerItem = {
        text: rawText,
        quote: quote || undefined,
        attachments: userAttachments.length > 0 ? userAttachments : undefined,
        timestamp: nowMs,
      };
      let splitTurnActive = false;
      setTurnsByBot((prev) => {
        const list = prev[targetBotId] || [];
        let streamIdx = -1;
        for (let i = list.length - 1; i >= 0; i -= 1) {
          if (list[i].status === "streaming") {
            streamIdx = i;
            break;
          }
        }
        if (streamIdx === -1) return prev;
        const activeTurn = list[streamIdx];
        if (activeTurn.assistantText.trim()) {
          splitTurnActive = true;
          const nextList = list.slice();
          nextList[streamIdx] = {
            ...activeTurn,
            id: `${activeTurn.id}-pre-${nowMs}`,
            assistantTimestamp: nowMs,
            status: "completed",
            liveStatus: "",
          };
          nextList.push({
            id: activeTurn.id,
            userText: rawText,
            userQuote: quote || undefined,
            userAttachments: userAttachments.length > 0 ? userAttachments : undefined,
            userTimestamp: nowMs,
            assistantText: "",
            assistantTimestamp: nowMs,
            liveStatus: activeTurn.liveStatus || "思考中...",
            approvals: [],
            artifactIds: [],
            status: "streaming",
          });
          return { ...prev, [targetBotId]: nextList };
        }
        const nextList = list.slice();
        nextList[streamIdx] = {
          ...activeTurn,
          steeredMessages: [...(activeTurn.steeredMessages || []), steerItem],
        };
        return { ...prev, [targetBotId]: nextList };
      });
      requestAnimationFrame(() => scrollToBottom(true));

      try {
        const res = await sendChatMessage(conn, {
          bot_id: targetBotId,
          message: wireMessage,
        });
        if (res.status === "started") {
          // The previous turn finished right as the user pressed Enter; promote into a new live turn cleanly
          setBusyByBot((prev) => ({ ...prev, [targetBotId]: true }));
          setLiveStatusByBot((prev) => ({ ...prev, [targetBotId]: "思考中..." }));
          setTurnsByBot((prev) => {
            const list = prev[targetBotId] || [];
            if (splitTurnActive) {
              const idx = list.findIndex(
                (t) => t.userTimestamp === nowMs && t.userText === rawText
              );
              if (idx !== -1) {
                const nextList = list.slice();
                nextList[idx] = {
                  ...nextList[idx],
                  id: res.turn_id,
                  liveStatus: "思考中...",
                  status: "streaming",
                };
                return { ...prev, [targetBotId]: nextList };
              }
            }
            const cleaned = list.map((t) =>
              t.steeredMessages?.includes(steerItem)
                ? {
                    ...t,
                    steeredMessages: t.steeredMessages.filter((s) => s !== steerItem),
                  }
                : t
            );
            return {
              ...prev,
              [targetBotId]: [
                ...cleaned,
                {
                  id: res.turn_id,
                  userText: rawText,
                  userQuote: quote || undefined,
                  userAttachments: userAttachments.length > 0 ? userAttachments : undefined,
                  userTimestamp: nowMs,
                  assistantText: "",
                  assistantTimestamp: nowMs,
                  liveStatus: "思考中...",
                  approvals: [],
                  artifactIds: [],
                  status: "streaming",
                },
              ],
            };
          });
        }
      } catch (err) {
        setActionError(err instanceof Error ? err.message : "插话发送失败");
      }
      return;
    }

    // Fresh turn on an idle Bot: create optimistic turn before awaiting HTTP so early SSE frames attach cleanly
    const tempId = `live-${nowMs}`;
    const newTurn: ChatTurn = {
      id: tempId,
      userText: rawText,
      userQuote: quote || undefined,
      userAttachments: userAttachments.length > 0 ? userAttachments : undefined,
      userTimestamp: nowMs,
      assistantText: "",
      assistantTimestamp: nowMs,
      liveStatus: "思考中...",
      approvals: [],
      artifactIds: [],
      status: "streaming",
    };

    setBusyByBot((prev) => ({ ...prev, [targetBotId]: true }));
    setLiveStatusByBot((prev) => ({ ...prev, [targetBotId]: "思考中..." }));
    needBreakAfterToolRef.current[targetBotId] = false;
    setTurnsByBot((prev) => ({
      ...prev,
      [targetBotId]: [...(prev[targetBotId] || []), newTurn],
    }));
    requestAnimationFrame(() => scrollToBottom(true));

    try {
      const res = await sendChatMessage(conn, {
        bot_id: targetBotId,
        message: wireMessage,
      });
      if (res.status === "steered" && res.turn_id) {
        // Server was already running a turn for this Bot; fold the optimistic bubble into that turn's steeredMessages
        // instead of renaming tempId to a duplicate turn_id.
        const steerItem = {
          text: rawText,
          quote: quote || undefined,
          attachments: userAttachments.length > 0 ? userAttachments : undefined,
          timestamp: nowMs,
        };
        setTurnsByBot((prev) => {
          const list = prev[targetBotId] || [];
          const hasTarget = list.some((t) => t.id === res.turn_id);
          if (!hasTarget) {
            return {
              ...prev,
              [targetBotId]: list.map((t) => (t.id === tempId ? { ...t, id: res.turn_id } : t)),
            };
          }
          return {
            ...prev,
            [targetBotId]: list
              .filter((t) => t.id !== tempId)
              .map((t) =>
                t.id === res.turn_id
                  ? { ...t, steeredMessages: [...(t.steeredMessages || []), steerItem] }
                  : t
              ),
          };
        });
      } else if (res.turn_id && res.turn_id !== tempId) {
        setTurnsByBot((prev) => ({
          ...prev,
          [targetBotId]: (prev[targetBotId] || []).map((t) =>
            t.id === tempId ? { ...t, id: res.turn_id } : t
          ),
        }));
      }
    } catch (err) {
      setBusyByBot((prev) => ({ ...prev, [targetBotId]: false }));
      setLiveStatusByBot((prev) => ({ ...prev, [targetBotId]: "" }));
      updateBotTurn(targetBotId, tempId, (t) => ({
        ...t,
        status: "error",
        errorMessage: err instanceof Error ? err.message : String(err),
      }));
    }
  };

  const handleAbort = async () => {
    if (!conn || !activeBot) return;
    try {
      await abortChat(conn, activeBot.id);
    } catch {
      // ignore
    }
  };

  const handleDecideApproval = async (
    approvalId: string,
    decision: "allow_once" | "allow_session" | "deny"
  ) => {
    if (!conn || !activeBotId) return;
    const bid = activeBotId;
    const patchApprovals = (
      fn: (a: ApprovalPayload) => ApprovalPayload
    ) => {
      setTurnsByBot((prev) => ({
        ...prev,
        [bid]: (prev[bid] || []).map((t) => ({
          ...t,
          approvals: t.approvals.map((a) => (a.approval_id === approvalId ? fn(a) : a)),
        })),
      }));
    };
    patchApprovals((a) => ({ ...a, submitting: true }));
    try {
      const res = await resolveApproval(conn, approvalId, decision);
      patchApprovals((a) => ({ ...a, decision: res.decision, submitting: false }));
    } catch {
      patchApprovals((a) => ({ ...a, submitting: false }));
    }
  };

  const handleAttachSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!activeBotId || attachSubmitting) return;
    const rel = attachPathInput.trim();
    if (!rel) return;
    const cleanName = rel.replace(/\\/g, "/").split("/").pop() || rel;
    setActionError("");
    setPendingAttachmentsByBot((prev) => ({
      ...prev,
      [activeBotId]: [
        ...(prev[activeBotId] || []),
        {
          draftId: `draft-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
          kind: "path",
          filename: cleanName,
          relPath: rel,
        },
      ],
    }));
    setAttachPathInput("");
    setAttachOpen(false);
  };

  const handleUploadFiles = (files: File[]) => {
    if (!activeBotId || files.length === 0) return;
    setActionError("");
    const addedDrafts: PendingAttachment[] = [];
    for (const file of files) {
      if (file.size > MAX_UPLOAD_BYTES) {
        setActionError(`文件 "${file.name}" 超过 10 MiB 大小限制。`);
        return;
      }
      const safeName =
        file.name && file.name !== "image.png"
          ? file.name
          : `clipboard-${new Date().toISOString().replace(/[:.]/g, "-")}.png`;
      let previewUrl: string | undefined;
      if ((file.type && file.type.startsWith("image/")) || /\.(png|jpe?g|webp|gif)$/i.test(safeName)) {
        previewUrl = URL.createObjectURL(file);
        pendingUrlsRef.current.add(previewUrl);
      }
      addedDrafts.push({
        draftId: `draft-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
        kind: "file",
        filename: safeName,
        file,
        mime: file.type || undefined,
        previewUrl,
      });
    }
    if (addedDrafts.length > 0) {
      setPendingAttachmentsByBot((prev) => ({
        ...prev,
        [activeBotId]: [...(prev[activeBotId] || []), ...addedDrafts],
      }));
    }
    setAttachOpen(false);
  };

  const handleRemovePendingAttachment = (att: PendingAttachment) => {
    // Pure client-side draft removal: never touches backend file_bindings or chat history
    if (att.previewUrl) {
      URL.revokeObjectURL(att.previewUrl);
      pendingUrlsRef.current.delete(att.previewUrl);
    }
    if (activeBotId) {
      setPendingAttachmentsByBot((prev) => ({
        ...prev,
        [activeBotId]: (prev[activeBotId] || []).filter((item) => item.draftId !== att.draftId),
      }));
    }
  };

  const handlePaste = (e: React.ClipboardEvent<HTMLTextAreaElement>) => {
    const items = Array.from(e.clipboardData?.items || []);
    const imageFiles: File[] = [];
    for (const item of items) {
      if (item.kind === "file" && item.type.startsWith("image/")) {
        const f = item.getAsFile();
        if (f) imageFiles.push(f);
      }
    }
    if (imageFiles.length > 0) {
      e.preventDefault();
      void handleUploadFiles(imageFiles);
    }
  };

  const handleDrop = (e: React.DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    e.stopPropagation();
    setDragActive(false);
    if (!conn || !activeBot || activeView !== "chat") return;
    const dropped = Array.from(e.dataTransfer?.files || []);
    if (dropped.length > 0) {
      void handleUploadFiles(dropped);
    }
  };

  const handleRevokeSessionFile = (bindingId: string, filename: string) => {
    if (!conn) return;
    setConfirmState({
      title: `隐私撤回「${filename}」`,
      description:
        "撤回会同时从上下文及引用该文件的历史回复中脱敏抹除（显示为 [REDACTED]）。此操作不可撤销。",
      confirmLabel: "确认撤回",
      tone: "danger",
      onConfirm: () => {
        setConfirmState(null);
        void (async () => {
          const targetBotId = activeBotId || undefined;
          try {
            setActionError("");
            await revokeFile(conn, bindingId, targetBotId);
            const res = await listFiles(conn, targetBotId);
            setAttachedFiles(res.files);
            if (targetBotId && !busyByBotRef.current[targetBotId]) {
              const act = await activateBot(conn, targetBotId);
              setTurnsByBot((prev) => ({
                ...prev,
                [targetBotId]: storedMessagesToTurns(
                  act.messages,
                  act.context_window || 1_000_000
                ),
              }));
            }
            pushToast("success", `已隐私撤回「${filename}」`);
          } catch (err) {
            const msg = err instanceof Error ? err.message : "撤销文件绑定失败";
            setActionError(msg);
            pushToast("error", msg);
          }
        })();
      },
    });
  };

  const handleModeChange = async (mode: "default" | "strict" | "plan" | "turbo") => {
    if (!conn) return;
    await setPermissionMode(conn, mode);
    const st = await fetchStatus(conn, activeBotId || undefined);
    setStatus(st);
    const labels: Record<string, string> = {
      default: "平衡模式",
      turbo: "省心自动",
      strict: "谨慎确认",
      plan: "只看不改",
    };
    pushToast("success", `已切换为「${labels[mode] || mode}」`);
  };

  const handleSwitchWorkspace = async (dirPath: string, createIfMissing = false) => {
    if (!window.paDesktop?.switchWorkspace) return;
    if (Object.values(busyByBotRef.current).some(Boolean)) {
      pushToast("warning", "当前有对话正在回复中，请稍候再切换工作文件夹");
      return;
    }
    setSwitchingWorkspace(true);
    try {
      const res = await window.paDesktop.switchWorkspace(dirPath, createIfMissing);
      if (!res.ok || !res.connection?.url || !res.connection?.token) {
        pushToast("error", res.error || "切换工作文件夹失败");
        return;
      }
      const nextConn: ConnectionInfo = {
        url: res.connection.url,
        token: res.connection.token,
        workspace: res.connection.workspace || dirPath,
      };
      try {
        window.localStorage.setItem(STORAGE_KEY, JSON.stringify(nextConn));
      } catch {
        // ignore storage errors
      }
      setTurnsByBot({});
      setDetachedWorkersByBot({});
      setActiveBotId(null);
      setConn(nextConn);
      setWorkspaceInfo((prev) => ({
        ...prev,
        currentWorkspace: nextConn.workspace || dirPath,
      }));
      const folderName = (nextConn.workspace || dirPath)
        .replace(/[\\/]+$/, "")
        .split(/[\\/]/)
        .pop();
      pushToast("success", `已切换工作文件夹：${folderName || dirPath}`);
    } catch (err) {
      pushToast("error", err instanceof Error ? err.message : "切换工作文件夹失败");
    } finally {
      setSwitchingWorkspace(false);
    }
  };

  const handlePickAndSwitchWorkspace = async () => {
    if (!window.paDesktop?.pickWorkspace || !window.paDesktop?.switchWorkspace) return;
    if (Object.values(busyByBotRef.current).some(Boolean)) {
      pushToast("warning", "当前有对话正在回复中，请稍候再切换工作文件夹");
      return;
    }
    try {
      const picked = await window.paDesktop.pickWorkspace();
      if (picked.canceled || !picked.path) return;
      await handleSwitchWorkspace(picked.path, false);
    } catch (err) {
      pushToast("error", err instanceof Error ? err.message : "打开文件夹选择器失败");
    }
  };

  const handleAllowFakeIpChange = async (enabled: boolean) => {
    if (!conn) return;
    await setNetworkSettings(conn, enabled);
    const st = await fetchStatus(conn, activeBotId || undefined);
    setStatus(st);
  };

  const handleLocateWeather = async () => {
    if (!conn) return;
    const coords = await requestDeviceLocation();
    await updateWeatherCities(conn, {
      action: "set_location",
      latitude: coords.latitude,
      longitude: coords.longitude,
    });
    const h = await fetchHome(conn);
    setHomeData(h);
  };

  const handleRefreshWeather = async () => {
    if (!conn) return;
    await fetchWeather(conn, true);
    const h = await fetchHome(conn);
    setHomeData(h);
  };

  const handleWeatherUpdated = async () => {
    if (!conn) return;
    const h = await fetchHome(conn);
    setHomeData(h);
  };

  const handleSelectModel = async (profile: string, model?: string, thinking?: string) => {
    if (!conn) return;
    await selectModel(conn, { profile, model, thinking_level: thinking });
    const [st, mdls] = await Promise.all([
      fetchStatus(conn, activeBotId || undefined),
      listModels(conn),
    ]);
    setStatus(st);
    setModels(mdls);
    const label = model || mdls.active_model || profile;
    pushToast(
      "success",
      thinking && !model ? `思考强度已切换为 ${thinking}` : `已切换模型：${label}`
    );
  };

  const handleRefreshModels = async () => {
    if (!conn) return;
    const [st, mdls] = await Promise.all([
      fetchStatus(conn, activeBotId || undefined),
      listModels(conn),
    ]);
    setStatus(st);
    setModels(mdls);
    void refreshVoiceStatus(conn);
  };

  const handleSaveBot = async (
    payload: Partial<BotProfile> & { name: string },
    botId?: string
  ) => {
    if (!conn) return;
    if (botId) {
      await updateBot(conn, botId, payload);
    } else {
      const created = await createBot(conn, payload);
      const bRes = await listBots(conn);
      setBots(bRes.bots);
      await handleSelectBot(created.bot.id);
      return;
    }
    const bRes = await listBots(conn);
    setBots(bRes.bots);
  };

  const handleUploadBotAvatar = async (botId: string, base64: string) => {
    if (!conn) return;
    await uploadAvatar(conn, base64, botId);
    const bRes = await listBots(conn);
    setBots(bRes.bots);
    setEditingBot(bRes.bots.find((b) => b.id === botId) || null);
  };

  const handleResetBot = async (botId: string) => {
    if (!conn || busyByBotRef.current[botId]) return;
    await resetBot(conn, botId);
    const bRes = await listBots(conn);
    setBots(bRes.bots);
    setTurnsByBot((prev) => ({ ...prev, [botId]: [] }));
    setDetachedWorkersByBot((prev) => ({ ...prev, [botId]: [] }));
    setPendingAttachmentsByBot((prev) => {
      for (const att of prev[botId] || []) {
        if (att.previewUrl) {
          URL.revokeObjectURL(att.previewUrl);
          pendingUrlsRef.current.delete(att.previewUrl);
        }
      }
      return { ...prev, [botId]: [] };
    });
    if (activeBotIdRef.current === botId) {
      setAttachedFiles([]);
      setQuotedDraft("");
      setSelectionPopup(null);
      Promise.all([fetchStatus(conn, botId), listFiles(conn, botId)])
        .then(([st, fl]) => {
          setStatus(st);
          setAttachedFiles(fl.files);
        })
        .catch(() => {});
    }
  };

  const handleDeleteBot = async (botId: string) => {
    if (!conn || busyByBotRef.current[botId]) return;
    await deleteBot(conn, botId);
    const bRes = await listBots(conn);
    setBots(bRes.bots);
    setTurnsByBot((prev) => {
      const next = { ...prev };
      delete next[botId];
      return next;
    });
    setDetachedWorkersByBot((prev) => {
      const next = { ...prev };
      delete next[botId];
      return next;
    });
    if (activeBotId === botId) {
      setActiveBotId(null);
      setActiveView("home");
    }
  };

  const handleResumeTask = async (taskId: string, guidance: string, extraAttempts = 1) => {
    if (!conn) return;
    await resumeBackgroundTask(conn, taskId, guidance, extraAttempts);
    await refreshTasks(conn);
  };

  const handleUpdateUserProfile = async (updates: Partial<UserProfile>) => {
    if (!conn) return;
    const res = await updateUserProfile(conn, updates);
    setUserProfile(res.user_profile);
    setHomeData((prev) => (prev ? { ...prev, user_profile: res.user_profile } : prev));
  };

  const handleUploadUserAvatar = async (base64: string) => {
    if (!conn) return;
    const res = await uploadAvatar(conn, base64, "user");
    if (res.user_profile) {
      setUserProfile(res.user_profile);
      setHomeData((prev) => (prev ? { ...prev, user_profile: res.user_profile! } : prev));
    }
  };

  const handleSyncMail = async () => {
    if (!conn) return;
    try {
      await syncMailNow(conn);
      const h = await fetchHome(conn);
      setHomeData(h);
      pushToast("success", "邮箱已同步");
    } catch (err) {
      pushToast("error", err instanceof Error ? err.message : "邮箱同步失败");
    }
  };

  const handleMarkAllRead = async () => {
    if (!conn) return;
    await markInboxRead(conn);
    const h = await fetchHome(conn);
    setHomeData(h);
    pushToast("success", "已全部标记为已读");
  };

  const handleOpenPushBot = () => {
    const pushBot = bots.find((b) => b.receives_push) || bots[0];
    if (pushBot) void handleSelectBot(pushBot.id);
  };

  const handleAskChiefWithPrompt = async (prompt: string) => {
    const chief = bots.find((b) => b.pinned) || bots[0];
    if (!chief) return;
    await handleSelectBot(chief.id);
    setInput(prompt);
    requestAnimationFrame(() => textareaRef.current?.focus());
  };

  const handleQuickSendToChief = async (prompt: string) => {
    const chief = bots.find((b) => b.pinned) || bots[0];
    if (!chief) return;
    await handleSelectBot(chief.id);
    await handleSend(prompt, chief);
  };

  const requestNewChatConfirm = (targetBot?: BotProfile | null) => {
    const bot = targetBot || activeBot || bots.find((b) => b.pinned) || bots[0];
    if (!bot) return;
    if (busyByBotRef.current[bot.id]) {
      pushToast("warning", "当前回复进行中，请等待完成或先停止后再开启新对话");
      return;
    }
    setConfirmState({
      title: `开启「${bot.name}」的新对话？`,
      description:
        "重置后会开启干净的新会话上下文；旧聊天记录仍会保留在长期记忆与历史账本中。",
      confirmLabel: "开启新对话",
      onConfirm: () => {
        setConfirmState(null);
        void handleResetBot(bot.id)
          .then(() => pushToast("success", `已为「${bot.name}」开启新对话`))
          .catch((err) =>
            pushToast("error", err instanceof Error ? err.message : "重置会话失败")
          );
      },
    });
  };

  const handleExecuteSlashCommand = (cmd: SlashCommandItem) => {
    const action = cmd.action;
    switch (action.type) {
      case "new_chat":
        requestNewChatConfirm(activeBot);
        break;
      case "nav":
        if (action.view === "home") {
          setActiveView("home");
          if (conn) {
            fetchHome(conn).then(setHomeData).catch(() => {});
          }
        } else {
          setActiveView("tasks");
          if (conn) void refreshTasks(conn);
        }
        break;
      case "open_settings":
        setSettingsTab(action.tab);
        setSettingsOpen(true);
        break;
      case "set_mode":
        if (Object.values(busyByBotRef.current).some(Boolean)) {
          pushToast("warning", "当前有回复进行中，暂无法切换权限模式");
          return;
        }
        void handleModeChange(action.mode).catch((err) =>
          pushToast("error", err instanceof Error ? err.message : "切换权限模式失败")
        );
        break;
      case "set_theme":
        handleSetTheme(action.theme);
        break;
      case "open_search":
        if (activeView === "chat" && activeBot) {
          setSearchOpen(true);
        } else {
          pushToast("info", "请先进入对话页面再搜索聊天记录");
        }
        break;
    }
  };

  if (!conn) {
    return (
      <div className="pa-chat-canvas relative flex h-screen w-screen items-center justify-center p-6">
        <div className="pa-drag-region fixed inset-x-0 top-0 h-10" aria-hidden="true" />
        <form
          onSubmit={handleManualConnect}
          className="pa-modal-enter w-full max-w-md rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-6 shadow-[var(--shadow-popover)]"
        >
          <div className="mb-4 flex items-center gap-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-[var(--accent-primary)] text-white shadow-sm">
              <Bot className="h-5 w-5" />
            </div>
            <div>
              <h1 className="text-base font-semibold text-[var(--text-primary)]">
                Piro-bot Desktop
              </h1>
              <p className="text-xs text-[var(--text-secondary)]">
                连接到本机 `personal-agent --serve` 无头内核
              </p>
            </div>
          </div>

          <label className="block text-xs text-[var(--text-secondary)]">本机服务地址</label>
          <input
            value={connUrlInput}
            onChange={(e) => setConnUrlInput(e.target.value)}
            className="mt-1 mb-3 w-full rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-input)] px-3 py-2 text-sm text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
            placeholder="http://127.0.0.1:8765"
          />

          <label className="block text-xs text-[var(--text-secondary)]">Bearer Token</label>
          <input
            type="password"
            value={connTokenInput}
            onChange={(e) => setConnTokenInput(e.target.value)}
            className="mt-1 mb-4 w-full rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-input)] px-3 py-2 text-sm text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
            placeholder="粘贴启动握手里的 token"
          />

          {connError && (
            <div className="mb-3 rounded-xl border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-600 dark:text-rose-200">
              {connError}
            </div>
          )}

          <button
            type="submit"
            className="w-full rounded-xl bg-[var(--accent-primary)] py-2 text-sm font-medium text-white transition hover:bg-[var(--accent-primary-hover)]"
          >
            连接本机内核
          </button>
        </form>
      </div>
    );
  }

  const chiefBot = bots.find((b) => b.pinned) || bots[0] || null;
  const legacyBots = bots.filter((b) => b.id !== chiefBot?.id);
  const runningSessionWorkers = sessionWorkers.filter(
    (w) => w.status === "running" || w.status === "rework"
  ).length;
  const totalTasksBadgeCount = bgTasksBadgeCount + runningSessionWorkers;
  const anyBotBusy = Object.values(busyByBot).some(Boolean);

  return (
    <div
      className="relative flex h-screen w-screen overflow-hidden bg-[var(--bg-canvas)] text-[var(--text-primary)]"
      onDragOver={(e) => {
        if (activeView === "chat" && activeBot && e.dataTransfer?.types?.includes("Files")) {
          e.preventDefault();
          if (!dragActive) setDragActive(true);
        }
      }}
      onDragLeave={(e) => {
        if (!e.relatedTarget || !e.currentTarget.contains(e.relatedTarget as Node)) {
          setDragActive(false);
        }
      }}
      onDrop={handleDrop}
    >
      {/* Drag & Drop File Upload Overlay */}
      {dragActive && activeView === "chat" && activeBot && (
        <div className="pointer-events-none fixed inset-0 z-50 flex items-center justify-center bg-[var(--bg-overlay)] backdrop-blur-sm">
          <div className="pa-modal-enter flex flex-col items-center rounded-3xl border-2 border-dashed border-[var(--accent-primary)] bg-[var(--bg-surface-elevated)] px-12 py-10 text-center shadow-[var(--shadow-popover)]">
            <Upload className="mb-3 h-10 w-10 text-[var(--accent-text)]" />
            <div className="text-base font-semibold text-[var(--text-primary)]">
              松手上传给「{activeBot.name}」
            </div>
            <div className="mt-1 text-xs text-[var(--text-secondary)]">
              支持图片截图、文档与代码文件（最大 10 MiB，随时可一键撤销）
            </div>
          </div>
        </div>
      )}

      {/* Left Collapsible Sidebar */}
      <BotSidebar
        conn={conn}
        sidebarCollapsed={sidebarCollapsed}
        onToggleCollapse={() =>
          updatePreferences({ sidebarCollapsed: !preferences.sidebarCollapsed })
        }
        activeView={activeView}
        activeBotId={activeBotId}
        chiefBot={chiefBot}
        legacyBots={legacyBots}
        busyByBot={busyByBot}
        unreadByBot={unreadByBot}
        liveStatusByBot={liveStatusByBot}
        activeTasksBadgeCount={totalTasksBadgeCount}
        userProfile={userProfile}
        workspacePath={workspaceInfo.currentWorkspace || status?.workspace || ""}
        canSwitchWorkspace={canSwitchWorkspace}
        switchingWorkspace={switchingWorkspace}
        themePreference={preferences.theme}
        onCycleTheme={handleCycleTheme}
        onOpenCommandPalette={() => setPaletteOpen(true)}
        onPickAndSwitchWorkspace={() => void handlePickAndSwitchWorkspace()}
        onOpenWorkspaceSettings={() => {
          setSettingsTab("profile");
          setSettingsOpen(true);
        }}
        onSelectHome={() => {
          setActiveView("home");
          if (conn) {
            fetchHome(conn)
              .then((h) => setHomeData(h))
              .catch(() => {});
          }
        }}
        onSelectTasks={() => {
          setActiveView("tasks");
          if (conn) void refreshTasks(conn);
        }}
        onSelectBot={(botId) => void handleSelectBot(botId)}
        onEditBot={(bot) => {
          setEditingBot(bot);
          setBotEditorOpen(true);
        }}
        onOpenSettings={(tab) => {
          setSettingsTab(tab);
          setSettingsOpen(true);
        }}
      />

      {/* Right Main Area: Home Dashboard OR Tasks/Workers Panel OR Chat */}
      <div className="relative flex min-h-0 min-w-0 flex-1 flex-col bg-[var(--bg-canvas)]">
        {status && !status.is_ready && !onboardingOpen && (
          <div className="flex shrink-0 items-center justify-between gap-3 border-b border-amber-500/30 bg-amber-500/10 px-4 py-2 text-xs text-amber-700 dark:text-amber-200">
            <div className="flex min-w-0 items-center gap-2">
              <Sparkles className="h-3.5 w-3.5 shrink-0 text-amber-500" />
              <span className="truncate">还没有连接 AI 大脑，1 分钟完成配置即可开始对话。</span>
            </div>
            <button
              type="button"
              onClick={() => setOnboardingOpen(true)}
              className="shrink-0 rounded-lg bg-[var(--accent-primary)] px-3 py-1 text-[11px] font-semibold text-white transition hover:bg-[var(--accent-primary-hover)]"
            >
              立即配置
            </button>
          </div>
        )}
        {activeView === "tasks" ? (
          <TasksPanel
            conn={conn}
            tasks={bgTasks}
            loading={bgTasksLoading}
            sessionWorkers={sessionWorkers}
            hasCustomTitleBar={hasCustomTitleBar}
            onRefresh={() => (conn ? refreshTasks(conn) : Promise.resolve())}
            onResumeTask={handleResumeTask}
            onOpenChiefChat={handleOpenPushBot}
          />
        ) : activeView === "home" || !activeBot ? (
          <HomeDashboard
            conn={conn}
            data={homeData}
            loading={homeLoading}
            tasks={bgTasks}
            sessionWorkers={sessionWorkers}
            hasCustomTitleBar={hasCustomTitleBar}
            onSyncMail={handleSyncMail}
            onMarkAllRead={handleMarkAllRead}
            onOpenPushBot={handleOpenPushBot}
            onOpenTasks={() => {
              setActiveView("tasks");
              if (conn) void refreshTasks(conn);
            }}
            onOpenCommandPalette={() => setPaletteOpen(true)}
            voiceReady={voiceStatus ? voiceStatus.ready : undefined}
            onOpenVoiceSettings={() => {
              setSettingsTab("voice");
              setSettingsOpen(true);
            }}
            onVoiceToast={pushToast}
            onAskChiefWithPrompt={(p) => void handleAskChiefWithPrompt(p)}
            onQuickSendToChief={handleQuickSendToChief}
            onLocateWeather={handleLocateWeather}
            onRefreshWeather={handleRefreshWeather}
            onOpenWeatherSettings={() => {
              setSettingsTab("profile");
              setSettingsOpen(true);
            }}
          />
        ) : (
          <>
            {/* Active Bot Top Header (integrated drag bar + quick switchers) */}
            <header
              className={`pa-drag-region relative z-30 flex h-14 shrink-0 items-center justify-between gap-2 border-b border-[var(--border-subtle)] bg-[var(--bg-surface)]/90 px-4 backdrop-blur-md ${
                hasCustomTitleBar ? "pr-[152px]" : ""
              }`}
            >
              <div className="flex min-w-0 items-center gap-3">
                <BotAvatar
                  conn={conn}
                  shape={activeBot.avatar_shape}
                  color={activeBot.avatar_color}
                  artifactId={activeBot.avatar_artifact_id}
                  size={34}
                  pinned={activeBot.pinned}
                  name={activeBot.name}
                />
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="truncate text-[14.5px] font-semibold text-[var(--text-primary)]">
                      {activeBot.name}
                    </span>
                    <ChatHeaderQuickSwitchers
                      status={status}
                      models={models}
                      busy={anyBotBusy}
                      onSelectModel={handleSelectModel}
                      onModeChange={handleModeChange}
                      onError={(msg) => pushToast("error", msg)}
                      onOpenModelSettings={() => {
                        setSettingsTab("models");
                        setSettingsOpen(true);
                      }}
                    />
                  </div>
                  <div className="truncate text-[11.5px] text-[var(--text-secondary)]">
                    {liveHeaderStatus ? (
                      <span className="text-[var(--accent-text)]">{liveHeaderStatus}</span>
                    ) : (
                      <span>{activeBot.tagline || "在线 · 共享长期记忆"}</span>
                    )}
                  </div>
                </div>
              </div>

              <div className="pa-no-drag flex shrink-0 items-center gap-0.5">
                <button
                  type="button"
                  onClick={() => setSearchOpen((v) => !v)}
                  className={`rounded-lg p-2 transition ${
                    searchOpen
                      ? "bg-[var(--accent-soft)] text-[var(--accent-text)]"
                      : "text-[var(--text-muted)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                  }`}
                  title="搜索聊天记录 (Ctrl+F)"
                >
                  <Search className="h-4 w-4" />
                </button>
                <button
                  type="button"
                  disabled={activeBotBusy}
                  onClick={() => requestNewChatConfirm(activeBot)}
                  className="inline-flex items-center gap-1 rounded-lg px-2 py-1.5 text-xs text-[var(--text-secondary)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)] disabled:opacity-40"
                  title="开启新对话（清空当前上下文窗口，保留长期记忆）"
                >
                  <RotateCcw className="h-3.5 w-3.5" />
                  <span className="hidden lg:inline">新对话</span>
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setEditingBot(activeBot);
                    setBotEditorOpen(true);
                  }}
                  className="rounded-lg p-2 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                  title="编辑此助手的名字、头像与人设"
                >
                  <Pencil className="h-4 w-4" />
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setSettingsTab("models");
                    setSettingsOpen(true);
                  }}
                  className="rounded-lg p-2 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                  title="模型、外观、MCP 与权限设置"
                >
                  <Settings2 className="h-4 w-4" />
                </button>
              </div>
            </header>

            {/* Message Stream Wrapper (for floating search bar) */}
            <div className="relative flex min-h-0 flex-1 flex-col">
              <ChatSearchBar
                open={searchOpen}
                query={searchQuery}
                onQueryChange={setSearchQuery}
                matchCount={searchMatches.length}
                activeMatchIndex={searchMatchIdx}
                onPrev={() =>
                  setSearchMatchIdx((i) =>
                    searchMatches.length > 0 ? (i - 1 + searchMatches.length) % searchMatches.length : 0
                  )
                }
                onNext={() =>
                  setSearchMatchIdx((i) =>
                    searchMatches.length > 0 ? (i + 1) % searchMatches.length : 0
                  )
                }
                onClose={() => {
                  setSearchOpen(false);
                  setSearchQuery("");
                }}
              />

              <main
                ref={scrollRef}
                onScroll={handleScroll}
                onMouseUp={handleStreamMouseUp}
                className="pa-chat-canvas min-h-0 flex-1 overflow-y-auto px-4 py-5"
              >
                <div className="mx-auto max-w-3xl space-y-5">
                  {connError && (
                    <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-2.5 text-xs text-rose-600 dark:text-rose-200">
                      {connError}
                    </div>
                  )}

                  {actionError && (
                    <div className="flex items-center justify-between gap-3 rounded-xl border border-amber-500/30 bg-amber-500/10 px-4 py-2 text-xs text-amber-700 dark:text-amber-200">
                      <span className="break-all">{actionError}</span>
                      <button
                        type="button"
                        onClick={() => setActionError("")}
                        className="shrink-0 text-amber-600 hover:text-[var(--text-primary)] dark:text-amber-300"
                      >
                        <X className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  )}

                  {turns.length === 0 && !connError && (
                    <div className="py-16 text-center">
                      <div className="mx-auto mb-3 flex justify-center">
                        <BotAvatar
                          conn={conn}
                          shape={activeBot.avatar_shape}
                          color={activeBot.avatar_color}
                          artifactId={activeBot.avatar_artifact_id}
                          size={64}
                          pinned={activeBot.pinned}
                          name={activeBot.name}
                        />
                      </div>
                      <p className="text-base font-semibold text-[var(--text-primary)]">
                        {activeBot.name}
                      </p>
                      <p className="mx-auto mt-1 max-w-md text-xs text-[var(--text-secondary)]">
                        {activeBot.tagline || "已接入共享长期记忆，随时可以开始对话"}
                      </p>
                    </div>
                  )}

                  {turns.map((turn) => (
                    <MessageTurn
                      key={turn.id}
                      turn={turn}
                      conn={conn}
                      bot={activeBot}
                      userProfile={userProfile}
                      onQuoteImage={handleQuoteImage}
                      onQuoteText={handleQuoteText}
                      onResend={(text) => void handleSend(text)}
                      highlightQuery={searchOpen ? searchQuery : ""}
                      isSearchActiveTurn={activeSearchTurnId === turn.id}
                      onDecideApproval={handleDecideApproval}
                    />
                  ))}
                </div>
              </main>

              {/* Floating Scroll-to-Bottom Button */}
              {showScrollBtn && (
                <button
                  type="button"
                  onClick={() => scrollToBottom(true)}
                  className="absolute bottom-4 right-5 z-20 flex h-9 w-9 items-center justify-center rounded-full border border-[var(--border-default)] bg-[var(--bg-surface-elevated)] text-[var(--text-primary)] shadow-[var(--shadow-popover)] transition hover:bg-[var(--bg-surface-hover)]"
                  title="回到底部"
                >
                  <ArrowDown className="h-4 w-4" />
                </button>
              )}
            </div>

            {/* Floating Mouse-Selection Quote Popover */}
            {selectionPopup && (
              <div
                style={{
                  left: `${selectionPopup.x}px`,
                  top: `${selectionPopup.y}px`,
                }}
                className="fixed z-40 -translate-x-1/2 -translate-y-full"
                onMouseDown={(e) => e.preventDefault()}
              >
                <div className="pa-popover-enter flex items-center gap-1 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface-elevated)]/95 p-1 text-xs shadow-[var(--shadow-popover)] backdrop-blur">
                  <button
                    type="button"
                    onClick={handleApplyQuote}
                    className="inline-flex items-center gap-1 rounded-lg bg-[var(--accent-primary)] px-2.5 py-1 font-medium text-white hover:bg-[var(--accent-primary-hover)]"
                  >
                    <Quote className="h-3 w-3" />
                    引用
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      void navigator.clipboard?.writeText(selectionPopup.text);
                      setSelectionPopup(null);
                      window.getSelection()?.removeAllRanges();
                      pushToast("success", "已复制选中内容");
                    }}
                    className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                  >
                    <Copy className="h-3 w-3" />
                    复制
                  </button>
                </div>
              </div>
            )}

            {/* Bottom Composer Bar */}
            <ChatComposer
              conn={conn}
              botId={activeBot.id}
              botName={activeBot.name}
              activeBotBusy={activeBotBusy}
              shortcutsDisabled={
                settingsOpen ||
                paletteOpen ||
                onboardingOpen ||
                botEditorOpen ||
                Boolean(confirmState)
              }
              input={input}
              onInputChange={setInput}
              quotedDraft={quotedDraft}
              onClearQuote={() => setQuotedDraft("")}
              pendingAttachments={pendingAttachments}
              onRemovePendingAttachment={(att) => void handleRemovePendingAttachment(att)}
              sessionFiles={sessionFiles}
              onRevokeSessionFile={handleRevokeSessionFile}
              attachOpen={attachOpen}
              onToggleAttachOpen={() => setAttachOpen((v) => !v)}
              onCloseAttach={() => setAttachOpen(false)}
              attachPathInput={attachPathInput}
              onAttachPathChange={setAttachPathInput}
              attachSubmitting={attachSubmitting}
              onAttachSubmit={handleAttachSubmit}
              onUploadFiles={(files) => void handleUploadFiles(files)}
              onPaste={handlePaste}
              onSend={() => void handleSend()}
              onVoiceSendText={(text) => void handleSend(text)}
              voiceReady={voiceStatus ? voiceStatus.ready : undefined}
              voiceSuggestion={voiceStatus?.suggestion ?? null}
              onQuickEnableVoice={handleQuickEnableVoice}
              onOpenVoiceSettings={() => {
                setSettingsTab("voice");
                setSettingsOpen(true);
              }}
              onVoiceToast={pushToast}
              onExecuteSlashCommand={handleExecuteSlashCommand}
              onAbort={() => void handleAbort()}
              textareaRef={textareaRef}
              filePickerRef={filePickerRef}
            />
          </>
        )}
      </div>

      {/* Global Command Palette (Ctrl+K) */}
      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        status={status}
        models={models}
        themePreference={preferences.theme}
        sidebarCollapsed={sidebarCollapsed}
        canSwitchWorkspace={canSwitchWorkspace}
        onNavigateHome={() => {
          setActiveView("home");
          if (conn) {
            fetchHome(conn).then(setHomeData).catch(() => {});
          }
        }}
        onNavigateChat={handleOpenPushBot}
        onNavigateTasks={() => {
          setActiveView("tasks");
          if (conn) void refreshTasks(conn);
        }}
        onOpenSettings={(tab) => {
          setSettingsTab(tab);
          setSettingsOpen(true);
        }}
        onToggleVoiceCapsule={
          typeof window !== "undefined" && window.paDesktop?.toggleVoiceCapsule
            ? () => void window.paDesktop?.toggleVoiceCapsule?.()
            : undefined
        }
        onOpenOnboarding={() => setOnboardingOpen(true)}
        onSwitchWorkspace={() => void handlePickAndSwitchWorkspace()}
        onSelectModel={(profile) => {
          if (anyBotBusy) {
            pushToast("warning", "当前有回复进行中，暂无法切换模型");
            return;
          }
          void handleSelectModel(profile).catch((err) =>
            pushToast("error", err instanceof Error ? err.message : "切换模型失败")
          );
        }}
        onSelectMode={(mode) => {
          if (anyBotBusy) {
            pushToast("warning", "当前有回复进行中，暂无法切换权限模式");
            return;
          }
          void handleModeChange(mode).catch((err) =>
            pushToast("error", err instanceof Error ? err.message : "切换权限模式失败")
          );
        }}
        onSelectTheme={handleSetTheme}
        onNewChat={() => requestNewChatConfirm(activeBot)}
        onOpenSearch={() => {
          if (activeView === "chat" && activeBot) {
            setSearchOpen(true);
          } else if (chiefBot) {
            void handleSelectBot(chiefBot.id).then(() => setSearchOpen(true));
          }
        }}
        onToggleSidebar={() =>
          updatePreferences({ sidebarCollapsed: !preferences.sidebarCollapsed })
        }
        onSyncMail={() => void handleSyncMail()}
      />

      {/* Settings Modal (Two-column layout with Appearance & Shortcuts) */}
      <SettingsModal
        open={settingsOpen}
        initialTab={settingsTab}
        conn={conn}
        status={status}
        models={models}
        userProfile={userProfile}
        preferences={preferences}
        currentWorkspace={workspaceInfo.currentWorkspace || status?.workspace || ""}
        canSwitchWorkspace={canSwitchWorkspace}
        switchingWorkspace={switchingWorkspace}
        busy={anyBotBusy}
        onClose={() => setSettingsOpen(false)}
        onOpenOnboarding={() => setOnboardingOpen(true)}
        onPickAndSwitchWorkspace={handlePickAndSwitchWorkspace}
        onUpdatePreferences={updatePreferences}
        onModeChange={handleModeChange}
        onAllowFakeIpChange={handleAllowFakeIpChange}
        onSelectModel={handleSelectModel}
        onRefreshModels={handleRefreshModels}
        onUpdateUserProfile={handleUpdateUserProfile}
        onUploadUserAvatar={handleUploadUserAvatar}
        onWeatherUpdated={handleWeatherUpdated}
        onVoiceConfigChanged={setVoiceStatus}
      />

      {/* First-Run 3-Step Onboarding Wizard */}
      <OnboardingWizard
        open={onboardingOpen}
        conn={conn}
        status={status}
        models={models}
        userProfile={userProfile}
        workspacePath={workspaceInfo.currentWorkspace || status?.workspace || ""}
        suggestedDefaultWorkspace={workspaceInfo.suggestedDefaultWorkspace}
        canSwitchWorkspace={canSwitchWorkspace}
        switchingWorkspace={switchingWorkspace}
        onClose={() => {
          setOnboardingOpen(false);
          setOnboardingDismissed(true);
        }}
        onComplete={() => {
          setOnboardingOpen(false);
          setOnboardingDismissed(true);
          pushToast("success", "配置完成，开始和 Piro-bot 对话吧！");
        }}
        onRefreshModels={handleRefreshModels}
        onAllowFakeIpChange={handleAllowFakeIpChange}
        onModeChange={handleModeChange}
        onUpdateUserProfile={handleUpdateUserProfile}
        onLocateWeather={handleLocateWeather}
        onSwitchWorkspace={handleSwitchWorkspace}
        onPickAndSwitchWorkspace={handlePickAndSwitchWorkspace}
      />

      {/* Fullscreen Workspace Switching Overlay */}
      {switchingWorkspace && (
        <div className="fixed inset-0 z-[90] flex flex-col items-center justify-center bg-[var(--bg-overlay)] backdrop-blur-sm">
          <div className="pa-modal-enter flex flex-col items-center gap-3 rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface-elevated)] px-8 py-6 text-center shadow-[var(--shadow-popover)]">
            <Loader2 className="h-7 w-7 animate-spin text-[var(--accent-text)]" />
            <div className="text-sm font-semibold text-[var(--text-primary)]">
              正在切换工作文件夹并重启本地引擎…
            </div>
            <div className="text-xs text-[var(--text-secondary)]">通常只需要 1~3 秒，请稍候</div>
          </div>
        </div>
      )}

      {/* Bot Create / Edit Modal */}
      <BotEditorModal
        open={botEditorOpen}
        conn={conn}
        bot={editingBot}
        models={models}
        canDelete={bots.length > 1}
        onClose={() => setBotEditorOpen(false)}
        onSave={handleSaveBot}
        onUploadBotAvatar={handleUploadBotAvatar}
        onResetBot={handleResetBot}
        onDeleteBot={handleDeleteBot}
      />

      {/* Built-in Non-blocking Confirm Dialog */}
      <ConfirmDialog
        open={Boolean(confirmState)}
        title={confirmState?.title || ""}
        description={confirmState?.description || ""}
        confirmLabel={confirmState?.confirmLabel || "确定"}
        tone={confirmState?.tone}
        onConfirm={() => confirmState?.onConfirm()}
        onCancel={() => setConfirmState(null)}
      />

      {/* Floating Toast Notifications */}
      <ToastStack toasts={toasts} onDismiss={dismissToast} />
    </div>
  );
}
