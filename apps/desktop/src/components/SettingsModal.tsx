"use client";

import React, { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Camera,
  Check,
  CheckCircle2,
  CloudSun,
  FolderOpen,
  Loader2,
  MapPin,
  Mic,
  Monitor,
  Moon,
  Palette,
  Plug,
  Plus,
  RefreshCw,
  Rss,
  Shield,
  Sparkles,
  Sun,
  Trash2,
  User,
  X,
  Zap,
} from "lucide-react";
import {
  deleteModelProfile,
  fetchModelCatalog,
  fetchWeather,
  testModelConnection,
  updateWeatherCities,
  upsertModelProfile,
} from "@/lib/api";
import { fileToBase64 } from "@/lib/files";
import { requestDeviceLocation } from "@/lib/location";
import { MODEL_PRESETS, suggestProfileName, type ModelProviderPreset } from "@/lib/modelPresets";
import { PERMISSION_MODES_INFO } from "@/lib/permissionModes";
import type { DesktopPreferences, FontScale, ThemePreference } from "@/lib/preferences";
import type {
  AppSystemSettings,
  ConnectionInfo,
  ModelConnectionTestResult,
  ModelsResponse,
  ServerStatus,
  UserProfile,
  VoiceConfigResponse,
  WeatherCityConfig,
  WeatherSnapshot,
} from "@/lib/types";
import { BOT_AVATAR_COLORS, UserAvatar } from "./BotAvatar";
import { FeedsSettingsTab } from "./FeedsSettingsTab";
import { McpSettingsTab } from "./McpSettingsTab";
import { VoiceSettingsTab } from "./VoiceSettingsTab";

export type SettingsTabId = "models" | "voice" | "appearance" | "mcp" | "feeds" | "profile";

interface SettingsModalProps {
  open: boolean;
  initialTab?: SettingsTabId;
  conn: ConnectionInfo;
  status: ServerStatus | null;
  models: ModelsResponse | null;
  userProfile: UserProfile;
  preferences: DesktopPreferences;
  currentWorkspace?: string;
  canSwitchWorkspace?: boolean;
  switchingWorkspace?: boolean;
  busy: boolean;
  onClose: () => void;
  onOpenOnboarding?: () => void;
  onPickAndSwitchWorkspace?: () => Promise<void>;
  onUpdatePreferences: (patch: Partial<DesktopPreferences>) => void;
  onModeChange: (mode: "default" | "strict" | "plan" | "turbo") => Promise<void>;
  onAllowFakeIpChange: (enabled: boolean) => Promise<void>;
  onSelectModel: (profile: string, model?: string, thinking?: string) => Promise<void>;
  onRefreshModels: () => Promise<void>;
  onUpdateUserProfile: (updates: Partial<UserProfile>) => Promise<void>;
  onUploadUserAvatar: (base64: string) => Promise<void>;
  onWeatherUpdated?: () => Promise<void>;
  onVoiceConfigChanged?: (res: VoiceConfigResponse) => void;
}

const NAV_ITEMS: Array<{ id: SettingsTabId; label: string; icon: React.ReactNode }> = [
  { id: "models", label: "模型与权限", icon: <Sparkles className="h-4 w-4" /> },
  { id: "voice", label: "语音输入", icon: <Mic className="h-4 w-4" /> },
  { id: "appearance", label: "常规与外观", icon: <Palette className="h-4 w-4" /> },
  { id: "mcp", label: "MCP / 连接器", icon: <Plug className="h-4 w-4" /> },
  { id: "feeds", label: "信息源 / 简报", icon: <Rss className="h-4 w-4" /> },
  { id: "profile", label: "个人资料与天气", icon: <User className="h-4 w-4" /> },
];

const SHORTCUTS: Array<{ keys: string; desc: string }> = [
  { keys: "Ctrl + K", desc: "打开全局命令面板（跳转页面 / 切模型 / 切主题）" },
  { keys: "Ctrl + Shift + V", desc: "唤起全局非抢焦语音胶囊（不打断当前窗口）" },
  { keys: "Alt + V", desc: "在聊天输入框快速开始 / 结束语音录音" },
  { keys: "Ctrl + F", desc: "搜索当前对话记录并高亮跳转" },
  { keys: "Ctrl + Shift + A", desc: "全局呼出或隐藏桌面窗口" },
  { keys: "/", desc: "在输入框唤起斜杠快捷命令补全菜单" },
  { keys: "Enter / Shift+Enter", desc: "发送消息（流式时为中途插话）/ 换行" },
  { keys: "Esc", desc: "关闭弹窗、搜索栏或菜单" },
];

export function SettingsModal({
  open,
  initialTab = "models",
  conn,
  status,
  models,
  userProfile,
  preferences,
  currentWorkspace = "",
  canSwitchWorkspace = false,
  switchingWorkspace = false,
  busy,
  onClose,
  onOpenOnboarding,
  onPickAndSwitchWorkspace,
  onUpdatePreferences,
  onModeChange,
  onAllowFakeIpChange,
  onSelectModel,
  onRefreshModels,
  onUpdateUserProfile,
  onUploadUserAvatar,
  onWeatherUpdated,
  onVoiceConfigChanged,
}: SettingsModalProps) {
  const [tab, setTab] = useState<SettingsTabId>(initialTab);
  const [error, setError] = useState("");
  const [info, setInfo] = useState("");
  const [switching, setSwitching] = useState(false);

  // Catalog & custom model switching inside active profile
  const [catalog, setCatalog] = useState<string[]>([]);
  const [catalogLoading, setCatalogLoading] = useState(false);
  const [catalogFilter, setCatalogFilter] = useState("");
  const [customModelInput, setCustomModelInput] = useState("");

  // Add / edit profile form
  const [showAddForm, setShowAddForm] = useState(false);
  const [formName, setFormName] = useState("");
  const [formProvider, setFormProvider] = useState("magpie");
  const [formModel, setFormModel] = useState("");
  const [formBaseUrl, setFormBaseUrl] = useState("");
  const [formApiKey, setFormApiKey] = useState("");
  const [formThinking, setFormThinking] = useState("medium");
  const [formCtx, setFormCtx] = useState("1000000");
  const [savingProfile, setSavingProfile] = useState(false);
  const [testingProfile, setTestingProfile] = useState(false);
  const [profileTestResult, setProfileTestResult] = useState<ModelConnectionTestResult | null>(null);

  // User profile form
  const [userNameInput, setUserNameInput] = useState(userProfile.name);
  const [uploadingAvatar, setUploadingAvatar] = useState(false);
  const avatarInputRef = useRef<HTMLInputElement | null>(null);

  // Dual-city weather settings (in Profile tab)
  const [weatherCities, setWeatherCities] = useState<WeatherCityConfig[]>([]);
  const [weatherSnaps, setWeatherSnaps] = useState<WeatherSnapshot[]>([]);
  const [cityInput, setCityInput] = useState("");
  const [weatherBusy, setWeatherBusy] = useState(false);

  // Electron system settings (autostart, silent tray launch, local data folder)
  const [appSettings, setAppSettings] = useState<AppSystemSettings | null>(null);
  const [savingAppSettings, setSavingAppSettings] = useState(false);

  useEffect(() => {
    if (open) {
      setTab(initialTab);
      setError("");
      setInfo("");
      setUserNameInput(userProfile.name);
      setCustomModelInput(models?.active_model || "");
      void fetchWeather(conn)
        .then((res) => {
          setWeatherCities(res.cities || []);
          setWeatherSnaps(res.snapshots || []);
        })
        .catch(() => {});
      if (typeof window !== "undefined" && window.paDesktop?.getAppSettings) {
        void window.paDesktop
          .getAppSettings()
          .then(setAppSettings)
          .catch(() => {});
      }
    }
  }, [open, initialTab, userProfile.name, models?.active_model, conn]);

  const handleToggleAppSetting = async (patch: {
    openAtLogin?: boolean;
    startMinimizedToTray?: boolean;
  }) => {
    if (!window.paDesktop?.setAppSettings || savingAppSettings) return;
    setSavingAppSettings(true);
    setError("");
    try {
      const updated = await window.paDesktop.setAppSettings(patch);
      setAppSettings(updated);
      setInfo("启动设置已保存。");
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存启动设置失败");
    } finally {
      setSavingAppSettings(false);
    }
  };

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  const activeProfileName = models?.active_profile || "";
  const activeTabLabel = NAV_ITEMS.find((n) => n.id === tab)?.label || "设置";
  const providersMap = models?.providers || {
    magpie: { label: "magpie", default_model: "deepseek/deepseek-chat", default_base_url: "http://127.0.0.1:3425/v1", requires_key: false },
    deepseek: { label: "deepseek", default_model: "deepseek-chat", default_base_url: "https://api.deepseek.com", requires_key: true },
    openai: { label: "openai", default_model: "gpt-4o", default_base_url: "https://api.openai.com/v1", requires_key: true },
    anthropic: { label: "anthropic", default_model: "claude-sonnet-4-5", default_base_url: "https://api.anthropic.com", requires_key: true },
    "openai-compatible": { label: "openai-compatible", default_model: "gpt-4o-mini", default_base_url: "https://api.openai.com/v1", requires_key: true },
  };

  const handleLoadCatalog = async (profileName?: string) => {
    const target = profileName || activeProfileName;
    if (!target) return;
    setCatalogLoading(true);
    setError("");
    try {
      const res = await fetchModelCatalog(conn, target);
      setCatalog(res.models || []);
      if (res.models.length === 0) {
        setInfo(`Profile "${target}" 未返回模型列表，可直接手动输入模型 ID 切换。`);
      } else {
        setInfo(`已拉取 ${res.models.length} 个可用模型。`);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "拉取模型列表失败");
    } finally {
      setCatalogLoading(false);
    }
  };

  const runSwitch = async (
    action: () => Promise<void>,
    successMessage: string,
    fallbackError: string
  ) => {
    if (busy || switching) return;
    setSwitching(true);
    setError("");
    setInfo("");
    try {
      await action();
      setInfo(successMessage);
    } catch (err) {
      setError(err instanceof Error ? err.message : fallbackError);
    } finally {
      setSwitching(false);
    }
  };

  const handleApplyCustomModel = async () => {
    const m = customModelInput.trim();
    if (!activeProfileName || !m) return;
    await runSwitch(
      () => onSelectModel(activeProfileName, m),
      `已切换模型为 ${m}`,
      "切换模型失败"
    );
  };

  const openNewProfileForm = () => {
    const def = MODEL_PRESETS[0];
    setFormName(suggestProfileName(def.profileName, Object.keys(models?.profiles || {})));
    setFormProvider(def.provider);
    setFormModel(def.defaultModel);
    setFormBaseUrl(def.baseUrl);
    setFormApiKey("");
    setFormThinking(def.thinkingLevel);
    setFormCtx(String(def.contextWindow));
    setProfileTestResult(null);
    setShowAddForm(true);
    setError("");
    setInfo("");
  };

  const applyPresetToForm = (preset: ModelProviderPreset) => {
    setFormName(suggestProfileName(preset.profileName, Object.keys(models?.profiles || {})));
    setFormProvider(preset.provider);
    setFormModel(preset.defaultModel);
    setFormBaseUrl(preset.baseUrl);
    setFormApiKey("");
    setFormThinking(preset.thinkingLevel);
    setFormCtx(String(preset.contextWindow));
    setProfileTestResult(null);
    setError("");
  };

  const handleTestFormConnection = async () => {
    if (testingProfile) return;
    setTestingProfile(true);
    setProfileTestResult(null);
    setError("");
    try {
      const res = await testModelConnection(conn, {
        provider: formProvider,
        model: formModel.trim(),
        base_url: formBaseUrl.trim(),
        api_key: formApiKey.trim(),
        profile_name: formName.trim(),
      });
      setProfileTestResult(res);
    } catch (err) {
      setProfileTestResult({
        ok: false,
        code: "request_failed",
        latency_ms: 0,
        message: err instanceof Error ? err.message : "测试连接失败",
        hint: "请检查本地服务是否运行正常。",
      });
    } finally {
      setTestingProfile(false);
    }
  };

  const handleProviderSelect = (prov: string) => {
    if (prov !== formProvider) {
      setFormApiKey("");
    }
    setFormProvider(prov);
    const meta = providersMap[prov];
    if (meta) {
      setFormBaseUrl(meta.default_base_url);
      if (!formModel) setFormModel(meta.default_model);
    }
  };

  const handleSaveProfile = async (e: React.FormEvent) => {
    e.preventDefault();
    if (savingProfile || busy) return;
    if (!formName.trim() || !formModel.trim()) {
      setError("请填写配置名称和 Model ID。");
      return;
    }
    setSavingProfile(true);
    setError("");
    setInfo("");
    try {
      await upsertModelProfile(conn, {
        name: formName.trim(),
        provider: formProvider,
        model: formModel.trim(),
        base_url: formBaseUrl.trim() || undefined,
        api_key: formApiKey.trim() || undefined,
        thinking_level: formThinking,
        context_window: Number(formCtx) || 1_000_000,
      });
      await onRefreshModels();
      setShowAddForm(false);
      setInfo(`已保存并激活模型配置 "${formName.trim()}"`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存模型配置失败");
    } finally {
      setSavingProfile(false);
    }
  };

  const handleDeleteProfile = async (name: string) => {
    if (busy) return;
    setError("");
    setInfo("");
    try {
      await deleteModelProfile(conn, name);
      await onRefreshModels();
      setInfo(`已删除配置 "${name}"`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "删除失败");
    }
  };

  const handleAvatarFile = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0];
    e.target.value = "";
    if (!f) return;
    setUploadingAvatar(true);
    setError("");
    try {
      const b64 = await fileToBase64(f);
      await onUploadUserAvatar(b64);
      setInfo("个人头像已更新。");
    } catch (err) {
      setError(err instanceof Error ? err.message : "上传头像失败");
    } finally {
      setUploadingAvatar(false);
    }
  };

  const handleAddWeatherCity = async () => {
    const clean = cityInput.trim();
    if (!clean || weatherBusy) return;
    setWeatherBusy(true);
    setError("");
    setInfo("");
    try {
      const res = await updateWeatherCities(conn, { action: "add", city: clean });
      setWeatherCities(res.cities || []);
      setWeatherSnaps(res.snapshots || []);
      setCityInput("");
      setInfo(`已更新天气城市（当前 ${res.cities.length}/2 个）。`);
      await onWeatherUpdated?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : "添加天气城市失败");
    } finally {
      setWeatherBusy(false);
    }
  };

  const handleLocateWeatherCity = async () => {
    if (weatherBusy) return;
    setWeatherBusy(true);
    setError("");
    setInfo("");
    try {
      const coords = await requestDeviceLocation();
      const res = await updateWeatherCities(conn, {
        action: "set_location",
        latitude: coords.latitude,
        longitude: coords.longitude,
      });
      setWeatherCities(res.cities || []);
      setWeatherSnaps(res.snapshots || []);
      const locName = res.cities[0]?.name || "当前位置";
      setInfo(`已通过系统定位设置「${locName}」天气。`);
      await onWeatherUpdated?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : "获取系统位置失败");
    } finally {
      setWeatherBusy(false);
    }
  };

  const handleRemoveWeatherCity = async (index: number) => {
    if (weatherBusy) return;
    setWeatherBusy(true);
    setError("");
    setInfo("");
    try {
      const res = await updateWeatherCities(conn, { action: "remove", index });
      setWeatherCities(res.cities || []);
      setWeatherSnaps(res.snapshots || []);
      setInfo("已移除该天气城市。");
      await onWeatherUpdated?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : "移除城市失败");
    } finally {
      setWeatherBusy(false);
    }
  };

  const filteredCatalog = catalogFilter.trim()
    ? catalog.filter((m) => m.toLowerCase().includes(catalogFilter.trim().toLowerCase()))
    : catalog;

  const themeOptions: Array<{ id: ThemePreference; label: string; desc: string; icon: React.ReactNode }> = [
    { id: "dark", label: "深色", desc: "精致深空暗色", icon: <Moon className="h-4 w-4" /> },
    { id: "light", label: "浅色", desc: "清爽高对比浅色", icon: <Sun className="h-4 w-4" /> },
    { id: "system", label: "跟随系统", desc: "自动匹配操作系统", icon: <Monitor className="h-4 w-4" /> },
  ];

  const fontOptions: Array<{ id: FontScale; label: string; sample: string }> = [
    { id: "compact", label: "紧凑", sample: "13.5px" },
    { id: "default", label: "标准", sample: "14.5px" },
    { id: "comfortable", label: "舒适", sample: "15.7px" },
  ];

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-[var(--bg-overlay)] p-4 backdrop-blur-sm"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        className="pa-modal-enter flex h-[min(84vh,680px)] w-full max-w-3xl overflow-hidden rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] shadow-[var(--shadow-popover)]"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Left Navigation Rail */}
        <nav className="flex w-44 shrink-0 flex-col border-r border-[var(--border-subtle)] bg-[var(--bg-sidebar)] p-3 sm:w-48">
          <div className="mb-3 px-2.5 text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
            设置
          </div>
          <div className="space-y-1">
            {NAV_ITEMS.map((item) => {
              const active = tab === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => {
                    setTab(item.id);
                    setError("");
                    setInfo("");
                  }}
                  className={`flex w-full items-center gap-2.5 rounded-xl px-2.5 py-2 text-left text-xs font-medium transition ${
                    active
                      ? "bg-[var(--accent-soft)] text-[var(--text-primary)] ring-1 ring-[var(--accent-primary)]/35"
                      : "text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                  }`}
                >
                  <span className={active ? "text-[var(--accent-text)]" : "text-[var(--text-muted)]"}>
                    {item.icon}
                  </span>
                  <span className="truncate">{item.label}</span>
                </button>
              );
            })}
          </div>
          {onOpenOnboarding && (
            <div className="mt-auto border-t border-[var(--border-subtle)] pt-3">
              <button
                type="button"
                onClick={() => {
                  onClose();
                  onOpenOnboarding();
                }}
                className="flex w-full items-center gap-2 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-2 text-left text-[11px] font-medium text-[var(--text-secondary)] transition hover:border-[var(--accent-primary)]/50 hover:text-[var(--text-primary)]"
              >
                <Sparkles className="h-3.5 w-3.5 shrink-0 text-[var(--accent-text)]" />
                <span className="truncate">新手引导向导</span>
              </button>
            </div>
          )}
        </nav>

        {/* Right Detail Pane */}
        <div className="flex min-w-0 flex-1 flex-col">
          <div className="flex h-13 shrink-0 items-center justify-between border-b border-[var(--border-subtle)] px-5">
            <h2 className="text-sm font-semibold text-[var(--text-primary)]">{activeTabLabel}</h2>
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg p-1.5 text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
              title="关闭设置 (Esc)"
            >
              <X className="h-4 w-4" />
            </button>
          </div>

          <div className="min-h-0 flex-1 space-y-4 overflow-y-auto p-5 text-xs">
            {error && (
              <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-rose-600 dark:text-rose-200">
                {error}
              </div>
            )}
            {info && (
              <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-3 py-2 text-emerald-700 dark:text-emerald-200">
                {info}
              </div>
            )}

            {tab === "models" ? (
              <>
                {/* Permission Mode (plain-language cards) */}
                <div>
                  <div className="mb-2 font-semibold text-[var(--text-primary)]">
                    使用习惯（权限模式）
                  </div>
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                    {PERMISSION_MODES_INFO.map((m) => {
                      const active = status?.permission_mode === m.id;
                      return (
                        <button
                          key={m.id}
                          type="button"
                          disabled={busy || switching}
                          onClick={() =>
                            void runSwitch(
                              () => onModeChange(m.id),
                              `已切换为「${m.label}」`,
                              "切换权限模式失败"
                            )
                          }
                          className={`flex flex-col items-start rounded-xl border p-2.5 text-left transition disabled:opacity-50 ${
                            active
                              ? m.id === "turbo"
                                ? "border-amber-500/50 bg-amber-500/15 text-[var(--text-primary)]"
                                : "border-[var(--accent-primary)] bg-[var(--accent-soft)] text-[var(--text-primary)] ring-1 ring-[var(--accent-primary)]/35"
                              : "border-[var(--border-subtle)] bg-[var(--bg-input)] text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                          }`}
                        >
                          <div className="flex w-full items-center justify-between gap-1.5">
                            <span className="inline-flex items-center gap-1 text-xs font-semibold">
                              {m.id === "turbo" ? (
                                <Zap className="h-3 w-3 text-amber-500" />
                              ) : (
                                <Shield className="h-3 w-3 text-[var(--accent-text)]" />
                              )}
                              {m.label}
                            </span>
                            <span className="rounded bg-[var(--bg-badge-subtle)] px-1 font-mono text-[9.5px] text-[var(--text-muted)]">
                              {m.id}
                            </span>
                          </div>
                          <span className="mt-1 text-[10.5px] leading-snug text-[var(--text-secondary)]">
                            {m.shortDesc}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                </div>

                {/* Proxy Fake-IP Compatibility */}
                <div className="flex items-center justify-between gap-3 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-input)] px-3.5 py-2.5">
                  <div className="min-w-0">
                    <div className="font-semibold text-[var(--text-primary)]">
                      允许代理 Fake-IP (198.18.0.0/15)
                    </div>
                    <div className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
                      使用 Clash / Mihomo TUN 假 IP 模式时开启，使 web_fetch 与订阅源抓取不再被 SSRF 拦截（仍严禁访问 127.0.0.1 及内网）。
                    </div>
                  </div>
                  <button
                    type="button"
                    disabled={switching}
                    onClick={() => {
                      const nextVal = !Boolean(status?.allow_fake_ip);
                      void runSwitch(
                        () => onAllowFakeIpChange(nextVal),
                        nextVal ? "已开启代理 Fake-IP 放行" : "已关闭代理 Fake-IP 放行",
                        "更新网络设置失败"
                      );
                    }}
                    className={`shrink-0 rounded-lg px-3 py-1.5 text-[11px] font-semibold transition ${
                      status?.allow_fake_ip
                        ? "bg-emerald-500/15 text-emerald-700 ring-1 ring-emerald-500/40 hover:bg-emerald-500/25 dark:text-emerald-300"
                        : "bg-[var(--bg-surface)] text-[var(--text-secondary)] ring-1 ring-[var(--border-subtle)] hover:bg-[var(--bg-surface-hover)]"
                    }`}
                  >
                    {status?.allow_fake_ip ? "已开启" : "已关闭"}
                  </button>
                </div>

                {/* Profiles List */}
                <div>
                  <div className="mb-2 flex items-center justify-between">
                    <span className="font-semibold text-[var(--text-primary)]">模型 Profile</span>
                    <button
                      type="button"
                      onClick={openNewProfileForm}
                      disabled={busy}
                      className="inline-flex items-center gap-1 rounded-lg bg-[var(--accent-primary)] px-2.5 py-1 text-[11px] font-medium text-white hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
                    >
                      <Plus className="h-3.5 w-3.5" />
                      添加新模型
                    </button>
                  </div>

                  <div className="space-y-1.5">
                    {Object.entries(models?.profiles || {}).map(([name, prof]) => {
                      const active = models?.active_profile === name;
                      return (
                        <div
                          key={name}
                          className={`flex items-center gap-2 rounded-xl border px-3 py-2 transition ${
                            active
                              ? "border-[var(--accent-primary)]/60 bg-[var(--accent-soft)] text-[var(--text-primary)]"
                              : "border-[var(--border-subtle)] bg-[var(--bg-input)] text-[var(--text-secondary)] hover:border-[var(--border-strong)]"
                          }`}
                        >
                          <button
                            type="button"
                            disabled={busy || switching}
                            onClick={() => {
                              void runSwitch(
                                async () => {
                                  await onSelectModel(name);
                                  setCatalog([]);
                                  setCustomModelInput(prof.model);
                                },
                                `已切换到配置「${name}」(${prof.model})`,
                                `切换到配置「${name}」失败`
                              );
                            }}
                            className="min-w-0 flex-1 text-left"
                          >
                            <div className="flex items-center gap-2">
                              <span className="font-semibold text-[var(--text-primary)]">{name}</span>
                              <span className="rounded bg-[var(--bg-badge-subtle)] px-1.5 py-0.5 text-[10px] text-[var(--text-secondary)]">
                                {prof.provider}
                              </span>
                              <span className="text-[10px] text-[var(--text-muted)]">
                                ctx {Math.round((prof.context_window || 1_000_000) / 1000)}k
                              </span>
                            </div>
                            <div className="mt-0.5 truncate font-mono text-[11px] text-[var(--accent-text)]">
                              {prof.model}
                            </div>
                          </button>
                          {!active && Object.keys(models?.profiles || {}).length > 1 && (
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() => void handleDeleteProfile(name)}
                              className="rounded-lg p-1.5 text-[var(--text-muted)] hover:bg-rose-500/15 hover:text-rose-500"
                              title="删除该配置"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          )}
                        </div>
                      );
                    })}
                  </div>
                </div>

                {/* Switch concrete model inside active profile */}
                {activeProfileName && (
                  <div className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-3.5">
                    <div className="mb-2 flex items-center justify-between">
                      <span className="font-semibold text-[var(--text-primary)]">
                        在「{activeProfileName}」中切换具体模型
                      </span>
                      <button
                        type="button"
                        disabled={catalogLoading}
                        onClick={() => void handleLoadCatalog(activeProfileName)}
                        className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1 text-[11px] text-[var(--accent-text)] hover:border-[var(--accent-primary)]/60"
                      >
                        <RefreshCw className={`h-3 w-3 ${catalogLoading ? "animate-spin" : ""}`} />
                        {catalogLoading ? "拉取中..." : "拉取可用模型列表"}
                      </button>
                    </div>

                    <div className="flex gap-2">
                      <input
                        value={customModelInput}
                        onChange={(e) => setCustomModelInput(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter" && !e.nativeEvent.isComposing && e.keyCode !== 229) {
                            e.preventDefault();
                            void handleApplyCustomModel();
                          }
                        }}
                        placeholder="输入或选择模型 ID，如 deepseek/deepseek-chat 或 gemini-2.5-pro"
                        className="flex-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                      />
                      <button
                        type="button"
                        disabled={busy || !customModelInput.trim()}
                        onClick={() => void handleApplyCustomModel()}
                        className="rounded-lg bg-[var(--accent-primary)] px-3 py-1.5 font-medium text-white hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
                      >
                        切换
                      </button>
                    </div>

                    {catalog.length > 0 && (
                      <div className="mt-2.5">
                        <input
                          value={catalogFilter}
                          onChange={(e) => setCatalogFilter(e.target.value)}
                          placeholder={`筛选 ${catalog.length} 个可用模型...`}
                          className="mb-1.5 w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1 text-[11px] text-[var(--text-primary)] placeholder-[var(--text-muted)] outline-none focus:border-[var(--accent-primary)]"
                        />
                        <div className="max-h-40 space-y-1 overflow-y-auto rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-1.5">
                          {filteredCatalog.map((m) => (
                            <button
                              key={m}
                              type="button"
                              disabled={busy || switching}
                              onClick={() => {
                                setCustomModelInput(m);
                                void runSwitch(
                                  () => onSelectModel(activeProfileName, m),
                                  `已切换模型为 ${m}`,
                                  "切换模型失败"
                                );
                              }}
                              className={`flex w-full items-center justify-between rounded-md px-2.5 py-1.5 text-left text-[11.5px] transition ${
                                models?.active_model === m
                                  ? "bg-[var(--accent-primary)] text-white"
                                  : "text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                              }`}
                            >
                              <span className="truncate font-mono">{m}</span>
                              {models?.active_model === m && <Check className="h-3.5 w-3.5 shrink-0" />}
                            </button>
                          ))}
                        </div>
                      </div>
                    )}
                  </div>
                )}

                {/* Thinking Level */}
                {models && (
                  <div>
                    <div className="mb-2 font-semibold text-[var(--text-primary)]">推理强度</div>
                    <div className="grid grid-cols-5 gap-1.5">
                      {models.thinking_levels.map((lvl) => (
                        <button
                          key={lvl}
                          type="button"
                          disabled={busy || switching || !activeProfileName}
                          onClick={() =>
                            activeProfileName &&
                            void runSwitch(
                              () => onSelectModel(activeProfileName, undefined, lvl),
                              `已切换推理强度为 ${lvl}`,
                              "切换推理强度失败"
                            )
                          }
                          className={`rounded-lg border py-1.5 text-[11px] font-medium transition ${
                            models.thinking_level === lvl
                              ? "border-[var(--accent-primary)] bg-[var(--accent-primary)] text-white"
                              : "border-[var(--border-subtle)] bg-[var(--bg-input)] text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                          }`}
                        >
                          {lvl}
                        </button>
                      ))}
                    </div>
                  </div>
                )}

                {/* Add / Edit New Model Profile Form */}
                {showAddForm && (
                  <form
                    onSubmit={handleSaveProfile}
                    className="space-y-3 rounded-2xl border border-[var(--accent-primary)]/45 bg-[var(--bg-input)] p-4"
                  >
                    <div className="flex items-center justify-between">
                      <span className="text-xs font-semibold text-[var(--text-primary)]">
                        添加 / 更新模型 Profile
                      </span>
                      <button
                        type="button"
                        onClick={() => setShowAddForm(false)}
                        className="text-[var(--text-muted)] hover:text-[var(--text-primary)]"
                      >
                        <X className="h-4 w-4" />
                      </button>
                    </div>

                    {/* Quick Provider Preset Chips */}
                    <div>
                      <div className="mb-1.5 text-[10.5px] text-[var(--text-muted)]">
                        常用服务商一键填充
                      </div>
                      <div className="flex flex-wrap gap-1.5">
                        {MODEL_PRESETS.map((preset) => (
                          <button
                            key={preset.id}
                            type="button"
                            onClick={() => applyPresetToForm(preset)}
                            className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2 py-1 text-[10.5px] text-[var(--text-secondary)] transition hover:border-[var(--accent-primary)]/60 hover:text-[var(--text-primary)]"
                          >
                            {preset.label.replace(/（.*）/, "")}
                          </button>
                        ))}
                      </div>
                    </div>

                    <div className="grid grid-cols-2 gap-2.5">
                      <div>
                        <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                          配置名称 *
                        </label>
                        <input
                          value={formName}
                          onChange={(e) => setFormName(e.target.value)}
                          placeholder="如 claude / gemini / local"
                          className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                        />
                      </div>
                      <div>
                        <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                          Provider *
                        </label>
                        <select
                          value={formProvider}
                          onChange={(e) => handleProviderSelect(e.target.value)}
                          className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                        >
                          {Object.keys(providersMap).map((p) => (
                            <option key={p} value={p}>
                              {p}
                            </option>
                          ))}
                        </select>
                      </div>
                    </div>

                    <div>
                      <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                        Model ID *
                      </label>
                      <input
                        value={formModel}
                        onChange={(e) => setFormModel(e.target.value)}
                        placeholder="如 gpt-4o / deepseek-reasoner / claude-sonnet-4-5"
                        className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                      />
                    </div>

                    <div>
                      <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                        Base URL
                      </label>
                      <input
                        value={formBaseUrl}
                        onChange={(e) => setFormBaseUrl(e.target.value)}
                        placeholder="https://api.openai.com/v1"
                        className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                      />
                    </div>

                    <div className="grid grid-cols-2 gap-2.5">
                      <div>
                        <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                          API Key（选填/本地网关留空）
                        </label>
                        <input
                          type="password"
                          value={formApiKey}
                          onChange={(e) => setFormApiKey(e.target.value)}
                          placeholder="sk-..."
                          className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                        />
                      </div>
                      <div>
                        <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                          上下文窗口 (tokens)
                        </label>
                        <input
                          type="number"
                          value={formCtx}
                          onChange={(e) => setFormCtx(e.target.value)}
                          className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                        />
                      </div>
                    </div>

                    {profileTestResult && (
                      <div
                        className={`rounded-xl border px-3 py-2 text-[11px] ${
                          profileTestResult.ok
                            ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-200"
                            : "border-amber-500/35 bg-amber-500/10 text-amber-700 dark:text-amber-200"
                        }`}
                      >
                        <div className="flex items-start gap-2">
                          {profileTestResult.ok ? (
                            <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-500" />
                          ) : (
                            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-500" />
                          )}
                          <div className="min-w-0 flex-1 space-y-0.5">
                            <div className="font-semibold">{profileTestResult.message}</div>
                            {profileTestResult.hint && <div>{profileTestResult.hint}</div>}
                            {!profileTestResult.ok &&
                              profileTestResult.suggest_proxy_compat &&
                              !status?.allow_fake_ip && (
                                <button
                                  type="button"
                                  onClick={() => {
                                    void onAllowFakeIpChange(true).then(() =>
                                      handleTestFormConnection()
                                    );
                                  }}
                                  className="mt-1 inline-flex rounded-md bg-amber-500 px-2 py-0.5 text-[10.5px] font-semibold text-slate-950 hover:bg-amber-400"
                                >
                                  开启代理兼容模式并重试
                                </button>
                              )}
                          </div>
                        </div>
                      </div>
                    )}

                    <div className="flex items-center justify-between gap-2 pt-1">
                      <button
                        type="button"
                        disabled={testingProfile}
                        onClick={() => void handleTestFormConnection()}
                        className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-3 py-1.5 text-[var(--text-primary)] hover:bg-[var(--bg-surface-hover)] disabled:opacity-40"
                      >
                        {testingProfile && <Loader2 className="h-3 w-3 animate-spin" />}
                        {testingProfile ? "测试中..." : "测试连接"}
                      </button>
                      <div className="flex gap-2">
                        <button
                          type="button"
                          onClick={() => setShowAddForm(false)}
                          className="rounded-lg px-3 py-1.5 text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)]"
                        >
                          取消
                        </button>
                        <button
                          type="submit"
                          disabled={savingProfile}
                          className="rounded-lg bg-[var(--accent-primary)] px-4 py-1.5 font-medium text-white hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
                        >
                          {savingProfile ? "保存中..." : "保存并启用"}
                        </button>
                      </div>
                    </div>
                  </form>
                )}
              </>
            ) : tab === "appearance" ? (
              <div className="space-y-6">
                {/* Theme Cards */}
                <div>
                  <div className="mb-2 font-semibold text-[var(--text-primary)]">外观主题</div>
                  <div className="grid grid-cols-3 gap-3">
                    {themeOptions.map((opt) => {
                      const active = preferences.theme === opt.id;
                      return (
                        <button
                          key={opt.id}
                          type="button"
                          onClick={() => onUpdatePreferences({ theme: opt.id })}
                          className={`flex flex-col items-start gap-2 rounded-2xl border p-3.5 text-left transition ${
                            active
                              ? "border-[var(--accent-primary)] bg-[var(--accent-soft)] text-[var(--text-primary)] ring-1 ring-[var(--accent-primary)]/40"
                              : "border-[var(--border-subtle)] bg-[var(--bg-input)] text-[var(--text-secondary)] hover:border-[var(--border-strong)]"
                          }`}
                        >
                          <span className={active ? "text-[var(--accent-text)]" : "text-[var(--text-muted)]"}>
                            {opt.icon}
                          </span>
                          <div>
                            <div className="text-xs font-semibold text-[var(--text-primary)]">
                              {opt.label}
                            </div>
                            <div className="mt-0.5 text-[10.5px] text-[var(--text-muted)]">
                              {opt.desc}
                            </div>
                          </div>
                        </button>
                      );
                    })}
                  </div>
                </div>

                {/* Font Comfort Scale */}
                <div>
                  <div className="mb-2 font-semibold text-[var(--text-primary)]">正文字号舒适度</div>
                  <div className="grid grid-cols-3 gap-2 rounded-xl bg-[var(--bg-input)] p-1">
                    {fontOptions.map((opt) => {
                      const active = preferences.fontScale === opt.id;
                      return (
                        <button
                          key={opt.id}
                          type="button"
                          onClick={() => onUpdatePreferences({ fontScale: opt.id })}
                          className={`rounded-lg py-2 text-center transition ${
                            active
                              ? "bg-[var(--bg-surface)] text-[var(--text-primary)] shadow-sm ring-1 ring-[var(--border-subtle)]"
                              : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                          }`}
                        >
                          <div className="text-xs font-semibold">{opt.label}</div>
                          <div className="font-mono text-[10px] text-[var(--text-muted)]">
                            {opt.sample}
                          </div>
                        </button>
                      );
                    })}
                  </div>
                  <p className="mt-2 text-[11px] text-[var(--text-muted)]">
                    预览：这段文字会随字号舒适度实时缩放，兼顾长文阅读与信息密度。
                  </p>
                </div>

                {/* Startup & Local Data Management (Electron Desktop only) */}
                {appSettings && (
                  <div className="space-y-3">
                    <div className="font-semibold text-[var(--text-primary)]">启动与数据管理</div>
                    <div className="divide-y divide-[var(--border-subtle)] overflow-hidden rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-input)]">
                      <div className="flex items-center justify-between gap-3 px-4 py-3">
                        <div className="min-w-0">
                          <div className="font-medium text-[var(--text-primary)]">开机自动启动</div>
                          <div className="mt-0.5 text-[11px] text-[var(--text-muted)]">
                            登录系统后自动启动 Piro-bot
                            {!appSettings.isPackaged ? "（安装包版本生效）" : ""}
                          </div>
                        </div>
                        <button
                          type="button"
                          disabled={savingAppSettings}
                          onClick={() =>
                            void handleToggleAppSetting({
                              openAtLogin: !appSettings.openAtLogin,
                            })
                          }
                          className={`shrink-0 rounded-lg px-3 py-1 text-[11px] font-semibold transition ${
                            appSettings.openAtLogin
                              ? "bg-[var(--accent-primary)] text-white hover:bg-[var(--accent-primary-hover)]"
                              : "bg-[var(--bg-surface)] text-[var(--text-secondary)] ring-1 ring-[var(--border-subtle)] hover:bg-[var(--bg-surface-hover)]"
                          }`}
                        >
                          {appSettings.openAtLogin ? "已开启" : "已关闭"}
                        </button>
                      </div>

                      <div className="flex items-center justify-between gap-3 px-4 py-3">
                        <div className="min-w-0">
                          <div className="font-medium text-[var(--text-primary)]">
                            开机启动时静默驻留托盘
                          </div>
                          <div className="mt-0.5 text-[11px] text-[var(--text-muted)]">
                            不弹出主窗口，按 Ctrl+Shift+A 或点击右下角托盘图标随时呼出
                          </div>
                        </div>
                        <button
                          type="button"
                          disabled={savingAppSettings || !appSettings.openAtLogin}
                          onClick={() =>
                            void handleToggleAppSetting({
                              startMinimizedToTray: !appSettings.startMinimizedToTray,
                            })
                          }
                          className={`shrink-0 rounded-lg px-3 py-1 text-[11px] font-semibold transition disabled:opacity-40 ${
                            appSettings.startMinimizedToTray
                              ? "bg-[var(--accent-primary)] text-white hover:bg-[var(--accent-primary-hover)]"
                              : "bg-[var(--bg-surface)] text-[var(--text-secondary)] ring-1 ring-[var(--border-subtle)] hover:bg-[var(--bg-surface-hover)]"
                          }`}
                        >
                          {appSettings.startMinimizedToTray ? "已开启" : "已关闭"}
                        </button>
                      </div>

                      <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3">
                        <div className="min-w-0 flex-1">
                          <div className="font-medium text-[var(--text-primary)]">本地数据目录</div>
                          <div className="mt-0.5 truncate font-mono text-[10.5px] text-[var(--text-muted)]">
                            {appSettings.dataDir}
                          </div>
                          <div className="mt-0.5 text-[10.5px] text-[var(--text-secondary)]">
                            聊天记录、长期记忆与配置均保存在本机此目录，换电脑可直接备份迁移。
                          </div>
                        </div>
                        <button
                          type="button"
                          onClick={() => void window.paDesktop?.openDataDir?.()}
                          className="inline-flex shrink-0 items-center gap-1.5 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-3 py-1.5 text-[11px] font-medium text-[var(--text-primary)] transition hover:bg-[var(--bg-surface-hover)]"
                        >
                          <FolderOpen className="h-3.5 w-3.5 text-[var(--accent-text)]" />
                          <span>打开目录</span>
                        </button>
                      </div>
                    </div>
                    <div className="text-right font-mono text-[10.5px] text-[var(--text-muted)]">
                      Piro-bot Desktop v{appSettings.appVersion}
                    </div>
                  </div>
                )}

                {/* Keyboard Shortcuts Reference */}
                <div>
                  <div className="mb-2 font-semibold text-[var(--text-primary)]">快捷键速查</div>
                  <div className="divide-y divide-[var(--border-subtle)] overflow-hidden rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-input)]">
                    {SHORTCUTS.map((sc) => (
                      <div
                        key={sc.keys}
                        className="flex items-center justify-between gap-4 px-3.5 py-2.5"
                      >
                        <span className="text-[var(--text-secondary)]">{sc.desc}</span>
                        <kbd className="shrink-0 rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 font-mono text-[10.5px] text-[var(--text-primary)]">
                          {sc.keys}
                        </kbd>
                      </div>
                    ))}
                  </div>
                </div>
              </div>
            ) : tab === "voice" ? (
              <VoiceSettingsTab
                conn={conn}
                onError={setError}
                onInfo={setInfo}
                onConfigChanged={onVoiceConfigChanged}
              />
            ) : tab === "mcp" ? (
              <McpSettingsTab
                conn={conn}
                busy={busy}
                onError={setError}
                onInfo={setInfo}
              />
            ) : tab === "feeds" ? (
              <FeedsSettingsTab
                conn={conn}
                onError={setError}
                onInfo={setInfo}
              />
            ) : (
              /* User Profile & Weather Tab */
              <div className="space-y-5">
                <div className="flex items-center gap-4 rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-4">
                  <UserAvatar
                    conn={conn}
                    name={userNameInput || userProfile.name}
                    color={userProfile.avatar_color}
                    artifactId={userProfile.avatar_artifact_id}
                    size={64}
                  />
                  <div className="flex-1 space-y-2">
                    <div className="text-sm font-semibold text-[var(--text-primary)]">我的头像</div>
                    <div className="flex flex-wrap gap-2">
                      <input
                        ref={avatarInputRef}
                        type="file"
                        accept="image/png,image/jpeg,image/webp,image/gif"
                        className="hidden"
                        onChange={handleAvatarFile}
                      />
                      <button
                        type="button"
                        disabled={uploadingAvatar}
                        onClick={() => avatarInputRef.current?.click()}
                        className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent-primary)] px-3 py-1.5 text-xs font-medium text-white hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
                      >
                        <Camera className="h-3.5 w-3.5" />
                        {uploadingAvatar ? "上传中..." : "上传本地图片"}
                      </button>
                      {userProfile.avatar_artifact_id && (
                        <button
                          type="button"
                          onClick={() => void onUpdateUserProfile({ avatar_artifact_id: "" })}
                          className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                        >
                          恢复默认文字头像
                        </button>
                      )}
                    </div>
                  </div>
                </div>

                <div>
                  <label className="mb-1.5 block font-semibold text-[var(--text-primary)]">
                    我的称呼
                  </label>
                  <div className="flex gap-2">
                    <input
                      value={userNameInput}
                      onChange={(e) => setUserNameInput(e.target.value)}
                      placeholder="如 Nelx / 你"
                      className="flex-1 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-input)] px-3 py-2 text-sm text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                    />
                    <button
                      type="button"
                      onClick={() => {
                        const clean = userNameInput.trim();
                        if (clean) {
                          void onUpdateUserProfile({ name: clean }).then(() =>
                            setInfo("已更新昵称。")
                          );
                        }
                      }}
                      className="rounded-xl bg-[var(--accent-primary)] px-4 py-2 text-xs font-medium text-white hover:bg-[var(--accent-primary-hover)]"
                    >
                      保存
                    </button>
                  </div>
                </div>

                <div>
                  <div className="mb-2 font-semibold text-[var(--text-primary)]">默认头像底色</div>
                  <div className="flex flex-wrap gap-2">
                    {BOT_AVATAR_COLORS.map((c) => (
                      <button
                        key={c}
                        type="button"
                        onClick={() => void onUpdateUserProfile({ avatar_color: c })}
                        className={`h-8 w-8 rounded-full transition ${
                          userProfile.avatar_color === c
                            ? "ring-2 ring-[var(--accent-primary)] ring-offset-2 ring-offset-[var(--bg-surface)]"
                            : ""
                        }`}
                        style={{ backgroundColor: c }}
                      />
                    ))}
                  </div>
                </div>

                {/* Workspace Directory Card */}
                {currentWorkspace && (
                  <div className="rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-4">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div>
                        <div className="flex items-center gap-1.5 font-semibold text-[var(--text-primary)]">
                          <FolderOpen className="h-4 w-4 text-[var(--accent-text)]" />
                          <span>当前工作文件夹</span>
                        </div>
                        <div className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
                          助手默认仅在此文件夹内读写文档，保护你的其他隐私目录。
                        </div>
                      </div>
                      {canSwitchWorkspace && onPickAndSwitchWorkspace && (
                        <button
                          type="button"
                          disabled={switchingWorkspace || busy}
                          onClick={() => void onPickAndSwitchWorkspace()}
                          className="inline-flex shrink-0 items-center gap-1 rounded-lg bg-[var(--accent-primary)] px-3 py-1.5 text-[11px] font-medium text-white hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
                        >
                          <FolderOpen className="h-3.5 w-3.5" />
                          <span>{switchingWorkspace ? "切换中..." : "更换文件夹"}</span>
                        </button>
                      )}
                    </div>
                    <div className="mt-2.5 break-all rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-[11px] text-[var(--text-primary)]">
                      {currentWorkspace}
                    </div>
                  </div>
                )}

                {/* Dual-City Weather Management */}
                <div className="rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-4">
                  <div className="mb-2 flex items-center justify-between gap-2">
                    <div>
                      <div className="flex items-center gap-1.5 font-semibold text-[var(--text-primary)]">
                        <CloudSun className="h-4 w-4 text-amber-500" />
                        首页天气与每日问候（最多 2 个城市）
                      </div>
                      <div className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
                        支持系统位置权限定位 + 再加 1 个关注城市；也可以直接在聊天里让 Piro-bot 帮你修改。
                      </div>
                    </div>
                    <button
                      type="button"
                      disabled={weatherBusy}
                      onClick={() => void handleLocateWeatherCity()}
                      className="inline-flex shrink-0 items-center gap-1 rounded-lg bg-[var(--accent-primary)] px-2.5 py-1.5 text-[11px] font-medium text-white hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
                    >
                      {weatherBusy ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      ) : (
                        <MapPin className="h-3.5 w-3.5" />
                      )}
                      获取当前位置
                    </button>
                  </div>

                  {weatherCities.length > 0 ? (
                    <div className="mb-3 space-y-1.5">
                      {weatherCities.map((city, idx) => {
                        const snap = weatherSnaps[idx];
                        return (
                          <div
                            key={`${city.name}-${idx}`}
                            className="flex items-center justify-between gap-2 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-2"
                          >
                            <div className="min-w-0 flex-1">
                              <div className="flex items-center gap-1.5">
                                <span className="font-semibold text-[var(--text-primary)]">
                                  {city.name}
                                </span>
                                {city.is_current_location && (
                                  <span className="rounded bg-[var(--accent-soft)] px-1.5 py-0.5 text-[10px] text-[var(--accent-text)]">
                                    当前定位
                                  </span>
                                )}
                                {snap && !snap.error && snap.temperature_c !== null && (
                                  <span className="text-[11px] text-amber-600 dark:text-amber-200">
                                    {snap.condition} {Math.round(snap.temperature_c)}°C
                                  </span>
                                )}
                              </div>
                              <div className="mt-0.5 text-[10.5px] text-[var(--text-muted)]">
                                {snap?.advice || `${city.latitude.toFixed(2)}, ${city.longitude.toFixed(2)}`}
                              </div>
                            </div>
                            <button
                              type="button"
                              disabled={weatherBusy}
                              onClick={() => void handleRemoveWeatherCity(idx)}
                              className="rounded-lg p-1.5 text-[var(--text-muted)] hover:bg-rose-500/15 hover:text-rose-500"
                              title="移除城市"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </div>
                        );
                      })}
                    </div>
                  ) : (
                    <div className="mb-3 rounded-xl border border-dashed border-[var(--border-default)] px-3 py-3 text-center text-[11px] text-[var(--text-muted)]">
                      尚未设置天气城市，点击右上角「获取当前位置」或在下方输入城市名添加。
                    </div>
                  )}

                  <div className="flex gap-2">
                    <input
                      value={cityInput}
                      onChange={(e) => setCityInput(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && !e.nativeEvent.isComposing && e.keyCode !== 229) {
                          e.preventDefault();
                          void handleAddWeatherCity();
                        }
                      }}
                      placeholder={
                        weatherCities.length >= 2
                          ? "已满 2 城，输入新城市将替换第 2 个城市"
                          : "输入城市名，如 北京 / 上海 / 深圳 / Tokyo"
                      }
                      className="flex-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                    />
                    <button
                      type="button"
                      disabled={weatherBusy || !cityInput.trim()}
                      onClick={() => void handleAddWeatherCity()}
                      className="rounded-lg bg-[var(--accent-primary)] px-3 py-1.5 text-xs font-medium text-white hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
                    >
                      {weatherCities.length >= 2 ? "替换第2城" : "添加城市"}
                    </button>
                  </div>
                </div>
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
