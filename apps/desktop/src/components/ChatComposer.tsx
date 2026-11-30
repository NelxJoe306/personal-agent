"use client";

import React from "react";
import { Paperclip, Quote, Send, Square, Upload, X } from "lucide-react";
import type { AttachedFile } from "@/lib/types";

interface ChatComposerProps {
  botName: string;
  activeBotBusy: boolean;
  input: string;
  onInputChange: (val: string) => void;
  quotedDraft: string;
  onClearQuote: () => void;
  attachedFiles: AttachedFile[];
  onRevokeFile: (bindingId: string) => void;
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

export function ChatComposer({
  botName,
  activeBotBusy,
  input,
  onInputChange,
  quotedDraft,
  onClearQuote,
  attachedFiles,
  onRevokeFile,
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
  return (
    <footer className="shrink-0 border-t border-[#22303c] bg-[#17212b] px-4 py-2.5">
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
                  onClick={() => onRevokeFile(f.id)}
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
            onSubmit={onAttachSubmit}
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
        )}

        <div className="flex items-end gap-2">
          <button
            type="button"
            onClick={onToggleAttachOpen}
            className={`flex h-10 w-10 shrink-0 items-center justify-center rounded-full transition ${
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
                onSend();
              }
            }}
            placeholder={
              activeBotBusy
                ? `${botName} 回复中，直接发消息可中途插话合并...`
                : `发消息给 ${botName}... (Enter 发送，Shift+Enter 换行，划选文字可引用)`
            }
            className="max-h-40 min-h-[40px] flex-1 resize-none rounded-2xl border border-[#22303c] bg-[#0e1621] px-4 py-2.5 text-[14px] leading-snug text-white placeholder-[#6c7f92] outline-none transition focus:border-[#5288c1]"
          />

          {activeBotBusy && (
            <button
              type="button"
              onClick={onAbort}
              className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-rose-600/90 text-white transition hover:bg-rose-500"
              title="停止当前 Bot 回复"
            >
              <Square className="h-4 w-4 fill-current" />
            </button>
          )}
          <button
            type="button"
            onClick={onSend}
            disabled={!input.trim()}
            className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-[#2b5278] text-white transition hover:bg-[#386996] disabled:opacity-40"
            title={activeBotBusy ? "中途插话发送（不中断当前回复）" : "发送"}
          >
            <Send className="h-4 w-4" />
          </button>
        </div>
      </div>
    </footer>
  );
}
