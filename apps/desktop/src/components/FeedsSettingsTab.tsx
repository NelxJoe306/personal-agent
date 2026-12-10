"use client";

import React, { useCallback, useEffect, useState } from "react";
import {
  AlertCircle,
  ExternalLink,
  Plus,
  RefreshCw,
  Rss,
  Sparkles,
  Trash2,
} from "lucide-react";
import {
  deleteFeedSource,
  fetchFeedsSnapshot,
  syncFeedsNow,
  triggerLifecycleWakeup,
  updateFeedsSettings,
  upsertFeedSource,
} from "@/lib/api";
import type {
  ConnectionInfo,
  FeedKind,
  FeedPresetTemplate,
  FeedSourceSummary,
  FeedsSnapshotResponse,
} from "@/lib/types";

interface FeedsSettingsTabProps {
  conn: ConnectionInfo;
  onError: (msg: string) => void;
  onInfo: (msg: string) => void;
}

const COOLDOWN_OPTIONS = [15, 30, 60, 120] as const;

export function FeedsSettingsTab({ conn, onError, onInfo }: FeedsSettingsTabProps) {
  const [snap, setSnap] = useState<FeedsSnapshotResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [busyAction, setBusyAction] = useState(false);

  // Add/edit source form
  const [showForm, setShowForm] = useState(false);
  const [formId, setFormId] = useState("");
  const [formName, setFormName] = useState("");
  const [formKind, setFormKind] = useState<FeedKind>("rss");
  const [formUrl, setFormUrl] = useState("");
  const [formPlaceholder, setFormPlaceholder] = useState("https://example.com/feed.xml");
  const [formTags, setFormTags] = useState("");

  const loadSnapshot = useCallback(async () => {
    setLoading(true);
    try {
      const data = await fetchFeedsSnapshot(conn, 20);
      setSnap(data);
    } catch (err) {
      onError(err instanceof Error ? err.message : "加载信息源配置失败");
    } finally {
      setLoading(false);
    }
  }, [conn, onError]);

  useEffect(() => {
    void loadSnapshot();
  }, [loadSnapshot]);

  const applyPreset = (preset: FeedPresetTemplate) => {
    setFormId(preset.default_id);
    setFormName(preset.default_name);
    setFormKind(preset.kind);
    setFormUrl(preset.default_url);
    setFormPlaceholder(preset.placeholder);
    setFormTags(preset.tags.join(", "));
    setShowForm(true);
    onError("");
    onInfo("");
  };

  const handleToggleDaily = async () => {
    if (!snap || busyAction) return;
    setBusyAction(true);
    onError("");
    try {
      const next = await updateFeedsSettings(conn, {
        daily_brief_enabled: !snap.daily_brief_enabled,
      });
      setSnap(next);
      onInfo(next.daily_brief_enabled ? "已开启每日首开自动简报。" : "已关闭每日首开自动简报。");
    } catch (err) {
      onError(err instanceof Error ? err.message : "更新设置失败");
    } finally {
      setBusyAction(false);
    }
  };

  const handleCooldownChange = async (minutes: number) => {
    if (!snap || busyAction || snap.cooldown_minutes === minutes) return;
    setBusyAction(true);
    onError("");
    try {
      const next = await updateFeedsSettings(conn, { cooldown_minutes: minutes });
      setSnap(next);
      onInfo(`重连增量检查冷却时间已设为 ${minutes} 分钟。`);
    } catch (err) {
      onError(err instanceof Error ? err.message : "更新冷却时间失败");
    } finally {
      setBusyAction(false);
    }
  };

  const handleManualWakeup = async () => {
    if (busyAction) return;
    setBusyAction(true);
    onError("");
    onInfo("");
    try {
      const res = await triggerLifecycleWakeup(conn, "manual", true);
      await loadSnapshot();
      if (res.status === "delivered") {
        onInfo(
          `已生成并推送「${res.briefing_title}」（邮件 ${res.total_emails} · 信息源 ${res.total_feed_items}）。`
        );
      } else {
        onInfo("已完成同步检查，当前没有新邮件、信息源更新或待处理任务（0 次模型调用）。");
      }
    } catch (err) {
      onError(err instanceof Error ? err.message : "触发简报失败");
    } finally {
      setBusyAction(false);
    }
  };

  const handleSyncFeedsOnly = async () => {
    if (busyAction) return;
    setBusyAction(true);
    onError("");
    onInfo("");
    try {
      const res = await syncFeedsNow(conn);
      setSnap(res);
      const errCount = Object.keys(res.errors || {}).length;
      onInfo(
        `已检查 ${res.sources_checked} 个信息源，新增 ${res.new_items_count} 条` +
          (errCount > 0 ? `（${errCount} 个源失败）` : "。")
      );
    } catch (err) {
      onError(err instanceof Error ? err.message : "同步信息源失败");
    } finally {
      setBusyAction(false);
    }
  };

  const handleSaveSource = async (e: React.FormEvent) => {
    e.preventDefault();
    if (busyAction) return;
    const cleanUrl = formUrl.trim();
    const cleanName = formName.trim() || cleanUrl;
    if (!cleanUrl) {
      onError("请填写订阅 URL 或 GitHub owner/repo。");
      return;
    }
    setBusyAction(true);
    onError("");
    try {
      const next = await upsertFeedSource(conn, {
        id: formId.trim() || undefined,
        name: cleanName,
        kind: formKind,
        url: cleanUrl,
        enabled: true,
        tags: formTags
          .split(",")
          .map((t) => t.trim())
          .filter(Boolean),
      });
      setSnap(next);
      setShowForm(false);
      setFormId("");
      setFormName("");
      setFormUrl("");
      setFormTags("");
      onInfo(`已保存信息源「${cleanName}」。`);
    } catch (err) {
      onError(err instanceof Error ? err.message : "保存信息源失败");
    } finally {
      setBusyAction(false);
    }
  };

  const handleToggleSource = async (src: FeedSourceSummary) => {
    if (busyAction) return;
    setBusyAction(true);
    onError("");
    try {
      const next = await upsertFeedSource(conn, {
        id: src.id,
        name: src.name,
        kind: src.kind,
        url: src.url,
        enabled: !src.enabled,
        max_items: src.max_items,
        tags: src.tags,
      });
      setSnap(next);
    } catch (err) {
      onError(err instanceof Error ? err.message : "切换状态失败");
    } finally {
      setBusyAction(false);
    }
  };

  const handleDeleteSource = async (src: FeedSourceSummary) => {
    if (busyAction) return;
    setBusyAction(true);
    onError("");
    try {
      const next = await deleteFeedSource(conn, src.id);
      setSnap(next);
      onInfo(`已删除信息源「${src.name}」。`);
    } catch (err) {
      onError(err instanceof Error ? err.message : "删除信息源失败");
    } finally {
      setBusyAction(false);
    }
  };

  if (loading && !snap) {
    return <div className="py-8 text-center text-[#8ea1b5]">正在加载信息源与简报配置...</div>;
  }

  return (
    <div className="space-y-4">
      {/* Wakeup & Daily Brief Controls */}
      <div className="space-y-3 rounded-xl border border-[#22303c] bg-[#0e1621]/80 p-3.5">
        <div className="flex items-center justify-between gap-3">
          <div>
            <div className="font-semibold text-white">电脑唤醒 / 每日首开自动简报</div>
            <div className="mt-0.5 text-[11px] text-[#8ea1b5]">
              每天首次打开自动汇总邮件、订阅源与待办；后续休眠唤醒/重连按冷却间隔静默去重，无新内容 0 Token 消耗。
            </div>
          </div>
          <button
            type="button"
            disabled={busyAction}
            onClick={() => void handleToggleDaily()}
            className={`shrink-0 rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
              snap?.daily_brief_enabled
                ? "bg-emerald-500/20 text-emerald-300 hover:bg-emerald-500/30"
                : "bg-white/[0.06] text-[#8ea1b5] hover:text-white"
            }`}
          >
            {snap?.daily_brief_enabled ? "已开启" : "已关闭"}
          </button>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[#22303c]/80 pt-2.5">
          <div className="flex items-center gap-1.5">
            <span className="text-[11px] text-[#8ea1b5]">重连冷却：</span>
            {COOLDOWN_OPTIONS.map((m) => (
              <button
                key={m}
                type="button"
                disabled={busyAction}
                onClick={() => void handleCooldownChange(m)}
                className={`rounded-md px-2 py-1 text-[11px] font-medium transition ${
                  snap?.cooldown_minutes === m
                    ? "bg-[#2b5278] text-white"
                    : "bg-white/[0.04] text-[#8ea1b5] hover:bg-white/[0.08] hover:text-white"
                }`}
              >
                {m}m
              </button>
            ))}
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={busyAction}
              onClick={() => void handleSyncFeedsOnly()}
              className="inline-flex items-center gap-1 rounded-lg border border-[#22303c] px-2.5 py-1.5 text-[11px] text-[#c7d6e6] hover:bg-white/[0.06] disabled:opacity-40"
            >
              <RefreshCw className={`h-3 w-3 ${busyAction ? "animate-spin" : ""}`} />
              仅拉取订阅
            </button>
            <button
              type="button"
              disabled={busyAction}
              onClick={() => void handleManualWakeup()}
              className="inline-flex items-center gap-1 rounded-lg bg-[#2b5278] px-3 py-1.5 text-[11px] font-semibold text-white hover:bg-[#386996] disabled:opacity-40"
            >
              <Sparkles className="h-3 w-3" />
              立即检查并生成简报
            </button>
          </div>
        </div>

        {snap?.wakeup && (
          <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-[#6d8299]">
            <span>上次早报日期：{snap.wakeup.last_daily_date || "尚未触发"}</span>
            <span>上次检查：{snap.wakeup.last_check_at || "尚未检查"}</span>
          </div>
        )}
      </div>

      {/* Presets */}
      <div>
        <div className="mb-2 flex items-center justify-between">
          <span className="font-semibold text-white">Tier-1 订阅源（RSS / Atom / GitHub Releases）</span>
          <button
            type="button"
            onClick={() => {
              setFormId("");
              setFormName("");
              setFormKind("rss");
              setFormUrl("");
              setFormPlaceholder("https://example.com/feed.xml");
              setFormTags("");
              setShowForm((v) => !v);
            }}
            className="inline-flex items-center gap-1 rounded-lg bg-white/[0.06] px-2.5 py-1 text-[11px] font-medium text-white hover:bg-white/[0.12]"
          >
            <Plus className="h-3 w-3" />
            添加订阅
          </button>
        </div>
        <div className="flex flex-wrap gap-1.5">
          {(snap?.presets || []).map((preset) => (
            <button
              key={preset.preset_id}
              type="button"
              onClick={() => applyPreset(preset)}
              className="rounded-lg border border-[#22303c] bg-[#0e1621]/70 px-2.5 py-1 text-[11px] text-[#b7c9dc] transition hover:border-[#5288c1] hover:text-white"
            >
              + {preset.label}
            </button>
          ))}
        </div>
      </div>

      {/* Add Source Form */}
      {showForm && (
        <form
          onSubmit={(e) => void handleSaveSource(e)}
          className="space-y-2.5 rounded-xl border border-[#2b5278]/60 bg-[#0e1621] p-3.5"
        >
          <div className="grid grid-cols-2 gap-2.5">
            <div>
              <label className="mb-1 block text-[11px] text-[#8ea1b5]">名称</label>
              <input
                value={formName}
                onChange={(e) => setFormName(e.target.value)}
                placeholder="如 Hacker News / Claude Code"
                className="w-full rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1.5 text-xs text-white outline-none focus:border-[#5288c1]"
              />
            </div>
            <div>
              <label className="mb-1 block text-[11px] text-[#8ea1b5]">类型</label>
              <select
                value={formKind}
                onChange={(e) => setFormKind(e.target.value as FeedKind)}
                className="w-full rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1.5 text-xs text-white outline-none focus:border-[#5288c1]"
              >
                <option value="rss">RSS / Atom</option>
                <option value="github_releases">GitHub Releases (owner/repo)</option>
                <option value="json_feed">JSON Feed</option>
              </select>
            </div>
          </div>

          <div>
            <label className="mb-1 block text-[11px] text-[#8ea1b5]">
              {formKind === "github_releases" ? "GitHub 仓库（owner/repo 或链接）" : "订阅 URL"}
            </label>
            <input
              value={formUrl}
              onChange={(e) => setFormUrl(e.target.value)}
              placeholder={formPlaceholder}
              className="w-full rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1.5 text-xs text-white outline-none focus:border-[#5288c1]"
            />
          </div>

          <div className="flex items-center justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={() => setShowForm(false)}
              className="rounded-lg px-3 py-1.5 text-xs text-[#8ea1b5] hover:text-white"
            >
              取消
            </button>
            <button
              type="submit"
              disabled={busyAction}
              className="rounded-lg bg-[#2b5278] px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-[#386996] disabled:opacity-40"
            >
              保存订阅
            </button>
          </div>
        </form>
      )}

      {/* Configured Sources List */}
      <div className="space-y-2">
        {(!snap?.sources || snap.sources.length === 0) ? (
          <div className="rounded-xl border border-dashed border-[#22303c] px-4 py-5 text-center text-[#6d8299]">
            <Rss className="mx-auto mb-1.5 h-5 w-5 opacity-50" />
            还没有订阅信息源。点击上方预设一键添加，或只保留邮箱每日简报。
          </div>
        ) : (
          snap.sources.map((src) => (
            <div
              key={src.id}
              className="flex items-start justify-between gap-3 rounded-xl border border-[#22303c] bg-[#0e1621]/70 px-3.5 py-2.5"
            >
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2">
                  <span className="truncate font-semibold text-white">{src.name}</span>
                  <span className="rounded bg-white/[0.06] px-1.5 py-0.5 text-[10px] text-[#8ea1b5]">
                    {src.kind}
                  </span>
                  <span className="text-[10px] text-[#6d8299]">已缓存 {src.item_count} 条</span>
                </div>
                <div className="mt-0.5 truncate text-[11px] text-[#6d8299]">{src.url}</div>
                {src.last_error && (
                  <div className="mt-1 flex items-center gap-1 text-[11px] text-rose-300">
                    <AlertCircle className="h-3 w-3 shrink-0" />
                    <span className="truncate">{src.last_error}</span>
                  </div>
                )}
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                <button
                  type="button"
                  disabled={busyAction}
                  onClick={() => void handleToggleSource(src)}
                  className={`rounded-md px-2 py-1 text-[11px] font-medium transition ${
                    src.enabled
                      ? "bg-emerald-500/15 text-emerald-300 hover:bg-emerald-500/25"
                      : "bg-white/[0.06] text-[#8ea1b5] hover:text-white"
                  }`}
                >
                  {src.enabled ? "启用" : "停用"}
                </button>
                <button
                  type="button"
                  disabled={busyAction}
                  onClick={() => void handleDeleteSource(src)}
                  className="rounded-md p-1 text-[#8ea1b5] hover:bg-rose-500/15 hover:text-rose-300"
                  title="删除订阅"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
          ))
        )}
      </div>

      {/* Recent Fetched Items Preview */}
      {snap?.recent_items && snap.recent_items.length > 0 && (
        <div>
          <div className="mb-1.5 font-semibold text-white">最近拉取（{snap.recent_items.length} 条）</div>
          <div className="max-h-44 space-y-1.5 overflow-y-auto rounded-xl border border-[#22303c] bg-[#0e1621]/60 p-2.5">
            {snap.recent_items.slice(0, 12).map((item) => (
              <div key={item.id} className="flex items-baseline justify-between gap-2 text-[11px]">
                <div className="min-w-0 flex-1 truncate">
                  <span className="mr-1.5 text-[#5288c1]">[{item.source_name}]</span>
                  {item.link ? (
                    <a
                      href={item.link}
                      target="_blank"
                      rel="noreferrer"
                      className="text-[#dce7f3] hover:text-white hover:underline"
                    >
                      {item.title}
                    </a>
                  ) : (
                    <span className="text-[#dce7f3]">{item.title}</span>
                  )}
                </div>
                {item.link && <ExternalLink className="h-3 w-3 shrink-0 text-[#6d8299]" />}
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
