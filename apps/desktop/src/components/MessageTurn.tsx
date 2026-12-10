"use client";

import React, { useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  Check,
  CheckCheck,
  Clock,
  Copy,
} from "lucide-react";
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
import { WorkerActivityCards } from "./WorkerActivityCards";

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
    <div className="my-2.5 overflow-hidden rounded-xl border border-[#22303c] bg-[#0d1620]">
      <div className="flex items-center justify-between border-b border-white/[0.06] bg-[#121e2b] px-3 py-1 text-[11px] text-[#8ea1b5]">
        <span className="font-mono uppercase tracking-wider text-[#6c7f92]">
          {lang || "code"}
        </span>
        <button
          type="button"
          onClick={handleCopy}
          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-[#8ea1b5] transition hover:bg-white/[0.06] hover:text-white"
        >
          {copied ? (
            <>
              <Check className="h-3 w-3 text-emerald-400" />
              <span className="text-emerald-300">已复制</span>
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
    <div className="my-2 overflow-x-auto rounded-lg border border-[#22303c]">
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
  const [copiedReply, setCopiedReply] = useState(false);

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
  const rawPreviewSource =
    turn.userText ||
    (hasUserAttachments
      ? `[附件] ${turn.userAttachments!.map((a) => a.filename).join(", ")}`
      : "");
  const quotedPreview =
    rawPreviewSource.length > 76 ? `${rawPreviewSource.slice(0, 76)}...` : rawPreviewSource;

  const handleCopyReply = () => {
    if (!turn.assistantText) return;
    void navigator.clipboard?.writeText(turn.assistantText).then(() => {
      setCopiedReply(true);
      setTimeout(() => setCopiedReply(false), 1600);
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
            className="max-w-[85%] rounded-2xl rounded-bl-sm bg-[#2b5278] px-3.5 py-2.5 text-[14.5px] leading-relaxed text-[#f1f5f9] shadow-sm"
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
                className="max-w-[85%] rounded-2xl rounded-bl-sm bg-[#2b5278] px-3.5 py-2.5 text-[14.5px] leading-relaxed text-[#f1f5f9] shadow-sm"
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
                <div className="mt-1 flex items-center justify-end gap-1.5 text-[11px] text-[#9ec4e6]">
                  <span className="rounded bg-white/15 px-1.5 py-0.2 text-[10px] text-amber-200">
                    插话
                  </span>
                  <span>{formatTimeShort(st.timestamp)}</span>
                  <CheckCheck className="h-3.5 w-3.5 text-[#7cc2ff]" />
                </div>
              </div>
            </div>
          ))}
        </div>
      )}

      {/* Bot Bubble (Pure IM style — no raw thinking/tool dump; clean status + Markdown + screenshots) */}
      <div className="flex items-end gap-2.5">
        <BotAvatar
          conn={conn}
          shape={bot.avatar_shape}
          color={bot.avatar_color}
          artifactId={bot.avatar_artifact_id}
          size={34}
          name={bot.name}
        />

        <div className="min-w-0 max-w-[88%] flex-1">
          <div
            data-selectable-message="true"
            className="group/bubble relative rounded-2xl rounded-bl-sm bg-[#182533] px-3.5 py-3 shadow-sm ring-1 ring-white/[0.05]"
          >
            {/* Hover Copy Full Reply */}
            {turn.assistantText && (
              <button
                type="button"
                onClick={handleCopyReply}
                className="absolute right-2.5 top-2.5 inline-flex items-center gap-1 rounded-lg bg-[#0e1621]/85 px-2 py-1 text-[11px] text-[#8ea1b5] opacity-0 ring-1 ring-white/10 backdrop-blur-sm transition hover:bg-[#22303c] hover:text-white group-hover/bubble:opacity-100"
                title="复制回复全文"
              >
                {copiedReply ? (
                  <>
                    <Check className="h-3 w-3 text-emerald-400" />
                    <span className="text-emerald-300">已复制</span>
                  </>
                ) : (
                  <>
                    <Copy className="h-3 w-3" />
                    <span>复制</span>
                  </>
                )}
              </button>
            )}

            {/* Quoted Original User Prompt Bar (Telegram reference style) */}
            {!turn.isPush && quotedPreview && (
              <div className="mb-2.5 rounded-r-lg border-l-[3px] border-[#e28743] bg-[#e28743]/[0.12] px-2.5 py-1.5">
                <div className="text-[12px] font-semibold text-[#e28743]">{userName}</div>
                <div className="truncate text-[12.5px] text-slate-200/90">{quotedPreview}</div>
              </div>
            )}

            {/* Collapsible Worker / Subagent Live Progress Cards */}
            {turn.workers && turn.workers.length > 0 && (
              <WorkerActivityCards workers={turn.workers} />
            )}

            {/* Main Markdown Answer + Persistent Inline Live Status while streaming */}
            {turn.assistantText && (
              <div className="pa-markdown">
                <ReactMarkdown
                  remarkPlugins={REMARK_PLUGINS}
                  components={MARKDOWN_COMPONENTS}
                >
                  {turn.assistantText}
                </ReactMarkdown>
              </div>
            )}

            {turn.status === "streaming" && (
              <div
                className={`flex items-center gap-2.5 text-sm text-[#9ec4e6] ${
                  turn.assistantText
                    ? "mt-3 border-t border-white/[0.06] pt-2.5"
                    : "py-1"
                }`}
              >
                <TypingDots />
                <span>{turn.liveStatus || "思考中..."}</span>
              </div>
            )}

            {turn.status !== "streaming" && turn.errorMessage && (
              <div
                className={`rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-200 ${
                  turn.assistantText ? "mt-2.5" : ""
                }`}
              >
                {turn.errorMessage}
              </div>
            )}

            {/* Inline Approvals (kept for mail-send / browser-config / security confirmation) */}
            {turn.approvals.map((apr) => (
              <ApprovalCard
                key={apr.approval_id}
                approval={apr}
                onDecide={onDecideApproval}
              />
            ))}

            {/* Divider + Single-line Run Telemetry Footer */}
            {(turn.telemetry || turn.status !== "streaming") && (
              <div className="mt-3 border-t border-white/[0.08] pt-2">
                <div className="flex flex-wrap items-center justify-between gap-2 text-[12px] text-[#8ea1b5]">
                  <div className="flex items-center gap-1.5">
                    {turn.telemetry ? (
                      <>
                        <Clock className="h-3.5 w-3.5 shrink-0 text-[#8ea1b5]" />
                        <span>{formatTelemetryLine(turn.telemetry)}</span>
                      </>
                    ) : turn.status === "aborted" ? (
                      <span className="text-amber-300">已中断</span>
                    ) : null}
                  </div>
                  <span className="ml-auto text-[11px] text-[#6c7f92]">
                    {formatTimeShort(turn.assistantTimestamp)}
                  </span>
                </div>
              </div>
            )}
          </div>

          {/* Inline Artifact / Screenshot Gallery right below the bubble (excluding attachments already shown in user bubble) */}
          {conn && botArtifactIds.length > 0 && (
            <ArtifactGallery
              conn={conn}
              artifactIds={botArtifactIds}
              onQuoteImage={onQuoteImage}
            />
          )}
        </div>
      </div>
    </div>
  );
});
