"use client";

import React, { useMemo, useState } from "react";
import {
  Bell,
  CheckCheck,
  Cloud,
  CloudFog,
  CloudLightning,
  CloudRain,
  CloudSnow,
  CloudSun,
  Globe,
  Loader2,
  Mail,
  MapPin,
  Plus,
  RefreshCw,
  Send,
  ShieldAlert,
  Sparkles,
  Sun,
} from "lucide-react";
import type { HomeDashboardData, HomeEmailSummary, WeatherSnapshot } from "@/lib/types";

interface HomeDashboardProps {
  data: HomeDashboardData | null;
  loading: boolean;
  onSyncMail: () => Promise<void>;
  onMarkAllRead: () => Promise<void>;
  onOpenPushBot: () => void;
  onAskChiefWithPrompt: (prompt: string) => void;
  onLocateWeather?: () => Promise<void>;
  onRefreshWeather?: () => Promise<void>;
  onOpenWeatherSettings?: () => void;
}

function WeatherIcon({ icon, className = "h-3.5 w-3.5" }: { icon: string; className?: string }) {
  switch (icon) {
    case "sun":
      return <Sun className={`${className} text-amber-300`} />;
    case "rain":
      return <CloudRain className={`${className} text-sky-300`} />;
    case "snow":
      return <CloudSnow className={`${className} text-cyan-200`} />;
    case "storm":
      return <CloudLightning className={`${className} text-amber-400`} />;
    case "fog":
      return <CloudFog className={`${className} text-slate-300`} />;
    case "cloud":
      return <Cloud className={`${className} text-slate-300`} />;
    default:
      return <CloudSun className={`${className} text-amber-300/90`} />;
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

export function HomeDashboard({
  data,
  loading,
  onSyncMail,
  onMarkAllRead,
  onOpenPushBot,
  onAskChiefWithPrompt,
  onLocateWeather,
  onRefreshWeather,
  onOpenWeatherSettings,
}: HomeDashboardProps) {
  const [syncing, setSyncing] = useState(false);
  const [locating, setLocating] = useState(false);
  const [refreshingWeather, setRefreshingWeather] = useState(false);
  const [weatherErr, setWeatherErr] = useState("");
  const [quickPrompt, setQuickPrompt] = useState("");

  const handleQuickAsk = (e: React.FormEvent) => {
    e.preventDefault();
    const text = quickPrompt.trim();
    if (!text) return;
    setQuickPrompt("");
    onAskChiefWithPrompt(text);
  };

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

  return (
    <div className="pa-chat-canvas flex min-h-0 flex-1 flex-col overflow-y-auto px-6 py-10">
      <div className="mx-auto flex w-full max-w-3xl flex-1 flex-col justify-center">
        {/* Top Greeting & Live Dual-City Weather Strip */}
        <div className="mb-7 text-center">
          <h1
            className="text-2xl font-semibold tracking-tight sm:text-3xl"
            style={{ color: "var(--text-heading)" }}
          >
            {greeting}，{userName === "你" ? "欢迎回来" : userName}
          </h1>
          <div className="mt-3 inline-flex flex-wrap items-center justify-center gap-2 text-xs" style={{ color: "var(--text-secondary)" }}>
            <span>{dateLabel}</span>
            <span className="text-[#334658]">·</span>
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
                    className="inline-flex items-center gap-1.5 rounded-full border border-[#22303c] bg-[#17212b]/85 px-2.5 py-0.5 text-[11px] text-[#cbe2f8] transition hover:border-[#5288c1]/60 hover:text-white"
                  >
                    {w.is_current_location && (
                      <MapPin className="h-3 w-3 shrink-0 text-[#6ab2f2]" />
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
                    className="inline-flex items-center gap-0.5 rounded-full border border-dashed border-[#2b3c4d] bg-[#17212b]/50 px-2 py-0.5 text-[11px] text-[#8ea1b5] transition hover:border-[#5288c1]/60 hover:text-white"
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
                    className="rounded-full p-1 text-[#6c7f92] transition hover:bg-white/[0.06] hover:text-white disabled:opacity-40"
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
                  className="inline-flex items-center gap-1 rounded-full border border-[#22303c] bg-[#17212b]/80 px-2.5 py-0.5 text-[11px] text-[#9ec4e6] transition hover:border-[#5288c1]/60 hover:text-white disabled:opacity-50"
                >
                  {locating ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin text-[#6ab2f2]" />
                  ) : (
                    <MapPin className="h-3.5 w-3.5 text-[#6ab2f2]" />
                  )}
                  {locating ? "定位中..." : "定位获取天气"}
                </button>
                {onOpenWeatherSettings && (
                  <button
                    type="button"
                    onClick={onOpenWeatherSettings}
                    className="inline-flex items-center gap-1 rounded-full border border-[#22303c] bg-[#17212b]/60 px-2.5 py-0.5 text-[11px] text-[#8ea1b5] transition hover:border-[#5288c1]/60 hover:text-white"
                  >
                    <CloudSun className="h-3 w-3 text-amber-300/80" />
                    手动选城市
                  </button>
                )}
              </div>
            )}
            {data?.browser && (
              <span
                className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] ${
                  data.browser.connected
                    ? "border-emerald-500/25 bg-emerald-500/10 text-emerald-300"
                    : "border-[#22303c] bg-[#17212b]/80 text-[#6c7f92]"
                }`}
              >
                <Globe className="h-3 w-3" />
                {data.browser.display_name}
                {data.browser.connected ? " 已就绪" : " 未连接"}
              </span>
            )}
          </div>
          {primaryAdvice && (
            <p className="mt-2 text-xs text-[#9ec4e6]/90">{primaryAdvice}</p>
          )}
          {weatherErr && (
            <p className="mt-2 text-xs text-amber-300/90">
              {weatherErr}
              {onOpenWeatherSettings && (
                <button
                  type="button"
                  onClick={onOpenWeatherSettings}
                  className="ml-2 underline hover:text-white"
                >
                  手动添加城市
                </button>
              )}
            </p>
          )}
        </div>

        {/* Quick-Start Floating Input */}
        <form onSubmit={handleQuickAsk} className="mb-6">
          <div className="pa-composer-card flex items-center gap-2 rounded-2xl px-4 py-2.5">
            <Sparkles className="h-4 w-4 shrink-0 text-sky-400" />
            <input
              type="text"
              value={quickPrompt}
              onChange={(e) => setQuickPrompt(e.target.value)}
              placeholder="直接问 Piro Bot 任何事，或交代一项后台任务（按 Enter 进入对话）..."
              className="flex-1 bg-transparent text-[14.5px] outline-none"
              style={{ color: "var(--text-primary)" }}
            />
            <button
              type="submit"
              disabled={!quickPrompt.trim()}
              className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[#2563eb] text-white transition hover:bg-[#1d4ed8] disabled:opacity-35"
              title="发送并进入对话"
            >
              <Send className="h-4 w-4" />
            </button>
          </div>
        </form>

        {/* Two Restrained Quick-Check Cards: Mailbox + Push Notifications */}
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          {/* Quick Mail Card */}
          <section className="flex flex-col rounded-2xl border border-[#22303c] bg-[#17212b]/85 p-4 shadow-lg">
            <div className="mb-3 flex items-center justify-between">
              <div className="flex items-center gap-2 text-sm font-semibold text-white">
                <Mail className="h-4 w-4 text-[#6ab2f2]" />
                <span>邮箱快览</span>
              </div>
              <button
                type="button"
                onClick={() => void handleSync()}
                disabled={syncing || loading}
                className="inline-flex items-center gap-1 rounded-lg border border-[#22303c] bg-[#0e1621] px-2.5 py-1 text-[11px] text-[#8ea1b5] transition hover:border-[#5288c1]/60 hover:text-white disabled:opacity-40"
              >
                <RefreshCw className={`h-3 w-3 ${syncing ? "animate-spin" : ""}`} />
                {syncing ? "同步中" : "同步"}
              </button>
            </div>

            {loading && !data ? (
              <div className="space-y-2 py-4">
                <div className="h-10 animate-pulse rounded-xl bg-[#0e1621]/70" />
                <div className="h-10 animate-pulse rounded-xl bg-[#0e1621]/70" />
              </div>
            ) : !data?.mail_configured ? (
              <div className="flex flex-1 flex-col items-center justify-center py-6 text-center text-xs text-[#6c7f92]">
                <p>尚未接入独立邮箱</p>
                <button
                  type="button"
                  onClick={() => onAskChiefWithPrompt("帮我配置一下我的独立邮箱账号。")}
                  className="mt-2 text-[#6ab2f2] hover:underline"
                >
                  让总管家帮你接入 →
                </button>
              </div>
            ) : (data.recent_emails || []).length === 0 ? (
              <div className="py-6 text-center text-xs text-[#6c7f92]">
                收件箱暂无邮件，点击右上角「同步」拉取最新邮件
              </div>
            ) : (
              <div className="space-y-1.5">
                {data.recent_emails.slice(0, 4).map((em) => (
                  <button
                    key={em.id}
                    type="button"
                    onClick={() => handleEmailClick(em)}
                    className="block w-full rounded-xl border border-transparent bg-[#0e1621]/65 px-3 py-2 text-left transition hover:border-[#5288c1]/40 hover:bg-[#121e2b]"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate text-xs font-medium text-slate-100">
                        {em.subject || "(无主题)"}
                      </span>
                      <span className="shrink-0 text-[10.5px] text-[#6c7f92]">
                        {formatShortDate(em.received_at)}
                      </span>
                    </div>
                    <div className="mt-0.5 truncate text-[11px] text-[#8ea1b5]">
                      {em.from}
                      {em.snippet ? ` · ${em.snippet}` : ""}
                    </div>
                  </button>
                ))}
              </div>
            )}
          </section>

          {/* Quick Push & Notifications Card */}
          <section className="flex flex-col rounded-2xl border border-[#22303c] bg-[#17212b]/85 p-4 shadow-lg">
            <div className="mb-3 flex items-center justify-between">
              <div className="flex items-center gap-2 text-sm font-semibold text-white">
                <Bell className="h-4 w-4 text-emerald-400" />
                <span>消息推送</span>
                {(data?.unread_notifications || 0) > 0 && (
                  <span className="rounded-full bg-[#5288c1] px-1.5 py-0.5 text-[10px] font-bold text-white">
                    {data?.unread_notifications}
                  </span>
                )}
              </div>
              <div className="flex items-center gap-2">
                {unreadNotifs.length > 0 && (
                  <button
                    type="button"
                    onClick={() => void onMarkAllRead()}
                    className="inline-flex items-center gap-1 text-[11px] text-[#6ab2f2] hover:underline"
                  >
                    <CheckCheck className="h-3 w-3" />
                    已读
                  </button>
                )}
                <button
                  type="button"
                  onClick={onOpenPushBot}
                  className="rounded-lg border border-[#22303c] bg-[#0e1621] px-2.5 py-1 text-[11px] text-[#8ea1b5] transition hover:border-[#5288c1]/60 hover:text-white"
                >
                  在总管家中查看
                </button>
              </div>
            </div>

            {(data?.pending_approvals || 0) > 0 && (
              <div className="mb-2 flex items-center gap-2 rounded-xl border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
                <ShieldAlert className="h-4 w-4 shrink-0" />
                <span>当前有 {data?.pending_approvals} 项待审批操作</span>
              </div>
            )}

            {loading && !data ? (
              <div className="space-y-2 py-4">
                <div className="h-10 animate-pulse rounded-xl bg-[#0e1621]/70" />
                <div className="h-10 animate-pulse rounded-xl bg-[#0e1621]/70" />
              </div>
            ) : (data?.notifications || []).length === 0 ? (
              <div className="flex flex-1 flex-col items-center justify-center py-6 text-center text-xs text-[#6c7f92]">
                <Sparkles className="mb-1.5 h-4 w-4 text-[#5288c1]/70" />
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
                        ? "border-transparent bg-[#0e1621]/50 text-slate-400 hover:bg-[#121e2b]"
                        : "border-[#5288c1]/35 bg-[#182533] text-slate-100 hover:border-[#5288c1]/70"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate text-xs font-medium">{n.title}</span>
                      <span className="shrink-0 text-[10.5px] text-[#6c7f92]">
                        {formatShortDate(n.created_at)}
                      </span>
                    </div>
                    {n.body && (
                      <div className="mt-0.5 line-clamp-1 text-[11px] text-[#8ea1b5]">{n.body}</div>
                    )}
                  </button>
                ))}
              </div>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}
