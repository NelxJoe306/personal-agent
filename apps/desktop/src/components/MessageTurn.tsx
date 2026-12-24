"use client";

import React, { useMemo, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  Check,
  CheckCheck,
  ChevronDown,
  ChevronUp,
  Clock,
  Copy,
} from "lucide-react";
import { splitAssistantReplyBubbles } from "@/lib/chatHistory";
import { formatTelemetryLine, formatTimeShort } from "@/lib/sse";
import type {
  BotProfile,
  ChatTurn,
  ConnectionInfo,
  UserProfile,
} from "@/lib/types";
import { ApprovalCard } from "./ApprovalCard";
import { ArtifactGallery } from "./ArtifactPreview";
import { BotAvatar, UserAvatar } from "./BotAvatar";

interface MessageTurnProps {
  turn: ChatTurn;
  conn: ConnectionInfo | null;
  bot: BotProfile;
  userProfile: UserProfile;
  onQuoteImage?: (artifactId: string, filename: string) => void;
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
    <div
      className="my-2.5 overflow-hidden rounded-xl border"
      style={{ borderColor: "var(--border-subtle)", backgroundColor: "var(--code-bg)" }}
    >
      <div
        className="flex items-center justify-between border-b px-3 py-1.5 text-[11px]"
        style={{
          borderColor: "var(--border-subtle)",
          backgroundColor: "var(--code-header-bg)",
          color: "var(--text-secondary)",
        }}
      >
        <span className="font-mono uppercase tracking-wider" style={{ color: "var(--text-muted)" }}>
          {lang || "code"}
        </span>
        <button
          type="button"
          onClick={handleCopy}
          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] transition hover:bg-black/10 dark:hover:bg-white/[0.08]"
          style={{ color: "var(--text-secondary)" }}
        >
          {copied ? (
            <>
              <Check className="h-3 w-3 text-emerald-500" />
              <span className="text-emerald-500">已复制</span>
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
      <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-[#6ab2f2] [animation-delay:-0.24s]" />
      <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-[#6ab2f2] [animation-delay:-0.12s]" />
      <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-[#6ab2f2]" />
    </span>
  );
}

const REMARK_PLUGINS = [remarkGfm];
const MARKDOWN_COMPONENTS: React.ComponentProps<typeof ReactMarkdown>["components"] = {
  pre: ({ children }) => <CodeBlock>{children}</CodeBlock>,
  table: ({ children }) => (
    <div
      className="my-2.5 overflow-x-auto rounded-xl border"
      style={{ borderColor: "var(--border-subtle)" }}
    >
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
  onDecideApproval,
}: MessageTurnProps) {
  const [copiedKey, setCopiedKey] = useState<string>("");
  const [telemetryExpanded, setTelemetryExpanded] = useState(false);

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

  const hasBotContent =
    turn.status === "streaming" ||
    replyBubbles.length > 0 ||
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

  return (
    <div className="pa-turn-enter space-y-2.5">
      {/* User Bubble (hidden for standalone proactive push messages) */}
      {!turn.isPush && (turn.userText || hasUserAttachments) && (
        <div className="flex items-end gap-2.5">
          <UserAvatar
            conn={conn}
            name={userName}
            color={userProfile.avatar_color}
            artifactId={userProfile.avatar_artifact_id}
            size={34}
          />
          <div
            data-selectable-message="true"
            className="pa-bubble-user max-w-[82%] rounded-2xl rounded-bl-sm px-4 py-2.5 text-[14.75px] leading-[1.68]"
          >
            {turn.userQuote && (
              <div className="mb-2 rounded-r-lg border-l-[3px] border-[#e28743] bg-black/20 px-2.5 py-1.5 text-xs text-slate-200/90">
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
              <div className="whitespace-pre-wrap break-words">{turn.userText}</div>
            )}
            <div className="mt-1 flex items-center justify-end gap-1 text-[11px] text-[#9ec4e6]">
              <span>{formatTimeShort(turn.userTimestamp)}</span>
              <CheckCheck className="h-3.5 w-3.5 text-[#7cc2ff]" />
            </div>
          </div>
        </div>
      )}

      {/* Mid-turn steered interjections (sent while Bot was actively replying) */}
      {turn.steeredMessages && turn.steeredMessages.length > 0 && (
        <div className="space-y-2">
          {turn.steeredMessages.map((st, idx) => (
            <div key={`${turn.id}-steer-${idx}`} className="flex items-end gap-2.5">
              <UserAvatar
                conn={conn}
                name={userName}
                color={userProfile.avatar_color}
                artifactId={userProfile.avatar_artifact_id}
                size={34}
              />
              <div
                data-selectable-message="true"
                className="pa-bubble-user max-w-[82%] rounded-2xl rounded-bl-sm px-4 py-2.5 text-[14.75px] leading-[1.68]"
              >
                {st.quote && (
                  <div className="mb-2 rounded-r-lg border-l-[3px] border-[#e28743] bg-black/20 px-2.5 py-1.5 text-xs text-slate-200/90">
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
                  <div className="whitespace-pre-wrap break-words">{st.text}</div>
                )}
                <div className="mt-1 flex items-center justify-end gap-1 text-[11px] text-[#9ec4e6]">
                  <span>{formatTimeShort(st.timestamp)}</span>
                  <CheckCheck className="h-3.5 w-3.5 text-[#7cc2ff]" />
                </div>
              </div>
            </div>
          ))}
        </div>
      )}

      {/* Chronological Bot Bubbles (auto-split into multiple IM bubbles when reply exceeds ~260 chars) */}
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

                <div className="min-w-0 max-w-[86%] flex-1">
                  <div
                    data-selectable-message="true"
                    className={`pa-bubble-bot group/bubble relative px-4 py-3.5 ${
                      isLast && turn.status === "streaming" ? "pa-bubble-bot-streaming" : ""
                    } ${
                      isMulti
                        ? isFirst
                          ? "rounded-2xl rounded-bl-md"
                          : isLast
                            ? "rounded-2xl rounded-tl-md rounded-bl-sm"
                            : "rounded-2xl rounded-l-md"
                        : "rounded-2xl rounded-bl-sm"
                    }`}
                  >
                    {/* Hover Copy Actions (anchored above the top-right rim so it never overlaps first-line text) */}
                    {segmentText && (
                      <div className="absolute -top-3 right-2.5 z-10 flex items-center gap-1 opacity-0 transition group-hover/bubble:opacity-100">
                        <button
                          type="button"
                          onClick={() => handleCopyText(segKey, segmentText)}
                          className="inline-flex items-center gap-1 rounded-lg border px-2 py-0.5 text-[11px] shadow-md transition"
                          style={{
                            backgroundColor: "var(--bg-surface-elevated)",
                            borderColor: "var(--border-strong)",
                            color: "var(--text-secondary)",
                          }}
                          title={isMulti ? "复制本段" : "复制回复"}
                        >
                          {copiedKey === segKey ? (
                            <>
                              <Check className="h-3 w-3 text-emerald-500" />
                              <span className="text-emerald-500">已复制</span>
                            </>
                          ) : (
                            <>
                              <Copy className="h-3 w-3" />
                              <span>{isMulti ? "复制本段" : "复制"}</span>
                            </>
                          )}
                        </button>
                        {isMulti && isLast && turn.assistantText && (
                          <button
                            type="button"
                            onClick={() => handleCopyText("full", turn.assistantText)}
                            className="inline-flex items-center gap-1 rounded-lg border px-2 py-0.5 text-[11px] shadow-md transition"
                            style={{
                              backgroundColor: "var(--bg-surface-elevated)",
                              borderColor: "var(--border-strong)",
                              color: "var(--text-secondary)",
                            }}
                            title="复制整轮回复全文"
                          >
                            {copiedKey === "full" ? (
                              <>
                                <Check className="h-3 w-3 text-emerald-500" />
                                <span className="text-emerald-500">已复制</span>
                              </>
                            ) : (
                              <span>全文</span>
                            )}
                          </button>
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

                    {/* Streaming indicator, errors, approvals, and telemetry live on the final bubble */}
                    {isLast && turn.status === "streaming" && (
                      <div
                        className={`flex items-center gap-2.5 text-sm text-[#9ec4e6] ${
                          segmentText
                            ? "mt-3 border-t border-white/[0.06] pt-2.5"
                            : "py-1"
                        }`}
                      >
                        <TypingDots />
                        <span>{turn.liveStatus || "思考中..."}</span>
                      </div>
                    )}

                    {isLast && turn.status !== "streaming" && turn.errorMessage && (
                      <div
                        className={`rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-200 ${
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

                    {isLast && (turn.telemetry || turn.status !== "streaming") && (
                      <div
                        className="mt-3 border-t pt-2"
                        style={{ borderColor: "var(--border-subtle)" }}
                      >
                        <div
                          className="flex flex-wrap items-center justify-between gap-2 text-[11.5px]"
                          style={{ color: "var(--text-muted)" }}
                        >
                          <div className="flex items-center gap-2">
                            {turn.telemetry ? (
                              <button
                                type="button"
                                onClick={() => setTelemetryExpanded((v) => !v)}
                                className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] transition hover:bg-black/5 dark:hover:bg-white/[0.06]"
                                style={{ color: "var(--text-muted)" }}
                                title="点击展开/收起完整耗时与 Token 指标"
                              >
                                <Clock className="h-3 w-3 shrink-0" />
                                <span className="tabular-nums">
                                  {(turn.telemetry.duration_ms / 1000).toFixed(1)}s
                                  {typeof turn.telemetry.cache_hit_rate === "number" &&
                                  turn.telemetry.cache_hit_rate >= 0
                                    ? ` · 缓存 ${Math.round(turn.telemetry.cache_hit_rate)}%`
                                    : ""}
                                </span>
                                {telemetryExpanded ? (
                                  <ChevronUp className="h-3 w-3 opacity-70" />
                                ) : (
                                  <ChevronDown className="h-3 w-3 opacity-70" />
                                )}
                              </button>
                            ) : turn.status === "aborted" ? (
                              <span className="text-amber-500">已中断</span>
                            ) : null}
                          </div>
                          <span className="ml-auto text-[11px] tabular-nums" style={{ color: "var(--text-muted)" }}>
                            {formatTimeShort(turn.assistantTimestamp)}
                          </span>
                        </div>
                        {telemetryExpanded && turn.telemetry && (
                          <div
                            className="mt-1.5 rounded-lg px-2.5 py-1.5 text-[11px] tabular-nums"
                            style={{
                              backgroundColor: "var(--code-bg)",
                              color: "var(--text-secondary)",
                            }}
                          >
                            {formatTelemetryLine(turn.telemetry)}
                          </div>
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
