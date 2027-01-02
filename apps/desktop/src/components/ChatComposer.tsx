"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ExternalLink,
  FileText,
  Image as ImageIcon,
  Loader2,
  Mic,
  Paperclip,
  Quote,
  Send,
  ShieldAlert,
  Sparkles,
  Square,
  Terminal,
  Upload,
  X,
} from "lucide-react";
import {
  matchSlashCommands,
  resolveExactSlashCommand,
  type SlashCommandItem,
} from "@/lib/slashCommands";
import type {
  AttachedFile,
  ConnectionInfo,
  PendingAttachment,
  VoiceSuggestion,
} from "@/lib/types";
import { MAX_RECORD_SECONDS, useVoiceRecorder } from "@/lib/useVoiceRecorder";
import { formatRecordDuration } from "@/lib/voiceRecorder";

interface ChatComposerProps {
  conn?: ConnectionInfo | null;
  botId?: string;
  botName: string;
  activeBotBusy: boolean;
  shortcutsDisabled?: boolean;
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
  onVoiceSendText?: (text: string) => void;
  onOpenVoiceSettings?: () => void;
  voiceReady?: boolean;
  voiceSuggestion?: VoiceSuggestion | null;
  onQuickEnableVoice?: () => Promise<void>;
  onVoiceToast?: (tone: "info" | "success" | "warning" | "error", text: string) => void;
  onExecuteSlashCommand?: (cmd: SlashCommandItem) => void;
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
  conn = null,
  botId = "",
  botName,
  activeBotBusy,
  shortcutsDisabled = false,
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
  onVoiceSendText,
  onOpenVoiceSettings,
  voiceReady,
  voiceSuggestion = null,
  onQuickEnableVoice,
  onVoiceToast,
  onExecuteSlashCommand,
  onAbort,
  textareaRef,
  filePickerRef,
}: ChatComposerProps) {
  const canSend = Boolean(input.trim()) || pendingAttachments.length > 0;
  const [slashDismissedFor, setSlashDismissedFor] = useState<string | null>(null);
  const [slashIndex, setSlashIndex] = useState(0);
  const [voiceQuickOpen, setVoiceQuickOpen] = useState(false);
  const [quickEnabling, setQuickEnabling] = useState(false);

  const handleVoiceResult = useCallback(
    (res: { text: string; polished: boolean; post_action: "fill" | "send" }) => {
      const clean = (res.text || "").trim();
      if (!clean) {
        onVoiceToast?.("warning", "未识别到有效语音内容。");
        return;
      }
      if (res.post_action === "send" && onVoiceSendText) {
        onVoiceSendText(clean);
        onVoiceToast?.("success", res.polished ? "已润色并发送语音指令" : "已发送语音指令");
        return;
      }
      const next = input.trim() ? `${input}${input.endsWith(" ") || input.endsWith("\n") ? "" : " "}${clean}` : clean;
      onInputChange(next);
      onVoiceToast?.("info", res.polished ? "已完成语音转写与口语润色" : "已完成语音转写");
      setTimeout(() => textareaRef.current?.focus(), 0);
    },
    [input, onInputChange, onVoiceSendText, onVoiceToast, textareaRef]
  );

  const voice = useVoiceRecorder({
    conn,
    onResult: handleVoiceResult,
    onNotConfigured: () => {
      setVoiceQuickOpen(true);
    },
    onError: (msg) => onVoiceToast?.("error", msg),
  });

  // Cancel any in-flight voice recording when switching Bots so transcripts never land in the wrong Bot.
  const prevBotIdRef = useRef(botId);
  useEffect(() => {
    if (prevBotIdRef.current && prevBotIdRef.current !== botId && voice.state === "recording") {
      voice.cancel();
    }
    prevBotIdRef.current = botId;
  }, [botId, voice]);

  const handleMicPress = useCallback(() => {
    if (voiceReady === false && voice.state === "idle") {
      setVoiceQuickOpen((v) => !v);
      return;
    }
    setVoiceQuickOpen(false);
    voice.toggle();
  }, [voice, voiceReady]);

  const handleQuickEnableClick = async () => {
    if (!onQuickEnableVoice || quickEnabling) return;
    setQuickEnabling(true);
    try {
      await onQuickEnableVoice();
      setVoiceQuickOpen(false);
    } finally {
      setQuickEnabling(false);
    }
  };

  useEffect(() => {
    if (voiceReady) {
      setVoiceQuickOpen(false);
    }
  }, [voiceReady]);

  // Alt+V toggles in-chat voice recording (or quick-config popover when unconfigured); Esc cancels
  useEffect(() => {
    if (shortcutsDisabled) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey && e.key.toLowerCase() === "v") {
        e.preventDefault();
        handleMicPress();
      } else if (e.key === "Escape") {
        if (voice.state === "recording") {
          e.preventDefault();
          voice.cancel();
        } else if (voiceQuickOpen) {
          e.preventDefault();
          setVoiceQuickOpen(false);
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [handleMicPress, shortcutsDisabled, voice, voiceQuickOpen]);

  const slashMatches = useMemo(() => matchSlashCommands(input), [input]);
  const showSlashMenu =
    Boolean(onExecuteSlashCommand) &&
    slashMatches.length > 0 &&
    slashDismissedFor !== input;

  useEffect(() => {
    setSlashIndex(0);
    if (!input.startsWith("/")) {
      setSlashDismissedFor(null);
    }
  }, [input]);

  const runSlashCommand = (cmd: SlashCommandItem) => {
    if (!onExecuteSlashCommand) return;
    onInputChange("");
    setSlashDismissedFor(null);
    onExecuteSlashCommand(cmd);
  };

  return (
    <footer className="shrink-0 px-4 pb-3 pt-1.5">
      <div className="relative mx-auto max-w-3xl">
        {/* `/` Slash Command Autocomplete Popover */}
        {showSlashMenu && (
          <div className="pa-popover-enter absolute bottom-full left-0 right-0 z-30 mb-2 overflow-hidden rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface-elevated)] p-1.5 shadow-[var(--shadow-popover)]">
            <div className="flex items-center justify-between px-2.5 py-1 text-[10.5px] font-semibold text-[var(--text-muted)]">
              <span className="inline-flex items-center gap-1">
                <Terminal className="h-3 w-3" />
                快捷命令
              </span>
              <span>↑↓ 选择 · Enter 执行 · Esc 关闭</span>
            </div>
            <div className="max-h-56 space-y-0.5 overflow-y-auto">
              {slashMatches.map((item, idx) => {
                const selected = idx === slashIndex;
                return (
                  <button
                    key={item.id}
                    type="button"
                    onMouseEnter={() => setSlashIndex(idx)}
                    onMouseDown={(e) => {
                      e.preventDefault();
                      runSlashCommand(item);
                    }}
                    className={`flex w-full items-center gap-3 rounded-xl px-2.5 py-1.5 text-left text-xs transition ${
                      selected
                        ? "bg-[var(--accent-soft)] text-[var(--text-primary)]"
                        : "text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)]"
                    }`}
                  >
                    <code className="shrink-0 rounded-md bg-[var(--bg-input)] px-1.5 py-0.5 font-mono text-[11px] font-semibold text-[var(--accent-text)]">
                      {item.command}
                    </code>
                    <span className="shrink-0 font-medium text-[var(--text-primary)]">
                      {item.label}
                    </span>
                    <span className="min-w-0 flex-1 truncate text-[11px] text-[var(--text-muted)]">
                      {item.description}
                    </span>
                  </button>
                );
              })}
            </div>
          </div>
        )}

        {/* Quoted Selection Preview Chip */}
        {quotedDraft && (
          <div className="mb-2 flex items-start gap-2 rounded-xl border-l-[3px] border-[var(--accent-quote)] bg-[var(--bg-quote)] px-3 py-2 text-xs">
            <Quote className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--accent-quote)]" />
            <div className="min-w-0 flex-1">
              <div className="text-[11px] font-semibold text-[var(--accent-quote)]">引用内容</div>
              <div className="line-clamp-2 whitespace-pre-wrap text-[var(--text-secondary)]">
                {quotedDraft}
              </div>
            </div>
            <button
              type="button"
              onClick={onClearQuote}
              className="rounded p-0.5 text-[var(--text-muted)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
              title="取消引用"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
        )}

        {/* Pending Unsent Attachments */}
        {pendingAttachments.length > 0 && (
          <div className="mb-2 flex flex-wrap items-center gap-2">
            {pendingAttachments.map((att) => {
              const isImg = isImageAttachment(att);
              return (
                <div
                  key={att.draftId}
                  className="group relative flex items-center gap-2 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-1.5 pr-7 text-xs text-[var(--text-primary)] shadow-sm"
                >
                  {isImg && att.previewUrl ? (
                    // eslint-disable-next-line @next/next/no-img-element
                    <img
                      src={att.previewUrl}
                      alt={att.filename}
                      className="h-11 w-11 rounded-lg object-cover ring-1 ring-black/10"
                    />
                  ) : isImg ? (
                    <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-[var(--accent-soft)] text-[var(--accent-text)]">
                      <ImageIcon className="h-4 w-4" />
                    </div>
                  ) : (
                    <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-[var(--accent-soft)] text-[var(--accent-text)]">
                      <FileText className="h-4 w-4" />
                    </div>
                  )}
                  <div className="min-w-0 max-w-[160px]">
                    <div className="truncate text-[11.5px] font-medium text-[var(--text-primary)]">
                      {att.filename}
                    </div>
                    <div className="text-[10px] text-[var(--text-muted)]">待随本条消息发送</div>
                  </div>
                  <button
                    type="button"
                    onClick={() => onRemovePendingAttachment(att)}
                    className="absolute right-1.5 top-1.5 rounded-full p-0.5 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-rose-500"
                    title="移除待发送附件（不影响历史对话）"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                </div>
              );
            })}
          </div>
        )}

        {/* File Attach Drawer */}
        {attachOpen && (
          <div className="pa-popover-enter mb-2 space-y-2 rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface-elevated)] p-2.5 shadow-[var(--shadow-card)]">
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
                className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-input)] px-2.5 py-1.5 text-xs text-[var(--accent-text)] transition hover:border-[var(--accent-primary)]/60"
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
                placeholder="或输入工作区内相对路径；也支持拖拽 / Ctrl+V 贴图"
                className="flex-1 bg-transparent px-2 text-xs text-[var(--text-primary)] placeholder-[var(--text-muted)] outline-none"
              />
              <button
                type="submit"
                disabled={attachSubmitting || !attachPathInput.trim()}
                className="rounded-lg bg-[var(--accent-primary)] px-3 py-1.5 text-xs font-medium text-white hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
              >
                {attachSubmitting ? "处理中..." : "附加"}
              </button>
              <button
                type="button"
                onClick={onCloseAttach}
                className="rounded-lg p-1 text-[var(--text-muted)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </form>

            {sessionFiles.length > 0 && (
              <div className="border-t border-[var(--border-subtle)] pt-2">
                <div className="mb-1.5 flex items-center gap-1.5 text-[11px] text-[var(--text-secondary)]">
                  <ShieldAlert className="h-3.5 w-3.5 text-amber-500" />
                  <span>
                    本会话历史已共享文件（{sessionFiles.length}）· 撤回会同时脱敏抹除引用该文件的历史回复
                  </span>
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {sessionFiles.map((f) => (
                    <span
                      key={f.id}
                      className="inline-flex items-center gap-1.5 rounded-full border border-[var(--border-subtle)] bg-[var(--bg-input)] px-2.5 py-0.5 text-[11px] text-[var(--text-secondary)]"
                    >
                      <span className="max-w-[180px] truncate">
                        {f.filename} v{f.version}
                      </span>
                      <button
                        type="button"
                        onClick={() => onRevokeSessionFile(f.id, f.filename)}
                        className="text-amber-600 transition hover:text-rose-500 dark:text-amber-300"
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

        {/* Voice API Quick-Config Popover (shown when unconfigured) */}
        {voiceQuickOpen && voice.state === "idle" && (
          <div className="pa-popover-enter mb-2 rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface-elevated)] p-3.5 text-xs shadow-[var(--shadow-popover)]">
            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0">
                <div className="flex items-center gap-1.5 font-semibold text-[var(--text-primary)]">
                  <Mic className="h-3.5 w-3.5 text-amber-500" />
                  <span>语音输入尚未配置 API</span>
                </div>
                <p className="mt-1 text-[11px] text-[var(--text-secondary)]">
                  开启后支持聊天框录音、AI 口语润色和全局浮窗胶囊（Ctrl+Shift+V）。
                </p>
              </div>
              <button
                type="button"
                onClick={() => setVoiceQuickOpen(false)}
                className="rounded-lg p-1 text-[var(--text-muted)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                title="关闭"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
            <div className="mt-3 flex flex-wrap items-center gap-2">
              {voiceSuggestion && onQuickEnableVoice && (
                <button
                  type="button"
                  disabled={quickEnabling}
                  onClick={() => void handleQuickEnableClick()}
                  className="inline-flex items-center gap-1 rounded-xl bg-[var(--accent-primary)] px-3 py-1.5 text-[11px] font-semibold text-white transition hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
                >
                  <Sparkles className="h-3 w-3" />
                  <span>
                    {quickEnabling
                      ? "启用中..."
                      : `复用「${voiceSuggestion.profile_name}」Key 一键开启`}
                  </span>
                </button>
              )}
              <button
                type="button"
                onClick={() => {
                  setVoiceQuickOpen(false);
                  onOpenVoiceSettings?.();
                }}
                className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] px-3 py-1.5 text-[11px] font-semibold text-[var(--text-primary)] transition hover:bg-[var(--bg-surface-hover)]"
              >
                前往配置语音 API →
              </button>
              <a
                href="https://cloud.siliconflow.cn/account/ak"
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-1 rounded-xl px-2 py-1.5 text-[11px] font-medium text-[var(--accent-text)] hover:underline"
              >
                <span>去硅基流动获取 API Key</span>
                <ExternalLink className="h-3 w-3" />
              </a>
            </div>
          </div>
        )}

        {/* Inline Voice Recording / Transcribing Bar */}
        {voice.state !== "idle" && (
          <div className="mb-2 flex items-center justify-between gap-3 rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface-elevated)] px-3.5 py-2 text-xs shadow-[var(--shadow-card)]">
            {voice.state === "recording" ? (
              <>
                <div className="flex min-w-0 items-center gap-2.5">
                  <span className="h-2.5 w-2.5 shrink-0 animate-pulse rounded-full bg-rose-500 shadow-[0_0_8px_rgba(244,63,94,0.7)]" />
                  <div className="flex h-5 items-center gap-0.5" aria-hidden="true">
                    {voice.levels.map((lv, idx) => (
                      <span
                        key={idx}
                        className="w-1 rounded-full bg-[var(--accent-primary)] transition-[height] duration-75"
                        style={{ height: `${Math.round(4 + lv * 16)}px` }}
                      />
                    ))}
                  </div>
                  <span className="font-medium text-[var(--text-primary)]">正在录音…</span>
                  <span className="font-mono text-[11px] text-[var(--text-muted)]">
                    {formatRecordDuration(voice.elapsedSec)} / {formatRecordDuration(MAX_RECORD_SECONDS)}
                  </span>
                </div>
                <div className="flex shrink-0 items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => voice.cancel()}
                    className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-input)] px-2.5 py-1 text-[11px] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                  >
                    取消 (Esc)
                  </button>
                  <button
                    type="button"
                    onClick={() => void voice.stop()}
                    className="rounded-lg bg-[var(--accent-primary)] px-3 py-1 text-[11px] font-semibold text-white hover:bg-[var(--accent-primary-hover)]"
                  >
                    完成并转写
                  </button>
                </div>
              </>
            ) : (
              <div className="flex items-center gap-2 text-[var(--text-secondary)]">
                <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent-text)]" />
                <span>正在转写并润色语音内容…</span>
              </div>
            )}
          </div>
        )}

        {/* Elevated Floating Composer Card */}
        <div className="flex items-end gap-2 rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-1.5 shadow-[var(--shadow-card)] transition focus-within:border-[var(--accent-primary)] focus-within:ring-2 focus-within:ring-[var(--accent-soft)]">
          <button
            type="button"
            onClick={onToggleAttachOpen}
            className={`relative flex h-9 w-9 shrink-0 items-center justify-center rounded-xl transition ${
              attachOpen
                ? "bg-[var(--accent-soft)] text-[var(--accent-text)]"
                : "text-[var(--text-muted)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
            }`}
            title="附加文件或上传图片（支持拖拽 & Ctrl+V 贴图）"
          >
            <Paperclip className="h-4.5 w-4.5" />
            {sessionFiles.length > 0 && !attachOpen && (
              <span className="absolute right-1.5 top-1.5 h-2 w-2 rounded-full bg-[var(--accent-primary)]" />
            )}
          </button>

          <textarea
            ref={textareaRef}
            rows={1}
            value={input}
            onChange={(e) => onInputChange(e.target.value)}
            onPaste={onPaste}
            onKeyDown={(e) => {
              if (showSlashMenu) {
                if (e.key === "ArrowDown") {
                  e.preventDefault();
                  setSlashIndex((i) => (i + 1) % slashMatches.length);
                  return;
                }
                if (e.key === "ArrowUp") {
                  e.preventDefault();
                  setSlashIndex((i) => (i - 1 + slashMatches.length) % slashMatches.length);
                  return;
                }
                if (e.key === "Escape") {
                  e.preventDefault();
                  setSlashDismissedFor(input);
                  return;
                }
                if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing)) {
                  e.preventDefault();
                  const chosen = slashMatches[slashIndex];
                  if (chosen) runSlashCommand(chosen);
                  return;
                }
              }

              if (
                e.key === "Enter" &&
                !e.shiftKey &&
                !e.nativeEvent.isComposing &&
                e.keyCode !== 229
              ) {
                e.preventDefault();
                if (onExecuteSlashCommand) {
                  const exact = resolveExactSlashCommand(input);
                  if (exact) {
                    runSlashCommand(exact);
                    return;
                  }
                }
                if (canSend) onSend();
              }
            }}
            placeholder={
              activeBotBusy
                ? `${botName} 回复中，直接发消息可中途插话合并…`
                : pendingAttachments.length > 0
                  ? `补充说明（可直接按 Enter 发送 ${pendingAttachments.length} 个附件）…`
                  : `发消息给 ${botName}…  (输入 / 唤起快捷命令，Enter 发送)`
            }
            className="max-h-40 min-h-[36px] flex-1 resize-none bg-transparent px-1.5 py-2 text-[14px] leading-snug text-[var(--text-primary)] placeholder-[var(--text-muted)] outline-none"
          />

          {conn && (
            <button
              type="button"
              disabled={voice.state === "transcribing"}
              onClick={handleMicPress}
              onContextMenu={(e) => {
                if (onOpenVoiceSettings) {
                  e.preventDefault();
                  setVoiceQuickOpen(false);
                  onOpenVoiceSettings();
                }
              }}
              className={`relative flex h-9 w-9 shrink-0 items-center justify-center rounded-xl transition disabled:opacity-40 ${
                voice.state === "recording"
                  ? "bg-rose-500 text-white shadow-sm hover:bg-rose-400"
                  : "text-[var(--text-muted)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
              }`}
              title={
                voice.state === "recording"
                  ? "停止录音并转写 (Alt+V)"
                  : voice.state === "transcribing"
                    ? "正在转写…"
                    : voiceReady === false
                      ? "语音输入（未配置 · 点击快速配置 API）"
                      : "语音输入 (Alt+V · 右键打开语音 API 设置)"
              }
            >
              {voice.state === "transcribing" ? (
                <Loader2 className="h-4 w-4 animate-spin" />
              ) : (
                <Mic className="h-4 w-4" />
              )}
              {voiceReady === false && voice.state === "idle" && (
                <span
                  className="absolute right-1.5 top-1.5 h-2 w-2 rounded-full bg-amber-500 ring-2 ring-[var(--bg-surface)]"
                  aria-hidden="true"
                />
              )}
            </button>
          )}
          {activeBotBusy && (
            <button
              type="button"
              onClick={onAbort}
              className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-rose-600 text-white transition hover:bg-rose-500"
              title="停止当前 Bot 回复"
            >
              <Square className="h-3.5 w-3.5 fill-current" />
            </button>
          )}
          <button
            type="button"
            onClick={() => {
              if (onExecuteSlashCommand) {
                const exact = resolveExactSlashCommand(input);
                if (exact) {
                  runSlashCommand(exact);
                  return;
                }
              }
              onSend();
            }}
            disabled={!canSend}
            className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[var(--accent-primary)] text-white transition hover:bg-[var(--accent-primary-hover)] disabled:opacity-35"
            title={activeBotBusy ? "中途插话发送（不中断当前回复）" : "发送"}
          >
            <Send className="h-4 w-4" />
          </button>
        </div>
      </div>
    </footer>
  );
}
