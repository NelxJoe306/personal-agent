"use client";

import React, { useEffect, useRef, useState } from "react";
import {
  Camera,
  Check,
  CloudSun,
  Loader2,
  MapPin,
  Plug,
  Plus,
  RefreshCw,
  Rss,
  Trash2,
  User,
  X,
  Zap,
} from "lucide-react";
import {
  deleteModelProfile,
  fetchModelCatalog,
  fetchWeather,
  updateWeatherCities,
  upsertModelProfile,
} from "@/lib/api";
import { fileToBase64 } from "@/lib/files";
import { requestDeviceLocation } from "@/lib/location";
import type {
  ConnectionInfo,
  ModelsResponse,
  ServerStatus,
  UserProfile,
  WeatherCityConfig,
  WeatherSnapshot,
} from "@/lib/types";
import { BOT_AVATAR_COLORS, UserAvatar } from "./BotAvatar";
import { FeedsSettingsTab } from "./FeedsSettingsTab";
import { McpSettingsTab } from "./McpSettingsTab";

interface SettingsModalProps {
  open: boolean;
  initialTab?: "models" | "mcp" | "feeds" | "profile";
  conn: ConnectionInfo;
  status: ServerStatus | null;
  models: ModelsResponse | null;
  userProfile: UserProfile;
  busy: boolean;
  onClose: () => void;
  onModeChange: (mode: "default" | "strict" | "plan" | "turbo") => Promise<void>;
  onAllowFakeIpChange: (enabled: boolean) => Promise<void>;
  onSelectModel: (profile: string, model?: string, thinking?: string) => Promise<void>;
  onRefreshModels: () => Promise<void>;
  onUpdateUserProfile: (updates: Partial<UserProfile>) => Promise<void>;
  onUploadUserAvatar: (base64: string) => Promise<void>;
  onWeatherUpdated?: () => Promise<void>;
}

export function SettingsModal({
  open,
  initialTab = "models",
  conn,
  status,
  models,
  userProfile,
  busy,
  onClose,
  onModeChange,
  onAllowFakeIpChange,
  onSelectModel,
  onRefreshModels,
  onUpdateUserProfile,
  onUploadUserAvatar,
  onWeatherUpdated,
}: SettingsModalProps) {
  const [tab, setTab] = useState<"models" | "mcp" | "feeds" | "profile">(initialTab);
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

  // User profile form
  const [userNameInput, setUserNameInput] = useState(userProfile.name);
  const [uploadingAvatar, setUploadingAvatar] = useState(false);
  const avatarInputRef = useRef<HTMLInputElement | null>(null);

  // Dual-city weather settings (in Profile tab)
  const [weatherCities, setWeatherCities] = useState<WeatherCityConfig[]>([]);
  const [weatherSnaps, setWeatherSnaps] = useState<WeatherSnapshot[]>([]);
  const [cityInput, setCityInput] = useState("");
  const [weatherBusy, setWeatherBusy] = useState(false);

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
    }
  }, [open, initialTab, userProfile.name, models?.active_model, conn]);

  if (!open) return null;

  const activeProfileName = models?.active_profile || "";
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

  const runSwitch = async (action: () => Promise<void>, successMessage: string, fallbackError: string) => {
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
    const def = providersMap["openai-compatible"] || Object.values(providersMap)[0];
    setFormName("");
    setFormProvider("openai-compatible");
    setFormModel(def?.default_model || "");
    setFormBaseUrl(def?.default_base_url || "");
    setFormApiKey("");
    setFormThinking("medium");
    setFormCtx("1000000");
    setShowAddForm(true);
    setError("");
    setInfo("");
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

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm"
      onClick={onClose}
    >
      <div
        className="flex max-h-[86vh] w-full max-w-xl flex-col overflow-hidden rounded-2xl border border-[#22303c] bg-[#17212b] shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header + Tabs */}
        <div className="flex items-center justify-between border-b border-[#22303c] px-5 py-3.5">
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => {
                setTab("models");
                setError("");
                setInfo("");
              }}
              className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
                tab === "models"
                  ? "bg-[#2b5278] text-white"
                  : "text-[#8ea1b5] hover:bg-white/[0.05] hover:text-white"
              }`}
            >
              模型与权限
            </button>
            <button
              type="button"
              onClick={() => {
                setTab("mcp");
                setError("");
                setInfo("");
              }}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
                tab === "mcp"
                  ? "bg-[#2b5278] text-white"
                  : "text-[#8ea1b5] hover:bg-white/[0.05] hover:text-white"
              }`}
            >
              <Plug className="h-3.5 w-3.5" />
              MCP / 连接器
            </button>
            <button
              type="button"
              onClick={() => {
                setTab("feeds");
                setError("");
                setInfo("");
              }}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
                tab === "feeds"
                  ? "bg-[#2b5278] text-white"
                  : "text-[#8ea1b5] hover:bg-white/[0.05] hover:text-white"
              }`}
            >
              <Rss className="h-3.5 w-3.5" />
              信息源 / 简报
            </button>
            <button
              type="button"
              onClick={() => {
                setTab("profile");
                setError("");
                setInfo("");
              }}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
                tab === "profile"
                  ? "bg-[#2b5278] text-white"
                  : "text-[#8ea1b5] hover:bg-white/[0.05] hover:text-white"
              }`}
            >
              <User className="h-3.5 w-3.5" />
              个人头像与资料
            </button>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1.5 text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Body */}
        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto p-5 text-xs">
          {error && (
            <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-rose-200">
              {error}
            </div>
          )}
          {info && (
            <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-3 py-2 text-emerald-200">
              {info}
            </div>
          )}

          {tab === "models" ? (
            <>
              {/* Permission Mode */}
              <div>
                <div className="mb-2 font-semibold text-white">权限模式</div>
                <div className="grid grid-cols-4 gap-2">
                  {(["turbo", "default", "strict", "plan"] as const).map((m) => (
                    <button
                      key={m}
                      type="button"
                      disabled={busy || switching}
                      onClick={() =>
                        void runSwitch(
                          () => onModeChange(m),
                          `已切换权限模式为 ${m}`,
                          "切换权限模式失败"
                        )
                      }
                      className={`inline-flex items-center justify-center gap-1 rounded-xl py-2 font-medium transition ${
                        status?.permission_mode === m
                          ? m === "turbo"
                            ? "bg-amber-500 text-slate-950"
                            : "bg-[#2b5278] text-white"
                          : "bg-[#0e1621] text-slate-300 hover:bg-[#22303c]"
                      }`}
                    >
                      {m === "turbo" && <Zap className="h-3 w-3" />}
                      {m}
                    </button>
                  ))}
                </div>
              </div>

              {/* Proxy Fake-IP Compatibility */}
              <div className="flex items-center justify-between gap-3 rounded-xl border border-[#22303c] bg-[#0e1621]/80 px-3.5 py-2.5">
                <div className="min-w-0">
                  <div className="font-semibold text-white">允许代理 Fake-IP (198.18.0.0/15)</div>
                  <div className="mt-0.5 text-[11px] text-[#8ea1b5]">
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
                      ? "bg-emerald-500/20 text-emerald-300 ring-1 ring-emerald-500/40 hover:bg-emerald-500/30"
                      : "bg-[#17212b] text-slate-300 ring-1 ring-[#22303c] hover:bg-[#22303c]"
                  }`}
                >
                  {status?.allow_fake_ip ? "已开启" : "已关闭"}
                </button>
              </div>

              {/* Profiles List */}
              <div>
                <div className="mb-2 flex items-center justify-between">
                  <span className="font-semibold text-white">模型 Profile</span>
                  <button
                    type="button"
                    onClick={openNewProfileForm}
                    disabled={busy}
                    className="inline-flex items-center gap-1 rounded-lg bg-[#2b5278] px-2.5 py-1 text-[11px] font-medium text-white hover:bg-[#386996] disabled:opacity-40"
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
                            ? "border-[#5288c1] bg-[#2b5278]/40 text-white"
                            : "border-[#22303c] bg-[#0e1621] text-slate-300 hover:border-[#354c61]"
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
                            <span className="font-semibold">{name}</span>
                            <span className="rounded bg-white/[0.06] px-1.5 py-0.5 text-[10px] text-[#8ea1b5]">
                              {prof.provider}
                            </span>
                            <span className="text-[10px] text-[#6c7f92]">
                              ctx {Math.round((prof.context_window || 1_000_000) / 1000)}k
                            </span>
                          </div>
                          <div className="mt-0.5 truncate text-[11px] text-[#9ec4e6]">
                            {prof.model}
                          </div>
                        </button>
                        {!active && Object.keys(models?.profiles || {}).length > 1 && (
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => void handleDeleteProfile(name)}
                            className="rounded-lg p-1.5 text-[#6c7f92] hover:bg-rose-500/15 hover:text-rose-300"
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
                <div className="rounded-xl border border-[#22303c] bg-[#0e1621]/80 p-3.5">
                  <div className="mb-2 flex items-center justify-between">
                    <span className="font-semibold text-white">
                      在「{activeProfileName}」中切换具体模型
                    </span>
                    <button
                      type="button"
                      disabled={catalogLoading}
                      onClick={() => void handleLoadCatalog(activeProfileName)}
                      className="inline-flex items-center gap-1 rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1 text-[11px] text-[#6ab2f2] hover:border-[#5288c1]/60"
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
                        if (e.key === "Enter") {
                          e.preventDefault();
                          void handleApplyCustomModel();
                        }
                      }}
                      placeholder="输入或选择模型 ID，如 deepseek/deepseek-chat 或 gemini-2.5-pro"
                      className="flex-1 rounded-lg border border-[#22303c] bg-[#17212b] px-3 py-1.5 text-xs text-white outline-none focus:border-[#5288c1]"
                    />
                    <button
                      type="button"
                      disabled={busy || !customModelInput.trim()}
                      onClick={() => void handleApplyCustomModel()}
                      className="rounded-lg bg-[#2b5278] px-3 py-1.5 font-medium text-white hover:bg-[#386996] disabled:opacity-40"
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
                        className="mb-1.5 w-full rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1 text-[11px] text-white placeholder-[#6c7f92] outline-none focus:border-[#5288c1]"
                      />
                      <div className="max-h-40 space-y-1 overflow-y-auto rounded-lg border border-[#22303c] bg-[#131e2a] p-1.5">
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
                                ? "bg-[#2b5278] text-white"
                                : "text-slate-300 hover:bg-white/[0.06]"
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
                  <div className="mb-2 font-semibold text-white">推理强度</div>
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
                        className={`rounded-lg py-1.5 text-[11px] font-medium transition ${
                          models.thinking_level === lvl
                            ? "bg-[#5288c1] text-white"
                            : "bg-[#0e1621] text-slate-300 hover:bg-[#22303c]"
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
                  className="space-y-3 rounded-2xl border border-[#5288c1]/50 bg-[#0e1621] p-4"
                >
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-white">添加 / 更新模型 Profile</span>
                    <button
                      type="button"
                      onClick={() => setShowAddForm(false)}
                      className="text-[#8ea1b5] hover:text-white"
                    >
                      <X className="h-4 w-4" />
                    </button>
                  </div>

                  <div className="grid grid-cols-2 gap-2.5">
                    <div>
                      <label className="mb-1 block text-[11px] text-[#8ea1b5]">配置名称 *</label>
                      <input
                        value={formName}
                        onChange={(e) => setFormName(e.target.value)}
                        placeholder="如 claude / gemini / local"
                        className="w-full rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1.5 text-white outline-none focus:border-[#5288c1]"
                      />
                    </div>
                    <div>
                      <label className="mb-1 block text-[11px] text-[#8ea1b5]">Provider *</label>
                      <select
                        value={formProvider}
                        onChange={(e) => handleProviderSelect(e.target.value)}
                        className="w-full rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1.5 text-white outline-none focus:border-[#5288c1]"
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
                    <label className="mb-1 block text-[11px] text-[#8ea1b5]">Model ID *</label>
                    <input
                      value={formModel}
                      onChange={(e) => setFormModel(e.target.value)}
                      placeholder="如 gpt-4o / deepseek-reasoner / claude-sonnet-4-5"
                      className="w-full rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1.5 text-white outline-none focus:border-[#5288c1]"
                    />
                  </div>

                  <div>
                    <label className="mb-1 block text-[11px] text-[#8ea1b5]">Base URL</label>
                    <input
                      value={formBaseUrl}
                      onChange={(e) => setFormBaseUrl(e.target.value)}
                      placeholder="https://api.openai.com/v1"
                      className="w-full rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1.5 text-white outline-none focus:border-[#5288c1]"
                    />
                  </div>

                  <div className="grid grid-cols-2 gap-2.5">
                    <div>
                      <label className="mb-1 block text-[11px] text-[#8ea1b5]">API Key（选填/本地网关留空）</label>
                      <input
                        type="password"
                        value={formApiKey}
                        onChange={(e) => setFormApiKey(e.target.value)}
                        placeholder="sk-..."
                        className="w-full rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1.5 text-white outline-none focus:border-[#5288c1]"
                      />
                    </div>
                    <div>
                      <label className="mb-1 block text-[11px] text-[#8ea1b5]">上下文窗口 (tokens)</label>
                      <input
                        type="number"
                        value={formCtx}
                        onChange={(e) => setFormCtx(e.target.value)}
                        className="w-full rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1.5 text-white outline-none focus:border-[#5288c1]"
                      />
                    </div>
                  </div>

                  <div className="flex justify-end gap-2 pt-1">
                    <button
                      type="button"
                      onClick={() => setShowAddForm(false)}
                      className="rounded-lg px-3 py-1.5 text-[#8ea1b5] hover:bg-white/[0.06]"
                    >
                      取消
                    </button>
                    <button
                      type="submit"
                      disabled={savingProfile}
                      className="rounded-lg bg-[#2b5278] px-4 py-1.5 font-medium text-white hover:bg-[#386996] disabled:opacity-40"
                    >
                      {savingProfile ? "保存中..." : "保存并启用"}
                    </button>
                  </div>
                </form>
              )}
            </>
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
            /* User Profile & Custom Avatar Tab */
            <div className="space-y-5">
              <div className="flex items-center gap-4 rounded-2xl border border-[#22303c] bg-[#0e1621]/80 p-4">
                <UserAvatar
                  conn={conn}
                  name={userNameInput || userProfile.name}
                  color={userProfile.avatar_color}
                  artifactId={userProfile.avatar_artifact_id}
                  size={64}
                />
                <div className="flex-1 space-y-2">
                  <div className="text-sm font-semibold text-white">我的头像</div>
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
                      className="inline-flex items-center gap-1.5 rounded-lg bg-[#2b5278] px-3 py-1.5 text-xs font-medium text-white hover:bg-[#386996] disabled:opacity-40"
                    >
                      <Camera className="h-3.5 w-3.5" />
                      {uploadingAvatar ? "上传中..." : "上传本地图片"}
                    </button>
                    {userProfile.avatar_artifact_id && (
                      <button
                        type="button"
                        onClick={() => void onUpdateUserProfile({ avatar_artifact_id: "" })}
                        className="rounded-lg border border-[#22303c] px-3 py-1.5 text-xs text-[#8ea1b5] hover:bg-white/[0.06] hover:text-white"
                      >
                        恢复默认文字头像
                      </button>
                    )}
                  </div>
                </div>
              </div>

              <div>
                <label className="mb-1.5 block font-semibold text-white">我的称呼</label>
                <div className="flex gap-2">
                  <input
                    value={userNameInput}
                    onChange={(e) => setUserNameInput(e.target.value)}
                    placeholder="如 Nelx / 你"
                    className="flex-1 rounded-xl border border-[#22303c] bg-[#0e1621] px-3 py-2 text-sm text-white outline-none focus:border-[#5288c1]"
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
                    className="rounded-xl bg-[#2b5278] px-4 py-2 text-xs font-medium text-white hover:bg-[#386996]"
                  >
                    保存
                  </button>
                </div>
              </div>

              <div>
                <div className="mb-2 font-semibold text-white">默认头像底色</div>
                <div className="flex flex-wrap gap-2">
                  {BOT_AVATAR_COLORS.map((c) => (
                    <button
                      key={c}
                      type="button"
                      onClick={() => void onUpdateUserProfile({ avatar_color: c })}
                      className={`h-8 w-8 rounded-full transition ${
                        userProfile.avatar_color === c ? "ring-2 ring-white ring-offset-2 ring-offset-[#17212b]" : ""
                      }`}
                      style={{ backgroundColor: c }}
                    />
                  ))}
                </div>
              </div>

              {/* Dual-City Weather Management */}
              <div className="rounded-2xl border border-[#22303c] bg-[#0e1621]/80 p-4">
                <div className="mb-2 flex items-center justify-between gap-2">
                  <div>
                    <div className="flex items-center gap-1.5 font-semibold text-white">
                      <CloudSun className="h-4 w-4 text-amber-300" />
                      首页天气与每日问候（最多 2 个城市）
                    </div>
                    <div className="mt-0.5 text-[11px] text-[#8ea1b5]">
                      支持系统位置权限定位 + 再加 1 个关注城市；也可以直接在聊天里对 Piro-bot 说「把天气城市改成北京和上海」。
                    </div>
                  </div>
                  <button
                    type="button"
                    disabled={weatherBusy}
                    onClick={() => void handleLocateWeatherCity()}
                    className="inline-flex shrink-0 items-center gap-1 rounded-lg bg-[#2b5278] px-2.5 py-1.5 text-[11px] font-medium text-white hover:bg-[#386996] disabled:opacity-40"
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
                          className="flex items-center justify-between gap-2 rounded-xl border border-[#22303c] bg-[#17212b] px-3 py-2"
                        >
                          <div className="min-w-0 flex-1">
                            <div className="flex items-center gap-1.5">
                              <span className="font-semibold text-white">{city.name}</span>
                              {city.is_current_location && (
                                <span className="rounded bg-[#2b5278]/50 px-1.5 py-0.5 text-[10px] text-[#9ec4e6]">
                                  当前定位
                                </span>
                              )}
                              {snap && !snap.error && snap.temperature_c !== null && (
                                <span className="text-[11px] text-amber-200">
                                  {snap.condition} {Math.round(snap.temperature_c)}°C
                                </span>
                              )}
                            </div>
                            <div className="mt-0.5 text-[10.5px] text-[#6c7f92]">
                              {snap?.advice || `${city.latitude.toFixed(2)}, ${city.longitude.toFixed(2)}`}
                            </div>
                          </div>
                          <button
                            type="button"
                            disabled={weatherBusy}
                            onClick={() => void handleRemoveWeatherCity(idx)}
                            className="rounded-lg p-1.5 text-[#6c7f92] hover:bg-rose-500/15 hover:text-rose-300"
                            title="移除城市"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </button>
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <div className="mb-3 rounded-xl border border-dashed border-[#22303c] px-3 py-3 text-center text-[11px] text-[#6c7f92]">
                    尚未设置天气城市，点击右上角「获取当前位置」或在下方输入城市名添加。
                  </div>
                )}

                <div className="flex gap-2">
                  <input
                    value={cityInput}
                    onChange={(e) => setCityInput(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") {
                        e.preventDefault();
                        void handleAddWeatherCity();
                      }
                    }}
                    placeholder={
                      weatherCities.length >= 2
                        ? "已满 2 城，输入新城市将替换第 2 个城市"
                        : "输入城市名，如 北京 / 上海 / 深圳 / Tokyo"
                    }
                    className="flex-1 rounded-lg border border-[#22303c] bg-[#17212b] px-3 py-1.5 text-xs text-white outline-none focus:border-[#5288c1]"
                  />
                  <button
                    type="button"
                    disabled={weatherBusy || !cityInput.trim()}
                    onClick={() => void handleAddWeatherCity()}
                    className="rounded-lg bg-[#2b5278] px-3 py-1.5 text-xs font-medium text-white hover:bg-[#386996] disabled:opacity-40"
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
  );
}
