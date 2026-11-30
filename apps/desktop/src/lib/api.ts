import { SseParser, type SseFrame } from "./sse";
import type {
  AttachedFile,
  BotProfile,
  ConnectionInfo,
  HomeDashboardData,
  HomeEmailSummary,
  InboxNotification,
  ModelsResponse,
  ServerStatus,
  SessionSummary,
  StoredMessage,
  UserProfile,
} from "./types";

export class ApiError extends Error {
  status: number;
  code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

function baseUrl(conn: ConnectionInfo): string {
  return conn.url.replace(/\/+$/, "");
}

function authHeaders(conn: ConnectionInfo, extra?: Record<string, string>): Record<string, string> {
  return {
    Authorization: `Bearer ${conn.token}`,
    ...(extra || {}),
  };
}

async function requestJson<T>(
  conn: ConnectionInfo,
  path: string,
  init: RequestInit = {}
): Promise<T> {
  const headers: Record<string, string> = authHeaders(conn);
  if (init.body && typeof init.body === "string") {
    headers["Content-Type"] = "application/json";
  }
  const resp = await fetch(`${baseUrl(conn)}${path}`, {
    ...init,
    headers: {
      ...headers,
      ...((init.headers as Record<string, string>) || {}),
    },
  });
  const text = await resp.text();
  let parsed: Record<string, unknown> = {};
  if (text) {
    try {
      parsed = JSON.parse(text) as Record<string, unknown>;
    } catch {
      parsed = { raw: text };
    }
  }
  if (!resp.ok) {
    const errObj = parsed.error as { code?: string; message?: string } | undefined;
    throw new ApiError(
      resp.status,
      errObj?.code || "http_error",
      errObj?.message || `HTTP ${resp.status}`
    );
  }
  return parsed as T;
}

export async function fetchStatus(conn: ConnectionInfo): Promise<ServerStatus> {
  return requestJson<ServerStatus>(conn, "/api/status");
}

export async function fetchHome(conn: ConnectionInfo): Promise<HomeDashboardData> {
  return requestJson<HomeDashboardData>(conn, "/api/home");
}

export async function syncMailNow(
  conn: ConnectionInfo
): Promise<{ synced_count: number; errors: string[]; recent_emails: HomeEmailSummary[] }> {
  return requestJson(conn, "/api/mail/sync", { method: "POST" });
}

// --- Bots & User Profile ---

export async function listBots(
  conn: ConnectionInfo
): Promise<{ bots: BotProfile[]; user_profile: UserProfile }> {
  return requestJson(conn, "/api/bots");
}

export async function createBot(
  conn: ConnectionInfo,
  payload: Partial<BotProfile> & { name: string }
): Promise<{ bot: BotProfile }> {
  return requestJson(conn, "/api/bots", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function updateBot(
  conn: ConnectionInfo,
  botId: string,
  payload: Partial<BotProfile>
): Promise<{ bot: BotProfile }> {
  return requestJson(conn, `/api/bots/${encodeURIComponent(botId)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export async function deleteBot(conn: ConnectionInfo, botId: string): Promise<void> {
  await requestJson(conn, `/api/bots/${encodeURIComponent(botId)}`, { method: "DELETE" });
}

export async function activateBot(
  conn: ConnectionInfo,
  botId: string
): Promise<{ bot: BotProfile; messages: StoredMessage[] }> {
  return requestJson(conn, `/api/bots/${encodeURIComponent(botId)}/activate`, {
    method: "POST",
  });
}

export async function resetBot(
  conn: ConnectionInfo,
  botId: string
): Promise<{ bot: BotProfile }> {
  return requestJson(conn, `/api/bots/${encodeURIComponent(botId)}/reset`, {
    method: "POST",
  });
}

export async function updateUserProfile(
  conn: ConnectionInfo,
  payload: Partial<UserProfile>
): Promise<{ user_profile: UserProfile }> {
  return requestJson(conn, "/api/profile", {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export async function uploadAvatar(
  conn: ConnectionInfo,
  contentBase64: string,
  target = "user"
): Promise<{ artifact_id: string; user_profile?: UserProfile; bot?: BotProfile }> {
  return requestJson(conn, "/api/profile/avatar", {
    method: "POST",
    body: JSON.stringify({ content_base64: contentBase64, target }),
  });
}

// --- Sessions (kept for compatibility) ---

export async function listSessions(
  conn: ConnectionInfo,
  limit = 40
): Promise<{ active_session_id: string; sessions: SessionSummary[] }> {
  return requestJson(conn, `/api/sessions?limit=${limit}&include_empty=true`);
}

export async function createSession(conn: ConnectionInfo, title = ""): Promise<{ id: string; title: string }> {
  return requestJson(conn, "/api/sessions", {
    method: "POST",
    body: JSON.stringify({ title }),
  });
}

export async function getSessionMessages(
  conn: ConnectionInfo,
  sessionId: string,
  offset = 0,
  limit = 200
): Promise<{ session_id: string; total: number; messages: StoredMessage[] }> {
  return requestJson(conn, `/api/sessions/${encodeURIComponent(sessionId)}/messages?offset=${offset}&limit=${limit}`);
}

export async function resumeSession(conn: ConnectionInfo, sessionId: string): Promise<void> {
  await requestJson(conn, `/api/sessions/${encodeURIComponent(sessionId)}/resume`, { method: "POST" });
}

export async function renameSession(
  conn: ConnectionInfo,
  sessionId: string,
  title: string
): Promise<{ id: string; title: string }> {
  return requestJson(conn, `/api/sessions/${encodeURIComponent(sessionId)}`, {
    method: "PATCH",
    body: JSON.stringify({ title }),
  });
}

// --- Models & Mode ---

export async function listModels(conn: ConnectionInfo): Promise<ModelsResponse> {
  return requestJson<ModelsResponse>(conn, "/api/models");
}

export async function fetchModelCatalog(
  conn: ConnectionInfo,
  profileName?: string
): Promise<{ profile: string; provider: string; models: string[] }> {
  const qs = profileName ? `?profile=${encodeURIComponent(profileName)}` : "";
  return requestJson(conn, `/api/models/catalog${qs}`);
}

export async function selectModel(
  conn: ConnectionInfo,
  payload: { profile?: string; model?: string; thinking_level?: string }
): Promise<void> {
  await requestJson(conn, "/api/models/select", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function upsertModelProfile(
  conn: ConnectionInfo,
  payload: {
    name: string;
    provider: string;
    model: string;
    base_url?: string;
    api_key?: string;
    thinking_level?: string;
    context_window?: number;
  }
): Promise<void> {
  await requestJson(conn, "/api/models/profiles", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function deleteModelProfile(conn: ConnectionInfo, profileName: string): Promise<void> {
  await requestJson(conn, `/api/models/profiles/${encodeURIComponent(profileName)}`, {
    method: "DELETE",
  });
}

export async function setPermissionMode(
  conn: ConnectionInfo,
  mode: "default" | "strict" | "plan" | "turbo"
): Promise<{ permission_mode: ServerStatus["permission_mode"] }> {
  return requestJson(conn, "/api/mode", {
    method: "POST",
    body: JSON.stringify({ mode, persist: true }),
  });
}

// --- Files & Artifacts ---

export async function listFiles(conn: ConnectionInfo): Promise<{ files: AttachedFile[] }> {
  return requestJson(conn, "/api/files?active_only=true");
}

export async function attachFile(conn: ConnectionInfo, relPath: string): Promise<AttachedFile> {
  return requestJson(conn, "/api/files/attach", {
    method: "POST",
    body: JSON.stringify({ path: relPath }),
  });
}

export async function uploadFile(
  conn: ConnectionInfo,
  filename: string,
  contentBase64: string,
  mime = ""
): Promise<AttachedFile> {
  return requestJson(conn, "/api/files/upload", {
    method: "POST",
    body: JSON.stringify({
      filename,
      content_base64: contentBase64,
      mime,
    }),
  });
}

export async function revokeFile(conn: ConnectionInfo, bindingId: string): Promise<void> {
  await requestJson(conn, `/api/files/${encodeURIComponent(bindingId)}/revoke`, { method: "POST" });
}

export async function fetchArtifactBlob(
  conn: ConnectionInfo,
  artifactId: string
): Promise<{ blob: Blob; contentType: string; filename: string }> {
  const resp = await fetch(`${baseUrl(conn)}/api/artifacts/${encodeURIComponent(artifactId)}`, {
    headers: authHeaders(conn),
  });
  if (!resp.ok) {
    throw new ApiError(resp.status, "artifact_error", `HTTP ${resp.status}`);
  }
  const contentType = resp.headers.get("content-type") || "application/octet-stream";
  const disp = resp.headers.get("content-disposition") || "";
  const match = disp.match(/filename="?([^";]+)"?/i);
  const filename = match ? match[1] : artifactId;
  const blob = await resp.blob();
  return { blob, contentType, filename };
}

// --- Inbox & Approvals ---

export async function listInbox(conn: ConnectionInfo, limit = 30): Promise<{ notifications: InboxNotification[] }> {
  return requestJson(conn, `/api/inbox?limit=${limit}`);
}

export async function markInboxRead(conn: ConnectionInfo, notificationId?: string): Promise<void> {
  await requestJson(conn, "/api/inbox/read", {
    method: "POST",
    body: JSON.stringify(notificationId ? { notification_id: notificationId } : {}),
  });
}

export async function resolveApproval(
  conn: ConnectionInfo,
  approvalId: string,
  decision: "allow_once" | "allow_session" | "deny"
): Promise<{ approval_id: string; decision: "allow_once" | "allow_session" | "deny" }> {
  return requestJson(conn, `/api/approvals/${encodeURIComponent(approvalId)}`, {
    method: "POST",
    body: JSON.stringify({ decision }),
  });
}

export async function abortChat(conn: ConnectionInfo): Promise<void> {
  await requestJson(conn, "/api/chat/abort", { method: "POST" });
}

// --- Streaming Chat & Global Events ---

export async function streamChat(
  conn: ConnectionInfo,
  payload: { message: string; session_id?: string; bot_id?: string },
  onFrame: (frame: SseFrame) => void,
  signal?: AbortSignal
): Promise<void> {
  const resp = await fetch(`${baseUrl(conn)}/api/chat/stream`, {
    method: "POST",
    headers: authHeaders(conn, { "Content-Type": "application/json" }),
    body: JSON.stringify(payload),
    signal,
  });
  if (!resp.ok) {
    const raw = await resp.text();
    let msg = `HTTP ${resp.status}`;
    try {
      const parsed = JSON.parse(raw) as { error?: { message?: string } };
      if (parsed.error?.message) msg = parsed.error.message;
    } catch {
      // ignore
    }
    throw new ApiError(resp.status, "chat_error", msg);
  }
  if (!resp.body) return;

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  const parser = new SseParser();

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      const chunk = decoder.decode(value, { stream: true });
      for (const frame of parser.feed(chunk)) {
        onFrame(frame);
      }
    }
    const tail = decoder.decode();
    if (tail) {
      for (const frame of parser.feed(tail)) {
        onFrame(frame);
      }
    }
    for (const frame of parser.flush()) {
      onFrame(frame);
    }
  } finally {
    reader.releaseLock();
  }
}

function sleepWithSignal(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) {
      resolve();
      return;
    }
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      resolve();
    };
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

export async function subscribeGlobalEvents(
  conn: ConnectionInfo,
  onFrame: (frame: SseFrame) => void,
  signal: AbortSignal
): Promise<void> {
  let backoffMs = 1000;

  while (!signal.aborted) {
    let reader: ReadableStreamDefaultReader<Uint8Array> | null = null;
    try {
      const resp = await fetch(`${baseUrl(conn)}/api/events`, {
        headers: authHeaders(conn),
        signal,
      });
      if (resp.ok && resp.body) {
        reader = resp.body.getReader();
        const decoder = new TextDecoder("utf-8");
        const parser = new SseParser();
        while (!signal.aborted) {
          const { value, done } = await reader.read();
          if (done) break;
          backoffMs = 1000;
          const chunk = decoder.decode(value, { stream: true });
          for (const frame of parser.feed(chunk)) {
            onFrame(frame);
          }
        }
      }
    } catch {
      // Network hiccup or intentional abort
    } finally {
      if (reader) {
        try {
          reader.releaseLock();
        } catch {
          // ignore
        }
      }
    }

    if (signal.aborted) break;
    await sleepWithSignal(backoffMs, signal);
    backoffMs = Math.min(backoffMs * 2, 15_000);
  }
}
