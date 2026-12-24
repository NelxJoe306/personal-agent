"use client";

import React from "react";
import {
  FileText,
  Image as ImageIcon,
  Paperclip,
  Quote,
  Send,
  ShieldAlert,
  Square,
  Upload,
  X,
} from "lucide-react";
import type { AttachedFile, PendingAttachment } from "@/lib/types";

interface ChatComposerProps {
  botName: string;
  activeBotBusy: boolean;
  input: string;
  onInputChange: (val: string) => void;
  quotedDraft: string;
  onClearQuote: () => void;
  pendingAttachments: PendingAttachment[];
  onRemovePendingAttachment: (att: PendingAttachment) => void;
  sessionFiles: AttachedFile[];
  onRevokeSessionFile: (bindingId: string, filename: string) => void;
  attachOpen: boolean;
  onToggleAttachOpen: () => void;
  onCloseAttach: () => void;
  attachPathInput: string;
  onAttachPathChange: (val: string) => void;
  attachSubmitting: boolean;
  onAttachSubmit: (e: React.FormEvent) => void;
  onUploadFiles: (files: File[]) => void;
  onPaste: (e: React.ClipboardEvent<HTMLTextAreaElement>) => void;
  onSend: () => void;
  onAbort: () => void;
  textareaRef: React.RefObject<HTMLTextAreaElement | null>;
  filePickerRef: React.RefObject<HTMLInputElement | null>;
}

function isImageAttachment(att: PendingAttachment): boolean {
  if (att.previewUrl) return true;
  if (att.mime && att.mime.startsWith("image/")) return true;
  return /\.(png|jpe?g|webp|gif)$/i.test(att.filename);
}

export function ChatComposer({
  botName,
  activeBotBusy,
  input,
  onInputChange,
  quotedDraft,
  onClearQuote,
  pendingAttachments,
  onRemovePendingAttachment,
  sessionFiles,
  onRevokeSessionFile,
  attachOpen,
  onToggleAttachOpen,
  onCloseAttach,
  attachPathInput,
  onAttachPathChange,
  attachSubmitting,
  onAttachSubmit,
  onUploadFiles,
  onPaste,
  onSend,
  onAbort,
  textareaRef,
  filePickerRef,
}: ChatComposerProps) {
  const canSend = Boolean(input.trim()) || pendingAttachments.length > 0;

  return (
    <footer className="shrink-0 px-4 pb-3.5 pt-1.5" style={{ backgroundColor: "transparent" }}>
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
              onClick={onClearQuote}
              className="rounded p-0.5 text-[#8ea1b5] hover:bg-white/[0.08] hover:text-white"
              title="取消引用"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
        )}

        {/* Pending Unsent Attachments for THIS message (cleared immediately on send) */}
        {pendingAttachments.length > 0 && (
          <div className="mb-2 flex flex-wrap items-center gap-2">
            {pendingAttachments.map((att) => {
              const isImg = isImageAttachment(att);
              return (
                <div
                  key={att.draftId}
                  className="group relative flex items-center gap-2 rounded-xl border border-[#2d4054] bg-[#0e1621] p-1.5 pr-7 text-xs text-slate-200 shadow-sm"
                >
                  {isImg && att.previewUrl ? (
                    // eslint-disable-next-line @next/next/no-img-element
                    <img
                      src={att.previewUrl}
                      alt={att.filename}
                      className="h-11 w-11 rounded-lg object-cover ring-1 ring-white/10"
                    />
                  ) : isImg ? (
                    <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-[#17212b] text-[#6ab2f2]">
                      <ImageIcon className="h-4 w-4" />
                    </div>
                  ) : (
                    <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-[#17212b] text-[#6ab2f2]">
                      <FileText className="h-4 w-4" />
                    </div>
                  )}
                  <div className="min-w-0 max-w-[160px]">
                    <div className="truncate text-[11.5px] font-medium text-slate-100">
                      {att.filename}
                    </div>
                    <div className="text-[10px] text-[#6c7f92]">待随本条消息发送</div>
                  </div>
                  <button
                    type="button"
                    onClick={() => onRemovePendingAttachment(att)}
                    className="absolute right-1.5 top-1.5 rounded-full p-0.5 text-slate-400 transition hover:bg-white/10 hover:text-rose-300"
                    title="移除待发送附件（不影响历史对话）"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                </div>
              );
            })}
          </div>
        )}

        {attachOpen && (
          <div className="mb-2 space-y-2 rounded-xl border border-[#22303c] bg-[#0e1621] p-2.5">
            <form onSubmit={onAttachSubmit} className="flex items-center gap-2">
              <input
                ref={filePickerRef}
                type="file"
                multiple
                className="hidden"
                onChange={(e) => {
                  const chosen = Array.from(e.target.files || []);
                  e.target.value = "";
                  if (chosen.length > 0) onUploadFiles(chosen);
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
                onChange={(e) => onAttachPathChange(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Escape") onCloseAttach();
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
                onClick={onCloseAttach}
                className="rounded-lg p-1 text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </form>

            {/* Separate privacy-revocation manager for already-sent session files */}
            {sessionFiles.length > 0 && (
              <div className="border-t border-[#22303c] pt-2">
                <div className="mb-1.5 flex items-center gap-1.5 text-[11px] text-[#8ea1b5]">
                  <ShieldAlert className="h-3.5 w-3.5 text-amber-400/90" />
                  <span>
                    本会话历史已共享文件（{sessionFiles.length}）· 撤回会同时脱敏抹除引用该文件的历史回复
                  </span>
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {sessionFiles.map((f) => (
                    <span
                      key={f.id}
                      className="inline-flex items-center gap-1.5 rounded-full border border-[#22303c] bg-[#17212b] px-2.5 py-0.5 text-[11px] text-slate-300"
                    >
                      <span className="max-w-[180px] truncate">
                        {f.filename} v{f.version}
                      </span>
                      <button
                        type="button"
                        onClick={() => onRevokeSessionFile(f.id, f.filename)}
                        className="text-amber-300/80 transition hover:text-rose-400"
                        title="隐私撤回：抹除上下文与历史回复中该文件的引用"
                      >
                        撤回
                      </button>
                    </span>
                  ))}
                </div>
              </div>
            )}
          </div>
        )}

        <div className="pa-composer-card rounded-2xl px-3.5 pb-2.5 pt-3">
          <textarea
            ref={textareaRef}
            rows={1}
            value={input}
            onChange={(e) => onInputChange(e.target.value)}
            onPaste={onPaste}
            onKeyDown={(e) => {
              if (
                e.key === "Enter" &&
                !e.shiftKey &&
                !e.nativeEvent.isComposing &&
                e.keyCode !== 229
              ) {
                e.preventDefault();
                if (canSend) onSend();
              }
            }}
            placeholder={
              activeBotBusy
                ? `${botName} 回复中，直接发消息可中途插话合并...`
                : pendingAttachments.length > 0
                  ? `补充说明（可直接按 Enter 发送 ${pendingAttachments.length} 个附件）...`
                  : `发消息给 ${botName}... (Enter 发送，Shift+Enter 换行，划选文字可引用)`
            }
            className="max-h-44 min-h-[34px] w-full resize-none bg-transparent text-[14.5px] leading-[1.6] outline-none"
            style={{ color: "var(--text-primary)" }}
          />

          <div
            className="mt-2 flex items-center justify-between gap-2 border-t pt-2"
            style={{ borderColor: "var(--border-subtle)" }}
          >
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={onToggleAttachOpen}
                className={`relative inline-flex h-8 items-center gap-1.5 rounded-xl px-2.5 text-xs transition ${
                  attachOpen
                    ? "bg-[#2563eb] text-white"
                    : "hover:bg-black/5 dark:hover:bg-white/[0.07]"
                }`}
                style={attachOpen ? undefined : { color: "var(--text-secondary)" }}
                title="附加文件或上传图片（支持拖拽 & Ctrl+V 贴图）"
              >
                <Paperclip className="h-4 w-4" />
                <span>附件</span>
                {sessionFiles.length > 0 && !attachOpen && (
                  <span className="h-1.5 w-1.5 rounded-full bg-sky-400" />
                )}
              </button>
              <span className="hidden text-[11px] sm:inline" style={{ color: "var(--text-muted)" }}>
                Enter 发送 · Shift+Enter 换行
              </span>
            </div>

            <div className="flex items-center gap-1.5">
              {activeBotBusy && (
                <button
                  type="button"
                  onClick={onAbort}
                  className="inline-flex h-8 items-center gap-1 rounded-xl bg-rose-600/90 px-3 text-xs font-medium text-white transition hover:bg-rose-500"
                  title="停止当前 Bot 回复"
                >
                  <Square className="h-3.5 w-3.5 fill-current" />
                  <span>停止</span>
                </button>
              )}
              <button
                type="button"
                onClick={onSend}
                disabled={!canSend}
                className="inline-flex h-8 w-8 items-center justify-center rounded-xl bg-[#2563eb] text-white shadow-sm transition hover:bg-[#1d4ed8] disabled:opacity-35"
                title={activeBotBusy ? "中途插话发送（不中断当前回复）" : "发送"}
              >
                <Send className="h-4 w-4" />
              </button>
            </div>
          </div>
        </div>
      </div>
    </footer>
  );
}
