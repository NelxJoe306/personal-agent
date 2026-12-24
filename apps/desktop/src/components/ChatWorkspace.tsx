"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowDown,
  Bot,
  Copy,
  Moon,
  Pencil,
  Quote,
  RotateCcw,
  Settings2,
  Sun,
  Upload,
  X,
  Zap,
} from "lucide-react";
import {
  abortChat,
  activateBot,
  attachFile,
  createBot,
  deleteBot,
  fetchHome,
  fetchStatus,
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
import { fileToBase64 } from "@/lib/files";
import { requestDeviceLocation } from "@/lib/location";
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
  WorkerActivityItem,
} from "@/lib/types";
import { BotAvatar } from "./BotAvatar";
import { BotEditorModal } from "./BotEditorModal";
import { type ActiveSidebarView, BotSidebar } from "./BotSidebar";
import { ChatComposer } from "./ChatComposer";
import { HomeDashboard } from "./HomeDashboard";
import { MessageTurn } from "./MessageTurn";
import { SettingsModal } from "./SettingsModal";
import { TasksPanel } from "./TasksPanel";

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

  // Sidebar & Modals
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [theme, setTheme] = useState<"dark" | "light">("dark");

  useEffect(() => {
    if (typeof window === "undefined") return;
    const saved = window.localStorage.getItem("pa_desktop_theme");
    const initial: "dark" | "light" = saved === "light" ? "light" : "dark";
    setTheme(initial);
    document.documentElement.dataset.theme = initial;
    window.paDesktop?.setTitleBarTheme?.(initial);
  }, []);

  const toggleTheme = useCallback(() => {
    setTheme((prev) => {
      const next: "dark" | "light" = prev === "dark" ? "light" : "dark";
      if (typeof window !== "undefined") {
        window.localStorage.setItem("pa_desktop_theme", next);
        document.documentElement.dataset.theme = next;
        window.paDesktop?.setTitleBarTheme?.(next);
      }
      return next;
    });
  }, []);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsTab, setSettingsTab] = useState<"models" | "mcp" | "feeds" | "profile">("models");
  const [botEditorOpen, setBotEditorOpen] = useState(false);
  const [editingBot, setEditingBot] = useState<BotProfile | null>(null);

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
            setConn({ url: normalized, token: qToken.trim() });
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

  // Keyboard shortcuts
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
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

  const handleSend = async (overrideText?: string) => {
    if (!conn || !activeBot || uploadingRef.current) return;
    const rawText = (overrideText ?? input).trim();
    const targetBotId = activeBot.id;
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

  const handleRevokeSessionFile = async (bindingId: string, filename: string) => {
    if (!conn) return;
    if (
      typeof window !== "undefined" &&
      !window.confirm(
        `确定要隐私撤回「${filename}」吗？\n\n撤回会同时从上下文及引用该文件的历史回复中脱敏抹除（显示为 [REDACTED]）。`
      )
    ) {
      return;
    }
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
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "撤销文件绑定失败");
    }
  };

  const handleModeChange = async (mode: "default" | "strict" | "plan" | "turbo") => {
    if (!conn) return;
    await setPermissionMode(conn, mode);
    const st = await fetchStatus(conn, activeBotId || undefined);
    setStatus(st);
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
  };

  const handleRefreshModels = async () => {
    if (!conn) return;
    const [st, mdls] = await Promise.all([
      fetchStatus(conn, activeBotId || undefined),
      listModels(conn),
    ]);
    setStatus(st);
    setModels(mdls);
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
    await syncMailNow(conn);
    const h = await fetchHome(conn);
    setHomeData(h);
  };

  const handleMarkAllRead = async () => {
    if (!conn) return;
    await markInboxRead(conn);
    const h = await fetchHome(conn);
    setHomeData(h);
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

  if (!conn) {
    return (
      <div className="flex h-screen w-screen items-center justify-center bg-[#0e1621] p-6">
        <form
          onSubmit={handleManualConnect}
          className="w-full max-w-md rounded-2xl border border-[#22303c] bg-[#17212b] p-6 shadow-xl"
        >
          <div className="mb-4 flex items-center gap-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-full bg-[#2b5278] text-white">
              <Bot className="h-5 w-5" />
            </div>
            <div>
              <h1 className="text-base font-semibold text-white">Piro-bot Desktop</h1>
              <p className="text-xs text-[#8ea1b5]">连接到本机 `personal-agent --serve` 无头内核</p>
            </div>
          </div>

          <label className="block text-xs text-[#8ea1b5]">本机服务地址</label>
          <input
            value={connUrlInput}
            onChange={(e) => setConnUrlInput(e.target.value)}
            className="mt-1 mb-3 w-full rounded-lg border border-[#22303c] bg-[#0e1621] px-3 py-2 text-sm text-white outline-none focus:border-[#5288c1]"
            placeholder="http://127.0.0.1:8765"
          />

          <label className="block text-xs text-[#8ea1b5]">Bearer Token</label>
          <input
            type="password"
            value={connTokenInput}
            onChange={(e) => setConnTokenInput(e.target.value)}
            className="mt-1 mb-4 w-full rounded-lg border border-[#22303c] bg-[#0e1621] px-3 py-2 text-sm text-white outline-none focus:border-[#5288c1]"
            placeholder="粘贴启动握手里的 token"
          />

          {connError && (
            <div className="mb-3 rounded-lg bg-rose-500/15 px-3 py-2 text-xs text-rose-200">
              {connError}
            </div>
          )}

          <button
            type="submit"
            className="w-full rounded-lg bg-[#2b5278] py-2 text-sm font-medium text-white transition hover:bg-[#35638f]"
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

  const activeModelShort = status?.resolved_model || status?.model || "未配置模型";
  const modeBadge = status?.permission_mode || "default";

  const formatTurnDatePill = (ts?: number): string => {
    if (!ts) return "";
    const d = new Date(ts > 1e11 ? ts : ts * 1000);
    if (Number.isNaN(d.getTime())) return "";
    const now = new Date();
    const sameDay = (a: Date, b: Date) =>
      a.getFullYear() === b.getFullYear() &&
      a.getMonth() === b.getMonth() &&
      a.getDate() === b.getDate();
    if (sameDay(d, now)) return "今天";
    const yest = new Date(now);
    yest.setDate(now.getDate() - 1);
    if (sameDay(d, yest)) return "昨天";
    return `${d.getMonth() + 1}月${d.getDate()}日`;
  };

  return (
    <div
      className="relative flex h-screen w-screen flex-col overflow-hidden"
      style={{ backgroundColor: "var(--bg-canvas)", color: "var(--text-primary)" }}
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
      {/* Seamless Electron Frameless Titlebar Strip */}
      <div
        className="pa-titlebar-drag flex h-[34px] shrink-0 items-center justify-between border-b px-3.5 text-[12px]"
        style={{
          backgroundColor: "var(--bg-titlebar)",
          borderColor: "var(--border-subtle)",
          color: "var(--text-secondary)",
        }}
      >
        <div className="flex items-center gap-2">
          <span className="inline-flex h-4 w-4 items-center justify-center rounded-md bg-gradient-to-br from-blue-500 to-indigo-600 text-[10px] font-bold text-white shadow-sm">
            P
          </span>
          <span className="font-semibold tracking-tight" style={{ color: "var(--text-primary)" }}>
            Piro Bot
          </span>
          <span className="hidden text-[11px] opacity-65 sm:inline">
            · {activeModelShort}
          </span>
        </div>
        {/* Leave ~136px clear on the right for Windows native titleBarOverlay controls */}
        <div className="pa-titlebar-nodrag flex items-center gap-1 pr-[136px]">
          <button
            type="button"
            onClick={toggleTheme}
            className="inline-flex h-6 items-center gap-1 rounded-md px-2 text-[11px] transition hover:bg-black/5 dark:hover:bg-white/[0.07]"
            style={{ color: "var(--text-secondary)" }}
            title={theme === "dark" ? "切换到浅色主题" : "切换到深色主题"}
          >
            {theme === "dark" ? <Sun className="h-3.5 w-3.5 text-amber-300" /> : <Moon className="h-3.5 w-3.5 text-indigo-500" />}
            <span>{theme === "dark" ? "浅色" : "深色"}</span>
          </button>
        </div>
      </div>

      <div className="relative flex min-h-0 flex-1 overflow-hidden">
      {/* Drag & Drop File Upload Overlay */}
      {dragActive && activeView === "chat" && activeBot && (
        <div className="pointer-events-none fixed inset-0 z-50 flex items-center justify-center bg-[#0e1621]/85 backdrop-blur-sm">
          <div className="flex flex-col items-center rounded-3xl border-2 border-dashed border-[#5288c1] bg-[#17212b]/95 px-12 py-10 text-center shadow-2xl">
            <Upload className="mb-3 h-10 w-10 text-[#6ab2f2]" />
            <div className="text-base font-semibold text-white">
              松手上传给「{activeBot.name}」
            </div>
            <div className="mt-1 text-xs text-[#8ea1b5]">
              支持图片截图、文档与代码文件（最大 10 MiB，随时可一键撤销）
            </div>
          </div>
        </div>
      )}

      {/* Left Collapsible Streamlined Route-2 Sidebar */}
      <BotSidebar
        conn={conn}
        sidebarCollapsed={sidebarCollapsed}
        onToggleCollapse={() => setSidebarCollapsed((v) => !v)}
        activeView={activeView}
        activeBotId={activeBotId}
        chiefBot={chiefBot}
        legacyBots={legacyBots}
        busyByBot={busyByBot}
        unreadByBot={unreadByBot}
        liveStatusByBot={liveStatusByBot}
        activeTasksBadgeCount={totalTasksBadgeCount}
        userProfile={userProfile}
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

      {/* Right Main Area: Home Dashboard OR Tasks/Workers Panel OR Piro-bot Chat */}
      <div
        className="relative flex min-h-0 min-w-0 flex-1 flex-col"
        style={{ backgroundColor: "var(--bg-canvas)" }}
      >
        {activeView === "tasks" ? (
          <TasksPanel
            tasks={bgTasks}
            loading={bgTasksLoading}
            sessionWorkers={sessionWorkers}
            onRefresh={() => (conn ? refreshTasks(conn) : Promise.resolve())}
            onResumeTask={handleResumeTask}
            onOpenChiefChat={handleOpenPushBot}
          />
        ) : activeView === "home" || !activeBot ? (
          <HomeDashboard
            data={homeData}
            loading={homeLoading}
            onSyncMail={handleSyncMail}
            onMarkAllRead={handleMarkAllRead}
            onOpenPushBot={handleOpenPushBot}
            onAskChiefWithPrompt={(p) => void handleAskChiefWithPrompt(p)}
            onLocateWeather={handleLocateWeather}
            onRefreshWeather={handleRefreshWeather}
            onOpenWeatherSettings={() => {
              setSettingsTab("profile");
              setSettingsOpen(true);
            }}
          />
        ) : (
          <>
            {/* Active Bot Top Header */}
            <header
              className="flex h-14 shrink-0 items-center justify-between border-b px-4 backdrop-blur-md"
              style={{
                backgroundColor: "var(--bg-surface)",
                borderColor: "var(--border-subtle)",
              }}
            >
              <div className="flex min-w-0 items-center gap-3">
                <BotAvatar
                  conn={conn}
                  shape={activeBot.avatar_shape}
                  color={activeBot.avatar_color}
                  artifactId={activeBot.avatar_artifact_id}
                  size={36}
                  pinned={activeBot.pinned}
                  name={activeBot.name}
                />
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="truncate text-[15px] font-semibold" style={{ color: "var(--text-heading)" }}>
                      {activeBot.name}
                    </span>
                    <button
                      type="button"
                      onClick={() => {
                        setSettingsTab("models");
                        setSettingsOpen(true);
                      }}
                      className={`inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase transition ${
                        modeBadge === "turbo"
                          ? "bg-amber-500/20 text-amber-300 hover:bg-amber-500/30"
                          : "bg-[#2b5278]/60 text-[#9ec4e6] hover:bg-[#2b5278]"
                      }`}
                      title="点击管理模型与权限"
                    >
                      {modeBadge === "turbo" && <Zap className="h-2.5 w-2.5" />}
                      {modeBadge}
                    </button>
                  </div>
                  <div className="truncate text-[12px] text-[#8ea1b5]">
                    {liveHeaderStatus ? (
                      <span className="text-[#6ab2f2]">{liveHeaderStatus}</span>
                    ) : (
                      <span>
                        在线 · {activeModelShort}
                        {activeBot.tagline ? ` · ${activeBot.tagline}` : ""}
                      </span>
                    )}
                  </div>
                </div>
              </div>

              <div className="flex items-center gap-1">
                <button
                  type="button"
                  disabled={activeBotBusy}
                  onClick={() => {
                    if (
                      typeof window !== "undefined" &&
                      !window.confirm(
                        `确定要重置「${activeBot.name}」的当前对话上下文吗？\n\n重置后会开启干净的新会话；旧聊天记录仍会保留在长期记忆与历史账本中。`
                      )
                    ) {
                      return;
                    }
                    void handleResetBot(activeBot.id);
                  }}
                  className="inline-flex items-center gap-1 rounded-lg px-2 py-1.5 text-xs text-[#8ea1b5] transition hover:bg-white/[0.06] hover:text-white disabled:opacity-40"
                  title="开启新对话（清空当前上下文窗口，保留长期记忆）"
                >
                  <RotateCcw className="h-3.5 w-3.5" />
                  <span className="hidden sm:inline">新对话</span>
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setEditingBot(activeBot);
                    setBotEditorOpen(true);
                  }}
                  className="rounded-lg p-2 text-[#8ea1b5] transition hover:bg-white/[0.06] hover:text-white"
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
                  className="rounded-lg p-2 text-[#8ea1b5] transition hover:bg-white/[0.06] hover:text-white"
                  title="模型、MCP 与权限设置"
                >
                  <Settings2 className="h-4 w-4" />
                </button>
              </div>
            </header>

            {/* Message Stream (supports mouse-selection floating Quote!) */}
            <main
              ref={scrollRef}
              onScroll={handleScroll}
              onMouseUp={handleStreamMouseUp}
              className="pa-chat-canvas min-h-0 flex-1 overflow-y-auto px-4 py-5"
            >
              <div className="mx-auto max-w-3xl space-y-5">
                {connError && (
                  <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-2.5 text-xs text-rose-200">
                    {connError}
                  </div>
                )}

                {actionError && (
                  <div className="flex items-center justify-between gap-3 rounded-xl border border-amber-500/30 bg-amber-500/10 px-4 py-2 text-xs text-amber-200">
                    <span className="break-all">{actionError}</span>
                    <button
                      type="button"
                      onClick={() => setActionError("")}
                      className="shrink-0 text-amber-300 hover:text-white"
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
                    <p className="text-base font-semibold text-white">{activeBot.name}</p>
                    <p className="mx-auto mt-1 max-w-md text-xs text-[#8ea1b5]">
                      {activeBot.tagline || "已接入共享长期记忆，随时可以开始对话"}
                    </p>
                  </div>
                )}

                {turns.map((turn, idx) => {
                  const curTs = turn.userTimestamp || turn.assistantTimestamp;
                  const prevTs = idx > 0 ? turns[idx - 1].userTimestamp || turns[idx - 1].assistantTimestamp : 0;
                  const curLabel = formatTurnDatePill(curTs);
                  const prevLabel = formatTurnDatePill(prevTs);
                  const showDateDivider = Boolean(curLabel && curLabel !== prevLabel);
                  return (
                    <React.Fragment key={turn.id}>
                      {showDateDivider && (
                        <div className="flex items-center justify-center py-1">
                          <span
                            className="rounded-full border px-3 py-0.5 text-[11px] font-medium"
                            style={{
                              backgroundColor: "var(--bg-surface)",
                              borderColor: "var(--border-subtle)",
                              color: "var(--text-muted)",
                            }}
                          >
                            {curLabel}
                          </span>
                        </div>
                      )}
                      <MessageTurn
                        turn={turn}
                        conn={conn}
                        bot={activeBot}
                        userProfile={userProfile}
                        onQuoteImage={handleQuoteImage}
                        onDecideApproval={handleDecideApproval}
                      />
                    </React.Fragment>
                  );
                })}
              </div>
            </main>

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
                <div className="flex items-center gap-1 rounded-xl border border-[#354c61] bg-[#17212b]/95 p-1 text-xs shadow-2xl backdrop-blur">
                  <button
                    type="button"
                    onClick={handleApplyQuote}
                    className="inline-flex items-center gap-1 rounded-lg bg-[#2b5278] px-2.5 py-1 font-medium text-white hover:bg-[#386996]"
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
                    }}
                    className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-slate-300 hover:bg-white/[0.08] hover:text-white"
                  >
                    <Copy className="h-3 w-3" />
                    复制
                  </button>
                </div>
              </div>
            )}

            {/* Floating Scroll-to-Bottom Button */}
            {showScrollBtn && (
              <button
                type="button"
                onClick={() => scrollToBottom(true)}
                className="absolute bottom-24 right-6 z-20 flex h-9 w-9 items-center justify-center rounded-full border border-[#22303c] bg-[#17212b]/95 text-slate-200 shadow-lg hover:bg-[#22303c]"
                title="回到底部"
              >
                <ArrowDown className="h-4 w-4" />
              </button>
            )}

            {/* Bottom Composer Bar */}
            <ChatComposer
              botName={activeBot.name}
              activeBotBusy={activeBotBusy}
              input={input}
              onInputChange={setInput}
              quotedDraft={quotedDraft}
              onClearQuote={() => setQuotedDraft("")}
              pendingAttachments={pendingAttachments}
              onRemovePendingAttachment={(att) => void handleRemovePendingAttachment(att)}
              sessionFiles={sessionFiles}
              onRevokeSessionFile={(id, name) => void handleRevokeSessionFile(id, name)}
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
              onAbort={() => void handleAbort()}
              textareaRef={textareaRef}
              filePickerRef={filePickerRef}
            />
          </>
        )}
      </div>

      {/* Settings Modal (Models / Profiles / Permissions + User Profile & Avatar) */}
      <SettingsModal
        open={settingsOpen}
        initialTab={settingsTab}
        conn={conn}
        status={status}
        models={models}
        userProfile={userProfile}
        busy={Object.values(busyByBot).some(Boolean)}
        onClose={() => setSettingsOpen(false)}
        onModeChange={handleModeChange}
        onAllowFakeIpChange={handleAllowFakeIpChange}
        onSelectModel={handleSelectModel}
        onRefreshModels={handleRefreshModels}
        onUpdateUserProfile={handleUpdateUserProfile}
        onUploadUserAvatar={handleUploadUserAvatar}
        onWeatherUpdated={handleWeatherUpdated}
      />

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
      </div>
    </div>
  );
}
