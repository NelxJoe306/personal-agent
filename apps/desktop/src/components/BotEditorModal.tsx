"use client";

import React, { useEffect, useRef, useState } from "react";
import { Camera, RotateCcw, Trash2, X } from "lucide-react";
import { fileToBase64 } from "@/lib/files";
import type {
  BotAvatarShape,
  BotProfile,
  ConnectionInfo,
  ModelsResponse,
} from "@/lib/types";
import {
  BOT_AVATAR_COLORS,
  BOT_AVATAR_SHAPES,
  BotAvatar,
} from "./BotAvatar";

interface BotEditorModalProps {
  open: boolean;
  conn: ConnectionInfo;
  bot: BotProfile | null; // null = create mode
  models: ModelsResponse | null;
  canDelete: boolean;
  onClose: () => void;
  onSave: (payload: Partial<BotProfile> & { name: string }, botId?: string) => Promise<void>;
  onUploadBotAvatar?: (botId: string, base64: string) => Promise<void>;
  onResetBot?: (botId: string) => Promise<void>;
  onDeleteBot?: (botId: string) => Promise<void>;
}

const MAX_BOT_PERSONA_CHARS = 12000;

export function BotEditorModal({
  open,
  conn,
  bot,
  models,
  canDelete,
  onClose,
  onSave,
  onUploadBotAvatar,
  onResetBot,
  onDeleteBot,
}: BotEditorModalProps) {
  const [name, setName] = useState("");
  const [tagline, setTagline] = useState("");
  const [shape, setShape] = useState<BotAvatarShape>("blob");
  const [color, setColor] = useState("#3b82f6");
  const [persona, setPersona] = useState("");
  const [pinned, setPinned] = useState(false);
  const [receivesPush, setReceivesPush] = useState(false);
  const [prefProfile, setPrefProfile] = useState("");
  const [prefModel, setPrefModel] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const fileRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!open) return;
    setError("");
    if (bot) {
      setName(bot.name);
      setTagline(bot.tagline);
      setShape(bot.avatar_shape);
      setColor(bot.avatar_color);
      setPersona(bot.persona);
      setPinned(bot.pinned);
      setReceivesPush(bot.receives_push);
      setPrefProfile(bot.preferred_profile || "");
      setPrefModel(bot.preferred_model || "");
    } else {
      setName("");
      setTagline("");
      setShape("blob");
      setColor("#3b82f6");
      setPersona("");
      setPinned(false);
      setReceivesPush(false);
      setPrefProfile("");
      setPrefModel("");
    }
  }, [open, bot]);

  if (!open) return null;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim() || saving) {
      setError("请给 Bot 起一个名字。");
      return;
    }
    setSaving(true);
    setError("");
    try {
      await onSave(
        {
          name: name.trim(),
          tagline: tagline.trim(),
          avatar_shape: shape,
          avatar_color: color,
          persona: persona.trim(),
          pinned,
          receives_push: receivesPush,
          preferred_profile: prefProfile,
          preferred_model: prefModel.trim(),
        },
        bot?.id
      );
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存失败");
    } finally {
      setSaving(false);
    }
  };

  const handleUploadCustomAvatar = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0];
    e.target.value = "";
    if (!f || !bot || !onUploadBotAvatar) return;
    try {
      const b64 = await fileToBase64(f);
      await onUploadBotAvatar(bot.id, b64);
    } catch (err) {
      setError(err instanceof Error ? err.message : "上传头像失败");
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm"
      onClick={onClose}
    >
      <form
        onSubmit={handleSubmit}
        onClick={(e) => e.stopPropagation()}
        className="flex max-h-[88vh] w-full max-w-lg flex-col overflow-hidden rounded-2xl border border-[#22303c] bg-[#17212b] shadow-2xl"
      >
        <div className="flex items-center justify-between border-b border-[#22303c] px-5 py-3.5">
          <span className="text-sm font-semibold text-white">
            {bot ? `编辑 Bot · ${bot.name}` : "新建 Bot"}
          </span>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1 text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto p-5 text-xs">
          {error && (
            <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-rose-200">
              {error}
            </div>
          )}

          {/* Avatar Live Preview + Shape + Color */}
          <div className="flex items-center gap-4 rounded-2xl border border-[#22303c] bg-[#0e1621]/80 p-3.5">
            <BotAvatar
              conn={conn}
              shape={shape}
              color={color}
              artifactId={bot?.avatar_artifact_id}
              size={58}
              pinned={pinned}
              name={name || "Bot"}
            />
            <div className="flex-1 space-y-2">
              <div className="flex flex-wrap gap-1.5">
                {BOT_AVATAR_SHAPES.map((s) => (
                  <button
                    key={s.id}
                    type="button"
                    onClick={() => setShape(s.id)}
                    className={`rounded-lg px-2 py-1 text-[11px] transition ${
                      shape === s.id
                        ? "bg-[#2b5278] text-white"
                        : "bg-[#17212b] text-[#8ea1b5] hover:text-white"
                    }`}
                  >
                    {s.label}
                  </button>
                ))}
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                {BOT_AVATAR_COLORS.map((c) => (
                  <button
                    key={c}
                    type="button"
                    onClick={() => setColor(c)}
                    className={`h-6 w-6 rounded-full transition ${
                      color === c ? "ring-2 ring-white ring-offset-2 ring-offset-[#0e1621]" : ""
                    }`}
                    style={{ backgroundColor: c }}
                  />
                ))}
                {bot && onUploadBotAvatar && (
                  <>
                    <input
                      ref={fileRef}
                      type="file"
                      accept="image/png,image/jpeg,image/webp,image/gif"
                      className="hidden"
                      onChange={handleUploadCustomAvatar}
                    />
                    <button
                      type="button"
                      onClick={() => fileRef.current?.click()}
                      className="ml-auto inline-flex items-center gap-1 rounded-lg border border-[#22303c] bg-[#17212b] px-2 py-1 text-[11px] text-[#6ab2f2] hover:border-[#5288c1]/60"
                    >
                      <Camera className="h-3 w-3" />
                      传图
                    </button>
                  </>
                )}
              </div>
            </div>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="mb-1 block text-[#8ea1b5]">Bot 名称 *</label>
              <input
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="如 Dede / 科研助手"
                className="w-full rounded-xl border border-[#22303c] bg-[#0e1621] px-3 py-2 text-white outline-none focus:border-[#5288c1]"
              />
            </div>
            <div>
              <label className="mb-1 block text-[#8ea1b5]">一句话定位</label>
              <input
                value={tagline}
                onChange={(e) => setTagline(e.target.value)}
                placeholder="如 每日情报、论文阅读"
                className="w-full rounded-xl border border-[#22303c] bg-[#0e1621] px-3 py-2 text-white outline-none focus:border-[#5288c1]"
              />
            </div>
          </div>

          <div>
            <div className="mb-1 flex items-center justify-between">
              <label className="block text-[#8ea1b5]">人设与专属指令（共享全局长期记忆）</label>
              <span
                className={`text-[11px] tabular-nums ${
                  persona.length >= MAX_BOT_PERSONA_CHARS ? "text-amber-400" : "text-[#6c7f93]"
                }`}
              >
                {persona.length} / {MAX_BOT_PERSONA_CHARS}
              </span>
            </div>
            <textarea
              rows={6}
              maxLength={MAX_BOT_PERSONA_CHARS}
              value={persona}
              onChange={(e) => setPersona(e.target.value)}
              placeholder="描述这个 Bot 的说话风格、擅长领域和工作习惯..."
              className="w-full resize-y rounded-xl border border-[#22303c] bg-[#0e1621] px-3 py-2 text-white outline-none focus:border-[#5288c1]"
            />
          </div>

          {/* Optional Bot-specific model */}
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="mb-1 block text-[#8ea1b5]">专属模型 Profile（可选）</label>
              <select
                value={prefProfile}
                onChange={(e) => setPrefProfile(e.target.value)}
                className="w-full rounded-xl border border-[#22303c] bg-[#0e1621] px-3 py-2 text-white outline-none focus:border-[#5288c1]"
              >
                <option value="">跟随全局默认</option>
                {Object.keys(models?.profiles || {}).map((p) => (
                  <option key={p} value={p}>
                    {p}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[#8ea1b5]">专属 Model ID（可选）</label>
              <input
                value={prefModel}
                onChange={(e) => setPrefModel(e.target.value)}
                placeholder="留空用 Profile 默认"
                className="w-full rounded-xl border border-[#22303c] bg-[#0e1621] px-3 py-2 text-white outline-none focus:border-[#5288c1]"
              />
            </div>
          </div>

          <div className="flex flex-wrap gap-4 pt-1">
            <label className="inline-flex cursor-pointer items-center gap-2 text-slate-200">
              <input
                type="checkbox"
                checked={pinned}
                onChange={(e) => setPinned(e.target.checked)}
                className="accent-amber-500"
              />
              设为置顶主 Bot（左侧顶部大卡片）
            </label>
            <label className="inline-flex cursor-pointer items-center gap-2 text-slate-200">
              <input
                type="checkbox"
                checked={receivesPush}
                onChange={(e) => setReceivesPush(e.target.checked)}
                className="accent-emerald-500"
              />
              接收后台邮箱/系统推送
            </label>
          </div>
        </div>

        <div className="flex items-center justify-between border-t border-[#22303c] px-5 py-3">
          <div className="flex items-center gap-2">
            {bot && onResetBot && (
              <button
                type="button"
                onClick={() => void onResetBot(bot.id).then(onClose)}
                className="inline-flex items-center gap-1 rounded-lg border border-[#22303c] px-2.5 py-1.5 text-xs text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
                title="清空当前对话记录（共享长期记忆不受影响）"
              >
                <RotateCcw className="h-3.5 w-3.5" />
                清空对话
              </button>
            )}
            {bot && canDelete && onDeleteBot && (
              <button
                type="button"
                onClick={() => void onDeleteBot(bot.id).then(onClose)}
                className="inline-flex items-center gap-1 rounded-lg border border-rose-500/30 px-2.5 py-1.5 text-xs text-rose-300 hover:bg-rose-500/15"
              >
                <Trash2 className="h-3.5 w-3.5" />
                删除
              </button>
            )}
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={onClose}
              className="rounded-xl px-3.5 py-1.5 text-xs text-[#8ea1b5] hover:bg-white/[0.06]"
            >
              取消
            </button>
            <button
              type="submit"
              disabled={saving}
              className="rounded-xl bg-[#2b5278] px-4 py-1.5 text-xs font-medium text-white hover:bg-[#386996] disabled:opacity-40"
            >
              {saving ? "保存中..." : "保存"}
            </button>
          </div>
        </div>
      </form>
    </div>
  );
}
