"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  CheckCircle2,
  ExternalLink,
  Loader2,
  Mic,
  Radio,
  Sparkles,
  Volume2,
  XCircle,
} from "lucide-react";
import {
  fetchVoiceConfig,
  saveVoiceConfig,
  testVoiceConnection,
} from "@/lib/api";
import type {
  ConnectionInfo,
  VoiceCapsuleAction,
  VoiceConfigResponse,
  VoicePostAction,
  VoicePresetInfo,
  VoiceTestResult,
} from "@/lib/types";

interface VoiceSettingsTabProps {
  conn: ConnectionInfo;
  onError: (msg: string) => void;
  onInfo: (msg: string) => void;
  onConfigChanged?: (res: VoiceConfigResponse) => void;
}

export function VoiceSettingsTab({ conn, onError, onInfo, onConfigChanged }: VoiceSettingsTabProps) {
  const [snapshot, setSnapshot] = useState<VoiceConfigResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [clearingKey, setClearingKey] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<VoiceTestResult | null>(null);
  const onErrorRef = useRef(onError);
  onErrorRef.current = onError;

  const [enabled, setEnabled] = useState(false);
  const [preset, setPreset] = useState("siliconflow");
  const [baseUrl, setBaseUrl] = useState("https://api.siliconflow.cn/v1");
  const [model, setModel] = useState("FunAudioLLM/SenseVoiceSmall");
  const [apiKey, setApiKey] = useState("");
  const [reuseProfileKey, setReuseProfileKey] = useState(true);
  const [language, setLanguage] = useState("zh");
  const [polishEnabled, setPolishEnabled] = useState(true);
  const [postAction, setPostAction] = useState<VoicePostAction>("fill");
  const [capsuleAction, setCapsuleAction] = useState<VoiceCapsuleAction>("chief_send");

  const applySnapshot = useCallback((res: VoiceConfigResponse) => {
    setSnapshot(res);
    setEnabled(res.config.enabled);
    setPreset(res.config.preset);
    setBaseUrl(res.config.base_url);
    setModel(res.config.model);
    setReuseProfileKey(res.config.reuse_profile_key);
    setLanguage(res.config.language || "zh");
    setPolishEnabled(res.config.polish_enabled);
    setPostAction(res.config.post_action || "fill");
    setCapsuleAction(res.config.capsule_action || "chief_send");
  }, []);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    fetchVoiceConfig(conn)
      .then((res) => {
        if (!cancelled) applySnapshot(res);
      })
      .catch((err) => {
        if (!cancelled) onErrorRef.current(err instanceof Error ? err.message : "加载语音配置失败");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [applySnapshot, conn]);

  const selectPreset = (p: VoicePresetInfo) => {
    setPreset(p.id);
    if (p.base_url) setBaseUrl(p.base_url);
    if (p.model) setModel(p.model);
    setTestResult(null);
  };

  const handleOneClickEnable = async () => {
    const sug = snapshot?.suggestion;
    if (!sug || saving) return;
    setSaving(true);
    onError("");
    onInfo("");
    try {
      const next = await saveVoiceConfig(conn, {
        enabled: true,
        preset: sug.preset,
        base_url: sug.base_url,
        model: sug.model,
        reuse_profile_key: true,
        polish_enabled: true,
        post_action: "fill",
        capsule_action: "chief_send",
      });
      applySnapshot(next);
      onConfigChanged?.(next);
      onInfo(`已复用「${sug.profile_name}」的 API Key 并开启语音输入！`);
    } catch (err) {
      onError(err instanceof Error ? err.message : "一键启用失败");
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async () => {
    if (testing) return;
    setTesting(true);
    setTestResult(null);
    onError("");
    try {
      const res = await testVoiceConnection(conn, {
        preset,
        base_url: baseUrl.trim(),
        model: model.trim(),
        api_key: apiKey.trim() || undefined,
        reuse_profile_key: reuseProfileKey,
        language,
      });
      setTestResult(res);
    } catch (err) {
      setTestResult({
        ok: false,
        code: "client_error",
        latency_ms: 0,
        message: err instanceof Error ? err.message : "测试失败",
        hint: "请确认本地引擎运行正常。",
      });
    } finally {
      setTesting(false);
    }
  };

  const handleClearKey = async () => {
    if (clearingKey || saving) return;
    setClearingKey(true);
    onError("");
    onInfo("");
    try {
      const next = await saveVoiceConfig(conn, { clear_api_key: true });
      applySnapshot(next);
      onConfigChanged?.(next);
      setApiKey("");
      onInfo("已清除单独保存的语音 API Key。");
    } catch (err) {
      onError(err instanceof Error ? err.message : "清除语音 API Key 失败");
    } finally {
      setClearingKey(false);
    }
  };

  const handleSave = async () => {
    if (saving) return;
    setSaving(true);
    onError("");
    onInfo("");
    try {
      const next = await saveVoiceConfig(conn, {
        enabled,
        preset,
        base_url: baseUrl.trim(),
        model: model.trim(),
        api_key: apiKey.trim() || undefined,
        reuse_profile_key: reuseProfileKey,
        language,
        polish_enabled: polishEnabled,
        post_action: postAction,
        capsule_action: capsuleAction,
      });
      applySnapshot(next);
      onConfigChanged?.(next);
      setApiKey("");
      onInfo("语音输入设置已保存。");
    } catch (err) {
      onError(err instanceof Error ? err.message : "保存语音设置失败");
    } finally {
      setSaving(false);
    }
  };

  const presets = snapshot?.presets || [];
  const activePreset = presets.find((p) => p.id === preset);
  const canTryCapsule = Boolean(
    typeof window !== "undefined" && window.paDesktop?.toggleVoiceCapsule
  );

  return (
    <div className="space-y-5 text-xs">
      {/* 1-Click Reuse Banner */}
      {snapshot?.suggestion && !enabled && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[var(--accent-primary)]/35 bg-[var(--accent-soft)] p-3.5">
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-1.5 font-semibold text-[var(--accent-text)]">
              <Sparkles className="h-3.5 w-3.5" />
              <span>检测到可复用的模型 API Key</span>
            </div>
            <div className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
              可直接复用「{snapshot.suggestion.profile_name}」的密钥开启{" "}
              {snapshot.suggestion.label}，无需重复填写。
            </div>
          </div>
          <button
            type="button"
            disabled={saving}
            onClick={() => void handleOneClickEnable()}
            className="shrink-0 rounded-xl bg-[var(--accent-primary)] px-3.5 py-1.5 text-[11px] font-semibold text-white transition hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
          >
            {saving ? "启用中..." : "一键启用"}
          </button>
        </div>
      )}

      {/* Enable Toggle */}
      <div className="flex items-center justify-between gap-3 rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-4">
        <div className="min-w-0">
          <div className="flex items-center gap-2 font-semibold text-[var(--text-primary)]">
            <Mic className="h-4 w-4 text-[var(--accent-text)]" />
            <span>启用语音输入（Voice-to-Agent）</span>
            {snapshot?.ready && (
              <span className="rounded border border-emerald-500/30 bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300">
                已就绪
              </span>
            )}
          </div>
          <p className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
            前端原生采集 16kHz 单声道 WAV（无需 ffmpeg），支持 AI 口语润色、音频附件自动转写与全局浮窗胶囊（Ctrl+Shift+V）。
          </p>
        </div>
        <button
          type="button"
          onClick={() => setEnabled((v) => !v)}
          className={`shrink-0 rounded-lg px-3 py-1.5 text-[11px] font-semibold transition ${
            enabled
              ? "bg-[var(--accent-primary)] text-white hover:bg-[var(--accent-primary-hover)]"
              : "bg-[var(--bg-surface)] text-[var(--text-secondary)] ring-1 ring-[var(--border-subtle)]"
          }`}
        >
          {enabled ? "已开启" : "已关闭"}
        </button>
      </div>

      {/* Presets */}
      <div>
        <div className="mb-2 font-semibold text-[var(--text-primary)]">选择语音识别服务</div>
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
          {presets.map((p) => {
            const active = preset === p.id;
            return (
              <button
                key={p.id}
                type="button"
                onClick={() => selectPreset(p)}
                className={`rounded-xl border p-3 text-left transition ${
                  active
                    ? "border-[var(--accent-primary)] bg-[var(--accent-soft)] ring-1 ring-[var(--accent-primary)]/40"
                    : "border-[var(--border-subtle)] bg-[var(--bg-input)] hover:border-[var(--border-strong)]"
                }`}
              >
                <div className="font-semibold text-[var(--text-primary)]">{p.label}</div>
                <div className="mt-0.5 line-clamp-2 text-[10.5px] text-[var(--text-secondary)]">
                  {p.description}
                </div>
              </button>
            );
          })}
        </div>
      </div>

      {/* Connection Fields */}
      <div className="space-y-3 rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-4">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div>
            <label className="mb-1 block font-medium text-[var(--text-secondary)]">
              接口地址（Base URL）
            </label>
            <input
              value={baseUrl}
              onChange={(e) => setBaseUrl(e.target.value)}
              placeholder="https://api.siliconflow.cn/v1"
              className="w-full rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-[11.5px] text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
            />
          </div>
          <div>
            <label className="mb-1 block font-medium text-[var(--text-secondary)]">
              识别模型名称
            </label>
            <input
              value={model}
              onChange={(e) => setModel(e.target.value)}
              placeholder="FunAudioLLM/SenseVoiceSmall"
              className="w-full rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-[11.5px] text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
            />
          </div>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-[1fr_140px]">
          <div>
            <div className="mb-1 flex flex-wrap items-center justify-between gap-2">
              <label className="font-medium text-[var(--text-secondary)]">
                API Key{" "}
                {snapshot?.config.has_api_key && (
                  <span className="inline-flex items-center gap-1.5 text-emerald-600 dark:text-emerald-300">
                    <span>（已单独保存，留空保持不变）</span>
                    <button
                      type="button"
                      disabled={clearingKey || saving}
                      onClick={() => void handleClearKey()}
                      className="text-rose-500 hover:underline disabled:opacity-40"
                    >
                      {clearingKey ? "清除中..." : "清除密钥"}
                    </button>
                  </span>
                )}
                {!snapshot?.config.has_api_key && snapshot?.key_source?.startsWith("profile:") && (
                  <span className="text-[var(--accent-text)]">
                    （当前复用 {snapshot.key_source.slice(8)}）
                  </span>
                )}
              </label>
              {activePreset?.key_guide_url && (
                <a
                  href={activePreset.key_guide_url}
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex items-center gap-1 text-[11px] font-medium text-[var(--accent-text)] hover:underline"
                >
                  <span>获取 API Key</span>
                  <ExternalLink className="h-3 w-3" />
                </a>
              )}
            </div>
            <input
              type="password"
              autoComplete="off"
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              placeholder="sk-...（独立加密隔离在 credentials/ 快照中）"
              className="w-full rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-[11.5px] text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
            />
          </div>
          <div>
            <label className="mb-1 block font-medium text-[var(--text-secondary)]">主要语言</label>
            <select
              value={language}
              onChange={(e) => setLanguage(e.target.value)}
              className="w-full rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-2 text-[11.5px] text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
            >
              <option value="zh">中文（zh）</option>
              <option value="auto">自动检测</option>
              <option value="en">英文（en）</option>
            </select>
          </div>
        </div>

        <label className="inline-flex cursor-pointer items-center gap-2 text-[11px] text-[var(--text-secondary)]">
          <input
            type="checkbox"
            checked={reuseProfileKey}
            onChange={(e) => setReuseProfileKey(e.target.checked)}
            className="h-3.5 w-3.5 accent-[var(--accent-primary)]"
          />
          <span>自动复用同域名模型 Profile 的 API Key（未单独填写时生效）</span>
        </label>
      </div>

      {/* Murmur-style Polish & Post-Transcribe Hooks */}
      <div className="space-y-3 rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-4">
        <div className="flex items-center justify-between gap-3">
          <div>
            <div className="flex items-center gap-1.5 font-semibold text-[var(--text-primary)]">
              <Sparkles className="h-3.5 w-3.5 text-[var(--accent-text)]" />
              <span>AI 口语润色（转写后自动清理）</span>
            </div>
            <div className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
              自动去除「嗯、那个、就是说」等口癖、补全标点，并参考 MEMORY.md 中的专有名词纠偏。
            </div>
          </div>
          <button
            type="button"
            onClick={() => setPolishEnabled((v) => !v)}
            className={`shrink-0 rounded-lg px-3 py-1 text-[11px] font-semibold transition ${
              polishEnabled
                ? "bg-[var(--accent-primary)] text-white"
                : "bg-[var(--bg-surface)] text-[var(--text-secondary)] ring-1 ring-[var(--border-subtle)]"
            }`}
          >
            {polishEnabled ? "已开启" : "已关闭"}
          </button>
        </div>

        <div className="border-t border-[var(--border-subtle)] pt-3">
          <div className="mb-1.5 font-medium text-[var(--text-primary)]">
            聊天内麦克风（Alt+V）识别后动作
          </div>
          <div className="grid grid-cols-2 gap-2">
            {(
              [
                ["fill", "回填输入框（方便微调）"],
                ["send", "识别完成后直接发送 / 插话"],
              ] as const
            ).map(([val, label]) => (
              <button
                key={val}
                type="button"
                onClick={() => setPostAction(val)}
                className={`rounded-xl border px-3 py-2 text-left text-[11px] transition ${
                  postAction === val
                    ? "border-[var(--accent-primary)] bg-[var(--accent-soft)] font-semibold text-[var(--text-primary)]"
                    : "border-[var(--border-subtle)] bg-[var(--bg-surface)] text-[var(--text-secondary)]"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>

        <div className="border-t border-[var(--border-subtle)] pt-3">
          <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
            <span className="inline-flex items-center gap-1.5 font-medium text-[var(--text-primary)]">
              <Radio className="h-3.5 w-3.5 text-rose-500" />
              全局非抢焦浮窗胶囊（Ctrl+Shift+V）识别后动作
            </span>
            {canTryCapsule && (
              <button
                type="button"
                onClick={() => void window.paDesktop?.toggleVoiceCapsule?.()}
                className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1 text-[10.5px] font-medium text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
              >
                <Volume2 className="h-3 w-3" />
                <span>试用浮窗胶囊</span>
              </button>
            )}
          </div>
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
            {(
              [
                ["chief_send", "直接派给总管家后台处理"],
                ["fill_main", "唤起主窗口并填入输入框"],
                ["copy", "仅复制到剪贴板"],
              ] as const
            ).map(([val, label]) => (
              <button
                key={val}
                type="button"
                onClick={() => setCapsuleAction(val)}
                className={`rounded-xl border px-3 py-2 text-left text-[11px] transition ${
                  capsuleAction === val
                    ? "border-[var(--accent-primary)] bg-[var(--accent-soft)] font-semibold text-[var(--text-primary)]"
                    : "border-[var(--border-subtle)] bg-[var(--bg-surface)] text-[var(--text-secondary)]"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>
      </div>

      {/* Test Feedback */}
      {testResult && (
        <div
          className={`flex items-start gap-2 rounded-xl border px-3.5 py-2.5 text-[11.5px] ${
            testResult.ok
              ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-200"
              : "border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-200"
          }`}
        >
          {testResult.ok ? (
            <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-emerald-500" />
          ) : (
            <XCircle className="mt-0.5 h-4 w-4 shrink-0 text-rose-500" />
          )}
          <div className="min-w-0">
            <div className="font-semibold">{testResult.message}</div>
            {testResult.hint && <div className="mt-0.5 opacity-90">{testResult.hint}</div>}
          </div>
        </div>
      )}

      {/* Action Buttons */}
      <div className="flex flex-wrap items-center justify-end gap-2">
        <button
          type="button"
          disabled={loading || testing}
          onClick={() => void handleTest()}
          className="inline-flex items-center gap-1.5 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] px-3.5 py-2 font-medium text-[var(--text-primary)] transition hover:bg-[var(--bg-surface-hover)] disabled:opacity-40"
        >
          {testing && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
          <span>测试连接</span>
        </button>
        <button
          type="button"
          disabled={loading || saving}
          onClick={() => void handleSave()}
          className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-4 py-2 font-semibold text-white transition hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
        >
          {saving && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
          <span>保存设置</span>
        </button>
      </div>
    </div>
  );
}
