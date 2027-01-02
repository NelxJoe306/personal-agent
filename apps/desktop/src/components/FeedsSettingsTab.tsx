"use client";

import React, { useCallback, useEffect, useState } from "react";
import {
  AlertCircle,
  CalendarClock,
  ChevronDown,
  ChevronRight,
  Edit3,
  ExternalLink,
  Loader2,
  Play,
  Plus,
  RefreshCw,
  Rss,
  Sparkles,
  Trash2,
} from "lucide-react";
import {
  deleteBriefingJob,
  deleteFeedSource,
  fetchFeedsSnapshot,
  runBriefingJobNow,
  syncFeedsNow,
  triggerLifecycleWakeup,
  updateFeedsSettings,
  upsertBriefingJob,
  upsertFeedSource,
} from "@/lib/api";
import type {
  BriefingDeliveryMode,
  BriefingJobSummary,
  BriefingScheduleKind,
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
const WEEKDAY_LABELS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"] as const;

function formatScheduleBadge(job: BriefingJobSummary): string {
  if (job.schedule_kind === "weekly") {
    const wd = WEEKDAY_LABELS[job.weekday] ?? "周一";
    return `每${wd} ${job.time_of_day}`;
  }
  return `每天 ${job.time_of_day}`;
}

export function FeedsSettingsTab({ conn, onError, onInfo }: FeedsSettingsTabProps) {
  const [snap, setSnap] = useState<FeedsSnapshotResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [busyAction, setBusyAction] = useState(false);

  // Briefing job create/edit form
  const [showBriefingForm, setShowBriefingForm] = useState(false);
  const [bId, setBId] = useState("");
  const [bName, setBName] = useState("");
  const [bScheduleKind, setBScheduleKind] = useState<BriefingScheduleKind>("daily");
  const [bTime, setBTime] = useState("07:00");
  const [bWeekday, setBWeekday] = useState(0);
  const [bEnabled, setBEnabled] = useState(true);
  const [bCatchUp, setBCatchUp] = useState(true);
  const [bDeliveryMode, setBDeliveryMode] = useState<BriefingDeliveryMode>("proactive_chat");
  const [bContent, setBContent] = useState("");

  // Collapsible legacy RSS section
  const [rssOpen, setRssOpen] = useState(false);
  const [showRssForm, setShowRssForm] = useState(false);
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

  // Poll gently while any briefing Worker is running so status flips to done automatically
  const hasRunningBriefing = Boolean(snap?.briefings?.some((b) => b.running));
  useEffect(() => {
    if (!hasRunningBriefing) return;
    const timer = setInterval(() => {
      void fetchFeedsSnapshot(conn, 20)
        .then(setSnap)
        .catch(() => {});
    }, 3000);
    return () => clearInterval(timer);
  }, [conn, hasRunningBriefing]);

  const openNewBriefing = () => {
    setBId("");
    setBName("");
    setBScheduleKind("daily");
    setBTime("07:00");
    setBWeekday(0);
    setBEnabled(true);
    setBCatchUp(true);
    setBDeliveryMode("proactive_chat");
    setBContent("");
    setShowBriefingForm(true);
    onError("");
    onInfo("");
  };

  const openEditBriefing = (job: BriefingJobSummary) => {
    setBId(job.id);
    setBName(job.name);
    setBScheduleKind(job.schedule_kind);
    setBTime(job.time_of_day);
    setBWeekday(job.weekday);
    setBEnabled(job.enabled);
    setBCatchUp(job.catch_up_on_wakeup);
    setBDeliveryMode(job.delivery_mode === "direct" ? "direct" : "proactive_chat");
    setBContent(job.content);
    setShowBriefingForm(true);
    onError("");
    onInfo("");
  };

  const handleSaveBriefing = async (e: React.FormEvent) => {
    e.preventDefault();
    if (busyAction) return;
    if (!bName.trim() || !bContent.trim()) {
      onError("请填写简报名称和订阅源/查询规则内容。");
      return;
    }
    setBusyAction(true);
    onError("");
    try {
      const next = await upsertBriefingJob(conn, {
        id: bId.trim() || undefined,
        name: bName.trim(),
        schedule_kind: bScheduleKind,
        time_of_day: bTime.trim() || "08:00",
        weekday: bWeekday,
        enabled: bEnabled,
        catch_up_on_wakeup: bCatchUp,
        delivery_mode: bDeliveryMode,
        content: bContent.trim(),
      });
      setSnap(next);
      setShowBriefingForm(false);
      onInfo(`已保存定时简报「${bName.trim()}」。`);
    } catch (err) {
      onError(err instanceof Error ? err.message : "保存定时简报失败");
    } finally {
      setBusyAction(false);
    }
  };

  const handleToggleBriefing = async (job: BriefingJobSummary) => {
    if (busyAction) return;
    setBusyAction(true);
    onError("");
    try {
      const next = await upsertBriefingJob(conn, {
        id: job.id,
        name: job.name,
        schedule_kind: job.schedule_kind,
        time_of_day: job.time_of_day,
        weekday: job.weekday,
        enabled: !job.enabled,
        catch_up_on_wakeup: job.catch_up_on_wakeup,
        delivery_mode: job.delivery_mode === "direct" ? "direct" : "proactive_chat",
        content: job.content,
      });
      setSnap(next);
    } catch (err) {
      onError(err instanceof Error ? err.message : "切换状态失败");
    } finally {
      setBusyAction(false);
    }
  };

  const handleDeleteBriefing = async (job: BriefingJobSummary) => {
    if (busyAction) return;
    setBusyAction(true);
    onError("");
    try {
      const next = await deleteBriefingJob(conn, job.id);
      setSnap(next);
      if (bId === job.id) setShowBriefingForm(false);
      onInfo(`已删除定时简报「${job.name}」。`);
    } catch (err) {
      onError(err instanceof Error ? err.message : "删除失败");
    } finally {
      setBusyAction(false);
    }
  };

  const handleRunBriefingNow = async (job: BriefingJobSummary) => {
    if (busyAction) return;
    setBusyAction(true);
    onError("");
    onInfo("");
    try {
      const res = await runBriefingJobNow(conn, job.id);
      setSnap(res);
      onInfo(
        res.status === "started"
          ? `已启动后台 Worker 查询「${job.name}」，完成后会自动推送到主对话（可在后台任务面板查看进度）。`
          : `「${job.name}」正在后台查询中。`
      );
    } catch (err) {
      onError(err instanceof Error ? err.message : "启动查询失败");
    } finally {
      setBusyAction(false);
    }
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
      onInfo(next.daily_brief_enabled ? "已开启唤醒自动检查。" : "已关闭唤醒自动检查。");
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
      onInfo(`重连冷却时间已设为 ${minutes} 分钟。`);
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
        onInfo(`已推送「${res.briefing_title}」（邮件 ${res.total_emails} · 订阅 ${res.total_feed_items}）。`);
      } else {
        onInfo("检查完成：当前无新邮件或待办（0 次模型调用）。");
      }
    } catch (err) {
      onError(err instanceof Error ? err.message : "检查失败");
    } finally {
      setBusyAction(false);
    }
  };

  const applyPreset = (preset: FeedPresetTemplate) => {
    setFormId(preset.default_id);
    setFormName(preset.default_name);
    setFormKind(preset.kind);
    setFormUrl(preset.default_url);
    setFormPlaceholder(preset.placeholder);
    setFormTags(preset.tags.join(", "));
    setShowRssForm(true);
    onError("");
    onInfo("");
  };

  const handleSyncFeedsOnly = async () => {
    if (busyAction) return;
    setBusyAction(true);
    onError("");
    try {
      const res = await syncFeedsNow(conn);
      setSnap(res);
      onInfo(`已拉取 ${res.sources_checked} 个 RSS 源，新增 ${res.new_items_count} 条。`);
    } catch (err) {
      onError(err instanceof Error ? err.message : "同步失败");
    } finally {
      setBusyAction(false);
    }
  };

  const handleSaveRssSource = async (e: React.FormEvent) => {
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
      setShowRssForm(false);
      setFormId("");
      setFormName("");
      setFormUrl("");
      setFormTags("");
      onInfo(`已保存 RSS 源「${cleanName}」。`);
    } catch (err) {
      onError(err instanceof Error ? err.message : "保存失败");
    } finally {
      setBusyAction(false);
    }
  };

  const handleDeleteRssSource = async (src: FeedSourceSummary) => {
    if (busyAction) return;
    setBusyAction(true);
    onError("");
    try {
      const next = await deleteFeedSource(conn, src.id);
      setSnap(next);
      onInfo(`已删除 RSS 源「${src.name}」。`);
    } catch (err) {
      onError(err instanceof Error ? err.message : "删除失败");
    } finally {
      setBusyAction(false);
    }
  };

  if (loading && !snap) {
    return <div className="py-8 text-center text-[var(--text-secondary)]">正在加载订阅与简报配置...</div>;
  }

  const briefings = snap?.briefings || [];
  const rssSources = snap?.sources || [];

  return (
    <div className="space-y-4">
      {/* Main Section: Scheduled Natural-Language Briefings */}
      <div className="space-y-2.5">
        <div className="flex items-center justify-between gap-2">
          <div>
            <div className="font-semibold text-[var(--text-primary)]">定时简报与订阅内容</div>
            <div className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
              直接用自然语言写信息源、X 账号、排除名单与推送格式；到点自动派后台 Worker 查询并推送，也可以直接发消息让 Piro-bot 帮你修改。
            </div>
          </div>
          <button
            type="button"
            onClick={openNewBriefing}
            className="inline-flex shrink-0 items-center gap-1 rounded-lg bg-[var(--accent-primary)] px-3 py-1.5 text-xs font-semibold text-white hover:bg-[var(--accent-primary-hover)]"
          >
            <Plus className="h-3.5 w-3.5" />
            新建简报
          </button>
        </div>

        {/* Create / Edit Briefing Form */}
        {showBriefingForm && (
          <form
            onSubmit={(e) => void handleSaveBriefing(e)}
            className="space-y-2.5 rounded-xl border border-[var(--accent-primary)]/40/70 bg-[var(--bg-input)] p-3.5"
          >
            <div className="grid grid-cols-12 gap-2">
              <div className="col-span-5">
                <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">简报名称</label>
                <input
                  value={bName}
                  onChange={(e) => setBName(e.target.value)}
                  placeholder="如 AI 早报 / 夹夹日报 / AI 周报"
                  className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
              <div className="col-span-3">
                <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">周期</label>
                <select
                  value={bScheduleKind}
                  onChange={(e) => setBScheduleKind(e.target.value as BriefingScheduleKind)}
                  className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2 py-1.5 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                >
                  <option value="daily">每天</option>
                  <option value="weekly">每周</option>
                </select>
              </div>
              {bScheduleKind === "weekly" && (
                <div className="col-span-2">
                  <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">星期</label>
                  <select
                    value={bWeekday}
                    onChange={(e) => setBWeekday(Number(e.target.value))}
                    className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-1.5 py-1.5 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                  >
                    {WEEKDAY_LABELS.map((lbl, idx) => (
                      <option key={lbl} value={idx}>
                        {lbl}
                      </option>
                    ))}
                  </select>
                </div>
              )}
              <div className={bScheduleKind === "weekly" ? "col-span-2" : "col-span-4"}>
                <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">时间</label>
                <input
                  type="time"
                  value={bTime}
                  onChange={(e) => setBTime(e.target.value)}
                  className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2 py-1.5 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
            </div>

            <div>
              <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                信息源、账号清单与推送规则（支持自由 Markdown）
              </label>
              <textarea
                rows={7}
                value={bContent}
                onChange={(e) => setBContent(e.target.value)}
                placeholder={
                  "示例：\n- 资讯：TLDR AI、Hugging Face Blog、OpenAI News\n- X 重点账号（每人最多 3 条）：@poteto、@mattpocockuk\n- 排除账号：@xxx\n- 要求：只保留近 24 小时新动态，附原链接"
                }
                className="w-full resize-y rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-2 text-xs leading-relaxed text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
              />
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 pt-0.5">
              <div className="flex flex-wrap items-center gap-3">
                <label className="inline-flex items-center gap-1.5 text-[11px] text-[var(--text-secondary)]">
                  <span>投递方式</span>
                  <select
                    value={bDeliveryMode}
                    onChange={(e) => setBDeliveryMode(e.target.value as BriefingDeliveryMode)}
                    className="rounded-md border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                  >
                    <option value="proactive_chat">Piro-bot 主动发起对话</option>
                    <option value="direct">原文直推（保留完整原文）</option>
                  </select>
                </label>
                <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11px] text-[var(--text-secondary)]">
                  <input
                    type="checkbox"
                    checked={bCatchUp}
                    onChange={(e) => setBCatchUp(e.target.checked)}
                    className="rounded border-[var(--border-subtle)] bg-[var(--bg-surface)]"
                  />
                  错过时间点唤醒后补跑一次
                </label>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setShowBriefingForm(false)}
                  className="rounded-lg px-3 py-1.5 text-xs text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                >
                  取消
                </button>
                <button
                  type="submit"
                  disabled={busyAction}
                  className="rounded-lg bg-[var(--accent-primary)] px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
                >
                  保存简报
                </button>
              </div>
            </div>
          </form>
        )}

        {/* Briefing Jobs List */}
        {briefings.length === 0 ? (
          <div className="rounded-xl border border-dashed border-[var(--border-subtle)] px-4 py-6 text-center text-[var(--text-muted)]">
            <CalendarClock className="mx-auto mb-1.5 h-5 w-5 opacity-60" />
            <div>还没有定时简报任务。</div>
            <div className="mt-1 text-[11px]">
              点右上角「新建简报」，或直接在聊天框里把你的信息源清单发给 Piro-bot 让它帮你建。
            </div>
          </div>
        ) : (
          <div className="space-y-2">
            {briefings.map((job) => (
              <div
                key={job.id}
                className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-input)]/80 p-3.5"
              >
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-semibold text-[var(--text-primary)]">{job.name}</span>
                      <span className="inline-flex items-center gap-1 rounded bg-[var(--accent-primary)]/40 px-2 py-0.5 text-[10px] font-medium text-[var(--accent-text)]">
                        <CalendarClock className="h-3 w-3" />
                        {formatScheduleBadge(job)}
                      </span>
                      <span className="rounded bg-[var(--bg-badge-subtle)] px-1.5 py-0.5 text-[10px] text-[var(--text-secondary)]">
                        {job.delivery_mode === "direct" ? "原文直推" : "主动对话"}
                      </span>
                      {job.running ? (
                        <span className="inline-flex items-center gap-1 rounded bg-amber-500/15 px-2 py-0.5 text-[10px] text-amber-300">
                          <Loader2 className="h-3 w-3 animate-spin" />
                          正在查询...
                        </span>
                      ) : job.last_slot ? (
                        <span className="text-[10px] text-[var(--text-muted)]">上次完成：{job.last_slot}</span>
                      ) : null}
                    </div>
                    <pre className="mt-2 line-clamp-3 whitespace-pre-wrap font-sans text-[11px] leading-relaxed text-[var(--text-secondary)]">
                      {job.content}
                    </pre>
                    {job.last_error && !job.running && (
                      <div className="mt-1.5 flex items-center gap-1 text-[11px] text-rose-300">
                        <AlertCircle className="h-3 w-3 shrink-0" />
                        <span className="truncate">{job.last_error}</span>
                      </div>
                    )}
                  </div>

                  <div className="flex shrink-0 items-center gap-1">
                    <button
                      type="button"
                      disabled={busyAction || job.running}
                      onClick={() => void handleRunBriefingNow(job)}
                      className="inline-flex items-center gap-1 rounded-md bg-[var(--accent-primary)] px-2 py-1 text-[11px] font-medium text-white hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
                      title="立即启动后台 Worker 查询并推送"
                    >
                      <Play className="h-3 w-3" />
                      立即查
                    </button>
                    <button
                      type="button"
                      disabled={busyAction}
                      onClick={() => openEditBriefing(job)}
                      className="rounded-md p-1.5 text-[var(--text-secondary)] hover:bg-[var(--bg-badge-subtle)] hover:text-[var(--text-primary)]"
                      title="编辑信息源与定时"
                    >
                      <Edit3 className="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      disabled={busyAction}
                      onClick={() => void handleToggleBriefing(job)}
                      className={`rounded-md px-2 py-1 text-[11px] font-medium transition ${
                        job.enabled
                          ? "bg-emerald-500/15 text-emerald-300 hover:bg-emerald-500/25"
                          : "bg-[var(--bg-badge-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                      }`}
                    >
                      {job.enabled ? "启用" : "停用"}
                    </button>
                    <button
                      type="button"
                      disabled={busyAction}
                      onClick={() => void handleDeleteBriefing(job)}
                      className="rounded-md p-1.5 text-[var(--text-secondary)] hover:bg-rose-500/15 hover:text-rose-300"
                      title="删除"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Compact Wakeup Card (Mail + Missed Briefing Catch-up) */}
      <div className="space-y-2.5 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-3.5">
        <div className="flex items-center justify-between gap-3">
          <div>
            <div className="font-semibold text-[var(--text-primary)]">电脑唤醒 / 每日首开检查（邮箱与待办）</div>
            <div className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
              开机、休眠恢复或重连时自动查新邮件并补跑错过的定时简报；无新内容 0 Token 静默。
            </div>
          </div>
          <button
            type="button"
            disabled={busyAction}
            onClick={() => void handleToggleDaily()}
            className={`shrink-0 rounded-lg px-3 py-1 text-xs font-semibold transition ${
              snap?.daily_brief_enabled
                ? "bg-emerald-500/20 text-emerald-300 hover:bg-emerald-500/30"
                : "bg-[var(--bg-badge-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
            }`}
          >
            {snap?.daily_brief_enabled ? "已开启" : "已关闭"}
          </button>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border-subtle)]/80 pt-2">
          <div className="flex items-center gap-1.5">
            <span className="text-[11px] text-[var(--text-secondary)]">重连冷却：</span>
            {COOLDOWN_OPTIONS.map((m) => (
              <button
                key={m}
                type="button"
                disabled={busyAction}
                onClick={() => void handleCooldownChange(m)}
                className={`rounded-md px-2 py-0.5 text-[11px] font-medium transition ${
                  snap?.cooldown_minutes === m
                    ? "bg-[var(--accent-primary)] text-white"
                    : "bg-[var(--bg-surface-hover)] text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                }`}
              >
                {m}m
              </button>
            ))}
          </div>
          <button
            type="button"
            disabled={busyAction}
            onClick={() => void handleManualWakeup()}
            className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-subtle)] px-2.5 py-1 text-[11px] text-[var(--text-secondary)] hover:bg-[var(--bg-badge-subtle)] disabled:opacity-40"
          >
            <Sparkles className="h-3 w-3" />
            立即检查邮箱
          </button>
        </div>
      </div>

      {/* Collapsible Advanced: Pure RSS / Atom Fast Sources */}
      <div className="rounded-xl border border-[var(--border-subtle)]/80 bg-[var(--bg-input)]/40">
        <button
          type="button"
          onClick={() => setRssOpen((v) => !v)}
          className="flex w-full items-center justify-between px-3.5 py-2.5 text-left text-[11px] font-medium text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
        >
          <span className="inline-flex items-center gap-1.5">
            {rssOpen ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
            <Rss className="h-3.5 w-3.5" />
            高级：直连 RSS / Atom / GitHub Releases 快速源（{rssSources.length}）
          </span>
          {rssOpen && rssSources.length > 0 && (
            <span
              role="button"
              tabIndex={0}
              onClick={(e) => {
                e.stopPropagation();
                void handleSyncFeedsOnly();
              }}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === " ") {
                  e.stopPropagation();
                  void handleSyncFeedsOnly();
                }
              }}
              className="inline-flex items-center gap-1 rounded border border-[var(--border-subtle)] px-2 py-0.5 text-[10px] text-[var(--text-secondary)] hover:bg-[var(--bg-badge-subtle)]"
            >
              <RefreshCw className="h-2.5 w-2.5" />
              拉取 RSS
            </span>
          )}
        </button>

        {rssOpen && (
          <div className="space-y-3 border-t border-[var(--border-subtle)]/70 p-3.5">
            <div className="flex flex-wrap gap-1.5">
              {(snap?.presets || []).map((preset) => (
                <button
                  key={preset.preset_id}
                  type="button"
                  onClick={() => applyPreset(preset)}
                  className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-input)] px-2 py-1 text-[11px] text-[var(--text-secondary)] hover:border-[var(--accent-primary)] hover:text-[var(--text-primary)]"
                >
                  + {preset.label}
                </button>
              ))}
            </div>

            {showRssForm && (
              <form
                onSubmit={(e) => void handleSaveRssSource(e)}
                className="space-y-2 rounded-xl border border-[var(--accent-primary)]/40/60 bg-[var(--bg-input)] p-3"
              >
                <div className="grid grid-cols-2 gap-2">
                  <input
                    value={formName}
                    onChange={(e) => setFormName(e.target.value)}
                    placeholder="名称"
                    className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                  />
                  <select
                    value={formKind}
                    onChange={(e) => setFormKind(e.target.value as FeedKind)}
                    className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                  >
                    <option value="rss">RSS / Atom</option>
                    <option value="github_releases">GitHub Releases (owner/repo)</option>
                    <option value="json_feed">JSON Feed</option>
                  </select>
                </div>
                <input
                  value={formUrl}
                  onChange={(e) => setFormUrl(e.target.value)}
                  placeholder={formPlaceholder}
                  className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                />
                <div className="flex justify-end gap-2">
                  <button
                    type="button"
                    onClick={() => setShowRssForm(false)}
                    className="px-2.5 py-1 text-xs text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                  >
                    取消
                  </button>
                  <button
                    type="submit"
                    disabled={busyAction}
                    className="rounded-lg bg-[var(--accent-primary)] px-3 py-1 text-xs font-semibold text-white hover:bg-[var(--accent-primary-hover)]"
                  >
                    保存
                  </button>
                </div>
              </form>
            )}

            {rssSources.map((src) => (
              <div
                key={src.id}
                className="flex items-center justify-between gap-2 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-input)] px-3 py-2"
              >
                <div className="min-w-0 flex-1">
                  <div className="truncate font-medium text-[var(--text-primary)]">{src.name}</div>
                  <div className="truncate text-[10px] text-[var(--text-muted)]">{src.url}</div>
                </div>
                <button
                  type="button"
                  onClick={() => void handleDeleteRssSource(src)}
                  className="rounded p-1 text-[var(--text-secondary)] hover:bg-rose-500/15 hover:text-rose-300"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            ))}

            {snap?.recent_items && snap.recent_items.length > 0 && (
              <div className="max-h-36 space-y-1 overflow-y-auto rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-input)]/60 p-2">
                {snap.recent_items.slice(0, 8).map((item) => (
                  <div key={item.id} className="flex items-center justify-between gap-2 text-[11px]">
                    <a
                      href={item.link || "#"}
                      target="_blank"
                      rel="noreferrer"
                      className="min-w-0 flex-1 truncate text-[var(--text-primary)] hover:text-[var(--text-primary)] hover:underline"
                    >
                      [{item.source_name}] {item.title}
                    </a>
                    {item.link && <ExternalLink className="h-3 w-3 shrink-0 text-[var(--text-muted)]" />}
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
