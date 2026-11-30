"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  ArrowDown,
  Bell,
  Bot,
  Camera,
  Check,
  FolderOpen,
  Globe,
  Menu,
  Paperclip,
  Pencil,
  Plus,
  Send,
  Settings2,
  Sparkles,
  Square,
  Upload,
  X,
  Zap,
} from "lucide-react";
import {
  abortChat,
  attachFile,
  createSession,
  fetchStatus,
  getSessionMessages,
  listFiles,
  listInbox,
  listModels,
  listSessions,
  markInboxRead,
  renameSession,
  resolveApproval,
  resumeSession,
  revokeFile,
  selectModel,
  setPermissionMode,
  streamChat,
  subscribeGlobalEvents,
  uploadFile,
} from "@/lib/api";
import { extractArtifactIds, isLoopbackHttpUrl } from "@/lib/sse";
import type {
  ApprovalPayload,
  AttachedFile,
  ChatTurn,
  ConnectionInfo,
  InboxNotification,
  ModelsResponse,
  ServerStatus,
  SessionSummary,
  StoredMessage,
} from "@/lib/types";
import { MessageTurn } from "./MessageTurn";

const STORAGE_KEY = "pa_desktop_connection_v1";
const MAX_UPLOAD_BYTES = 10 * 1024 * 1024;

function readFileAsBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = typeof reader.result === "string" ? reader.result : "";
      const commaIdx = result.indexOf(",");
      resolve(commaIdx >= 0 ? result.slice(commaIdx + 1) : result);
    };
    reader.onerror = () => reject(new Error(`读取文件 ${file.name} 失败`));
    reader.readAsDataURL(file);
  });
}

const STARTER_PROMPTS = [
  {
    icon: "camera" as const,
    title: "浏览网页并截图发我",
    desc: "调用 ego-browser 打开页面、自检并在气泡下方直出截图",
    prompt: "用 ego-browser 打开 GitHub 首页，截一张图并调用 share_image 发给我看看登录状态。",
  },
  {
    icon: "folder" as const,
    title: "检查当前工作区",
    desc: "快速扫描目录结构与最近文件，总结可做的下一步",
    prompt: "帮我查看当前工作区的目录结构和已有文件，简要总结一下现状。",
  },
  {
    icon: "sparkles" as const,
    title: "查看通知与待审批",
    desc: "汇总收件箱推送、邮件摘要与待处理审批项",
    prompt: "帮我检查一下最近的通知收件箱和待审批事项。",
  },
];

function storedMessagesToTurns(messages: StoredMessage[]): ChatTurn[] {
  const turns: ChatTurn[] = [];
  let current: ChatTurn | null = null;
  let seq = 0;

  for (const m of messages) {
    if (m.role === "user") {
      if (current) turns.push(current);
      seq += 1;
      current = {
        id: `hist-${seq}`,
        userText: m.text,
        userTimestamp: m.timestamp || Date.now(),
        assistantText: "",
        assistantTimestamp: m.timestamp || Date.now(),
        thinking: "",
        tools: [],
        subagents: [],
        approvals: [],
        artifactIds: [],
        status: "completed",
      };
    } else if (m.role === "assistant" && current) {
      if (m.thinking) {
        current.thinking = current.thinking ? `${current.thinking}\n${m.thinking}` : m.thinking;
      }
      if (m.text) {
        current.assistantText = current.assistantText ? `${current.assistantText}\n\n${m.text}` : m.text;
        for (const id of extractArtifactIds(m.text)) {
          if (!current.artifactIds.includes(id)) current.artifactIds.push(id);
        }
      }
      current.assistantTimestamp = m.timestamp || current.assistantTimestamp;
    } else if (m.role === "tool_result" && current) {
      current.tools.push({
        call_id: m.tool_call_id || `t-${current.tools.length}`,
        tool_name: m.tool_name || "tool",
        short_arg: "",
        done: true,
        is_error: Boolean(m.is_error),
        preview: m.text.slice(0, 140),
      });
      for (const id of extractArtifactIds(m.text)) {
        if (!current.artifactIds.includes(id)) current.artifactIds.push(id);
      }
    }
  }
  if (current) turns.push(current);
  return turns;
}

export function ChatWorkspace() {
  const [conn, setConn] = useState<ConnectionInfo | null>(null);
  const [connUrlInput, setConnUrlInput] = useState("http://127.0.0.1:8765");
  const [connTokenInput, setConnTokenInput] = useState("");
  const [connError, setConnError] = useState("");

  const [status, setStatus] = useState<ServerStatus | null>(null);
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [models, setModels] = useState<ModelsResponse | null>(null);
  const [attachedFiles, setAttachedFiles] = useState<AttachedFile[]>([]);
  const [inbox, setInbox] = useState<InboxNotification[]>([]);
  const [turns, setTurns] = useState<ChatTurn[]>([]);

  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [inboxOpen, setInboxOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [attachOpen, setAttachOpen] = useState(false);
  const [attachPathInput, setAttachPathInput] = useState("");
  const [attachSubmitting, setAttachSubmitting] = useState(false);
  const [dragActive, setDragActive] = useState(false);
  const [renamingSessionId, setRenamingSessionId] = useState<string | null>(null);
  const [renameInput, setRenameInput] = useState("");
  const [actionError, setActionError] = useState("");
  const [showScrollBtn, setShowScrollBtn] = useState(false);

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const filePickerRef = useRef<HTMLInputElement | null>(null);
  const pinnedRef = useRef<boolean>(true);
  const abortRef = useRef<AbortController | null>(null);
  const busyRef = useRef<boolean>(false);
  const uploadingRef = useRef<boolean>(false);
  busyRef.current = busy;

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
          // fall through to manual/query
        }
      }
      if (typeof window !== "undefined") {
        const params = new URLSearchParams(window.location.search);
        const qUrl = params.get("url");
        const qToken = params.get("token");
        if (qUrl || qToken) {
          // Immediately strip credentials from browser history/address bar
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

  const refreshAll = useCallback(async (activeConn: ConnectionInfo) => {
    const [st, sess, mdls, files, notifs] = await Promise.all([
      fetchStatus(activeConn),
      listSessions(activeConn),
      listModels(activeConn),
      listFiles(activeConn),
      listInbox(activeConn),
    ]);
    setStatus(st);
    setSessions(sess.sessions);
    setModels(mdls);
    setAttachedFiles(files.files);
    setInbox(notifs.notifications);
    const hist = await getSessionMessages(activeConn, st.session.id);
    setTurns(storedMessagesToTurns(hist.messages));
    requestAnimationFrame(() => scrollToBottom(true));
  }, [scrollToBottom]);

  useEffect(() => {
    if (!conn) return;
    setConnError("");
    refreshAll(conn).catch((err) => {
      setConnError(err instanceof Error ? err.message : String(err));
    });

    const globalAbort = new AbortController();
    void subscribeGlobalEvents(
      conn,
      (frame) => {
        if (frame.event === "webhook_delivery" || frame.event === "notification") {
          const title = String(frame.data.title || "Personal Agent 通知");
          const body = String(frame.data.event_type || frame.data.body || "");
          const sessionId =
            typeof frame.data.session_id === "string" ? frame.data.session_id : "";
          window.paDesktop?.notify(title, body, sessionId);
          listInbox(conn)
            .then((res) => setInbox(res.notifications))
            .catch(() => {});
          fetchStatus(conn)
            .then((st) => setStatus(st))
            .catch(() => {});
        }
      },
      globalAbort.signal
    );

    const unsubFocus = window.paDesktop?.onFocusSession?.((sessionId) => {
      if (!sessionId || busyRef.current) return;
      resumeSession(conn, sessionId)
        .then(() => refreshAll(conn))
        .then(() => setActionError(""))
        .catch((err) => {
          setActionError(err instanceof Error ? err.message : "切换通知会话失败");
        });
    });

    return () => {
      globalAbort.abort();
      unsubFocus?.();
    };
  }, [conn, refreshAll]);

  // Sticky auto-scroll whenever turns mutate (ONLY if user was already near bottom!)
  useEffect(() => {
    if (pinnedRef.current) {
      const el = scrollRef.current;
      if (el) el.scrollTop = el.scrollHeight;
    }
  }, [turns]);

  // Auto-grow composer textarea cleanly
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
  }, [input]);

  // Global keyboard shortcuts: Ctrl+K toggles sessions drawer; Esc closes overlays
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setDrawerOpen((v) => !v);
        setInboxOpen(false);
        setSettingsOpen(false);
      } else if (e.key === "Escape") {
        setDrawerOpen(false);
        setInboxOpen(false);
        setSettingsOpen(false);
        setAttachOpen(false);
        setRenamingSessionId(null);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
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

  const handleSend = async () => {
    const text = input.trim();
    if (!text || !conn || busy) return;

    setInput("");
    setBusy(true);
    const turnId = `live-${Date.now()}`;
    const nowMs = Date.now();
    const newTurn: ChatTurn = {
      id: turnId,
      userText: text,
      userTimestamp: nowMs,
      assistantText: "",
      assistantTimestamp: nowMs,
      thinking: "",
      tools: [],
      subagents: [],
      approvals: [],
      artifactIds: [],
      status: "streaming",
    };

    pinnedRef.current = true;
    setTurns((prev) => [...prev, newTurn]);
    requestAnimationFrame(() => scrollToBottom(true));

    const ctrl = new AbortController();
    abortRef.current = ctrl;

    const updateTurn = (fn: (t: ChatTurn) => ChatTurn) => {
      setTurns((prev) => prev.map((item) => (item.id === turnId ? fn(item) : item)));
    };

    try {
      await streamChat(
        conn,
        { message: text, session_id: status?.session.id },
        (frame) => {
          const d = frame.data;
          if (frame.event === "thinking_delta") {
            const delta = String(d.delta || "");
            updateTurn((t) => ({ ...t, thinking: t.thinking + delta }));
          } else if (frame.event === "text_delta") {
            const delta = String(d.delta || "");
            updateTurn((t) => {
              const nextText = t.assistantText + delta;
              const arts = new Set(t.artifactIds);
              for (const id of extractArtifactIds(nextText)) arts.add(id);
              return { ...t, assistantText: nextText, artifactIds: Array.from(arts) };
            });
          } else if (frame.event === "tool_start") {
            updateTurn((t) => ({
              ...t,
              tools: [
                ...t.tools,
                {
                  call_id: String(d.call_id || `call-${t.tools.length}`),
                  tool_name: String(d.tool_name || "tool"),
                  short_arg: String(d.short_arg || ""),
                  done: false,
                  is_error: false,
                  preview: "",
                },
              ],
            }));
          } else if (frame.event === "tool_end") {
            const callId = String(d.call_id || "");
            const preview = String(d.preview || "");
            const isErr = Boolean(d.is_error);
            const explicitArtIds = Array.isArray(d.artifact_ids)
              ? d.artifact_ids.filter((x): x is string => typeof x === "string")
              : [];
            updateTurn((t) => {
              const arts = new Set(t.artifactIds);
              for (const id of explicitArtIds) arts.add(id);
              for (const id of extractArtifactIds(preview)) arts.add(id);
              const nextTools = t.tools.map((tool) =>
                tool.call_id === callId || (!callId && !tool.done)
                  ? { ...tool, done: true, is_error: isErr, preview }
                  : tool
              );
              return { ...t, tools: nextTools, artifactIds: Array.from(arts) };
            });
          } else if (frame.event === "subagent_event") {
            const idx = Number(d.subagent_index || 1);
            const kind = String(d.kind || "");
            updateTurn((t) => {
              const existing = t.subagents.find((s) => s.index === idx);
              const base = existing || {
                index: idx,
                task_id: String(d.task_id || ""),
                title: String(d.title || `Subagent #${idx}`),
                attempt: Number(d.attempt || 1),
                status: "running",
                thinking: "",
                steps: [],
                is_error: false,
              };
              const updated = { ...base };
              if (kind === "thinking_delta") {
                updated.thinking += String(d.delta || "");
              } else if (kind === "tool_start") {
                const label = d.short_arg ? `${d.tool_name}(${d.short_arg})` : String(d.tool_name || "tool");
                updated.steps = [...updated.steps, `→ ${label}`];
              } else if (kind === "finished") {
                updated.status = String(d.status || "done");
                updated.is_error = Boolean(d.is_error);
              }
              const nextSubs = existing
                ? t.subagents.map((s) => (s.index === idx ? updated : s))
                : [...t.subagents, updated];
              return { ...t, subagents: nextSubs };
            });
          } else if (frame.event === "approval_required") {
            const apr: ApprovalPayload = {
              approval_id: String(d.approval_id || ""),
              tool_name: String(d.tool_name || "tool"),
              tier: String(d.tier || "standard"),
              summary: String(d.summary || ""),
              allow_session: Boolean(d.allow_session),
              detail_title: String(d.detail_title || ""),
              detail_body: String(d.detail_body || ""),
            };
            updateTurn((t) => ({ ...t, approvals: [...t.approvals, apr] }));
          } else if (frame.event === "approval_resolved") {
            const aprId = String(d.approval_id || "");
            const dec = String(d.decision || "deny") as ApprovalPayload["decision"];
            updateTurn((t) => ({
              ...t,
              approvals: t.approvals.map((a) =>
                a.approval_id === aprId ? { ...a, decision: dec, submitting: false } : a
              ),
            }));
          } else if (frame.event === "telemetry") {
            updateTurn((t) => ({
              ...t,
              telemetry: {
                duration_ms: Number(d.duration_ms || 0),
                model_calls: Number(d.model_calls || 0),
                estimated_tokens: Number(d.estimated_tokens || 0),
                context_window: Number(d.context_window || 0),
                tool_calls: Number(d.tool_calls || 0),
                provider: String(d.provider || ""),
                model: String(d.model || ""),
                thinking_level: String(d.thinking_level || ""),
              },
            }));
          } else if (frame.event === "turn_end") {
            const finalText = String(d.final_text || "");
            const statusStr = String(d.status || "completed");
            updateTurn((t) => {
              const mergedText = t.assistantText || finalText;
              const arts = new Set(t.artifactIds);
              for (const id of extractArtifactIds(mergedText)) arts.add(id);
              return {
                ...t,
                assistantText: mergedText,
                assistantTimestamp: Date.now(),
                artifactIds: Array.from(arts),
                status: statusStr === "aborted" ? "aborted" : "completed",
              };
            });
          } else if (frame.event === "error") {
            updateTurn((t) => ({
              ...t,
              status: "error",
              errorMessage: String(d.message || "请求出错"),
            }));
          }
        },
        ctrl.signal
      );
    } catch (err) {
      updateTurn((t) => ({
        ...t,
        status: ctrl.signal.aborted ? "aborted" : "error",
        errorMessage: ctrl.signal.aborted ? undefined : err instanceof Error ? err.message : String(err),
      }));
    } finally {
      abortRef.current = null;
      setBusy(false);
      if (conn) {
        fetchStatus(conn).then(setStatus).catch(() => {});
        listSessions(conn).then((res) => setSessions(res.sessions)).catch(() => {});
        listFiles(conn).then((res) => setAttachedFiles(res.files)).catch(() => {});
      }
    }
  };

  const handleAbort = async () => {
    abortRef.current?.abort();
    if (conn) {
      await abortChat(conn).catch(() => {});
    }
  };

  const handleDecideApproval = async (
    approvalId: string,
    decision: "allow_once" | "allow_session" | "deny"
  ) => {
    if (!conn) return;
    setTurns((prev) =>
      prev.map((t) => ({
        ...t,
        approvals: t.approvals.map((a) =>
          a.approval_id === approvalId ? { ...a, submitting: true } : a
        ),
      }))
    );
    try {
      const res = await resolveApproval(conn, approvalId, decision);
      setTurns((prev) =>
        prev.map((t) => ({
          ...t,
          approvals: t.approvals.map((a) =>
            a.approval_id === approvalId ? { ...a, decision: res.decision, submitting: false } : a
          ),
        }))
      );
    } catch {
      setTurns((prev) =>
        prev.map((t) => ({
          ...t,
          approvals: t.approvals.map((a) =>
            a.approval_id === approvalId ? { ...a, submitting: false } : a
          ),
        }))
      );
    }
  };

  const handleSwitchSession = async (sessionId: string) => {
    if (!conn || busy) return;
    try {
      setActionError("");
      await resumeSession(conn, sessionId);
      await refreshAll(conn);
      setDrawerOpen(false);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "切换会话失败");
    }
  };

  const handleNewSession = async () => {
    if (!conn || busy) return;
    try {
      setActionError("");
      await createSession(conn);
      await refreshAll(conn);
      setDrawerOpen(false);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "新建会话失败");
    }
  };

  const handleAttachSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!conn || attachSubmitting) return;
    const rel = attachPathInput.trim();
    if (!rel) return;
    setAttachSubmitting(true);
    setActionError("");
    try {
      await attachFile(conn, rel);
      const res = await listFiles(conn);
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
    uploadingRef.current = true;
    setAttachSubmitting(true);
    setActionError("");
    try {
      for (const file of files) {
        if (file.size > MAX_UPLOAD_BYTES) {
          throw new Error(`文件 "${file.name}" 超过 10 MiB 大小限制。`);
        }
        const b64 = await readFileAsBase64(file);
        const safeName =
          file.name && file.name !== "image.png"
            ? file.name
            : `clipboard-${new Date().toISOString().replace(/[:.]/g, "-")}.png`;
        await uploadFile(conn, safeName, b64, file.type || "");
      }
      const res = await listFiles(conn);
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
    if (!conn || busy) return;
    const dropped = Array.from(e.dataTransfer?.files || []);
    if (dropped.length > 0) {
      void handleUploadFiles(dropped);
    }
  };

  const handleRenameSubmit = async (sessionId: string) => {
    if (!conn) return;
    const trimmed = renameInput.trim();
    if (!trimmed) {
      setRenamingSessionId(null);
      return;
    }
    try {
      setActionError("");
      await renameSession(conn, sessionId, trimmed);
      const sess = await listSessions(conn);
      setSessions(sess.sessions);
      setRenamingSessionId(null);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "重命名会话失败");
    }
  };

  const handleRevoke = async (bindingId: string) => {
    if (!conn) return;
    try {
      setActionError("");
      await revokeFile(conn, bindingId);
      const res = await listFiles(conn);
      setAttachedFiles(res.files);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "撤销文件绑定失败");
    }
  };

  const handleModeChange = async (mode: "default" | "strict" | "plan" | "turbo") => {
    if (!conn || busy) return;
    try {
      setActionError("");
      await setPermissionMode(conn, mode);
      const st = await fetchStatus(conn);
      setStatus(st);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "切换权限模式失败");
    }
  };

  const handleProfileChange = async (profile: string, thinking?: string) => {
    if (!conn || busy) return;
    try {
      setActionError("");
      await selectModel(conn, { profile, thinking_level: thinking });
      const [st, mdls] = await Promise.all([fetchStatus(conn), listModels(conn)]);
      setStatus(st);
      setModels(mdls);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "切换模型配置失败");
    }
  };

  const handleMarkAllRead = async () => {
    if (!conn) return;
    try {
      setActionError("");
      await markInboxRead(conn);
      const res = await listInbox(conn);
      setInbox(res.notifications);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "标记已读失败");
    }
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

          <label className="block text-xs text-[#8ea1b5]">Bearer Token（启动 `--serve` 时输出）</label>
          <input
            type="password"
            value={connTokenInput}
            onChange={(e) => setConnTokenInput(e.target.value)}
            className="mt-1 mb-4 w-full rounded-lg border border-[#22303c] bg-[#0e1621] px-3 py-2 text-sm text-white outline-none focus:border-[#5288c1]"
            placeholder="粘贴启动握手里的 token"
          />

          {connError && (
            <div className="mb-3 rounded-lg bg-rose-500/15 px-3 py-2 text-xs text-rose-200">{connError}</div>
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

  const unreadCount = inbox.filter((n) => !n.read_at).length;
  const activeModelShort = status?.resolved_model || status?.model || "未配置模型";
  const modeBadge = status?.permission_mode || "default";

  return (
    <div
      className="relative flex h-screen w-screen flex-col bg-[#0e1621] text-[#f1f5f9]"
      onDragOver={(e) => {
        if (e.dataTransfer?.types?.includes("Files")) {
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
      {/* Drag & Drop File Upload Overlay (pointer-events-none so root container owns drag/drop cleanly without bubbling duplicates) */}
      {dragActive && (
        <div className="pointer-events-none fixed inset-0 z-50 flex items-center justify-center bg-[#0e1621]/85 backdrop-blur-sm">
          <div className="flex flex-col items-center rounded-3xl border-2 border-dashed border-[#5288c1] bg-[#17212b]/95 px-12 py-10 text-center shadow-2xl">
            <Upload className="mb-3 h-10 w-10 text-[#6ab2f2]" />
            <div className="text-base font-semibold text-white">松手即可上传附件给 Agent</div>
            <div className="mt-1 text-xs text-[#8ea1b5]">
              支持图片截图、文档与代码文件（最大 10 MiB，随时可一键撤销）
            </div>
          </div>
        </div>
      )}

      {/* Top Telegram-style Header Bar */}
      <header className="flex h-14 shrink-0 items-center justify-between border-b border-[#22303c] bg-[#17212b]/95 px-4 backdrop-blur">
        <div className="flex min-w-0 items-center gap-3">
          <button
            type="button"
            onClick={() => setDrawerOpen((v) => !v)}
            className="rounded-lg p-1.5 text-[#8ea1b5] transition hover:bg-white/[0.06] hover:text-white"
            title="历史会话 (Ctrl+K)"
          >
            <Menu className="h-5 w-5" />
          </button>
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <span className="truncate text-[15px] font-semibold text-white">Personal Agent</span>
              <button
                type="button"
                onClick={() => {
                  setSettingsOpen((v) => !v);
                  setInboxOpen(false);
                }}
                className={`inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase transition ${
                  modeBadge === "turbo"
                    ? "bg-amber-500/20 text-amber-300 hover:bg-amber-500/30"
                    : modeBadge === "strict"
                      ? "bg-rose-500/20 text-rose-300 hover:bg-rose-500/30"
                      : "bg-[#2b5278]/60 text-[#9ec4e6] hover:bg-[#2b5278]"
                }`}
                title="点击切换权限模式与模型"
              >
                {modeBadge === "turbo" && <Zap className="h-2.5 w-2.5" />}
                {modeBadge}
              </button>
              {status?.browser && (
                <span
                  className={`hidden items-center gap-1 rounded px-1.5 py-0.5 text-[10px] sm:inline-flex ${
                    status.browser.connected
                      ? "bg-emerald-500/15 text-emerald-300"
                      : "bg-white/[0.05] text-[#6c7f92]"
                  }`}
                  title={
                    status.browser.connected
                      ? `${status.browser.display_name} 已连接`
                      : `${status.browser.display_name} 未连接`
                  }
                >
                  <span
                    className={`h-1.5 w-1.5 rounded-full ${
                      status.browser.connected ? "bg-emerald-400" : "bg-slate-500"
                    }`}
                  />
                  <Globe className="h-2.5 w-2.5" />
                  {status.browser.adapter}
                </span>
              )}
            </div>
            <div className="truncate text-[12px] text-[#8ea1b5]">
              bot · {activeModelShort}
              {status?.workspace ? ` · ${status.workspace.split(/[\\/]/).pop()}` : ""}
            </div>
          </div>
        </div>

        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={handleNewSession}
            disabled={busy}
            className="rounded-lg p-2 text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white disabled:opacity-40"
            title="新建对话"
          >
            <Plus className="h-4 w-4" />
          </button>
          <button
            type="button"
            onClick={() => {
              setInboxOpen((v) => !v);
              setSettingsOpen(false);
            }}
            className="relative rounded-lg p-2 text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
            title="收件箱与通知"
          >
            <Bell className="h-4 w-4" />
            {unreadCount > 0 && (
              <span className="absolute right-1 top-1 flex h-4 min-w-4 items-center justify-center rounded-full bg-[#5288c1] px-1 text-[10px] font-bold text-white">
                {unreadCount}
              </span>
            )}
          </button>
          <button
            type="button"
            onClick={() => {
              setSettingsOpen((v) => !v);
              setInboxOpen(false);
            }}
            className="rounded-lg p-2 text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
            title="模型与权限模式"
          >
            <Settings2 className="h-4 w-4" />
          </button>
        </div>
      </header>

      {/* Sessions Slide-Over Drawer */}
      {drawerOpen && (
        <div className="absolute inset-0 z-30 flex">
          <div className="flex h-full w-72 flex-col border-r border-[#22303c] bg-[#17212b] shadow-2xl">
            <div className="flex items-center justify-between border-b border-[#22303c] px-4 py-3">
              <span className="text-sm font-semibold text-white">会话历史</span>
              <button
                type="button"
                onClick={() => setDrawerOpen(false)}
                className="rounded p-1 text-[#8ea1b5] hover:text-white"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="flex-1 overflow-y-auto p-2">
              {sessions.map((s) => {
                const active = s.id === status?.session.id;
                const isEditing = renamingSessionId === s.id;
                if (isEditing) {
                  return (
                    <form
                      key={s.id}
                      onSubmit={(e) => {
                        e.preventDefault();
                        void handleRenameSubmit(s.id);
                      }}
                      className="mb-1 flex items-center gap-1.5 rounded-xl border border-[#5288c1] bg-[#0e1621] px-2.5 py-1.5"
                    >
                      <input
                        autoFocus
                        value={renameInput}
                        onChange={(e) => setRenameInput(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Escape") setRenamingSessionId(null);
                        }}
                        className="min-w-0 flex-1 bg-transparent text-xs text-white outline-none"
                      />
                      <button
                        type="submit"
                        className="rounded p-1 text-emerald-400 hover:bg-white/[0.06]"
                        title="保存名称"
                      >
                        <Check className="h-3.5 w-3.5" />
                      </button>
                    </form>
                  );
                }
                return (
                  <div
                    key={s.id}
                    className={`group mb-1 flex items-center gap-1 rounded-xl transition ${
                      active ? "bg-[#2b5278] text-white" : "text-slate-300 hover:bg-white/[0.05]"
                    }`}
                  >
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() => handleSwitchSession(s.id)}
                      className="min-w-0 flex-1 px-3 py-2 text-left"
                    >
                      <div className="truncate text-sm font-medium">{s.title || s.id}</div>
                      <div className="mt-0.5 truncate text-[11px] text-[#8ea1b5]">{s.model || s.id}</div>
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setRenamingSessionId(s.id);
                        setRenameInput(s.title || "");
                      }}
                      className="mr-1.5 rounded-lg p-1.5 text-[#8ea1b5] opacity-0 transition hover:bg-white/[0.1] hover:text-white group-hover:opacity-100"
                      title="重命名会话"
                    >
                      <Pencil className="h-3.5 w-3.5" />
                    </button>
                  </div>
                );
              })}
            </div>
          </div>
          <div className="flex-1 bg-black/40" onClick={() => setDrawerOpen(false)} />
        </div>
      )}

      {/* Inbox Popover */}
      {inboxOpen && (
        <div className="absolute right-4 top-16 z-30 w-80 rounded-2xl border border-[#22303c] bg-[#17212b] p-3 shadow-2xl">
          <div className="mb-2 flex items-center justify-between">
            <span className="text-xs font-semibold text-white">收件箱与推送（{inbox.length}）</span>
            {unreadCount > 0 && (
              <button
                type="button"
                onClick={() => void handleMarkAllRead()}
                className="text-[11px] text-[#6ab2f2] hover:underline"
              >
                全部已读
              </button>
            )}
          </div>
          <div className="max-h-72 space-y-1.5 overflow-y-auto">
            {inbox.length === 0 ? (
              <div className="py-6 text-center text-xs text-[#6c7f92]">暂无新通知</div>
            ) : (
              inbox.map((n) => (
                <div
                  key={n.id}
                  className={`rounded-xl border px-2.5 py-2 text-xs ${
                    n.read_at
                      ? "border-[#22303c] bg-[#0e1621]/50 text-slate-400"
                      : "border-[#5288c1]/40 bg-[#182533] text-slate-200"
                  }`}
                >
                  <div className="font-medium">{n.title}</div>
                  {n.body && <div className="mt-0.5 line-clamp-2 text-[11px] text-[#8ea1b5]">{n.body}</div>}
                </div>
              ))
            )}
          </div>
        </div>
      )}

      {/* Model & Permission Mode Popover */}
      {settingsOpen && (
        <div className="absolute right-4 top-16 z-30 w-80 rounded-2xl border border-[#22303c] bg-[#17212b] p-3.5 text-xs shadow-2xl">
          <div className="mb-2 font-semibold text-white">权限模式</div>
          <div className="mb-3 grid grid-cols-4 gap-1.5">
            {(["turbo", "default", "strict", "plan"] as const).map((m) => (
              <button
                key={m}
                type="button"
                disabled={busy}
                onClick={() => handleModeChange(m)}
                className={`rounded-lg py-1.5 font-medium transition ${
                  status?.permission_mode === m
                    ? m === "turbo"
                      ? "bg-amber-500 text-slate-950"
                      : "bg-[#2b5278] text-white"
                    : "bg-[#0e1621] text-slate-300 hover:bg-[#22303c]"
                }`}
              >
                {m}
              </button>
            ))}
          </div>

          {models && Object.keys(models.profiles).length > 0 && (
            <>
              <div className="mb-1.5 font-semibold text-white">模型 Profile</div>
              <div className="mb-3 space-y-1">
                {Object.entries(models.profiles).map(([name, prof]) => (
                  <button
                    key={name}
                    type="button"
                    disabled={busy}
                    onClick={() => handleProfileChange(name)}
                    className={`flex w-full items-center justify-between rounded-lg px-2.5 py-1.5 text-left ${
                      models.active_profile === name
                        ? "bg-[#2b5278] text-white"
                        : "bg-[#0e1621] text-slate-300 hover:bg-[#22303c]"
                    }`}
                  >
                    <span className="font-medium">{name}</span>
                    <span className="truncate pl-2 text-[11px] text-[#8ea1b5]">{prof.model}</span>
                  </button>
                ))}
              </div>

              <div className="mb-1.5 font-semibold text-white">推理强度</div>
              <div className="grid grid-cols-5 gap-1">
                {models.thinking_levels.map((lvl) => (
                  <button
                    key={lvl}
                    type="button"
                    disabled={busy || !models.active_profile}
                    onClick={() => models.active_profile && handleProfileChange(models.active_profile, lvl)}
                    className={`rounded py-1 text-[11px] ${
                      models.thinking_level === lvl
                        ? "bg-[#5288c1] text-white"
                        : "bg-[#0e1621] text-slate-300 hover:bg-[#22303c]"
                    }`}
                  >
                    {lvl}
                  </button>
                ))}
              </div>
            </>
          )}

          {status?.browser && (
            <div className="mt-3 border-t border-[#22303c] pt-2.5 text-[11px] text-[#8ea1b5]">
              浏览器：{status.browser.display_name}（{status.browser.connected ? "已连接" : "未连接"}）
            </div>
          )}
        </div>
      )}

      {/* Main Single-Column IM Message Stream */}
      <main
        ref={scrollRef}
        onScroll={handleScroll}
        className="pa-chat-canvas flex-1 overflow-y-auto px-4 py-5"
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
                title="关闭提示"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          )}

          {turns.length === 0 && !connError && (
            <div className="py-14 text-center">
              <div className="mx-auto mb-3.5 flex h-14 w-14 items-center justify-center rounded-full bg-[#182533] text-[#6ab2f2] shadow-lg ring-1 ring-[#6ab2f2]/30">
                <Bot className="h-7 w-7" />
              </div>
              <p className="text-base font-semibold text-slate-100">Personal Agent 已就绪</p>
              <p className="mt-1 text-xs text-[#8ea1b5]">
                工作区：{status?.workspace || "..."} · 支持截图直出、拖拽/粘贴传图、ego-browser 与多代理编排
              </p>

              <div className="mx-auto mt-7 grid max-w-2xl grid-cols-1 gap-2.5 text-left sm:grid-cols-3">
                {STARTER_PROMPTS.map((card) => (
                  <button
                    key={card.title}
                    type="button"
                    disabled={busy}
                    onClick={() => {
                      setInput(card.prompt);
                      textareaRef.current?.focus();
                    }}
                    className="group rounded-2xl border border-[#22303c] bg-[#17212b]/85 p-3.5 transition hover:border-[#5288c1]/60 hover:bg-[#1c2a38]"
                  >
                    <div className="mb-1.5 flex items-center gap-2 text-xs font-semibold text-white">
                      {card.icon === "camera" && <Camera className="h-3.5 w-3.5 text-[#6ab2f2]" />}
                      {card.icon === "folder" && <FolderOpen className="h-3.5 w-3.5 text-amber-300" />}
                      {card.icon === "sparkles" && <Sparkles className="h-3.5 w-3.5 text-emerald-300" />}
                      <span className="truncate">{card.title}</span>
                    </div>
                    <p className="line-clamp-2 text-[11.5px] leading-relaxed text-[#8ea1b5] group-hover:text-slate-300">
                      {card.desc}
                    </p>
                  </button>
                ))}
              </div>
            </div>
          )}

          {turns.map((turn) => (
            <MessageTurn
              key={turn.id}
              turn={turn}
              conn={conn}
              onDecideApproval={handleDecideApproval}
            />
          ))}
        </div>
      </main>

      {/* Floating Scroll-to-Bottom Button (when user scrolled up) */}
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
                    onClick={() => handleRevoke(f.id)}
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
                className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1 text-xs text-[#6ab2f2] transition hover:border-[#5288c1]/60 hover:bg-[#1e2c3a]"
                title="从电脑选择任意图片或文件上传"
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
                  if (e.key === "Escape") {
                    setAttachOpen(false);
                  }
                }}
                placeholder="或输入工作区内相对路径（如 README.md）；也支持直接拖拽/Ctrl+V 贴图"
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
                title="取消"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </form>
          )}

          <div className="flex items-end gap-2">
            <button
              type="button"
              onClick={() => setAttachOpen((v) => !v)}
              disabled={busy}
              className={`flex h-10 w-10 shrink-0 items-center justify-center rounded-full transition disabled:opacity-40 ${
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
              placeholder="发消息给 Personal Agent... (Enter 发送，Shift+Enter 换行，支持拖拽/Ctrl+V 贴图)"
              className="max-h-40 min-h-[40px] flex-1 resize-none rounded-2xl border border-[#22303c] bg-[#0e1621] px-4 py-2.5 text-[14px] leading-snug text-white placeholder-[#6c7f92] outline-none transition focus:border-[#5288c1]"
            />

            {busy ? (
              <button
                type="button"
                onClick={handleAbort}
                className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-rose-600 text-white transition hover:bg-rose-500"
                title="停止生成"
              >
                <Square className="h-4 w-4 fill-current" />
              </button>
            ) : (
              <button
                type="button"
                onClick={() => void handleSend()}
                disabled={!input.trim()}
                className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-[#2b5278] text-white transition hover:bg-[#386996] disabled:opacity-40"
                title="发送"
              >
                <Send className="h-4 w-4" />
              </button>
            )}
          </div>
        </div>
      </footer>
    </div>
  );
}
