import { extractArtifactIds } from "./sse";
import type { ChatTurn, StoredMessage, TurnTelemetry, UserAttachmentRef } from "./types";

const ATTACHMENTS_PREFIX_RE = /^\[附件\]\n((?:- [^\n]+(?:\n|$))+)(?:\n)?([\s\S]*)$/;
const ATTACHMENT_LINE_RE = /^- (.+?)\s+\((art_[0-9a-f]{16})\)$/;
const QUOTE_PREFIX_RE = /^\[引用\]\n((?:> [^\n]*(?:\n|$))+)(?:\n)?([\s\S]*)$/;

export function friendlyToolStatus(toolName: string, shortArg = ""): string {
  const n = toolName.toLowerCase();
  const arg = shortArg.toLowerCase();
  if (n === "share_image") return "正在整理截图...";
  if (n.includes("email") || n.includes("mail") || n === "list_threads") return "正在查阅邮件...";
  if (n === "web_fetch" || n === "manage_browser" || n === "browser_run" || arg.includes("ego-browser")) {
    return "正在查看网页...";
  }
  if (n === "run_worker" || n === "run_subagents" || n === "dispatch_coding_task") return "正在协同处理...";
  if (n === "check_worker") return "正在查看后台进度...";
  if (n === "stop_worker") return "正在终止后台任务...";
  if (n === "manage_weather") return "正在查询天气...";
  if (n === "manage_feeds") return "正在管理订阅与简报...";
  if (n === "search_ledger" || n === "fetch_messages") return "正在回忆记忆...";
  if (n === "read" || n === "read_attached_file") return "正在查阅内容...";
  return "正在处理...";
}

export function parseQuotedMessage(raw: string): { quote: string; body: string } {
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

export function formatQuotedPayload(quote: string, body: string): string {
  const cleanQ = quote.trim();
  if (!cleanQ) return body;
  const quotedLines = cleanQ
    .split(/\r?\n/)
    .map((l) => `> ${l}`)
    .join("\n");
  return `[引用]\n${quotedLines}\n\n${body}`;
}

export function formatUserMessagePayload(
  quote: string,
  attachments: UserAttachmentRef[],
  body: string
): string {
  const parts: string[] = [];
  if (attachments.length > 0) {
    const lines = attachments.map((a) => `- ${a.filename} (${a.artifact_id})`);
    parts.push(`[附件]\n${lines.join("\n")}`);
  }
  const cleanQ = quote.trim();
  if (cleanQ) {
    const quotedLines = cleanQ
      .split(/\r?\n/)
      .map((l) => `> ${l}`)
      .join("\n");
    parts.push(`[引用]\n${quotedLines}`);
  }
  const cleanBody = body.trim();
  if (cleanBody) {
    parts.push(cleanBody);
  }
  return parts.join("\n\n");
}

export function parseUserMessagePayload(raw: string): {
  quote: string;
  attachments: UserAttachmentRef[];
  body: string;
} {
  let rest = raw;
  const attachments: UserAttachmentRef[] = [];
  const attMatch = rest.match(ATTACHMENTS_PREFIX_RE);
  if (attMatch) {
    for (const line of attMatch[1].split("\n")) {
      const m = line.trim().match(ATTACHMENT_LINE_RE);
      if (m) {
        attachments.push({ filename: m[1].trim(), artifact_id: m[2] });
      }
    }
    rest = attMatch[2] || "";
  }
  const quoted = parseQuotedMessage(rest);
  return {
    quote: quoted.quote,
    attachments,
    body: quoted.body,
  };
}

export function storedMessagesToTurns(
  messages: StoredMessage[],
  defaultContextWindow = 1_000_000
): ChatTurn[] {
  const turns: ChatTurn[] = [];
  let current: ChatTurn | null = null;
  let seq = 0;

  let turnDurationMs = 0;
  let turnModelCalls = 0;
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
    turnModelCalls = 0;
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
        model_calls: Math.max(1, turnModelCalls),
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
      const rawText = m.text || "";
      const trimmedStart = rawText.trimStart();
      const isSystemTriggered =
        trimmedStart.startsWith("[System: Background Worker Update]") ||
        trimmedStart.startsWith("[System: Proactive Message]");
      if (isSystemTriggered) {
        finalizeCurrent();
        seq += 1;
        current = {
          id: m.id || `bg-${seq}`,
          userText: "",
          userTimestamp: m.timestamp || Date.now(),
          assistantText: "",
          assistantTimestamp: m.timestamp || Date.now(),
          isPush: true,
          approvals: [],
          artifactIds: [],
          status: "completed",
        };
        continue;
      }
      const parsed = parseUserMessagePayload(rawText);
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
            attachments: parsed.attachments.length > 0 ? parsed.attachments : undefined,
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
        userAttachments: parsed.attachments.length > 0 ? parsed.attachments : undefined,
        userTimestamp: m.timestamp || Date.now(),
        assistantText: "",
        assistantTimestamp: m.timestamp || Date.now(),
        approvals: [],
        artifactIds: [],
        status: "completed",
      };
    } else if (m.role === "assistant") {
      if (!current) {
        // Standalone proactive push message (e.g., pushed into the pinned Chief Bot)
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
      turnModelCalls += 1;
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
      if (m.tool_name === "run_worker") {
        try {
          const parsed = JSON.parse(m.text);
          if (Array.isArray(parsed)) {
            for (const row of parsed) {
              if (row && typeof row === "object" && row.status === "done" && Array.isArray(row.artifact_ids)) {
                for (const id of row.artifact_ids) {
                  if (typeof id === "string" && !current.artifactIds.includes(id)) {
                    current.artifactIds.push(id);
                  }
                }
              }
            }
          }
        } catch {
          // Ignore malformed or truncated historical run_worker payloads
        }
      } else {
        for (const id of extractArtifactIds(m.text)) {
          if (!current.artifactIds.includes(id)) current.artifactIds.push(id);
        }
      }
    }
  }
  finalizeCurrent();
  return turns;
}
