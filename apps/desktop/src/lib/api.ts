import { SseParser, type SseFrame } from "./sse";
import type {
  AttachedFile,
  BackgroundTaskSummary,
  BackgroundTasksResponse,
  BotProfile,
  BriefingScheduleKind,
  ConnectionInfo,
  FeedKind,
  FeedsSnapshotResponse,
  HerdrPanesResponse,
  HerdrStatus,
  HomeDashboardData,
  HomeEmailSummary,
  McpSnapshotResponse,
  ModelConnectionTestResult,
  ModelsResponse,
  ServerStatus,
  StoredMessage,
  UserProfile,
  VoiceCapsuleAction,
  VoiceConfigResponse,
  VoicePostAction,
  VoiceTestResult,
  VoiceTranscribeResult,
  WakeupResponse,
  WeatherResponse,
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

export async function fetchStatus(conn: ConnectionInfo, botId?: string): Promise<ServerStatus> {
  const qs = botId ? `?bot_id=${encodeURIComponent(botId)}` : "";
  return requestJson<ServerStatus>(conn, `/api/status${qs}`);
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
): Promise<{
  bot: BotProfile;
  messages: StoredMessage[];
  context_window?: number;
  busy?: boolean;
  active_turn_id?: string;
  live_status?: string;
}> {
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

export async function testModelConnection(
  conn: ConnectionInfo,
  payload: {
    provider: string;
    model?: string;
    base_url?: string;
    api_key?: string;
    profile_name?: string;
  }
): Promise<ModelConnectionTestResult> {
  return requestJson<ModelConnectionTestResult>(conn, "/api/models/test", {
    method: "POST",
    body: JSON.stringify(payload),
  });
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

export async function setNetworkSettings(
  conn: ConnectionInfo,
  allowFakeIp: boolean
): Promise<{ allow_fake_ip: boolean }> {
  return requestJson(conn, "/api/network", {
    method: "POST",
    body: JSON.stringify({ allow_fake_ip: allowFakeIp, persist: true }),
  });
}

// --- MCP Connectors & Isolated Secrets ---

export async function fetchMcpSnapshot(conn: ConnectionInfo): Promise<McpSnapshotResponse> {
  return requestJson<McpSnapshotResponse>(conn, "/api/mcp");
}

export async function upsertMcpServer(
  conn: ConnectionInfo,
  payload: {
    name: string;
    transport: "stdio" | "http";
    command?: string;
    args?: string[];
    cwd?: string;
    url?: string;
    env?: Record<string, string>;
    headers?: Record<string, string>;
    prefix?: string;
    enabled?: boolean;
    init_timeout?: number;
    secrets?: Record<string, string>;
    reload?: boolean;
  }
): Promise<McpSnapshotResponse> {
  return requestJson<McpSnapshotResponse>(conn, "/api/mcp/servers", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function deleteMcpServer(
  conn: ConnectionInfo,
  serverName: string,
  reload = true
): Promise<McpSnapshotResponse> {
  const qs = reload ? "" : "?reload=false";
  return requestJson<McpSnapshotResponse>(
    conn,
    `/api/mcp/servers/${encodeURIComponent(serverName)}${qs}`,
    { method: "DELETE" }
  );
}

export async function upsertMcpSecret(
  conn: ConnectionInfo,
  payload: { name: string; value: string; reload?: boolean }
): Promise<McpSnapshotResponse> {
  return requestJson<McpSnapshotResponse>(conn, "/api/mcp/secrets", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function deleteMcpSecret(
  conn: ConnectionInfo,
  secretName: string,
  reload = true
): Promise<McpSnapshotResponse> {
  const qs = reload ? "" : "?reload=false";
  return requestJson<McpSnapshotResponse>(
    conn,
    `/api/mcp/secrets/${encodeURIComponent(secretName)}${qs}`,
    { method: "DELETE" }
  );
}

export async function reloadMcp(conn: ConnectionInfo): Promise<McpSnapshotResponse> {
  return requestJson<McpSnapshotResponse>(conn, "/api/mcp/reload", { method: "POST" });
}

// --- Background Orchestrator Tasks ---

export async function listBackgroundTasks(
  conn: ConnectionInfo,
  status = "",
  limit = 30
): Promise<BackgroundTasksResponse> {
  const params = new URLSearchParams();
  if (status.trim()) params.set("status", status.trim());
  params.set("limit", String(limit));
  return requestJson<BackgroundTasksResponse>(conn, `/api/tasks?${params.toString()}`);
}

export async function resumeBackgroundTask(
  conn: ConnectionInfo,
  taskId: string,
  guidance = "",
  extraAttempts = 1
): Promise<{ task: BackgroundTaskSummary }> {
  return requestJson(conn, `/api/tasks/${encodeURIComponent(taskId)}/resume`, {
    method: "POST",
    body: JSON.stringify({ guidance, extra_attempts: extraAttempts }),
  });
}

// --- Files & Artifacts ---

export async function listFiles(
  conn: ConnectionInfo,
  botId?: string
): Promise<{ files: AttachedFile[] }> {
  const qs = botId ? `&bot_id=${encodeURIComponent(botId)}` : "";
  return requestJson(conn, `/api/files?active_only=true${qs}`);
}

export async function attachFile(
  conn: ConnectionInfo,
  relPath: string,
  botId?: string
): Promise<AttachedFile> {
  return requestJson(conn, "/api/files/attach", {
    method: "POST",
    body: JSON.stringify(botId ? { path: relPath, bot_id: botId } : { path: relPath }),
  });
}

export async function uploadFile(
  conn: ConnectionInfo,
  filename: string,
  contentBase64: string,
  mime = "",
  botId?: string
): Promise<AttachedFile> {
  return requestJson(conn, "/api/files/upload", {
    method: "POST",
    body: JSON.stringify({
      filename,
      content_base64: contentBase64,
      mime,
      ...(botId ? { bot_id: botId } : {}),
    }),
  });
}

export async function revokeFile(
  conn: ConnectionInfo,
  bindingId: string,
  botId?: string
): Promise<void> {
  const qs = botId ? `?bot_id=${encodeURIComponent(botId)}` : "";
  await requestJson(conn, `/api/files/${encodeURIComponent(bindingId)}/revoke${qs}`, {
    method: "POST",
  });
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

export async function sendChatMessage(
  conn: ConnectionInfo,
  payload: { bot_id: string; message: string }
): Promise<{ status: "started" | "steered"; bot_id: string; turn_id: string }> {
  return requestJson(conn, "/api/chat/send", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function abortChat(conn: ConnectionInfo, botId?: string): Promise<void> {
  await requestJson(conn, "/api/chat/abort", {
    method: "POST",
    body: JSON.stringify(botId ? { bot_id: botId } : {}),
  });
}

// --- Wakeup Lifecycle & Tier-1 Feeds ---

export async function fetchWeather(
  conn: ConnectionInfo,
  refresh = false
): Promise<WeatherResponse> {
  const qs = refresh ? "?refresh=1" : "";
  return requestJson<WeatherResponse>(conn, `/api/weather${qs}`);
}

export async function updateWeatherCities(
  conn: ConnectionInfo,
  payload:
    | { action: "add"; city: string }
    | { action: "set_location"; latitude: number; longitude: number; name?: string }
    | { action: "remove"; index?: number; name?: string }
    | { action: "replace"; cities: Array<string | { name: string; latitude: number; longitude: number; is_current_location?: boolean }> }
): Promise<WeatherResponse> {
  return requestJson<WeatherResponse>(conn, "/api/weather/cities", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function triggerLifecycleWakeup(
  conn: ConnectionInfo,
  reason: "app_start" | "resume" | "unlock" | "online" | "manual" = "manual",
  force = false
): Promise<WakeupResponse> {
  return requestJson(conn, "/api/lifecycle/wakeup", {
    method: "POST",
    body: JSON.stringify({ reason, force }),
  });
}

export async function fetchFeedsSnapshot(conn: ConnectionInfo, limit = 20): Promise<FeedsSnapshotResponse> {
  return requestJson(conn, `/api/feeds?limit=${encodeURIComponent(String(limit))}`);
}

export async function upsertFeedSource(
  conn: ConnectionInfo,
  payload: {
    id?: string;
    name: string;
    kind: FeedKind;
    url: string;
    enabled?: boolean;
    max_items?: number;
    tags?: string[];
  }
): Promise<FeedsSnapshotResponse> {
  return requestJson(conn, "/api/feeds/sources", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function deleteFeedSource(
  conn: ConnectionInfo,
  sourceId: string
): Promise<FeedsSnapshotResponse> {
  return requestJson(conn, `/api/feeds/sources/${encodeURIComponent(sourceId)}`, {
    method: "DELETE",
  });
}

export async function updateFeedsSettings(
  conn: ConnectionInfo,
  payload: { daily_brief_enabled?: boolean; cooldown_minutes?: number }
): Promise<FeedsSnapshotResponse> {
  return requestJson(conn, "/api/feeds/settings", {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export async function syncFeedsNow(
  conn: ConnectionInfo
): Promise<FeedsSnapshotResponse & { sources_checked: number; new_items_count: number; errors: Record<string, string> }> {
  return requestJson(conn, "/api/feeds/sync", {
    method: "POST",
    body: JSON.stringify({}),
  });
}

export async function upsertBriefingJob(
  conn: ConnectionInfo,
  payload: {
    id?: string;
    name: string;
    schedule_kind: BriefingScheduleKind;
    time_of_day: string;
    weekday?: number;
    enabled?: boolean;
    catch_up_on_wakeup?: boolean;
    delivery_mode?: "proactive_chat" | "direct";
    content: string;
  }
): Promise<FeedsSnapshotResponse> {
  return requestJson(conn, "/api/feeds/briefings", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function deleteBriefingJob(
  conn: ConnectionInfo,
  jobId: string
): Promise<FeedsSnapshotResponse> {
  return requestJson(conn, `/api/feeds/briefings/${encodeURIComponent(jobId)}`, {
    method: "DELETE",
  });
}

export async function runBriefingJobNow(
  conn: ConnectionInfo,
  jobId: string
): Promise<FeedsSnapshotResponse & { status: "started" | "already_running"; job_id: string }> {
  return requestJson(conn, `/api/feeds/briefings/${encodeURIComponent(jobId)}/run`, {
    method: "POST",
    body: JSON.stringify({}),
  });
}

// --- Optional Herdr Plugin ---

export async function fetchHerdrStatus(
  conn: ConnectionInfo,
  checkDaemon = false
): Promise<HerdrStatus> {
  const qs = checkDaemon ? "?check_daemon=1" : "";
  return requestJson(conn, `/api/herdr/status${qs}`);
}

export async function connectHerdr(
  conn: ConnectionInfo,
  herdrPath = ""
): Promise<HerdrStatus> {
  return requestJson(conn, "/api/herdr/connect", {
    method: "POST",
    body: JSON.stringify({ path: herdrPath }),
  });
}

export async function disconnectHerdr(conn: ConnectionInfo): Promise<HerdrStatus> {
  return requestJson(conn, "/api/herdr/disconnect", {
    method: "POST",
    body: JSON.stringify({}),
  });
}

export async function fetchHerdrPanes(
  conn: ConnectionInfo,
  includeAll = false
): Promise<HerdrPanesResponse> {
  const qs = includeAll ? "?include_all=1" : "";
  return requestJson(conn, `/api/herdr/panes${qs}`);
}

export async function readHerdrPaneOutput(
  conn: ConnectionInfo,
  target: string,
  lines = 120
): Promise<{ target: string; output: string }> {
  return requestJson(
    conn,
    `/api/herdr/panes/${encodeURIComponent(target)}/output?lines=${Math.max(1, Math.min(500, lines))}`
  );
}

export async function sendHerdrPaneInput(
  conn: ConnectionInfo,
  target: string,
  text: string
): Promise<{ ok: boolean; target: string; output: string }> {
  return requestJson(conn, `/api/herdr/panes/${encodeURIComponent(target)}/send`, {
    method: "POST",
    body: JSON.stringify({ text }),
  });
}

export async function killHerdrPane(
  conn: ConnectionInfo,
  target: string
): Promise<{ ok: boolean; target: string; output: string }> {
  return requestJson(conn, `/api/herdr/panes/${encodeURIComponent(target)}/kill`, {
    method: "POST",
    body: JSON.stringify({}),
  });
}

// --- Voice Input (Stage 1 & Stage 2) ---

export async function fetchVoiceConfig(conn: ConnectionInfo): Promise<VoiceConfigResponse> {
  return requestJson(conn, "/api/voice/config");
}

export async function saveVoiceConfig(
  conn: ConnectionInfo,
  payload: {
    enabled?: boolean;
    preset?: string;
    base_url?: string;
    model?: string;
    api_key?: string;
    clear_api_key?: boolean;
    reuse_profile_key?: boolean;
    language?: string;
    polish_enabled?: boolean;
    post_action?: VoicePostAction;
    capsule_action?: VoiceCapsuleAction;
  }
): Promise<VoiceConfigResponse> {
  return requestJson(conn, "/api/voice/config", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function testVoiceConnection(
  conn: ConnectionInfo,
  payload: {
    preset?: string;
    base_url?: string;
    model?: string;
    api_key?: string;
    reuse_profile_key?: boolean;
    language?: string;
  } = {}
): Promise<VoiceTestResult> {
  return requestJson(conn, "/api/voice/test", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function transcribeVoiceAudio(
  conn: ConnectionInfo,
  payload: {
    audio_base64: string;
    filename?: string;
    polish?: boolean;
  }
): Promise<VoiceTranscribeResult> {
  return requestJson(conn, "/api/voice/transcribe", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

// --- Global SSE Events ---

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
      if (resp.status === 401 || resp.status === 403) {
        break;
      }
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
