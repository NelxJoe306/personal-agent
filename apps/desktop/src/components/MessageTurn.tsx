"use client";

import React, { useMemo, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  Check,
  CheckCheck,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  Cpu,
  Loader2,
  Quote,
  RotateCw,
  XCircle,
} from "lucide-react";
import { splitAssistantReplyBubbles } from "@/lib/chatHistory";
import {
  formatCompactCount,
  formatDuration,
  formatTelemetryCompact,
  formatTimeShort,
} from "@/lib/sse";
import type {
  BotProfile,
  ChatTurn,
  ConnectionInfo,
  TurnTelemetry,
  UserProfile,
} from "@/lib/types";
import { ApprovalCard } from "./ApprovalCard";
import { ArtifactGallery } from "./ArtifactPreview";
import { BotAvatar, UserAvatar } from "./BotAvatar";
import { WorkerActivityCards } from "./WorkerActivityCards";

interface MessageTurnProps {
  turn: ChatTurn;
  conn: ConnectionInfo | null;
  bot: BotProfile;
  userProfile: UserProfile;
  onQuoteImage?: (artifactId: string, filename: string) => void;
  onQuoteText?: (text: string) => void;
  onResend?: (text: string) => void;
  highlightQuery?: string;
  isSearchActiveTurn?: boolean;
  onDecideApproval: (
    approvalId: string,
    decision: "allow_once" | "allow_session" | "deny"
  ) => Promise<void>;
}

function extractTextFromNode(node: React.ReactNode): string {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(extractTextFromNode).join("");
  if (React.isValidElement<{ children?: React.ReactNode }>(node)) {
    return extractTextFromNode(node.props.children);
  }
  return "";
}

function CodeBlock({ children }: { children?: React.ReactNode }) {
  const [copied, setCopied] = useState(false);

  let lang = "";
  if (React.isValidElement<{ className?: string }>(children)) {
    const match = (children.props.className || "").match(/language-([\w+-]+)/);
    if (match) lang = match[1];
  }
  const rawCode = extractTextFromNode(children).replace(/\n$/, "");

  const handleCopy = () => {
    void navigator.clipboard?.writeText(rawCode).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1600);
    });
  };

  return (
    <div className="my-2.5 overflow-hidden rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-code-body)]">
      <div className="flex items-center justify-between border-b border-[var(--border-subtle)] bg-[var(--bg-code-header)] px-3 py-1.5 text-[11px] text-[var(--text-secondary)]">
        <span className="font-mono uppercase tracking-wider text-[var(--text-muted)]">
          {lang || "code"}
        </span>
        <button
          type="button"
          onClick={handleCopy}
          className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] text-[var(--text-secondary)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
        >
          {copied ? (
            <>
              <Check className="h-3 w-3 text-emerald-500" />
              <span className="text-emerald-600 dark:text-emerald-400">已复制</span>
            </>
          ) : (
            <>
              <Copy className="h-3 w-3" />
              <span>复制</span>
            </>
          )}
        </button>
      </div>
      <pre>{children}</pre>
    </div>
  );
}

function TypingDots() {
  return (
    <span className="inline-flex items-center gap-1">
      <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-[var(--accent-primary)] [animation-delay:-0.24s]" />
      <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-[var(--accent-primary)] [animation-delay:-0.12s]" />
      <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-[var(--accent-primary)]" />
    </span>
  );
}

function TelemetryDetails({ telemetry }: { telemetry: TurnTelemetry }) {
  const modelLabel =
    telemetry.provider && telemetry.model && !telemetry.model.startsWith(`${telemetry.provider}/`)
      ? `${telemetry.provider}/${telemetry.model}`
      : telemetry.model || telemetry.provider || "—";
  const ctxPct =
    telemetry.context_window > 0
      ? Math.min(100, Math.round((telemetry.estimated_tokens / telemetry.context_window) * 100))
      : 0;

  return (
    <div className="pa-popover-enter mt-2 grid grid-cols-2 gap-x-4 gap-y-2 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-3 text-[11px] sm:grid-cols-3">
      <div>
        <div className="text-[var(--text-muted)]">总耗时 / 首字 TTFT</div>
        <div className="mt-0.5 font-mono font-medium text-[var(--text-primary)]">
          {formatDuration(telemetry.duration_ms)}
          {typeof telemetry.ttft_ms === "number" && telemetry.ttft_ms > 0
            ? ` / ${formatDuration(telemetry.ttft_ms)}`
            : ""}
        </div>
      </div>
      <div>
        <div className="text-[var(--text-muted)]">KV 缓存命中率</div>
        <div className="mt-0.5 font-mono font-medium text-[var(--text-primary)]">
          {typeof telemetry.cache_hit_rate === "number"
            ? `${Math.round(telemetry.cache_hit_rate)}%`
            : "—"}
          {typeof telemetry.cache_read_tokens === "number" && telemetry.cache_read_tokens > 0
            ? ` (读 ${formatCompactCount(telemetry.cache_read_tokens)})`
            : ""}
        </div>
      </div>
      <div>
        <div className="text-[var(--text-muted)]">输入 / 输出 Tokens</div>
        <div className="mt-0.5 font-mono font-medium text-[var(--text-primary)]">
          {formatCompactCount(telemetry.input_tokens || 0)} /{" "}
          {formatCompactCount(telemetry.output_tokens || 0)}
        </div>
      </div>
      <div>
        <div className="text-[var(--text-muted)]">调用轮次 / 工具</div>
        <div className="mt-0.5 font-mono font-medium text-[var(--text-primary)]">
          {telemetry.model_calls || 0} 轮 · {telemetry.tool_calls || 0} 次工具
        </div>
      </div>
      <div className="col-span-2">
        <div className="text-[var(--text-muted)]">模型与思考强度</div>
        <div className="mt-0.5 truncate font-mono font-medium text-[var(--text-primary)]">
          {modelLabel}
          {telemetry.thinking_level ? ` (${telemetry.thinking_level})` : ""}
        </div>
      </div>
      {telemetry.context_window > 0 && (
        <div className="col-span-2 sm:col-span-3">
          <div className="flex items-center justify-between text-[var(--text-muted)]">
            <span>上下文占用</span>
            <span className="font-mono text-[var(--text-secondary)]">
              {formatCompactCount(telemetry.estimated_tokens)} /{" "}
              {formatCompactCount(telemetry.context_window)} ({ctxPct}%)
            </span>
          </div>
          <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-[var(--bg-badge-subtle)]">
            <div
              className={`h-full rounded-full transition-all ${
                ctxPct >= 85
                  ? "bg-rose-500"
                  : ctxPct >= 65
                    ? "bg-amber-500"
                    : "bg-[var(--accent-primary)]"
              }`}
              style={{ width: `${Math.max(ctxPct, 2)}%` }}
            />
          </div>
        </div>
      )}
    </div>
  );
}

const REMARK_PLUGINS = [remarkGfm];
const MARKDOWN_COMPONENTS: React.ComponentProps<typeof ReactMarkdown>["components"] = {
  pre: ({ children }) => <CodeBlock>{children}</CodeBlock>,
  table: ({ children }) => (
    <div className="my-2 overflow-x-auto rounded-lg border border-[var(--border-subtle)]">
      <table>{children}</table>
    </div>
  ),
  a: ({ href, children }) => (
    <a href={href} target="_blank" rel="noreferrer">
      {children}
    </a>
  ),
};

export const MessageTurn = React.memo(function MessageTurn({
  turn,
  conn,
  bot,
  userProfile,
  onQuoteImage,
  onQuoteText,
  onResend,
  highlightQuery,
  isSearchActiveTurn = false,
  onDecideApproval,
}: MessageTurnProps) {
  const [copiedKey, setCopiedKey] = useState<string>("");
  const [telemetryOpen, setTelemetryOpen] = useState(false);
  const [userToggledWorkers, setUserToggledWorkers] = useState<boolean | null>(null);

  const userName = userProfile.name || "你";
  const hasUserAttachments = Boolean(turn.userAttachments && turn.userAttachments.length > 0);
  const userShownArtifactIds = new Set<string>();
  for (const att of turn.userAttachments || []) {
    userShownArtifactIds.add(att.artifact_id);
  }
  for (const st of turn.steeredMessages || []) {
    for (const att of st.attachments || []) {
      userShownArtifactIds.add(att.artifact_id);
    }
  }
  const botArtifactIds = turn.artifactIds.filter((id) => !userShownArtifactIds.has(id));

  const replyBubbles = useMemo(
    () =>
      splitAssistantReplyBubbles(turn.assistantText, {
        isStreaming: turn.status === "streaming",
      }),
    [turn.assistantText, turn.status]
  );

  const workers = turn.workers || [];
  const hasRunningWorker = workers.some(
    (w) => w.status === "running" || w.status === "rework"
  );
  const hasFailedWorker = workers.some((w) => w.status === "failed");
  const totalWorkerSteps = workers.reduce((sum, w) => sum + w.toolCount, 0);
  const workersExpanded = userToggledWorkers !== null ? userToggledWorkers : hasRunningWorker;

  const hasBotContent =
    turn.status === "streaming" ||
    replyBubbles.length > 0 ||
    workers.length > 0 ||
    Boolean(turn.errorMessage) ||
    turn.approvals.length > 0 ||
    botArtifactIds.length > 0;

  const bubblesToRender = replyBubbles.length > 0 ? replyBubbles : [""];

  const handleCopyText = (key: string, text: string) => {
    if (!text) return;
    void navigator.clipboard?.writeText(text).then(() => {
      setCopiedKey(key);
      setTimeout(() => setCopiedKey((prev) => (prev === key ? "" : prev)), 1600);
    });
  };

  const hasSearchMatch = Boolean(
    highlightQuery &&
      highlightQuery.trim() &&
      [
        turn.userText,
        turn.userQuote || "",
        turn.assistantText,
        ...(turn.steeredMessages || []).map((s) => s.text),
      ].some((s) => s.toLowerCase().includes(highlightQuery.trim().toLowerCase()))
  );

  return (
    <div
      data-turn-id={turn.id}
      className={`pa-turn-enter space-y-2.5 rounded-2xl transition ${
        isSearchActiveTurn
          ? "p-2 ring-2 ring-[var(--accent-ring)] bg-[var(--accent-soft)]/25"
          : hasSearchMatch
            ? "p-1.5 ring-1 ring-amber-400/50"
            : ""
      }`}
    >
      {/* Right-aligned User Bubble (hidden for standalone proactive push messages) */}
      {!turn.isPush && (turn.userText || hasUserAttachments) && (
        <div className="group/user flex items-end justify-end gap-2">
          {/* Hover Quick Actions for User Message */}
          <div className="mb-1 flex shrink-0 items-center gap-0.5 opacity-0 transition group-hover/user:opacity-100">
            {turn.userText && (
              <button
                type="button"
                onClick={() => handleCopyText("user", turn.userText)}
                className="rounded-lg p-1.5 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                title="复制消息"
              >
                {copiedKey === "user" ? (
                  <Check className="h-3.5 w-3.5 text-emerald-500" />
                ) : (
                  <Copy className="h-3.5 w-3.5" />
                )}
              </button>
            )}
            {turn.userText && onQuoteText && (
              <button
                type="button"
                onClick={() => onQuoteText(turn.userText)}
                className="rounded-lg p-1.5 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                title="引用消息"
              >
                <Quote className="h-3.5 w-3.5" />
              </button>
            )}
            {turn.userText && onResend && (
              <button
                type="button"
                onClick={() => onResend(turn.userText)}
                className="rounded-lg p-1.5 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                title="重新发送"
              >
                <RotateCw className="h-3.5 w-3.5" />
              </button>
            )}
          </div>

          <div
            data-selectable-message="true"
            className="max-w-[78%] rounded-2xl rounded-br-sm border border-[var(--bg-bubble-user-border)] bg-[var(--bg-bubble-user)] px-3.5 py-2.5 text-[var(--text-on-user-bubble)] shadow-sm"
          >
            {turn.userQuote && (
              <div className="mb-2 rounded-r-lg border-l-[3px] border-[var(--accent-quote)] bg-black/15 px-2.5 py-1.5 text-xs opacity-90">
                <div className="line-clamp-3 whitespace-pre-wrap">{turn.userQuote}</div>
              </div>
            )}
            {conn && hasUserAttachments && (
              <div className={turn.userText ? "mb-2" : ""}>
                <ArtifactGallery
                  conn={conn}
                  artifactIds={turn.userAttachments!.map((a) => a.artifact_id)}
                  onQuoteImage={onQuoteImage}
                />
              </div>
            )}
            {turn.userText && (
              <div className="pa-user-text whitespace-pre-wrap break-words">{turn.userText}</div>
            )}
            <div className="mt-1 flex items-center justify-end gap-1 text-[11px] opacity-80">
              <span>{formatTimeShort(turn.userTimestamp)}</span>
              <CheckCheck className="h-3.5 w-3.5" />
            </div>
          </div>

          <UserAvatar
            conn={conn}
            name={userName}
            color={userProfile.avatar_color}
            artifactId={userProfile.avatar_artifact_id}
            size={32}
          />
        </div>
      )}

      {/* Mid-turn steered interjections (right-aligned) */}
      {turn.steeredMessages && turn.steeredMessages.length > 0 && (
        <div className="space-y-2">
          {turn.steeredMessages.map((st, idx) => (
            <div key={`${turn.id}-steer-${idx}`} className="flex items-end justify-end gap-2">
              <div
                data-selectable-message="true"
                className="max-w-[78%] rounded-2xl rounded-br-sm border border-[var(--bg-bubble-user-border)] bg-[var(--bg-bubble-user)] px-3.5 py-2.5 text-[var(--text-on-user-bubble)] shadow-sm"
              >
                {st.quote && (
                  <div className="mb-2 rounded-r-lg border-l-[3px] border-[var(--accent-quote)] bg-black/15 px-2.5 py-1.5 text-xs opacity-90">
                    <div className="line-clamp-3 whitespace-pre-wrap">{st.quote}</div>
                  </div>
                )}
                {conn && st.attachments && st.attachments.length > 0 && (
                  <div className={st.text ? "mb-2" : ""}>
                    <ArtifactGallery
                      conn={conn}
                      artifactIds={st.attachments.map((a) => a.artifact_id)}
                      onQuoteImage={onQuoteImage}
                    />
                  </div>
                )}
                {st.text && (
                  <div className="pa-user-text whitespace-pre-wrap break-words">{st.text}</div>
                )}
                <div className="mt-1 flex items-center justify-end gap-1 text-[11px] opacity-80">
                  <span>{formatTimeShort(st.timestamp)}</span>
                  <CheckCheck className="h-3.5 w-3.5" />
                </div>
              </div>
              <UserAvatar
                conn={conn}
                name={userName}
                color={userProfile.avatar_color}
                artifactId={userProfile.avatar_artifact_id}
                size={32}
              />
            </div>
          ))}
        </div>
      )}

      {/* Left-aligned Chronological Bot Bubbles */}
      {hasBotContent && (
        <div className="space-y-1.5">
          {bubblesToRender.map((segmentText, idx) => {
            const isFirst = idx === 0;
            const isLast = idx === bubblesToRender.length - 1;
            const isMulti = bubblesToRender.length > 1;
            const segKey = `seg-${idx}`;

            return (
              <div key={`${turn.id}-bot-${idx}`} className="flex items-end gap-2.5">
                {isLast ? (
                  <BotAvatar
                    conn={conn}
                    shape={bot.avatar_shape}
                    color={bot.avatar_color}
                    artifactId={bot.avatar_artifact_id}
                    size={34}
                    name={bot.name}
                  />
                ) : (
                  <div className="w-[34px] shrink-0" aria-hidden="true" />
                )}

                <div className="min-w-0 max-w-[85%] flex-1">
                  <div
                    data-selectable-message="true"
                    className={`group/bubble relative border border-[var(--bg-bubble-bot-border)] bg-[var(--bg-bubble-bot)] px-4 py-3 shadow-[var(--shadow-card)] ${
                      isMulti
                        ? isFirst
                          ? "rounded-2xl rounded-bl-md"
                          : isLast
                            ? "rounded-2xl rounded-tl-md rounded-bl-sm"
                            : "rounded-2xl rounded-l-md"
                        : "rounded-2xl rounded-bl-sm"
                    }`}
                  >
                    {/* Hover Copy & Quote Actions */}
                    {segmentText && (
                      <div className="absolute right-2.5 top-2.5 z-10 flex items-center gap-1 opacity-0 transition group-hover/bubble:opacity-100">
                        <button
                          type="button"
                          onClick={() => handleCopyText(segKey, segmentText)}
                          className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface-elevated)]/95 px-2 py-1 text-[11px] text-[var(--text-secondary)] shadow-sm backdrop-blur-sm transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                          title={isMulti ? "复制本段" : "复制回复"}
                        >
                          {copiedKey === segKey ? (
                            <>
                              <Check className="h-3 w-3 text-emerald-500" />
                              <span className="text-emerald-600 dark:text-emerald-400">已复制</span>
                            </>
                          ) : (
                            <>
                              <Copy className="h-3 w-3" />
                              <span>{isMulti ? "复制" : "复制"}</span>
                            </>
                          )}
                        </button>
                        {onQuoteText && (
                          <button
                            type="button"
                            onClick={() => onQuoteText(segmentText)}
                            className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface-elevated)]/95 px-1.5 py-1 text-[11px] text-[var(--text-secondary)] shadow-sm backdrop-blur-sm transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                            title={isMulti ? "引用本段" : "引用整条回复"}
                          >
                            <Quote className="h-3 w-3" />
                          </button>
                        )}
                        {isMulti && isLast && turn.assistantText && (
                          <button
                            type="button"
                            onClick={() => handleCopyText("full", turn.assistantText)}
                            className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface-elevated)]/95 px-2 py-1 text-[11px] text-[var(--text-secondary)] shadow-sm backdrop-blur-sm transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                            title="复制整轮回复全文"
                          >
                            {copiedKey === "full" ? (
                              <>
                                <Check className="h-3 w-3 text-emerald-500" />
                                <span className="text-emerald-600 dark:text-emerald-400">已复制</span>
                              </>
                            ) : (
                              <span>全文</span>
                            )}
                          </button>
                        )}
                      </div>
                    )}

                    {/* Inline Collapsible Worker Micro-Card (expanded while running, auto-collapsed when done) */}
                    {isFirst && workers.length > 0 && (
                      <div className={segmentText || turn.status === "streaming" ? "mb-2.5" : ""}>
                        <button
                          type="button"
                          onClick={() => setUserToggledWorkers(!workersExpanded)}
                          className={`inline-flex w-full items-center gap-2 rounded-xl border px-2.5 py-1.5 text-left text-[11.5px] transition hover:bg-[var(--bg-surface-hover)] ${
                            hasRunningWorker
                              ? "border-[var(--accent-primary)]/35 bg-[var(--accent-soft)]/60 text-[var(--text-primary)]"
                              : hasFailedWorker
                                ? "border-rose-500/30 bg-rose-500/[0.06] text-rose-600 dark:text-rose-200"
                                : "border-[var(--border-subtle)] bg-[var(--bg-input)] text-[var(--text-secondary)]"
                          }`}
                        >
                          {hasRunningWorker ? (
                            <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-[var(--accent-text)]" />
                          ) : hasFailedWorker ? (
                            <XCircle className="h-3.5 w-3.5 shrink-0 text-rose-500" />
                          ) : (
                            <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-500" />
                          )}
                          <Cpu className="h-3 w-3 shrink-0 opacity-70" />
                          <span className="min-w-0 flex-1 truncate font-medium">
                            {hasRunningWorker
                              ? `${workers.length} 个 Worker 执行中`
                              : hasFailedWorker
                                ? `${workers.length} 个 Worker 执行完成（含失败）`
                                : `${workers.length} 个 Worker 已完成`}
                            {totalWorkerSteps > 0 ? ` · ${totalWorkerSteps} 步` : ""}
                          </span>
                          {workersExpanded ? (
                            <ChevronDown className="h-3.5 w-3.5 shrink-0 opacity-70" />
                          ) : (
                            <ChevronRight className="h-3.5 w-3.5 shrink-0 opacity-70" />
                          )}
                        </button>
                        {workersExpanded && (
                          <div className="mt-1.5">
                            <WorkerActivityCards workers={workers} compact />
                          </div>
                        )}
                      </div>
                    )}

                    {/* Segment Markdown Content */}
                    {segmentText && (
                      <div className="pa-markdown">
                        <ReactMarkdown
                          remarkPlugins={REMARK_PLUGINS}
                          components={MARKDOWN_COMPONENTS}
                        >
                          {segmentText}
                        </ReactMarkdown>
                      </div>
                    )}

                    {/* Streaming indicator */}
                    {isLast && turn.status === "streaming" && (
                      <div
                        className={`flex items-center gap-2.5 text-sm text-[var(--accent-text)] ${
                          segmentText
                            ? "mt-3 border-t border-[var(--border-subtle)] pt-2.5"
                            : "py-0.5"
                        }`}
                      >
                        <TypingDots />
                        <span>{turn.liveStatus || "思考中..."}</span>
                      </div>
                    )}

                    {isLast && turn.status !== "streaming" && turn.errorMessage && (
                      <div
                        className={`rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-600 dark:text-rose-200 ${
                          segmentText ? "mt-2.5" : ""
                        }`}
                      >
                        {turn.errorMessage}
                      </div>
                    )}

                    {isLast &&
                      turn.approvals.map((apr) => (
                        <ApprovalCard
                          key={apr.approval_id}
                          approval={apr}
                          onDecide={onDecideApproval}
                        />
                      ))}

                    {/* Concise Footer Telemetry + Expandable Detail Grid */}
                    {isLast && (turn.telemetry || turn.status !== "streaming") && (
                      <div className="mt-3 border-t border-[var(--border-subtle)] pt-2">
                        <div className="flex flex-wrap items-center justify-between gap-2 text-[11.5px] text-[var(--text-muted)]">
                          <div className="flex items-center gap-1.5">
                            {turn.telemetry ? (
                              <button
                                type="button"
                                onClick={() => setTelemetryOpen((v) => !v)}
                                className="inline-flex items-center gap-1.5 rounded-md px-1.5 py-0.5 transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                                title={telemetryOpen ? "收起遥测详情" : "点击展开完整 Token / 缓存 / 延迟明细"}
                              >
                                <Clock className="h-3 w-3 shrink-0" />
                                <span className="font-mono text-[11px]">
                                  {formatTelemetryCompact(turn.telemetry)}
                                </span>
                                {telemetryOpen ? (
                                  <ChevronDown className="h-3 w-3 opacity-70" />
                                ) : (
                                  <ChevronRight className="h-3 w-3 opacity-70" />
                                )}
                              </button>
                            ) : turn.status === "aborted" ? (
                              <span className="text-amber-500">已中断</span>
                            ) : null}
                          </div>
                          <span className="ml-auto text-[11px] text-[var(--text-muted)]">
                            {formatTimeShort(turn.assistantTimestamp)}
                          </span>
                        </div>
                        {telemetryOpen && turn.telemetry && (
                          <TelemetryDetails telemetry={turn.telemetry} />
                        )}
                      </div>
                    )}
                  </div>

                  {/* Inline Artifact / Screenshot Gallery right below the final bubble */}
                  {isLast && conn && botArtifactIds.length > 0 && (
                    <ArtifactGallery
                      conn={conn}
                      artifactIds={botArtifactIds}
                      onQuoteImage={onQuoteImage}
                    />
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
});
