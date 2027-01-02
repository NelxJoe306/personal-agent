"use client";

import React, { useEffect, useMemo, useState } from "react";
import {
  ArrowRight,
  Bell,
  CheckCheck,
  Cloud,
  CloudFog,
  CloudLightning,
  CloudRain,
  CloudSnow,
  CloudSun,
  Cpu,
  Globe,
  Loader2,
  Mail,
  MapPin,
  Mic,
  Plus,
  RefreshCw,
  Send,
  ShieldAlert,
  Sparkles,
  Sun,
} from "lucide-react";
import type {
  BackgroundTaskSummary,
  ConnectionInfo,
  HomeDashboardData,
  HomeEmailSummary,
  WeatherSnapshot,
  WorkerActivityItem,
} from "@/lib/types";
import { MAX_RECORD_SECONDS, useVoiceRecorder } from "@/lib/useVoiceRecorder";
import { formatRecordDuration } from "@/lib/voiceRecorder";

interface HomeDashboardProps {
  conn?: ConnectionInfo | null;
  data: HomeDashboardData | null;
  loading: boolean;
  tasks?: BackgroundTaskSummary[];
  sessionWorkers?: WorkerActivityItem[];
  hasCustomTitleBar?: boolean;
  onSyncMail: () => Promise<void>;
  onMarkAllRead: () => Promise<void>;
  onOpenPushBot: () => void;
  onOpenTasks?: () => void;
  onOpenCommandPalette?: () => void;
  voiceReady?: boolean;
  onOpenVoiceSettings?: () => void;
  onVoiceToast?: (tone: "info" | "success" | "warning" | "error", text: string) => void;
  onAskChiefWithPrompt: (prompt: string) => void;
  onQuickSendToChief?: (prompt: string) => Promise<void>;
  onLocateWeather?: () => Promise<void>;
  onRefreshWeather?: () => Promise<void>;
  onOpenWeatherSettings?: () => void;
}

function WeatherIcon({ icon, className = "h-3.5 w-3.5" }: { icon: string; className?: string }) {
  switch (icon) {
    case "sun":
      return <Sun className={`${className} text-amber-500`} />;
    case "rain":
      return <CloudRain className={`${className} text-sky-500`} />;
    case "snow":
      return <CloudSnow className={`${className} text-cyan-500`} />;
    case "storm":
      return <CloudLightning className={`${className} text-amber-500`} />;
    case "fog":
      return <CloudFog className={`${className} text-[var(--text-muted)]`} />;
    case "cloud":
      return <Cloud className={`${className} text-[var(--text-muted)]`} />;
    default:
      return <CloudSun className={`${className} text-amber-500`} />;
  }
}

function formatWeatherPillText(w: WeatherSnapshot): string {
  if (w.error || w.temperature_c === null) {
    return `${w.city} · 暂无数据`;
  }
  const cur = `${Math.round(w.temperature_c)}°C`;
  const range =
    w.temp_min_c !== null && w.temp_max_c !== null
      ? ` ${Math.round(w.temp_min_c)}°~${Math.round(w.temp_max_c)}°`
      : "";
  return `${w.city} ${w.condition} ${cur}${range}`;
}

function getTimeGreeting(hour: number): string {
  if (hour >= 5 && hour < 9) return "早上好";
  if (hour >= 9 && hour < 12) return "上午好";
  if (hour >= 12 && hour < 14) return "中午好";
  if (hour >= 14 && hour < 18) return "下午好";
  if (hour >= 18 && hour < 23) return "晚上好";
  return "夜深了";
}

function formatShortDate(raw: string): string {
  if (!raw) return "";
  try {
    const d = new Date(raw);
    if (Number.isNaN(d.getTime())) return raw.slice(0, 16);
    const now = new Date();
    const sameDay =
      d.getFullYear() === now.getFullYear() &&
      d.getMonth() === now.getMonth() &&
      d.getDate() === now.getDate();
    if (sameDay) {
      return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    }
    return `${d.getMonth() + 1}/${d.getDate()}`;
  } catch {
    return "";
  }
}

const TASK_STATUS_LABEL: Record<string, { label: string; cls: string }> = {
  pending: { label: "排队中", cls: "bg-[var(--bg-badge-subtle)] text-[var(--text-secondary)]" },
  planning_done: { label: "待执行", cls: "bg-[var(--accent-soft)] text-[var(--accent-text)]" },
  running: { label: "执行中", cls: "bg-[var(--accent-soft)] text-[var(--accent-text)]" },
  verifying: { label: "验收中", cls: "bg-indigo-500/15 text-indigo-600 dark:text-indigo-200" },
  needs_human: { label: "待介入", cls: "bg-amber-500/15 text-amber-700 dark:text-amber-200" },
  done: { label: "已完成", cls: "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300" },
  rejected: { label: "已拒绝", cls: "bg-rose-500/15 text-rose-600 dark:text-rose-300" },
};

export function HomeDashboard({
  conn = null,
  data,
  loading,
  tasks = [],
  sessionWorkers = [],
  hasCustomTitleBar = false,
  onSyncMail,
  onMarkAllRead,
  onOpenPushBot,
  onOpenTasks,
  onOpenCommandPalette,
  voiceReady,
  onOpenVoiceSettings,
  onVoiceToast,
  onAskChiefWithPrompt,
  onQuickSendToChief,
  onLocateWeather,
  onRefreshWeather,
  onOpenWeatherSettings,
}: HomeDashboardProps) {
  const [syncing, setSyncing] = useState(false);
  const [locating, setLocating] = useState(false);
  const [refreshingWeather, setRefreshingWeather] = useState(false);
  const [weatherErr, setWeatherErr] = useState("");
  const [quickPrompt, setQuickPrompt] = useState("");
  const [sendingQuick, setSendingQuick] = useState(false);

  const homeVoice = useVoiceRecorder({
    conn,
    onResult: (res) => {
      const clean = (res.text || "").trim();
      if (!clean) {
        onVoiceToast?.("warning", "未识别到有效语音内容。");
        return;
      }
      if (res.post_action === "send" && onQuickSendToChief) {
        onVoiceToast?.("success", res.polished ? "已润色并发送给总管家" : "已发送给总管家");
        void onQuickSendToChief(clean);
        return;
      }
      setQuickPrompt((prev) => (prev.trim() ? `${prev} ${clean}` : clean));
      onVoiceToast?.("info", res.polished ? "已完成语音转写与润色" : "已完成语音转写");
    },
    onNotConfigured: () => {
      onVoiceToast?.("info", "请先在「设置 -> 语音输入」开启语音转写。");
      onOpenVoiceSettings?.();
    },
    onError: (msg) => onVoiceToast?.("error", msg),
  });

  useEffect(() => {
    if (homeVoice.state !== "recording") return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        homeVoice.cancel();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [homeVoice]);

  const { greeting, dateLabel } = useMemo(() => {
    const now = new Date();
    const g = getTimeGreeting(now.getHours());
    const d = now.toLocaleDateString("zh-CN", {
      month: "long",
      day: "numeric",
      weekday: "long",
    });
    return { greeting: g, dateLabel: d };
  }, []);

  const userName = data?.user_profile?.name || "你";
  const unreadNotifs = (data?.notifications || []).filter((n) => !n.read_at);
  const weatherList = (data?.weather || []).slice(0, 2);
  const primaryAdvice =
    weatherList.find((w) => !w.error && w.advice && w.advice !== "体感舒适")?.advice || "";

  const activeTaskCount = tasks.filter((t) =>
    ["pending", "planning_done", "running", "verifying"].includes(t.status)
  ).length;
  const needsHumanCount = tasks.filter((t) => t.status === "needs_human").length;
  const doneTaskCount = tasks.filter((t) => t.status === "done").length;
  const runningWorkers = sessionWorkers.filter(
    (w) => w.status === "running" || w.status === "rework"
  ).length;

  const highlightTasks = useMemo(() => {
    const priority = (s: string) => {
      if (s === "needs_human") return 0;
      if (s === "running" || s === "verifying") return 1;
      if (s === "pending" || s === "planning_done") return 2;
      return 3;
    };
    return [...tasks].sort((a, b) => priority(a.status) - priority(b.status)).slice(0, 2);
  }, [tasks]);

  const handleLocate = async () => {
    if (!onLocateWeather || locating) return;
    setLocating(true);
    setWeatherErr("");
    try {
      await onLocateWeather();
    } catch (err) {
      setWeatherErr(err instanceof Error ? err.message : "定位失败，请手动添加城市");
    } finally {
      setLocating(false);
    }
  };

  const handleRefreshWeather = async () => {
    if (!onRefreshWeather || refreshingWeather) return;
    setRefreshingWeather(true);
    setWeatherErr("");
    try {
      await onRefreshWeather();
    } catch {
      // ignore transient error
    } finally {
      setRefreshingWeather(false);
    }
  };

  const handleSync = async () => {
    if (syncing) return;
    setSyncing(true);
    try {
      await onSyncMail();
    } finally {
      setSyncing(false);
    }
  };

  const handleEmailClick = (email: HomeEmailSummary) => {
    onAskChiefWithPrompt(
      `帮我查看并总结这封邮件（发件人：${email.from}，主题：${email.subject}），看看是否需要回复或跟进。`
    );
  };

  const handleQuickSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const text = quickPrompt.trim();
    if (!text || sendingQuick) return;
    setSendingQuick(true);
    setQuickPrompt("");
    try {
      if (onQuickSendToChief) {
        await onQuickSendToChief(text);
      } else {
        onAskChiefWithPrompt(text);
      }
    } finally {
      setSendingQuick(false);
    }
  };

  return (
    <div className="pa-chat-canvas relative flex min-h-0 flex-1 flex-col overflow-y-auto">
      {/* Top Frameless Window Drag Strip */}
      <div
        className={`pa-drag-region shrink-0 ${hasCustomTitleBar ? "h-10" : "h-4"}`}
        aria-hidden="true"
      />

      <div className="mx-auto flex w-full max-w-3xl flex-1 flex-col justify-center px-6 pb-10 pt-2">
        {/* Greeting & Live Status Strip */}
        <div className="mb-7 text-center">
          <h1 className="text-2xl font-semibold tracking-tight text-[var(--text-primary)] sm:text-3xl">
            {greeting}，{userName === "你" ? "欢迎回来" : userName}
          </h1>
          <div className="mt-3 inline-flex flex-wrap items-center justify-center gap-2 text-xs text-[var(--text-secondary)]">
            <span>{dateLabel}</span>
            <span className="opacity-35">·</span>
            {weatherList.length > 0 ? (
              <>
                {weatherList.map((w) => (
                  <button
                    key={`${w.city}-${w.latitude}-${w.longitude}`}
                    type="button"
                    onClick={onOpenWeatherSettings}
                    title={[
                      w.advice,
                      w.apparent_c !== null ? `体感 ${Math.round(w.apparent_c)}°C` : "",
                      w.humidity !== null ? `湿度 ${w.humidity}%` : "",
                      w.precip_prob !== null ? `降水概率 ${w.precip_prob}%` : "",
                      "点击管理天气城市（最多 2 个）",
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                    className="inline-flex items-center gap-1.5 rounded-full border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-0.5 text-[11px] text-[var(--text-primary)] shadow-sm transition hover:border-[var(--accent-primary)]/50"
                  >
                    {w.is_current_location && (
                      <MapPin className="h-3 w-3 shrink-0 text-[var(--accent-text)]" />
                    )}
                    <WeatherIcon icon={w.icon} className="h-3.5 w-3.5 shrink-0" />
                    <span>{formatWeatherPillText(w)}</span>
                  </button>
                ))}
                {weatherList.length < 2 && onOpenWeatherSettings && (
                  <button
                    type="button"
                    onClick={onOpenWeatherSettings}
                    title="添加第 2 个关注城市"
                    className="inline-flex items-center gap-0.5 rounded-full border border-dashed border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 text-[11px] text-[var(--text-secondary)] transition hover:border-[var(--accent-primary)]/60 hover:text-[var(--text-primary)]"
                  >
                    <Plus className="h-3 w-3" />
                    第2城
                  </button>
                )}
                {onRefreshWeather && (
                  <button
                    type="button"
                    onClick={() => void handleRefreshWeather()}
                    disabled={refreshingWeather}
                    title="刷新天气"
                    className="rounded-full p-1 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)] disabled:opacity-40"
                  >
                    <RefreshCw className={`h-3 w-3 ${refreshingWeather ? "animate-spin" : ""}`} />
                  </button>
                )}
              </>
            ) : (
              <div className="inline-flex items-center gap-1.5">
                <button
                  type="button"
                  disabled={locating}
                  onClick={() => void handleLocate()}
                  className="inline-flex items-center gap-1 rounded-full border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-0.5 text-[11px] text-[var(--text-secondary)] transition hover:border-[var(--accent-primary)]/60 hover:text-[var(--text-primary)] disabled:opacity-50"
                >
                  {locating ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent-text)]" />
                  ) : (
                    <MapPin className="h-3.5 w-3.5 text-[var(--accent-text)]" />
                  )}
                  {locating ? "定位中..." : "定位获取天气"}
                </button>
                {onOpenWeatherSettings && (
                  <button
                    type="button"
                    onClick={onOpenWeatherSettings}
                    className="inline-flex items-center gap-1 rounded-full border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-0.5 text-[11px] text-[var(--text-muted)] transition hover:border-[var(--accent-primary)]/60 hover:text-[var(--text-primary)]"
                  >
                    <CloudSun className="h-3 w-3 text-amber-500" />
                    手动选城市
                  </button>
                )}
              </div>
            )}
            {data?.browser && (
              <span
                className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] ${
                  data.browser.connected
                    ? "border-emerald-500/25 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                    : "border-[var(--border-subtle)] bg-[var(--bg-surface)] text-[var(--text-muted)]"
                }`}
              >
                <Globe className="h-3 w-3" />
                {data.browser.display_name}
                {data.browser.connected ? " 已就绪" : " 未连接"}
              </span>
            )}
          </div>
          {primaryAdvice && (
            <p className="mt-2 text-xs text-[var(--accent-text)]">{primaryAdvice}</p>
          )}
          {weatherErr && (
            <p className="mt-2 text-xs text-amber-600 dark:text-amber-300">
              {weatherErr}
              {onOpenWeatherSettings && (
                <button
                  type="button"
                  onClick={onOpenWeatherSettings}
                  className="ml-2 underline hover:text-[var(--text-primary)]"
                >
                  手动添加城市
                </button>
              )}
            </p>
          )}
        </div>

        {/* Quick Ask Input Box */}
        {homeVoice.state !== "idle" && (
          <div className="mb-2 flex items-center justify-between gap-3 rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface-elevated)] px-3.5 py-2 text-xs shadow-[var(--shadow-card)]">
            {homeVoice.state === "recording" ? (
              <>
                <div className="flex min-w-0 items-center gap-2.5">
                  <span className="h-2.5 w-2.5 shrink-0 animate-pulse rounded-full bg-rose-500" />
                  <div className="flex h-4 items-center gap-0.5" aria-hidden="true">
                    {homeVoice.levels.map((lv, idx) => (
                      <span
                        key={idx}
                        className="w-1 rounded-full bg-[var(--accent-primary)] transition-[height] duration-75"
                        style={{ height: `${Math.round(4 + lv * 12)}px` }}
                      />
                    ))}
                  </div>
                  <span className="font-medium text-[var(--text-primary)]">正在录音…</span>
                  <span className="font-mono text-[11px] text-[var(--text-muted)]">
                    {formatRecordDuration(homeVoice.elapsedSec)} / {formatRecordDuration(MAX_RECORD_SECONDS)}
                  </span>
                </div>
                <div className="flex shrink-0 items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => homeVoice.cancel()}
                    className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-input)] px-2.5 py-1 text-[11px] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                  >
                    取消 (Esc)
                  </button>
                  <button
                    type="button"
                    onClick={() => void homeVoice.stop()}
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
        <form
          onSubmit={(e) => void handleQuickSubmit(e)}
          className="mb-6 flex items-center gap-2 rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-2 pl-4 shadow-[var(--shadow-card)] transition focus-within:border-[var(--accent-primary)] focus-within:ring-2 focus-within:ring-[var(--accent-soft)]"
        >
          <Sparkles className="h-4 w-4 shrink-0 text-[var(--accent-text)]" />
          <input
            value={quickPrompt}
            onChange={(e) => setQuickPrompt(e.target.value)}
            placeholder="直接问总管家点什么… (Enter 立即发送)"
            className="min-w-0 flex-1 bg-transparent py-1 text-sm text-[var(--text-primary)] placeholder-[var(--text-muted)] outline-none"
          />
          {onOpenCommandPalette && (
            <button
              type="button"
              onClick={onOpenCommandPalette}
              className="hidden shrink-0 items-center gap-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-input)] px-2 py-1 font-mono text-[10.5px] text-[var(--text-muted)] transition hover:text-[var(--text-primary)] sm:inline-flex"
              title="打开全局命令面板"
            >
              Ctrl+K
            </button>
          )}
          {conn && (
            <button
              type="button"
              disabled={homeVoice.state === "transcribing"}
              onClick={() => {
                if (voiceReady === false && homeVoice.state === "idle") {
                  onVoiceToast?.("info", "请先配置语音 API（可一键复用已有模型 Key）。");
                  onOpenVoiceSettings?.();
                  return;
                }
                homeVoice.toggle();
              }}
              className={`relative flex h-8 w-8 shrink-0 items-center justify-center rounded-xl transition disabled:opacity-40 ${
                homeVoice.state === "recording"
                  ? "animate-pulse bg-rose-500 text-white"
                  : "text-[var(--text-muted)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
              }`}
              title={
                homeVoice.state === "recording"
                  ? "点击完成并转写"
                  : voiceReady === false
                    ? "语音提问（未配置 · 点击跳转语音 API 设置）"
                    : "语音提问"
              }
            >
              {homeVoice.state === "transcribing" ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Mic className="h-3.5 w-3.5" />
              )}
              {voiceReady === false && homeVoice.state === "idle" && (
                <span
                  className="absolute right-1 top-1 h-2 w-2 rounded-full bg-amber-500 ring-2 ring-[var(--bg-surface)]"
                  aria-hidden="true"
                />
              )}
            </button>
          )}
          <button
            type="submit"
            disabled={!quickPrompt.trim() || sendingQuick}
            className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[var(--accent-primary)] text-white transition hover:bg-[var(--accent-primary-hover)] disabled:opacity-35"
            title="发送给总管家"
          >
            {sendingQuick ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Send className="h-3.5 w-3.5" />
            )}
          </button>
        </form>

        {/* Row 1: Mailbox + Push Notifications */}
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          {/* Quick Mail Card */}
          <section className="flex flex-col rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4 shadow-[var(--shadow-card)]">
            <div className="mb-3 flex items-center justify-between">
              <div className="flex items-center gap-2 text-sm font-semibold text-[var(--text-primary)]">
                <Mail className="h-4 w-4 text-[var(--accent-text)]" />
                <span>邮箱快览</span>
              </div>
              <button
                type="button"
                onClick={() => void handleSync()}
                disabled={syncing || loading}
                className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-input)] px-2.5 py-1 text-[11px] text-[var(--text-secondary)] transition hover:border-[var(--border-strong)] hover:text-[var(--text-primary)] disabled:opacity-40"
              >
                <RefreshCw className={`h-3 w-3 ${syncing ? "animate-spin" : ""}`} />
                {syncing ? "同步中" : "同步"}
              </button>
            </div>

            {loading && !data ? (
              <div className="space-y-2 py-4">
                <div className="h-10 animate-pulse rounded-xl bg-[var(--bg-input)]" />
                <div className="h-10 animate-pulse rounded-xl bg-[var(--bg-input)]" />
              </div>
            ) : !data?.mail_configured ? (
              <div className="flex flex-1 flex-col items-center justify-center py-6 text-center text-xs text-[var(--text-muted)]">
                <p>尚未接入独立邮箱</p>
                <button
                  type="button"
                  onClick={() => onAskChiefWithPrompt("帮我配置一下我的独立邮箱账号。")}
                  className="mt-2 font-medium text-[var(--accent-text)] hover:underline"
                >
                  让总管家帮你接入 →
                </button>
              </div>
            ) : (data.recent_emails || []).length === 0 ? (
              <div className="py-6 text-center text-xs text-[var(--text-muted)]">
                收件箱暂无邮件，点击右上角「同步」拉取最新邮件
              </div>
            ) : (
              <div className="space-y-1.5">
                {data.recent_emails.slice(0, 4).map((em) => (
                  <button
                    key={em.id}
                    type="button"
                    onClick={() => handleEmailClick(em)}
                    className="block w-full rounded-xl border border-transparent bg-[var(--bg-input)] px-3 py-2 text-left transition hover:border-[var(--accent-primary)]/40 hover:bg-[var(--bg-surface-hover)]"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate text-xs font-medium text-[var(--text-primary)]">
                        {em.subject || "(无主题)"}
                      </span>
                      <span className="shrink-0 text-[10.5px] text-[var(--text-muted)]">
                        {formatShortDate(em.received_at)}
                      </span>
                    </div>
                    <div className="mt-0.5 truncate text-[11px] text-[var(--text-secondary)]">
                      {em.from}
                      {em.snippet ? ` · ${em.snippet}` : ""}
                    </div>
                  </button>
                ))}
              </div>
            )}
          </section>

          {/* Quick Push & Notifications Card */}
          <section className="flex flex-col rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4 shadow-[var(--shadow-card)]">
            <div className="mb-3 flex items-center justify-between">
              <div className="flex items-center gap-2 text-sm font-semibold text-[var(--text-primary)]">
                <Bell className="h-4 w-4 text-emerald-500" />
                <span>消息推送</span>
                {(data?.unread_notifications || 0) > 0 && (
                  <span className="rounded-full bg-[var(--accent-primary)] px-1.5 py-0.5 text-[10px] font-bold text-white">
                    {data?.unread_notifications}
                  </span>
                )}
              </div>
              <div className="flex items-center gap-2">
                {unreadNotifs.length > 0 && (
                  <button
                    type="button"
                    onClick={() => void onMarkAllRead()}
                    className="inline-flex items-center gap-1 text-[11px] text-[var(--accent-text)] hover:underline"
                  >
                    <CheckCheck className="h-3 w-3" />
                    已读
                  </button>
                )}
                <button
                  type="button"
                  onClick={onOpenPushBot}
                  className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-input)] px-2.5 py-1 text-[11px] text-[var(--text-secondary)] transition hover:border-[var(--border-strong)] hover:text-[var(--text-primary)]"
                >
                  去对话查看
                </button>
              </div>
            </div>

            {(data?.pending_approvals || 0) > 0 && (
              <div className="mb-2 flex items-center gap-2 rounded-xl border border-amber-500/35 bg-amber-500/12 px-3 py-2 text-xs text-amber-700 dark:text-amber-200">
                <ShieldAlert className="h-4 w-4 shrink-0" />
                <span>当前有 {data?.pending_approvals} 项待审批操作</span>
              </div>
            )}

            {loading && !data ? (
              <div className="space-y-2 py-4">
                <div className="h-10 animate-pulse rounded-xl bg-[var(--bg-input)]" />
                <div className="h-10 animate-pulse rounded-xl bg-[var(--bg-input)]" />
              </div>
            ) : (data?.notifications || []).length === 0 ? (
              <div className="flex flex-1 flex-col items-center justify-center py-6 text-center text-xs text-[var(--text-muted)]">
                <Sparkles className="mb-1.5 h-4 w-4 text-[var(--accent-text)] opacity-70" />
                <span>一切安静，暂无未读消息推送</span>
              </div>
            ) : (
              <div className="space-y-1.5">
                {data!.notifications.slice(0, 4).map((n) => (
                  <button
                    key={n.id}
                    type="button"
                    onClick={onOpenPushBot}
                    className={`block w-full rounded-xl border px-3 py-2 text-left transition ${
                      n.read_at
                        ? "border-transparent bg-[var(--bg-input)] text-[var(--text-muted)] hover:bg-[var(--bg-surface-hover)]"
                        : "border-[var(--accent-primary)]/35 bg-[var(--accent-soft)]/55 text-[var(--text-primary)] hover:border-[var(--accent-primary)]/60"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate text-xs font-medium">{n.title}</span>
                      <span className="shrink-0 text-[10.5px] text-[var(--text-muted)]">
                        {formatShortDate(n.created_at)}
                      </span>
                    </div>
                    {n.body && (
                      <div className="mt-0.5 line-clamp-1 text-[11px] text-[var(--text-secondary)]">
                        {n.body}
                      </div>
                    )}
                  </button>
                ))}
              </div>
            )}
          </section>
        </div>

        {/* Row 2: Background Tasks & Worker Overview */}
        <section className="mt-4 rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4 shadow-[var(--shadow-card)]">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 text-sm font-semibold text-[var(--text-primary)]">
              <Cpu className="h-4 w-4 text-[var(--accent-text)]" />
              <span>后台任务与 Worker 概览</span>
            </div>
            <div className="flex items-center gap-3 text-[11px]">
              <span className="text-[var(--text-secondary)]">
                运行中{" "}
                <strong className="font-mono text-[var(--text-primary)]">
                  {activeTaskCount + runningWorkers}
                </strong>
              </span>
              <span className={needsHumanCount > 0 ? "text-amber-600 dark:text-amber-300" : "text-[var(--text-secondary)]"}>
                待介入 <strong className="font-mono">{needsHumanCount}</strong>
              </span>
              <span className="text-[var(--text-secondary)]">
                已完成 <strong className="font-mono text-[var(--text-primary)]">{doneTaskCount}</strong>
              </span>
              {onOpenTasks && (
                <button
                  type="button"
                  onClick={onOpenTasks}
                  className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-input)] px-2.5 py-1 text-[11px] font-medium text-[var(--accent-text)] transition hover:border-[var(--accent-primary)]/50 hover:bg-[var(--bg-surface-hover)]"
                >
                  <span>查看全部任务</span>
                  <ArrowRight className="h-3 w-3" />
                </button>
              )}
            </div>
          </div>

          {highlightTasks.length > 0 && (
            <div className="mt-3 grid grid-cols-1 gap-2 sm:grid-cols-2">
              {highlightTasks.map((t) => {
                const badge = TASK_STATUS_LABEL[t.status] || {
                  label: t.status,
                  cls: "bg-[var(--bg-badge-subtle)] text-[var(--text-secondary)]",
                };
                return (
                  <button
                    key={t.task_id}
                    type="button"
                    onClick={onOpenTasks}
                    className="flex items-center justify-between gap-2 rounded-xl border border-transparent bg-[var(--bg-input)] px-3 py-2 text-left transition hover:border-[var(--accent-primary)]/40 hover:bg-[var(--bg-surface-hover)]"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-xs font-medium text-[var(--text-primary)]">
                        {t.title}
                      </div>
                      <div className="truncate font-mono text-[10.5px] text-[var(--text-muted)]">
                        {t.task_id}
                      </div>
                    </div>
                    <span className={`shrink-0 rounded-md px-1.5 py-0.5 text-[10px] font-medium ${badge.cls}`}>
                      {badge.label}
                    </span>
                  </button>
                );
              })}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
