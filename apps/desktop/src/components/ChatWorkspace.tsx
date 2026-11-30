"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowDown,
  Bot,
  Copy,
  Home,
  PanelLeftClose,
  PanelLeftOpen,
  Paperclip,
  Pencil,
  Plus,
  Quote,
  Search,
  Send,
  Settings2,
  Square,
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
  listBots,
  listFiles,
  listModels,
  markInboxRead,
  resetBot,
  resolveApproval,
  revokeFile,
  selectModel,
  sendChatMessage,
  setPermissionMode,
  subscribeGlobalEvents,
  syncMailNow,
  updateBot,
  updateUserProfile,
  uploadAvatar,
  uploadFile,
} from "@/lib/api";
import { fileToBase64 } from "@/lib/files";
import { extractArtifactIds, isLoopbackHttpUrl } from "@/lib/sse";
import type {
  ApprovalPayload,
  AttachedFile,
  BotProfile,
  ChatTurn,
  ConnectionInfo,
  HomeDashboardData,
  ModelsResponse,
  ServerStatus,
  StoredMessage,
  TurnTelemetry,
  UserProfile,
} from "@/lib/types";
import { BotAvatar, UserAvatar } from "./BotAvatar";
import { BotEditorModal } from "./BotEditorModal";
import { HomeDashboard } from "./HomeDashboard";
import { MessageTurn } from "./MessageTurn";
import { SettingsModal } from "./SettingsModal";

const STORAGE_KEY = "pa_desktop_connection_v1";
const MAX_UPLOAD_BYTES = 10 * 1024 * 1024;
const QUOTE_PREFIX_RE = /^\[引用\]\n((?:> .*\n)+)\n([\s\S]*)$/;

function friendlyToolStatus(toolName: string, shortArg = ""): string {
  const n = toolName.toLowerCase();
  const arg = shortArg.toLowerCase();
  if (n === "share_image") return "正在整理截图...";
  if (n.includes("email") || n.includes("mail") || n === "list_threads") return "正在查阅邮件...";
  if (n === "web_fetch" || n === "manage_browser" || arg.includes("ego-browser")) {
    return "正在查看网页...";
  }
  if (n === "run_subagents" || n === "dispatch_coding_task") return "正在协同处理...";
  if (n === "search_ledger" || n === "fetch_messages") return "正在回忆记忆...";
  if (n === "read" || n === "read_attached_file") return "正在查阅内容...";
  return "正在处理...";
}

function parseQuotedMessage(raw: string): { quote: string; body: string } {
  const m = raw.match(QUOTE_PREFIX_RE);
  if (!m) return { quote: "", body: raw };
  const quote = m[1]
    .split("\n")
    .filter((l) => l.startsWith("> "))
    .map((l) => l.slice(2))
    .join("\n")
    .trim();
  return { quote, body: m[2] };
}

function formatQuotedPayload(quote: string, body: string): string {
  const cleanQ = quote.trim();
  if (!cleanQ) return body;
  const quotedLines = cleanQ
    .split(/\r?\n/)
    .map((l) => `> ${l}`)
    .join("\n");
  return `[引用]\n${quotedLines}\n\n${body}`;
}

function storedMessagesToTurns(
  messages: StoredMessage[],
  defaultContextWindow = 1_000_000
): ChatTurn[] {
  const turns: ChatTurn[] = [];
  let current: ChatTurn | null = null;
  let seq = 0;

  let turnDurationMs = 0;
  let turnToolCalls = 0;
  let turnInTok = 0;
  let turnOutTok = 0;
  let turnCacheRead = 0;
  let turnCacheWrite = 0;
  let turnLastTotalTok = 0;
  let turnProvider = "";
  let turnModel = "";
  let turnThinking = "";
  let persistedTelemetry: TurnTelemetry | undefined;

  const resetAcc = () => {
    turnDurationMs = 0;
    turnToolCalls = 0;
    turnInTok = 0;
    turnOutTok = 0;
    turnCacheRead = 0;
    turnCacheWrite = 0;
    turnLastTotalTok = 0;
    turnProvider = "";
    turnModel = "";
    turnThinking = "";
    persistedTelemetry = undefined;
  };

  const finalizeCurrent = () => {
    if (!current) return;
    if (persistedTelemetry) {
      current.telemetry = persistedTelemetry;
    } else if (turnDurationMs > 0 || turnProvider || turnModel || turnLastTotalTok > 0) {
      const totalPrompt = turnInTok + turnCacheRead + turnCacheWrite;
      const cacheHitRate =
        totalPrompt > 0 ? Math.round((turnCacheRead / totalPrompt) * 1000) / 10 : -1;
      current.telemetry = {
        duration_ms: turnDurationMs,
        model_calls: seq,
        estimated_tokens: turnLastTotalTok || turnInTok + turnOutTok + turnCacheRead + turnCacheWrite,
        context_window: defaultContextWindow,
        tool_calls: turnToolCalls,
        input_tokens: turnInTok,
        output_tokens: turnOutTok,
        cache_read_tokens: turnCacheRead,
        cache_write_tokens: turnCacheWrite,
        cache_hit_rate: cacheHitRate,
        provider: turnProvider,
        model: turnModel,
        thinking_level: turnThinking,
      };
    }
    turns.push(current);
    current = null;
    resetAcc();
  };

  for (const m of messages) {
    if (m.role === "user") {
      const parsed = parseQuotedMessage(m.text || "");
      // Consecutive UserMessage within a short window before any assistant/tool output represents a persisted mid-turn steer
      const msgTs = m.timestamp || 0;
      const withinSteerWindow =
        !msgTs || !current?.userTimestamp || Math.abs(msgTs - current.userTimestamp) <= 600_000;
      if (
        current &&
        !current.assistantText &&
        !current.errorMessage &&
        turnToolCalls === 0 &&
        withinSteerWindow
      ) {
        current.steeredMessages = [
          ...(current.steeredMessages || []),
          {
            text: parsed.body,
            quote: parsed.quote || undefined,
            timestamp: m.timestamp || Date.now(),
          },
        ];
        continue;
      }
      finalizeCurrent();
      seq += 1;
      current = {
        id: m.id || `hist-${seq}`,
        userText: parsed.body,
        userQuote: parsed.quote || undefined,
        userTimestamp: m.timestamp || Date.now(),
        assistantText: "",
        assistantTimestamp: m.timestamp || Date.now(),
        approvals: [],
        artifactIds: [],
        status: "completed",
      };
    } else if (m.role === "assistant") {
      if (!current) {
        // Standalone proactive push message (e.g., inside 信息推送 Bot)
        seq += 1;
        turns.push({
          id: m.id || `push-${seq}`,
          userText: "",
          userTimestamp: m.timestamp || Date.now(),
          assistantText: m.text || "",
          assistantTimestamp: m.timestamp || Date.now(),
          isPush: true,
          approvals: [],
          artifactIds: extractArtifactIds(m.text || ""),
          telemetry: m.telemetry,
          status: "completed",
        });
        continue;
      }
      if (m.text) {
        current.assistantText = current.assistantText
          ? `${current.assistantText}\n\n${m.text}`
          : m.text;
        for (const id of extractArtifactIds(m.text)) {
          if (!current.artifactIds.includes(id)) current.artifactIds.push(id);
        }
      }
      if (m.stop_reason === "error" || (m.error && !current.assistantText)) {
        current.status = "error";
        if (m.error) current.errorMessage = m.error;
      }
      if (typeof m.duration_ms === "number" && m.duration_ms > 0) {
        turnDurationMs += m.duration_ms;
      }
      if (m.provider) turnProvider = m.provider;
      if (m.model) turnModel = m.model;
      if (m.thinking_level) turnThinking = m.thinking_level;
      if (m.usage && typeof m.usage === "object") {
        turnInTok += Number(m.usage.input || 0);
        turnOutTok += Number(m.usage.output || 0);
        turnCacheRead += Number(m.usage.cache_read || 0);
        turnCacheWrite += Number(m.usage.cache_write || 0);
        const tot = Number(m.usage.total_tokens || 0);
        if (tot > 0) turnLastTotalTok = tot;
      }
      if (m.telemetry) {
        persistedTelemetry = m.telemetry;
      }
      current.assistantTimestamp = m.timestamp || current.assistantTimestamp;
    } else if (m.role === "tool_result" && current) {
      turnToolCalls += 1;
      for (const id of extractArtifactIds(m.text)) {
        if (!current.artifactIds.includes(id)) current.artifactIds.push(id);
      }
    }
  }
  finalizeCurrent();
  return turns;
}

export function ChatWorkspace() {
  const [conn, setConn] = useState<ConnectionInfo | null>(null);
  const [connUrlInput, setConnUrlInput] = useState("http://127.0.0.1:8765");
  const [connTokenInput, setConnTokenInput] = useState("");
  const [connError, setConnError] = useState("");

  const [status, setStatus] = useState<ServerStatus | null>(null);
  const [models, setModels] = useState<ModelsResponse | null>(null);
  const [attachedFiles, setAttachedFiles] = useState<AttachedFile[]>([]);

  // Multi-Bot & Home state (null activeBotId = Home Dashboard!)
  const [bots, setBots] = useState<BotProfile[]>([]);
  const [userProfile, setUserProfile] = useState<UserProfile>({
    name: "你",
    avatar_artifact_id: "",
    avatar_color: "#2b5278",
  });
  const [activeBotId, setActiveBotId] = useState<string | null>(null);
  const [unreadByBot, setUnreadByBot] = useState<Record<string, number>>({});
  const [homeData, setHomeData] = useState<HomeDashboardData | null>(null);
  const [homeLoading, setHomeLoading] = useState(false);

  // Sidebar & Modals
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [botSearchOpen, setBotSearchOpen] = useState(false);
  const [botSearchQuery, setBotSearchQuery] = useState("");
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsTab, setSettingsTab] = useState<"models" | "profile">("models");
  const [botEditorOpen, setBotEditorOpen] = useState(false);
  const [editingBot, setEditingBot] = useState<BotProfile | null>(null);

  // Per-Bot Chat state (supports concurrent Bots, instant switching without abort, and mid-turn steering)
  const [turnsByBot, setTurnsByBot] = useState<Record<string, ChatTurn[]>>({});
  const [busyByBot, setBusyByBot] = useState<Record<string, boolean>>({});
  const [liveStatusByBot, setLiveStatusByBot] = useState<Record<string, string>>({});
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
  const busyByBotRef = useRef<Record<string, boolean>>({});
  const needBreakAfterToolRef = useRef<Record<string, boolean>>({});
  activeBotIdRef.current = activeBotId;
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

  const refreshCore = useCallback(async (activeConn: ConnectionInfo) => {
    setHomeLoading(true);
    try {
      const [st, botsRes, mdls, files, home] = await Promise.all([
        fetchStatus(activeConn),
        listBots(activeConn),
        listModels(activeConn),
        listFiles(activeConn),
        fetchHome(activeConn),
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
    } finally {
      setHomeLoading(false);
    }
  }, []);

  const handleSelectBot = useCallback(
    async (botId: string) => {
      if (!conn) return;
      try {
        setActionError("");
        setSelectionPopup(null);
        setQuotedDraft("");
        const res = await activateBot(conn, botId);
        setActiveBotId(botId);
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
        if (frame.event === "webhook_delivery" || frame.event === "notification") {
          const title = String(d.title || "新消息推送");
          const body = String(d.body || d.event_type || "");
          const targetBotId = typeof d.bot_id === "string" ? d.bot_id : "";
          const sessionId = typeof d.session_id === "string" ? d.session_id : "";
          window.paDesktop?.notify(title, body, targetBotId || sessionId);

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
          setBusyByBot((prev) => ({ ...prev, [botId]: true }));
          setLiveStatusByBot((prev) => ({ ...prev, [botId]: "思考中..." }));
          needBreakAfterToolRef.current[botId] = false;
          updateBotTurn(botId, turnId, (t) => ({
            ...t,
            id: turnId || t.id,
            liveStatus: "思考中...",
          }));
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
          const preview = String(d.preview || "");
          const explicitArtIds = Array.isArray(d.artifact_ids)
            ? d.artifact_ids.filter((x): x is string => typeof x === "string")
            : [];
          setLiveStatusByBot((prev) => ({ ...prev, [botId]: "思考中..." }));
          updateBotTurn(botId, turnId, (t) => {
            const arts = new Set(t.artifactIds);
            for (const id of explicitArtIds) arts.add(id);
            for (const id of extractArtifactIds(preview)) arts.add(id);
            return { ...t, liveStatus: "思考中...", artifactIds: Array.from(arts) };
          });
        } else if (frame.event === "bot_subagent_event") {
          setLiveStatusByBot((prev) => ({ ...prev, [botId]: "正在协同处理..." }));
          updateBotTurn(botId, turnId, (t) => ({ ...t, liveStatus: "正在协同处理..." }));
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
          if (activeBotIdRef.current !== botId) {
            setUnreadByBot((prev) => ({
              ...prev,
              [botId]: (prev[botId] || 0) + 1,
            }));
          }
          Promise.all([fetchStatus(conn), listBots(conn)])
            .then(([st, bRes]) => {
              setStatus(st);
              setBots(bRes.bots);
            })
            .catch(() => {});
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

    return () => {
      globalAbort.abort();
      unsubFocus?.();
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
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setSidebarCollapsed(false);
        setBotSearchOpen(true);
      } else if (e.key === "Escape") {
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
    const rawText = (overrideText ?? input).trim();
    if (!rawText || !conn || !activeBot) return;

    const targetBotId = activeBot.id;
    const quote = quotedDraft.trim();
    const wireMessage = formatQuotedPayload(quote, rawText);
    const nowMs = Date.now();
    const wasBusy = Boolean(busyByBotRef.current[targetBotId]);

    if (overrideText === undefined) setInput("");
    setQuotedDraft("");
    setSelectionPopup(null);
    setActionError("");
    pinnedRef.current = true;

    if (wasBusy) {
      // Mid-turn steering: immediately render user interjection without aborting the active turn
      const steerItem = { text: rawText, quote: quote || undefined, timestamp: nowMs };
      updateBotTurn(targetBotId, "", (t) => ({
        ...t,
        steeredMessages: [...(t.steeredMessages || []), steerItem],
      }));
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
            const list = (prev[targetBotId] || []).map((t) =>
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
                ...list,
                {
                  id: res.turn_id,
                  userText: rawText,
                  userQuote: quote || undefined,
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
      if (res.turn_id && res.turn_id !== tempId) {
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

  const handleAttachSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!conn || attachSubmitting) return;
    const rel = attachPathInput.trim();
    if (!rel) return;
    const targetBotId = activeBotId || undefined;
    setAttachSubmitting(true);
    setActionError("");
    try {
      await attachFile(conn, rel, targetBotId);
      const res = await listFiles(conn, targetBotId);
      setAttachedFiles(res.files);
      setAttachPathInput("");
      setAttachOpen(false);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "附加文件失败");
    } finally {
      setAttachSubmitting(false);
    }
  };

  const handleUploadFiles = async (files: File[]) => {
    if (!conn || files.length === 0 || uploadingRef.current) return;
    const targetBotId = activeBotId || undefined;
    uploadingRef.current = true;
    setAttachSubmitting(true);
    setActionError("");
    try {
      for (const file of files) {
        if (file.size > MAX_UPLOAD_BYTES) {
          throw new Error(`文件 "${file.name}" 超过 10 MiB 大小限制。`);
        }
        const b64 = await fileToBase64(file);
        const safeName =
          file.name && file.name !== "image.png"
            ? file.name
            : `clipboard-${new Date().toISOString().replace(/[:.]/g, "-")}.png`;
        await uploadFile(conn, safeName, b64, file.type || "", targetBotId);
      }
      const res = await listFiles(conn, targetBotId);
      setAttachedFiles(res.files);
      setAttachOpen(false);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "上传附件失败");
    } finally {
      uploadingRef.current = false;
      setAttachSubmitting(false);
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
    if (!conn || !activeBot) return;
    const dropped = Array.from(e.dataTransfer?.files || []);
    if (dropped.length > 0) {
      void handleUploadFiles(dropped);
    }
  };

  const handleRevoke = async (bindingId: string) => {
    if (!conn) return;
    const targetBotId = activeBotId || undefined;
    try {
      setActionError("");
      await revokeFile(conn, bindingId, targetBotId);
      const res = await listFiles(conn, targetBotId);
      setAttachedFiles(res.files);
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
    if (activeBotId === botId) {
      setActiveBotId(null);
    }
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
              <h1 className="text-base font-semibold text-white">Personal Agent Desktop</h1>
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

  const pinnedBot = bots.find((b) => b.pinned) || null;
  const otherBots = bots.filter((b) => b.id !== pinnedBot?.id);
  const queryLow = botSearchQuery.trim().toLowerCase();
  const filteredOtherBots = queryLow
    ? otherBots.filter(
        (b) =>
          b.name.toLowerCase().includes(queryLow) ||
          (b.tagline || "").toLowerCase().includes(queryLow)
      )
    : otherBots;
  const showPinnedHero =
    pinnedBot &&
    (!queryLow ||
      pinnedBot.name.toLowerCase().includes(queryLow) ||
      (pinnedBot.tagline || "").toLowerCase().includes(queryLow));

  const activeModelShort = status?.resolved_model || status?.model || "未配置模型";
  const modeBadge = status?.permission_mode || "default";

  return (
    <div
      className="relative flex h-screen w-screen overflow-hidden bg-[#0e1621] text-[#f1f5f9]"
      onDragOver={(e) => {
        if (activeBot && e.dataTransfer?.types?.includes("Files")) {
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
      {dragActive && activeBot && (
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

      {/* Left Collapsible Bot Roster Sidebar (Grok / Reference Screenshot 3 style) */}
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
              onClick={() => {
                setActiveBotId(null);
                if (conn) {
                  fetchHome(conn)
                    .then((h) => setHomeData(h))
                    .catch(() => {});
                }
              }}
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
                  onClick={() => setBotSearchOpen((v) => !v)}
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
                  onClick={() => {
                    setEditingBot(null);
                    setBotEditorOpen(true);
                  }}
                  className="rounded-full p-1.5 text-[#8ea1b5] transition hover:bg-white/[0.06] hover:text-white"
                  title="新建 Bot"
                >
                  <Plus className="h-4 w-4" />
                </button>
              </>
            )}
            <button
              type="button"
              onClick={() => setSidebarCollapsed((v) => !v)}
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
              onChange={(e) => setBotSearchQuery(e.target.value)}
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
              onClick={() => setActiveBotId(null)}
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

          {/* Pinned Hero Bot Card (always clickable — switching never interrupts active Bots!) */}
          {showPinnedHero && pinnedBot && (
            <div className="mb-3">
              {sidebarCollapsed ? (
                <button
                  type="button"
                  onClick={() => void handleSelectBot(pinnedBot.id)}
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
                    onClick={() => void handleSelectBot(pinnedBot.id)}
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
                    onClick={() => {
                      setEditingBot(pinnedBot);
                      setBotEditorOpen(true);
                    }}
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
                    onClick={() => void handleSelectBot(bot.id)}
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
                    onClick={() => void handleSelectBot(bot.id)}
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
                    onClick={() => {
                      setEditingBot(bot);
                      setBotEditorOpen(true);
                    }}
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
                onClick={() => {
                  setSettingsTab("profile");
                  setSettingsOpen(true);
                }}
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
                onClick={() => {
                  setSettingsTab("models");
                  setSettingsOpen(true);
                }}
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
                onClick={() => {
                  setSettingsTab("profile");
                  setSettingsOpen(true);
                }}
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
                onClick={() => {
                  setSettingsTab("models");
                  setSettingsOpen(true);
                }}
                className="rounded-xl p-2 text-[#8ea1b5] transition hover:bg-white/[0.06] hover:text-white"
                title="模型与权限设置"
              >
                <Settings2 className="h-4 w-4" />
              </button>
            </div>
          )}
        </div>
      </aside>

      {/* Right Main Area: Home Dashboard OR Selected Bot IM Chat */}
      <div className="relative flex min-h-0 min-w-0 flex-1 flex-col bg-[#0e1621]">
        {!activeBot ? (
          <HomeDashboard
            data={homeData}
            loading={homeLoading}
            onSyncMail={handleSyncMail}
            onMarkAllRead={handleMarkAllRead}
            onOpenPushBot={handleOpenPushBot}
            onAskChiefWithPrompt={(p) => void handleAskChiefWithPrompt(p)}
          />
        ) : (
          <>
            {/* Active Bot Top Header */}
            <header className="flex h-14 shrink-0 items-center justify-between border-b border-[#22303c] bg-[#17212b]/95 px-4 backdrop-blur">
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
                    <span className="truncate text-[15px] font-semibold text-white">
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
                  onClick={() => {
                    setEditingBot(activeBot);
                    setBotEditorOpen(true);
                  }}
                  className="rounded-lg p-2 text-[#8ea1b5] transition hover:bg-white/[0.06] hover:text-white"
                  title="编辑此 Bot 的名字、头像与人设"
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
                  title="模型与权限设置"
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

                {turns.map((turn) => (
                  <MessageTurn
                    key={turn.id}
                    turn={turn}
                    conn={conn}
                    bot={activeBot}
                    userProfile={userProfile}
                    onQuoteImage={handleQuoteImage}
                    onDecideApproval={handleDecideApproval}
                  />
                ))}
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
            <footer className="shrink-0 border-t border-[#22303c] bg-[#17212b] px-4 py-2.5">
              <div className="mx-auto max-w-3xl">
                {/* Quoted Selection Preview Chip */}
                {quotedDraft && (
                  <div className="mb-2 flex items-start gap-2 rounded-xl border-l-[3px] border-[#e28743] bg-[#e28743]/[0.12] px-3 py-2 text-xs">
                    <Quote className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#e28743]" />
                    <div className="min-w-0 flex-1">
                      <div className="text-[11px] font-semibold text-[#e28743]">引用内容</div>
                      <div className="line-clamp-2 whitespace-pre-wrap text-slate-200">
                        {quotedDraft}
                      </div>
                    </div>
                    <button
                      type="button"
                      onClick={() => setQuotedDraft("")}
                      className="rounded p-0.5 text-[#8ea1b5] hover:bg-white/[0.08] hover:text-white"
                      title="取消引用"
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </div>
                )}

                {attachedFiles.length > 0 && (
                  <div className="mb-2 flex flex-wrap gap-1.5">
                    {attachedFiles.map((f) => (
                      <span
                        key={f.id}
                        className="inline-flex items-center gap-1.5 rounded-full border border-[#22303c] bg-[#0e1621] px-2.5 py-0.5 text-[11px] text-[#6ab2f2]"
                      >
                        <span>
                          {f.filename} v{f.version}
                        </span>
                        <button
                          type="button"
                          onClick={() => void handleRevoke(f.id)}
                          className="text-slate-400 hover:text-rose-300"
                          title="撤销该文件绑定"
                        >
                          <X className="h-3 w-3" />
                        </button>
                      </span>
                    ))}
                  </div>
                )}

                {attachOpen && (
                  <form
                    onSubmit={handleAttachSubmit}
                    className="mb-2 flex items-center gap-2 rounded-xl border border-[#22303c] bg-[#0e1621] p-2"
                  >
                    <input
                      ref={filePickerRef}
                      type="file"
                      multiple
                      className="hidden"
                      onChange={(e) => {
                        const chosen = Array.from(e.target.files || []);
                        e.target.value = "";
                        if (chosen.length > 0) void handleUploadFiles(chosen);
                      }}
                    />
                    <button
                      type="button"
                      disabled={attachSubmitting}
                      onClick={() => filePickerRef.current?.click()}
                      className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1 text-xs text-[#6ab2f2] transition hover:border-[#5288c1]/60"
                    >
                      <Upload className="h-3.5 w-3.5" />
                      选本地文件
                    </button>
                    <input
                      type="text"
                      autoFocus
                      value={attachPathInput}
                      onChange={(e) => setAttachPathInput(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Escape") setAttachOpen(false);
                      }}
                      placeholder="或输入工作区内相对路径；也支持直接拖拽/Ctrl+V 贴图"
                      className="flex-1 bg-transparent px-2 text-xs text-white placeholder-[#6c7f92] outline-none"
                    />
                    <button
                      type="submit"
                      disabled={attachSubmitting || !attachPathInput.trim()}
                      className="rounded-lg bg-[#2b5278] px-3 py-1 text-xs font-medium text-white hover:bg-[#386996] disabled:opacity-40"
                    >
                      {attachSubmitting ? "处理中..." : "附加"}
                    </button>
                    <button
                      type="button"
                      onClick={() => setAttachOpen(false)}
                      className="rounded-lg p-1 text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </form>
                )}

                <div className="flex items-end gap-2">
                  <button
                    type="button"
                    onClick={() => setAttachOpen((v) => !v)}
                    className={`flex h-10 w-10 shrink-0 items-center justify-center rounded-full transition ${
                      attachOpen
                        ? "bg-[#2b5278] text-white"
                        : "text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
                    }`}
                    title="附加文件或上传图片（支持拖拽 & Ctrl+V 贴图）"
                  >
                    <Paperclip className="h-5 w-5" />
                  </button>

                  <textarea
                    ref={textareaRef}
                    rows={1}
                    value={input}
                    onChange={(e) => setInput(e.target.value)}
                    onPaste={handlePaste}
                    onKeyDown={(e) => {
                      if (
                        e.key === "Enter" &&
                        !e.shiftKey &&
                        !e.nativeEvent.isComposing &&
                        e.keyCode !== 229
                      ) {
                        e.preventDefault();
                        void handleSend();
                      }
                    }}
                    placeholder={
                      activeBotBusy
                        ? `${activeBot.name} 回复中，直接发消息可中途插话合并...`
                        : `发消息给 ${activeBot.name}... (Enter 发送，Shift+Enter 换行，划选文字可引用)`
                    }
                    className="max-h-40 min-h-[40px] flex-1 resize-none rounded-2xl border border-[#22303c] bg-[#0e1621] px-4 py-2.5 text-[14px] leading-snug text-white placeholder-[#6c7f92] outline-none transition focus:border-[#5288c1]"
                  />

                  {activeBotBusy && (
                    <button
                      type="button"
                      onClick={() => void handleAbort()}
                      className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-rose-600/90 text-white transition hover:bg-rose-500"
                      title="停止当前 Bot 回复"
                    >
                      <Square className="h-4 w-4 fill-current" />
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => void handleSend()}
                    disabled={!input.trim()}
                    className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-[#2b5278] text-white transition hover:bg-[#386996] disabled:opacity-40"
                    title={activeBotBusy ? "中途插话发送（不中断当前回复）" : "发送"}
                  >
                    <Send className="h-4 w-4" />
                  </button>
                </div>
              </div>
            </footer>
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
        busy={false}
        onClose={() => setSettingsOpen(false)}
        onModeChange={handleModeChange}
        onSelectModel={handleSelectModel}
        onRefreshModels={handleRefreshModels}
        onUpdateUserProfile={handleUpdateUserProfile}
        onUploadUserAvatar={handleUploadUserAvatar}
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
  );
}
