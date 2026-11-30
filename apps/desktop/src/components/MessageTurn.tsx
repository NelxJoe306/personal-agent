"use client";

import React, { useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  Bot,
  Check,
  CheckCheck,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  Cpu,
  Image as ImageIcon,
  Loader2,
  User,
  Wrench,
} from "lucide-react";
import { formatTelemetryLine, formatTimeShort } from "@/lib/sse";
import type { ChatTurn, ConnectionInfo, SubagentState } from "@/lib/types";
import { ApprovalCard } from "./ApprovalCard";
import { ArtifactGallery } from "./ArtifactPreview";

interface MessageTurnProps {
  turn: ChatTurn;
  conn: ConnectionInfo | null;
  userName?: string;
  onDecideApproval: (approvalId: string, decision: "allow_once" | "allow_session" | "deny") => Promise<void>;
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
        <span className="font-mono uppercase tracking-wider text-[#6c7f92]">{lang || "code"}</span>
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

function SubagentFold({ sub }: { sub: SubagentState }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="rounded-lg border border-[#22303c] bg-[#101a24] text-xs">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center gap-2 px-2.5 py-1.5 text-left text-slate-300 hover:bg-white/[0.03]"
      >
        {open ? <ChevronDown className="h-3.5 w-3.5 shrink-0" /> : <ChevronRight className="h-3.5 w-3.5 shrink-0" />}
        <Cpu className="h-3.5 w-3.5 shrink-0 text-[#6ab2f2]" />
        <span className="truncate font-medium">
          Subagent #{sub.index} · {sub.title}
        </span>
        <span
          className={`ml-auto shrink-0 rounded px-1.5 py-0.5 text-[10px] ${
            sub.is_error
              ? "bg-rose-500/20 text-rose-300"
              : sub.status === "completed" || sub.status === "done"
                ? "bg-emerald-500/20 text-emerald-300"
                : "bg-sky-500/20 text-sky-300"
          }`}
        >
          {sub.status || "running"}
        </span>
      </button>
      {open && (
        <div className="space-y-1.5 border-t border-[#22303c] px-3 py-2 text-[11.5px] text-slate-300">
          {sub.thinking && (
            <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-words font-mono text-[11px] text-slate-400">
              {sub.thinking}
            </pre>
          )}
          {sub.steps.length > 0 && (
            <ul className="space-y-0.5 font-mono text-[11px] text-slate-300">
              {sub.steps.map((s, idx) => (
                <li key={idx} className="truncate">
                  {s}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}

export function MessageTurn({
  turn,
  conn,
  userName = "你",
  onDecideApproval,
}: MessageTurnProps) {
  const [processOpen, setProcessOpen] = useState(false);
  const [copiedReply, setCopiedReply] = useState(false);

  const hasProcess = Boolean(turn.thinking || turn.tools.length > 0 || turn.subagents.length > 0);
  const processSummaryParts: string[] = [];
  if (turn.thinking) processSummaryParts.push("思考");
  if (turn.tools.length > 0) processSummaryParts.push(`${turn.tools.length} tools`);
  if (turn.subagents.length > 0) processSummaryParts.push(`${turn.subagents.length} subagents`);
  if (turn.artifactIds.length > 0) processSummaryParts.push(`${turn.artifactIds.length} 产物`);

  const activeTool = [...turn.tools].reverse().find((t) => !t.done);
  const liveStepHint =
    turn.status === "streaming" && activeTool
      ? `正在执行 ${activeTool.tool_name}${activeTool.short_arg ? `(${activeTool.short_arg.slice(0, 32)})` : ""}`
      : turn.status === "streaming" && turn.thinking && !turn.assistantText
        ? "深度思考中..."
        : "";

  const quotedPreview =
    turn.userText.length > 76 ? `${turn.userText.slice(0, 76)}...` : turn.userText;

  const handleCopyReply = () => {
    if (!turn.assistantText) return;
    void navigator.clipboard?.writeText(turn.assistantText).then(() => {
      setCopiedReply(true);
      setTimeout(() => setCopiedReply(false), 1600);
    });
  };

  return (
    <div className="pa-turn-enter space-y-2.5">
      {/* User Bubble (Telegram dark slate-blue with timestamp + double-check) */}
      <div className="flex items-end gap-2.5">
        <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-[#243447] text-slate-200 ring-1 ring-white/10">
          <User className="h-4 w-4" />
        </div>
        <div className="max-w-[85%] rounded-2xl rounded-bl-sm bg-[#2b5278] px-3.5 py-2.5 text-[14.5px] leading-relaxed text-[#f1f5f9] shadow-sm">
          <div className="whitespace-pre-wrap break-words">{turn.userText}</div>
          <div className="mt-1 flex items-center justify-end gap-1 text-[11px] text-[#9ec4e6]">
            <span>{formatTimeShort(turn.userTimestamp)}</span>
            <CheckCheck className="h-3.5 w-3.5 text-[#7cc2ff]" />
          </div>
        </div>
      </div>

      {/* Assistant Bubble (Telegram dark #182533 with orange quoted-prompt header, process fold, telemetry footer & attached screenshots) */}
      <div className="flex items-end gap-2.5">
        <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-[#1d2d3e] text-[#6ab2f2] ring-1 ring-[#6ab2f2]/30">
          <Bot className="h-4 w-4" />
        </div>

        <div className="min-w-0 max-w-[88%] flex-1">
          <div className="group/bubble relative rounded-2xl rounded-bl-sm bg-[#182533] px-3.5 py-3 shadow-sm ring-1 ring-white/[0.05]">
            {/* Hover Copy Full Reply Action */}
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

            {/* Quoted Original User Prompt Bar (matching Telegram reference) */}
            <div className="mb-2.5 rounded-r-lg border-l-[3px] border-[#e28743] bg-[#e28743]/[0.12] px-2.5 py-1.5">
              <div className="text-[12px] font-semibold text-[#e28743]">{userName}</div>
              <div className="truncate text-[12.5px] text-slate-200/90">{quotedPreview}</div>
            </div>

            {/* Collapsible Thinking / Tools / Subagent Process Group */}
            {hasProcess && (
              <div className="mb-2.5 rounded-xl border border-[#22303c] bg-[#121d29]">
                <button
                  type="button"
                  onClick={() => setProcessOpen((v) => !v)}
                  className="flex w-full items-center gap-2 px-2.5 py-1.5 text-left text-xs text-[#8ea1b5] transition hover:bg-white/[0.03] hover:text-slate-200"
                >
                  {processOpen ? (
                    <ChevronDown className="h-3.5 w-3.5 shrink-0" />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5 shrink-0" />
                  )}
                  {turn.status === "streaming" ? (
                    <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-[#6ab2f2]" />
                  ) : (
                    <Wrench className="h-3.5 w-3.5 shrink-0 text-[#6ab2f2]" />
                  )}
                  <span className="truncate">
                    {liveStepHint
                      ? `${liveStepHint} · ${processSummaryParts.join(" · ")}`
                      : `${turn.status === "streaming" ? "处理中" : "执行过程"} · ${processSummaryParts.join(" · ")}`}
                  </span>
                </button>

                {processOpen && (
                  <div className="space-y-2 border-t border-[#22303c] px-3 py-2.5">
                    {turn.thinking && (
                      <div>
                        <div className="mb-1 text-[11px] font-medium uppercase tracking-wide text-[#6c7f92]">
                          Thinking
                        </div>
                        <pre className="max-h-48 overflow-auto whitespace-pre-wrap break-words rounded-lg bg-[#0e1621] p-2.5 font-mono text-[11.5px] leading-relaxed text-slate-300">
                          {turn.thinking}
                        </pre>
                      </div>
                    )}

                    {turn.tools.length > 0 && (
                      <div className="space-y-1">
                        {turn.tools.map((t, idx) => (
                          <div
                            key={`${t.call_id}-${idx}`}
                            className="flex items-start gap-2 rounded-lg bg-[#0e1621] px-2.5 py-1.5 font-mono text-[11.5px]"
                          >
                            <span
                              className={`mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full ${
                                !t.done
                                  ? "animate-pulse bg-sky-400"
                                  : t.is_error
                                    ? "bg-rose-400"
                                    : "bg-emerald-400"
                              }`}
                            />
                            <div className="min-w-0 flex-1">
                              <span className="text-[#6ab2f2]">{t.tool_name}</span>
                              {t.short_arg && (
                                <span className="text-slate-400">({t.short_arg})</span>
                              )}
                              {t.preview && (
                                <div className="mt-0.5 truncate text-[11px] text-slate-400">
                                  {t.preview}
                                </div>
                              )}
                            </div>
                          </div>
                        ))}
                      </div>
                    )}

                    {turn.subagents.length > 0 && (
                      <div className="space-y-1.5">
                        {turn.subagents.map((sub) => (
                          <SubagentFold key={sub.index} sub={sub} />
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>
            )}

            {/* Main Markdown Answer */}
            {turn.assistantText ? (
              <div className="pa-markdown">
                <ReactMarkdown
                  remarkPlugins={[remarkGfm]}
                  components={{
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
                  }}
                >
                  {turn.assistantText}
                </ReactMarkdown>
              </div>
            ) : turn.status === "streaming" ? (
              <div className="flex items-center gap-2 py-1 text-sm text-[#8ea1b5]">
                <Loader2 className="h-4 w-4 animate-spin text-[#6ab2f2]" />
                <span>{liveStepHint || "正在思考并准备回复..."}</span>
              </div>
            ) : turn.errorMessage ? (
              <div className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-200">
                {turn.errorMessage}
              </div>
            ) : null}

            {/* Inline Approvals */}
            {turn.approvals.map((apr) => (
              <ApprovalCard key={apr.approval_id} approval={apr} onDecide={onDecideApproval} />
            ))}

            {/* Divider + Single-line Run Telemetry Footer (matching reference screenshot) */}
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
                    {turn.artifactIds.length > 0 && (
                      <span className="ml-1 inline-flex items-center gap-1 rounded bg-[#0e1621] px-1.5 py-0.5 text-[10.5px] text-[#6ab2f2]">
                        <ImageIcon className="h-2.5 w-2.5" />
                        {turn.artifactIds.length}
                      </span>
                    )}
                  </div>
                  <span className="ml-auto text-[11px] text-[#6c7f92]">
                    {formatTimeShort(turn.assistantTimestamp)}
                  </span>
                </div>
              </div>
            )}
          </div>

          {/* Inline Artifact / Screenshot Gallery right below the bubble */}
          {conn && turn.artifactIds.length > 0 && (
            <ArtifactGallery conn={conn} artifactIds={turn.artifactIds} />
          )}
        </div>
      </div>
    </div>
  );
}
