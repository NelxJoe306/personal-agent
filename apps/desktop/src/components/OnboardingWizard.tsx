"use client";

import React, { useEffect, useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  Eye,
  EyeOff,
  FolderOpen,
  Loader2,
  MapPin,
  Shield,
  Sparkles,
  User,
  X,
  Zap,
} from "lucide-react";
import { testModelConnection, upsertModelProfile } from "@/lib/api";
import {
  MODEL_PRESETS,
  suggestProfileName,
  type ModelProviderPreset,
} from "@/lib/modelPresets";
import { PERMISSION_MODES_INFO, type PermissionModeId } from "@/lib/permissionModes";
import type {
  ConnectionInfo,
  ModelConnectionTestResult,
  ModelsResponse,
  ServerStatus,
  UserProfile,
} from "@/lib/types";

interface OnboardingWizardProps {
  open: boolean;
  conn: ConnectionInfo;
  status: ServerStatus | null;
  models: ModelsResponse | null;
  userProfile: UserProfile;
  workspacePath: string;
  suggestedDefaultWorkspace: string;
  canSwitchWorkspace: boolean;
  switchingWorkspace: boolean;
  onClose: () => void;
  onComplete: () => void;
  onRefreshModels: () => Promise<void>;
  onAllowFakeIpChange: (enabled: boolean) => Promise<void>;
  onModeChange: (mode: PermissionModeId) => Promise<void>;
  onUpdateUserProfile: (updates: Partial<UserProfile>) => Promise<void>;
  onLocateWeather: () => Promise<void>;
  onSwitchWorkspace: (dirPath: string, createIfMissing?: boolean) => Promise<void>;
  onPickAndSwitchWorkspace: () => Promise<void>;
}

const STEPS = [
  { num: 1, title: "连接 AI 大脑" },
  { num: 2, title: "选择工作文件夹" },
  { num: 3, title: "使用习惯" },
] as const;

export function OnboardingWizard({
  open,
  conn,
  status,
  models,
  userProfile,
  workspacePath,
  suggestedDefaultWorkspace,
  canSwitchWorkspace,
  switchingWorkspace,
  onClose,
  onComplete,
  onRefreshModels,
  onAllowFakeIpChange,
  onModeChange,
  onUpdateUserProfile,
  onLocateWeather,
  onSwitchWorkspace,
  onPickAndSwitchWorkspace,
}: OnboardingWizardProps) {
  const [step, setStep] = useState<1 | 2 | 3>(1);

  // Step 1: Model preset + live test
  const [selectedPresetId, setSelectedPresetId] = useState<string>("deepseek");
  const [apiKey, setApiKey] = useState("");
  const [showKey, setShowKey] = useState(false);
  const [modelId, setModelId] = useState("deepseek-chat");
  const [baseUrl, setBaseUrl] = useState("https://api.deepseek.com");
  const [profileName, setProfileName] = useState("deepseek");
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<ModelConnectionTestResult | null>(null);
  const [savingModel, setSavingModel] = useState(false);
  const [step1Error, setStep1Error] = useState("");
  const [enablingProxy, setEnablingProxy] = useState(false);

  // Step 3: Permission mode + personalization
  const [selectedMode, setSelectedMode] = useState<PermissionModeId>(
    (status?.permission_mode as PermissionModeId) || "default"
  );
  const [displayName, setDisplayName] = useState(userProfile.name || "你");
  const [locatingWeather, setLocatingWeather] = useState(false);
  const [weatherStatusMsg, setWeatherStatusMsg] = useState("");
  const [step3Error, setStep3Error] = useState("");
  const [finishing, setFinishing] = useState(false);

  const selectedPreset =
    MODEL_PRESETS.find((p) => p.id === selectedPresetId) || MODEL_PRESETS[0];

  useEffect(() => {
    if (!open) return;
    setStep(1);
    setStep1Error("");
    setStep3Error("");
    setTestResult(null);
    setWeatherStatusMsg("");
    setSelectedMode((status?.permission_mode as PermissionModeId) || "default");
    setDisplayName(userProfile.name || "你");
    const defaultPreset = MODEL_PRESETS[0];
    setSelectedPresetId(defaultPreset.id);
    setModelId(defaultPreset.defaultModel);
    setBaseUrl(defaultPreset.baseUrl);
    setProfileName(
      suggestProfileName(defaultPreset.profileName, Object.keys(models?.profiles || {}))
    );
    setAdvancedOpen(Boolean(defaultPreset.showAdvancedByDefault));
    setApiKey("");
    setShowKey(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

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

  const isAlreadyConfigured = Boolean(status?.is_ready && Object.keys(models?.profiles || {}).length > 0);

  const handleSelectPreset = (preset: ModelProviderPreset) => {
    setSelectedPresetId(preset.id);
    setModelId(preset.defaultModel);
    setBaseUrl(preset.baseUrl);
    setProfileName(suggestProfileName(preset.profileName, Object.keys(models?.profiles || {})));
    setAdvancedOpen(Boolean(preset.showAdvancedByDefault));
    setTestResult(null);
    setStep1Error("");
    if (preset.id !== selectedPresetId) {
      setApiKey("");
    }
  };

  const runConnectionTest = async () => {
    setTesting(true);
    setStep1Error("");
    setStep3Error("");
    setTestResult(null);
    try {
      const res = await testModelConnection(conn, {
        provider: selectedPreset.provider,
        model: modelId.trim() || selectedPreset.defaultModel,
        base_url: baseUrl.trim() || selectedPreset.baseUrl,
        api_key: apiKey.trim(),
      });
      setTestResult(res);
    } catch (err) {
      setTestResult({
        ok: false,
        code: "request_failed",
        latency_ms: 0,
        message: err instanceof Error ? err.message : "测试请求发送失败",
        hint: "请确认桌面端本地内核仍在运行。",
      });
    } finally {
      setTesting(false);
    }
  };

  const handleEnableProxyAndRetry = async () => {
    setEnablingProxy(true);
    try {
      await onAllowFakeIpChange(true);
      await runConnectionTest();
    } catch (err) {
      setStep1Error(err instanceof Error ? err.message : "开启代理兼容失败");
    } finally {
      setEnablingProxy(false);
    }
  };

  const handleSaveModelAndNext = async () => {
    const cleanModel = modelId.trim() || selectedPreset.defaultModel;
    const cleanBase = baseUrl.trim() || selectedPreset.baseUrl;
    const cleanName = profileName.trim() || selectedPreset.profileName;
    if (selectedPreset.requiresKey && !apiKey.trim()) {
      setStep1Error("请先粘贴 API Key（如果没有，可点击上方链接前往官网获取）");
      return;
    }
    if (!cleanModel) {
      setStep1Error("请填写模型名称");
      return;
    }
    setSavingModel(true);
    setStep1Error("");
    try {
      await upsertModelProfile(conn, {
        name: cleanName,
        provider: selectedPreset.provider,
        model: cleanModel,
        base_url: cleanBase,
        api_key: apiKey.trim() || undefined,
        thinking_level: selectedPreset.thinkingLevel,
        context_window: selectedPreset.contextWindow,
      });
      await onRefreshModels();
      setStep(2);
    } catch (err) {
      setStep1Error(err instanceof Error ? err.message : "保存模型配置失败，请重试");
    } finally {
      setSavingModel(false);
    }
  };

  const handleLocateInWizard = async () => {
    setLocatingWeather(true);
    setWeatherStatusMsg("");
    try {
      await onLocateWeather();
      setWeatherStatusMsg("定位成功，主页将自动显示你所在城市的天气。");
    } catch (err) {
      setWeatherStatusMsg(err instanceof Error ? err.message : "定位失败，稍后可在设置中手动添加城市。");
    } finally {
      setLocatingWeather(false);
    }
  };

  const handleFinish = async () => {
    setFinishing(true);
    setStep3Error("");
    try {
      if (selectedMode !== (status?.permission_mode || "default")) {
        await onModeChange(selectedMode);
      }
      const cleanName = displayName.trim();
      if (cleanName && cleanName !== userProfile.name) {
        await onUpdateUserProfile({ name: cleanName });
      }
      onComplete();
    } catch (err) {
      setStep3Error(err instanceof Error ? err.message : "保存偏好设置失败，请重试");
    } finally {
      setFinishing(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-[72] flex items-center justify-center bg-[var(--bg-overlay)] p-4 backdrop-blur-sm"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        onClick={(e) => e.stopPropagation()}
        className="pa-modal-enter flex max-h-[90vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] shadow-[var(--shadow-popover)]"
      >
        {/* Header & Stepper */}
        <div className="border-b border-[var(--border-subtle)] bg-[var(--bg-sidebar)] px-6 py-4">
          <div className="flex items-center justify-between gap-3">
            <div className="flex items-center gap-2.5">
              <div className="flex h-8 w-8 items-center justify-center rounded-xl bg-[var(--accent-primary)] text-white shadow-sm">
                <Sparkles className="h-4 w-4" />
              </div>
              <div>
                <h2 className="text-sm font-semibold text-[var(--text-primary)]">
                  欢迎使用 Piro-bot · 快速上手向导
                </h2>
                <p className="text-[11px] text-[var(--text-secondary)]">
                  只需 3 步，1 分钟内完成配置即可开始使用
                </p>
              </div>
            </div>
            <button
              type="button"
              onClick={onClose}
              className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-xs text-[var(--text-muted)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
              title="稍后配置"
            >
              <span>稍后</span>
              <X className="h-3.5 w-3.5" />
            </button>
          </div>

          {/* 3-Step Indicator */}
          <div className="mt-4 flex items-center gap-2">
            {STEPS.map((s, idx) => {
              const active = step === s.num;
              const done = step > s.num;
              return (
                <React.Fragment key={s.num}>
                  <button
                    type="button"
                    onClick={() => {
                      if (done || (s.num > 1 && isAlreadyConfigured)) {
                        setStep(s.num as 1 | 2 | 3);
                      }
                    }}
                    className={`flex items-center gap-2 rounded-full px-3 py-1 text-xs font-medium transition ${
                      active
                        ? "bg-[var(--accent-primary)] text-white"
                        : done
                          ? "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300"
                          : "bg-[var(--bg-surface)] text-[var(--text-muted)]"
                    }`}
                  >
                    <span className="flex h-4 w-4 items-center justify-center rounded-full bg-black/15 text-[10px] font-bold">
                      {done ? <Check className="h-2.5 w-2.5" /> : s.num}
                    </span>
                    <span>{s.title}</span>
                  </button>
                  {idx < STEPS.length - 1 && (
                    <div className="h-px flex-1 bg-[var(--border-subtle)]" />
                  )}
                </React.Fragment>
              );
            })}
          </div>
        </div>

        {/* Body */}
        <div className="min-h-0 flex-1 overflow-y-auto p-6 text-xs">
          {step === 1 && (
            <div className="space-y-4">
              <div>
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                  选一个 AI 大脑服务商
                </h3>
                <p className="mt-1 text-[11.5px] text-[var(--text-secondary)]">
                  已内置国内直连常用服务商预设，选中后只需粘贴 API Key，无需手填复杂接口参数。
                </p>
              </div>

              {/* Preset Grid */}
              <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                {MODEL_PRESETS.map((preset) => {
                  const selected = preset.id === selectedPresetId;
                  return (
                    <button
                      key={preset.id}
                      type="button"
                      onClick={() => handleSelectPreset(preset)}
                      className={`flex flex-col items-start rounded-xl border p-2.5 text-left transition ${
                        selected
                          ? "border-[var(--accent-primary)] bg-[var(--accent-soft)] ring-1 ring-[var(--accent-primary)]/40"
                          : "border-[var(--border-subtle)] bg-[var(--bg-input)] hover:border-[var(--border-strong)]"
                      }`}
                    >
                      <div className="flex w-full items-center justify-between gap-1">
                        <span className="truncate text-xs font-semibold text-[var(--text-primary)]">
                          {preset.label}
                        </span>
                      </div>
                      <p className="mt-0.5 line-clamp-1 text-[10.5px] text-[var(--text-secondary)]">
                        {preset.shortDesc}
                      </p>
                      {preset.badge && (
                        <span className="mt-1.5 rounded-md bg-[var(--accent-primary)]/15 px-1.5 py-0.5 text-[9.5px] font-semibold text-[var(--accent-text)]">
                          {preset.badge}
                        </span>
                      )}
                    </button>
                  );
                })}
              </div>

              {/* Selected Preset Configuration Card */}
              <div className="space-y-3 rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="text-xs font-semibold text-[var(--text-primary)]">
                    配置「{selectedPreset.label}」
                  </div>
                  {selectedPreset.keyGuideUrl && (
                    <a
                      href={selectedPreset.keyGuideUrl}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-1 text-[11px] font-medium text-[var(--accent-text)] hover:underline"
                    >
                      <span>没有 Key？点此去官网获取</span>
                      <ExternalLink className="h-3 w-3" />
                    </a>
                  )}
                </div>

                {selectedPreset.requiresKey ? (
                  <div>
                    <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                      API Key（密钥仅保存在你的电脑本地）
                    </label>
                    <div className="flex items-center gap-1.5 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] px-3 py-1.5 focus-within:border-[var(--accent-primary)] focus-within:ring-2 focus-within:ring-[var(--accent-soft)]">
                      <input
                        type={showKey ? "text" : "password"}
                        value={apiKey}
                        onChange={(e) => {
                          setApiKey(e.target.value);
                          setStep1Error("");
                        }}
                        placeholder={selectedPreset.keyPlaceholder || "粘贴你的 API Key"}
                        className="min-w-0 flex-1 bg-transparent py-0.5 font-mono text-xs text-[var(--text-primary)] placeholder-[var(--text-muted)] outline-none"
                      />
                      <button
                        type="button"
                        onClick={() => setShowKey((v) => !v)}
                        className="rounded p-1 text-[var(--text-muted)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                        title={showKey ? "隐藏 Key" : "显示 Key"}
                      >
                        {showKey ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                      </button>
                    </div>
                  </div>
                ) : (
                  <div className="rounded-xl border border-emerald-500/25 bg-emerald-500/10 px-3 py-2 text-[11px] text-emerald-700 dark:text-emerald-300">
                    本机离线模式无需 API Key，请确认你已启动 Ollama（默认端口 11434）并下载了至少一个模型。
                  </div>
                )}

                {/* Collapsible Advanced Options */}
                <div>
                  <button
                    type="button"
                    onClick={() => setAdvancedOpen((v) => !v)}
                    className="inline-flex items-center gap-1 text-[11px] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                  >
                    {advancedOpen ? (
                      <ChevronDown className="h-3.5 w-3.5" />
                    ) : (
                      <ChevronRight className="h-3.5 w-3.5" />
                    )}
                    <span>高级选项（模型名称 / 接口地址）</span>
                  </button>

                  {advancedOpen && (
                    <div className="mt-2.5 space-y-2.5 border-t border-[var(--border-subtle)] pt-2.5">
                      {selectedPreset.modelOptions.length > 0 && (
                        <div className="flex flex-wrap gap-1.5">
                          {selectedPreset.modelOptions.map((opt) => (
                            <button
                              key={opt}
                              type="button"
                              onClick={() => setModelId(opt)}
                              className={`rounded-lg border px-2 py-0.5 font-mono text-[10.5px] transition ${
                                modelId === opt
                                  ? "border-[var(--accent-primary)] bg-[var(--accent-soft)] text-[var(--accent-text)]"
                                  : "border-[var(--border-subtle)] bg-[var(--bg-surface)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                              }`}
                            >
                              {opt}
                            </button>
                          ))}
                        </div>
                      )}
                      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                        <div>
                          <label className="mb-1 block text-[10.5px] text-[var(--text-muted)]">
                            模型名称 (Model ID)
                          </label>
                          <input
                            value={modelId}
                            onChange={(e) => setModelId(e.target.value)}
                            className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-[11px] text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                          />
                        </div>
                        <div>
                          <label className="mb-1 block text-[10.5px] text-[var(--text-muted)]">
                            配置备注名
                          </label>
                          <input
                            value={profileName}
                            onChange={(e) => setProfileName(e.target.value)}
                            className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[11px] text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                          />
                        </div>
                      </div>
                      <div>
                        <label className="mb-1 block text-[10.5px] text-[var(--text-muted)]">
                          接口地址 (Base URL)
                        </label>
                        <input
                          value={baseUrl}
                          onChange={(e) => setBaseUrl(e.target.value)}
                          className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-[11px] text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                        />
                      </div>
                    </div>
                  )}
                </div>

                {/* Test Connection Result */}
                {testResult && (
                  <div
                    className={`rounded-xl border px-3 py-2.5 text-[11.5px] ${
                      testResult.ok
                        ? "border-emerald-500/35 bg-emerald-500/10 text-emerald-700 dark:text-emerald-200"
                        : "border-amber-500/35 bg-amber-500/10 text-amber-700 dark:text-amber-200"
                    }`}
                  >
                    <div className="flex items-start gap-2">
                      {testResult.ok ? (
                        <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-emerald-500" />
                      ) : (
                        <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-500" />
                      )}
                      <div className="min-w-0 flex-1 space-y-1">
                        <div className="font-semibold">{testResult.message}</div>
                        {testResult.hint && <div className="opacity-90">{testResult.hint}</div>}
                        {testResult.ok &&
                          testResult.sample_models &&
                          testResult.sample_models.length > 0 &&
                          testResult.model_matched === false && (
                            <div className="flex flex-wrap gap-1 pt-1">
                              {testResult.sample_models.slice(0, 6).map((m) => (
                                <button
                                  key={m}
                                  type="button"
                                  onClick={() => setModelId(m)}
                                  className="rounded border border-emerald-500/35 bg-[var(--bg-surface)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-primary)] hover:border-emerald-500"
                                >
                                  改用 {m}
                                </button>
                              ))}
                            </div>
                          )}
                        {!testResult.ok &&
                          testResult.suggest_proxy_compat &&
                          !status?.allow_fake_ip && (
                            <button
                              type="button"
                              disabled={enablingProxy || testing}
                              onClick={() => void handleEnableProxyAndRetry()}
                              className="mt-1 inline-flex items-center gap-1 rounded-lg bg-amber-500 px-2.5 py-1 text-[11px] font-semibold text-slate-950 transition hover:bg-amber-400 disabled:opacity-50"
                            >
                              {enablingProxy ? "正在开启..." : "开启代理兼容模式并重试"}
                            </button>
                          )}
                      </div>
                    </div>
                  </div>
                )}

                {step1Error && (
                  <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-[11.5px] text-rose-600 dark:text-rose-200">
                    {step1Error}
                  </div>
                )}
              </div>
            </div>
          )}

          {step === 2 && (
            <div className="space-y-5">
              <div>
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                  选择你的专属工作文件夹
                </h3>
                <p className="mt-1 text-[11.5px] leading-relaxed text-[var(--text-secondary)]">
                  Piro-bot 默认只能在你选定的这个文件夹里读写文档和整理资料，不会乱碰电脑里的其他隐私文件。
                </p>
              </div>

              <div className="rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-4">
                <div className="flex items-center gap-2 text-[11px] font-medium text-[var(--text-muted)]">
                  <FolderOpen className="h-3.5 w-3.5 text-[var(--accent-text)]" />
                  <span>当前工作文件夹</span>
                </div>
                <div className="mt-1.5 break-all rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-xs text-[var(--text-primary)]">
                  {workspacePath || "未指定"}
                </div>

                {canSwitchWorkspace ? (
                  <div className="mt-3 flex flex-wrap gap-2">
                    {suggestedDefaultWorkspace && (
                      <button
                        type="button"
                        disabled={switchingWorkspace}
                        onClick={() => void onSwitchWorkspace(suggestedDefaultWorkspace, true)}
                        className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-3.5 py-2 text-xs font-medium text-white transition hover:bg-[var(--accent-primary-hover)] disabled:opacity-45"
                      >
                        {switchingWorkspace ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <Sparkles className="h-3.5 w-3.5" />
                        )}
                        <span>使用推荐目录（我的文档\Piro-bot 工作区）</span>
                      </button>
                    )}
                    <button
                      type="button"
                      disabled={switchingWorkspace}
                      onClick={() => void onPickAndSwitchWorkspace()}
                      className="inline-flex items-center gap-1.5 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] px-3.5 py-2 text-xs font-medium text-[var(--text-primary)] transition hover:bg-[var(--bg-surface-hover)] disabled:opacity-45"
                    >
                      <FolderOpen className="h-3.5 w-3.5 text-[var(--accent-text)]" />
                      <span>选择其他文件夹…</span>
                    </button>
                  </div>
                ) : (
                  <p className="mt-3 text-[11px] text-[var(--text-muted)]">
                    当前为网页预览模式；在桌面客户端中可随时点击左侧边栏底部文件夹图标切换工作区。
                  </p>
                )}
              </div>
            </div>
          )}

          {step === 3 && (
            <div className="space-y-5">
              <div>
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                  选一个适合你的使用习惯
                </h3>
                <p className="mt-1 text-[11.5px] text-[var(--text-secondary)]">
                  随时可以在聊天顶栏或设置中一键切换，不用担心选错。
                </p>
              </div>

              <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                {PERMISSION_MODES_INFO.map((mode) => {
                  const selected = selectedMode === mode.id;
                  return (
                    <button
                      key={mode.id}
                      type="button"
                      onClick={() => setSelectedMode(mode.id)}
                      className={`flex flex-col items-start rounded-2xl border p-3.5 text-left transition ${
                        selected
                          ? "border-[var(--accent-primary)] bg-[var(--accent-soft)] ring-1 ring-[var(--accent-primary)]/40"
                          : "border-[var(--border-subtle)] bg-[var(--bg-input)] hover:border-[var(--border-strong)]"
                      }`}
                    >
                      <div className="flex w-full items-center justify-between gap-2">
                        <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-[var(--text-primary)]">
                          {mode.id === "turbo" ? (
                            <Zap className="h-3.5 w-3.5 text-amber-500" />
                          ) : (
                            <Shield className="h-3.5 w-3.5 text-[var(--accent-text)]" />
                          )}
                          {mode.label}
                        </span>
                        {mode.badge && (
                          <span className="rounded-md bg-[var(--accent-primary)]/15 px-1.5 py-0.5 text-[10px] font-semibold text-[var(--accent-text)]">
                            {mode.badge}
                          </span>
                        )}
                      </div>
                      <p className="mt-1.5 text-[11px] leading-relaxed text-[var(--text-secondary)]">
                        {mode.shortDesc}
                      </p>
                    </button>
                  );
                })}
              </div>

              {/* Optional Personalization */}
              <div className="grid grid-cols-1 gap-3 rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-4 sm:grid-cols-2">
                <div>
                  <label className="mb-1 flex items-center gap-1 text-[11px] font-medium text-[var(--text-secondary)]">
                    <User className="h-3 w-3" />
                    <span>我希望助手怎么称呼我（选填）</span>
                  </label>
                  <input
                    value={displayName}
                    onChange={(e) => setDisplayName(e.target.value)}
                    placeholder="如 小明 / Alex"
                    className="w-full rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                  />
                </div>
                <div className="flex flex-col justify-end">
                  <button
                    type="button"
                    disabled={locatingWeather}
                    onClick={() => void handleLocateInWizard()}
                    className="inline-flex items-center justify-center gap-1.5 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-medium text-[var(--text-primary)] transition hover:bg-[var(--bg-surface-hover)] disabled:opacity-45"
                  >
                    {locatingWeather ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent-text)]" />
                    ) : (
                      <MapPin className="h-3.5 w-3.5 text-[var(--accent-text)]" />
                    )}
                    <span>{locatingWeather ? "定位中..." : "定位显示今日天气（可选）"}</span>
                  </button>
                  {weatherStatusMsg && (
                    <span className="mt-1 truncate text-[10.5px] text-[var(--text-secondary)]">
                      {weatherStatusMsg}
                    </span>
                  )}
                </div>
              </div>
              {step3Error && (
                <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-[11.5px] text-rose-600 dark:text-rose-200">
                  {step3Error}
                </div>
              )}
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="flex items-center justify-between gap-2 border-t border-[var(--border-subtle)] bg-[var(--bg-sidebar)] px-6 py-3.5">
          {step === 1 ? (
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={testing || savingModel}
                onClick={() => void runConnectionTest()}
                className="inline-flex items-center gap-1.5 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] px-3.5 py-2 text-xs font-medium text-[var(--text-primary)] transition hover:bg-[var(--bg-surface-hover)] disabled:opacity-45"
              >
                {testing && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                <span>{testing ? "测试中..." : "测试连接"}</span>
              </button>
              {isAlreadyConfigured && (
                <button
                  type="button"
                  onClick={() => setStep(2)}
                  className="rounded-xl px-2.5 py-2 text-xs text-[var(--text-secondary)] hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
                >
                  已配置，跳过 →
                </button>
              )}
            </div>
          ) : (
            <button
              type="button"
              onClick={() => setStep((s) => (s === 3 ? 2 : 1))}
              className="inline-flex items-center gap-1.5 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] px-3.5 py-2 text-xs font-medium text-[var(--text-secondary)] transition hover:bg-[var(--bg-surface-hover)] hover:text-[var(--text-primary)]"
            >
              <ArrowLeft className="h-3.5 w-3.5" />
              <span>上一步</span>
            </button>
          )}

          {step === 1 ? (
            <button
              type="button"
              disabled={savingModel}
              onClick={() => void handleSaveModelAndNext()}
              className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-4 py-2 text-xs font-semibold text-white transition hover:bg-[var(--accent-primary-hover)] disabled:opacity-45"
            >
              {savingModel && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
              <span>{savingModel ? "保存中..." : "保存并下一步"}</span>
              <ArrowRight className="h-3.5 w-3.5" />
            </button>
          ) : step === 2 ? (
            <button
              type="button"
              disabled={switchingWorkspace}
              onClick={() => setStep(3)}
              className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-4 py-2 text-xs font-semibold text-white transition hover:bg-[var(--accent-primary-hover)] disabled:opacity-45"
            >
              <span>下一步</span>
              <ArrowRight className="h-3.5 w-3.5" />
            </button>
          ) : (
            <button
              type="button"
              disabled={finishing}
              onClick={() => void handleFinish()}
              className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-5 py-2 text-xs font-semibold text-white transition hover:bg-[var(--accent-primary-hover)] disabled:opacity-45"
            >
              {finishing ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Check className="h-3.5 w-3.5" />
              )}
              <span>完成配置，开始使用</span>
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
