import type { TurnTelemetry } from "./types";

export interface SseFrame {
  event: string;
  data: Record<string, unknown>;
}

/**
 * Incremental SSE parser that buffers partial chunks across network reads.
 */
export class SseParser {
  private buffer = "";

  feed(chunk: string): SseFrame[] {
    this.buffer += chunk.replace(/\r\n/g, "\n");
    const frames: SseFrame[] = [];
    let sepIndex = this.buffer.indexOf("\n\n");
    while (sepIndex !== -1) {
      const rawBlock = this.buffer.slice(0, sepIndex);
      this.buffer = this.buffer.slice(sepIndex + 2);
      const parsed = parseSseBlock(rawBlock);
      if (parsed) {
        frames.push(parsed);
      }
      sepIndex = this.buffer.indexOf("\n\n");
    }
    return frames;
  }

  flush(): SseFrame[] {
    if (!this.buffer.trim()) {
      this.buffer = "";
      return [];
    }
    const parsed = parseSseBlock(this.buffer);
    this.buffer = "";
    return parsed ? [parsed] : [];
  }
}

export function parseSseBlock(block: string): SseFrame | null {
  let eventName = "message";
  const dataLines: string[] = [];
  for (const line of block.split("\n")) {
    if (!line || line.startsWith(":")) {
      continue;
    }
    if (line.startsWith("event:")) {
      eventName = line.slice(6).trim() || "message";
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).trimStart());
    }
  }
  if (dataLines.length === 0) {
    return null;
  }
  const rawJson = dataLines.join("\n");
  try {
    const parsed = JSON.parse(rawJson);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return { event: eventName, data: parsed as Record<string, unknown> };
    }
    return { event: eventName, data: { value: parsed } };
  } catch {
    return { event: eventName, data: { raw: rawJson } };
  }
}

const ARTIFACT_ID_RE = /\bart_[0-9a-f]{16}\b/g;

export function extractArtifactIds(text: string): string[] {
  if (!text) return [];
  const found = text.match(ARTIFACT_ID_RE);
  if (!found) return [];
  return Array.from(new Set(found));
}

export function formatCompactCount(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return "0";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(Math.round(n));
}

export function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms < 0) return "0s";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const secs = ms / 1000;
  if (secs < 60) return `${secs < 10 ? secs.toFixed(1) : Math.round(secs)}s`;
  const mins = Math.floor(secs / 60);
  const rem = Math.round(secs % 60);
  return `${mins}m${rem}s`;
}

export function formatTelemetryLine(t: TurnTelemetry): string {
  const parts: string[] = [formatDuration(t.duration_ms)];
  if (typeof t.ttft_ms === "number" && t.ttft_ms > 0) {
    parts.push(`首字 ${formatDuration(t.ttft_ms)}`);
  }
  if (typeof t.cache_hit_rate === "number" && Number.isFinite(t.cache_hit_rate) && t.cache_hit_rate >= 0) {
    parts.push(`缓存 ${Math.round(t.cache_hit_rate)}%`);
  }
  parts.push(`tokens ${formatCompactCount(t.estimated_tokens)}`);
  const modelLabel = t.provider && t.model && !t.model.startsWith(`${t.provider}/`)
    ? `${t.provider}/${t.model}`
    : t.model || t.provider;
  if (modelLabel) {
    parts.push(modelLabel);
  }
  if (t.model_calls > 0) {
    parts.push(`轮 ${t.model_calls}`);
  }
  if (t.context_window > 0) {
    parts.push(`ctx ${formatCompactCount(t.estimated_tokens)}/${formatCompactCount(t.context_window)}`);
  }
  parts.push(`tools ${t.tool_calls}`);
  return parts.join(" · ");
}

export function formatTelemetryCompact(t: TurnTelemetry): string {
  const parts: string[] = [formatDuration(t.duration_ms)];
  if (
    typeof t.cache_hit_rate === "number" &&
    Number.isFinite(t.cache_hit_rate) &&
    t.cache_hit_rate >= 0
  ) {
    parts.push(`缓存 ${Math.round(t.cache_hit_rate)}%`);
  }
  parts.push(`${formatCompactCount(t.estimated_tokens)} tokens`);
  return parts.join(" · ");
}

export function formatTimeShort(tsMs: number): string {
  const d = new Date(tsMs || Date.now());
  return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);

export function isLoopbackHttpUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol !== "http:") {
      return false;
    }
    return LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase());
  } catch {
    return false;
  }
}
