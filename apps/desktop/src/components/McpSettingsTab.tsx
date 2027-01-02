"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  KeyRound,
  Pencil,
  Plug,
  Plus,
  RefreshCw,
  ShieldCheck,
  Trash2,
} from "lucide-react";
import {
  deleteMcpSecret,
  deleteMcpServer,
  fetchMcpSnapshot,
  reloadMcp,
  upsertMcpSecret,
  upsertMcpServer,
} from "@/lib/api";
import {
  extractPlaceholderSecretNames,
  kvRowsToMap,
  mapToKvRows,
  type McpKvRow,
} from "@/lib/mcpHelpers";
import type {
  ConnectionInfo,
  McpPresetSecretField,
  McpPresetTemplate,
  McpServerRecord,
  McpSnapshotResponse,
} from "@/lib/types";
import { HerdrSettingsCard } from "./HerdrSettingsCard";

interface McpSettingsTabProps {
  conn: ConnectionInfo;
  busy: boolean;
  onError: (msg: string) => void;
  onInfo: (msg: string) => void;
}

export function McpSettingsTab({ conn, busy, onError, onInfo }: McpSettingsTabProps) {
  const [snapshot, setSnapshot] = useState<McpSnapshotResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [reloading, setReloading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [expandedTools, setExpandedTools] = useState<Record<string, boolean>>({});

  // Server editor state
  const [showForm, setShowForm] = useState(false);
  const [editingName, setEditingName] = useState<string | null>(null);
  const [activePresetMeta, setActivePresetMeta] = useState<Record<string, McpPresetSecretField>>({});
  const [formName, setFormName] = useState("");
  const [formTransport, setFormTransport] = useState<"stdio" | "http">("stdio");
  const [formCommand, setFormCommand] = useState("npx");
  const [formArgsText, setFormArgsText] = useState("");
  const [formCwd, setFormCwd] = useState("");
  const [formUrl, setFormUrl] = useState("");
  const [formPrefix, setFormPrefix] = useState("");
  const [formEnabled, setFormEnabled] = useState(true);
  const [formEnvRows, setFormEnvRows] = useState<McpKvRow[]>([]);
  const [formHeaderRows, setFormHeaderRows] = useState<McpKvRow[]>([]);
  const [formSecretInputs, setFormSecretInputs] = useState<Record<string, string>>({});

  // Standalone secret vault form
  const [vaultName, setVaultName] = useState("");
  const [vaultValue, setVaultValue] = useState("");
  const [savingSecret, setSavingSecret] = useState(false);

  const loadSnapshot = useCallback(async () => {
    setLoading(true);
    try {
      const data = await fetchMcpSnapshot(conn);
      setSnapshot(data);
    } catch (err) {
      onError(err instanceof Error ? err.message : "加载 MCP 配置失败");
    } finally {
      setLoading(false);
    }
  }, [conn, onError]);

  useEffect(() => {
    void loadSnapshot();
  }, [loadSnapshot]);

  const configuredSecretSet = useMemo(
    () => new Set((snapshot?.secrets || []).map((s) => s.name)),
    [snapshot?.secrets]
  );

  const referencedSecretsInForm = useMemo(() => {
    const activeRows = formTransport === "stdio" ? formEnvRows : formHeaderRows;
    return extractPlaceholderSecretNames(activeRows);
  }, [formTransport, formEnvRows, formHeaderRows]);

  const applyPreset = (preset: McpPresetTemplate) => {
    setEditingName(null);
    setFormName(preset.name);
    setFormTransport(preset.transport);
    setFormCommand(preset.command || "");
    setFormArgsText((preset.args || []).join("\n"));
    setFormCwd("");
    setFormUrl(preset.url || "");
    setFormPrefix(preset.prefix || preset.name);
    setFormEnabled(true);
    setFormEnvRows(mapToKvRows(preset.env));
    setFormHeaderRows(mapToKvRows(preset.headers));
    setFormSecretInputs({});
    const metaMap: Record<string, McpPresetSecretField> = {};
    for (const req of preset.required_secrets || []) {
      metaMap[req.name] = req;
    }
    setActivePresetMeta(metaMap);
    setShowForm(true);
    onError("");
    onInfo("");
  };

  const openEditServer = (srv: McpServerRecord) => {
    setEditingName(srv.name);
    setFormName(srv.name);
    setFormTransport(srv.transport);
    setFormCommand(srv.command || "");
    setFormArgsText((srv.args || []).join("\n"));
    setFormCwd(srv.cwd || "");
    setFormUrl(srv.url || "");
    setFormPrefix(srv.prefix || srv.name);
    setFormEnabled(srv.enabled);
    setFormEnvRows(mapToKvRows(srv.env));
    setFormHeaderRows(mapToKvRows(srv.headers));
    setFormSecretInputs({});
    const matchingPreset = (snapshot?.presets || []).find((p) => p.name === srv.name);
    const metaMap: Record<string, McpPresetSecretField> = {};
    for (const req of matchingPreset?.required_secrets || []) {
      metaMap[req.name] = req;
    }
    setActivePresetMeta(metaMap);
    setShowForm(true);
    onError("");
    onInfo("");
  };

  const handleReload = async () => {
    if (reloading || busy) return;
    setReloading(true);
    onError("");
    onInfo("");
    try {
      const next = await reloadMcp(conn);
      setSnapshot(next);
      const connectedCount = next.servers.filter((s) => s.state === "connected").length;
      const toolCount = next.servers.reduce((acc, s) => acc + s.tool_names.length, 0);
      onInfo(`MCP 已热重载：已连接 ${connectedCount}/${next.servers.length} 个服务，共 ${toolCount} 个工具。`);
    } catch (err) {
      onError(err instanceof Error ? err.message : "重载 MCP 失败");
    } finally {
      setReloading(false);
    }
  };

  const handleSaveServer = async (e: React.FormEvent) => {
    e.preventDefault();
    if (saving) return;
    const cleanName = formName.trim();
    if (!cleanName) {
      onError("请填写 MCP 服务名称（如 notion、github）。");
      return;
    }
    if (formTransport === "stdio" && !formCommand.trim()) {
      onError("Stdio MCP 需要填写启动命令（如 npx、uvx、python）。");
      return;
    }
    if (formTransport === "http" && !formUrl.trim()) {
      onError("HTTP MCP 需要填写远程服务 URL（http:// 或 https://）。");
      return;
    }

    const args = formArgsText
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
    const secretsPayload: Record<string, string> = {};
    for (const secName of referencedSecretsInForm) {
      const val = (formSecretInputs[secName] || "").trim();
      if (val) secretsPayload[secName] = val;
    }

    setSaving(true);
    onError("");
    onInfo("");
    try {
      const next = await upsertMcpServer(conn, {
        name: cleanName,
        transport: formTransport,
        command: formTransport === "stdio" ? formCommand.trim() : "",
        args: formTransport === "stdio" ? args : [],
        cwd: formTransport === "stdio" ? formCwd.trim() : "",
        url: formTransport === "http" ? formUrl.trim() : "",
        env: formTransport === "stdio" ? kvRowsToMap(formEnvRows) : {},
        headers: formTransport === "http" ? kvRowsToMap(formHeaderRows) : {},
        prefix: formPrefix.trim() || cleanName,
        enabled: formEnabled,
        secrets: Object.keys(secretsPayload).length > 0 ? secretsPayload : undefined,
        reload: true,
      });
      setSnapshot(next);
      setShowForm(false);
      setEditingName(null);
      setFormSecretInputs({});
      const savedSrv = next.servers.find((s) => s.name === cleanName);
      if (next.reload_deferred) {
        onInfo(`已保存「${cleanName}」（当前对话运行中，请待本轮结束后点「重载 MCP」生效）。`);
      } else if (savedSrv?.state === "connected") {
        onInfo(`已保存并连接「${cleanName}」（${savedSrv.tool_names.length} 个工具）。`);
      } else if (savedSrv?.state === "error") {
        onError(`「${cleanName}」已保存，但连接失败：${savedSrv.detail}`);
      } else {
        onInfo(`已保存 MCP 配置「${cleanName}」。`);
      }
    } catch (err) {
      onError(err instanceof Error ? err.message : "保存 MCP 配置失败");
    } finally {
      setSaving(false);
    }
  };

  const handleToggleEnabled = async (srv: McpServerRecord) => {
    if (saving) return;
    setSaving(true);
    onError("");
    onInfo("");
    try {
      const next = await upsertMcpServer(conn, {
        name: srv.name,
        transport: srv.transport,
        command: srv.command,
        args: srv.args,
        cwd: srv.cwd,
        url: srv.url,
        env: srv.env,
        headers: srv.headers,
        prefix: srv.prefix,
        enabled: !srv.enabled,
        init_timeout: srv.init_timeout,
        reload: true,
      });
      setSnapshot(next);
      onInfo(
        next.reload_deferred
          ? `已${srv.enabled ? "禁用" : "启用"}「${srv.name}」（本轮对话结束后点重载生效）。`
          : `已${srv.enabled ? "禁用" : "启用"}「${srv.name}」并完成重载。`
      );
    } catch (err) {
      onError(err instanceof Error ? err.message : "切换 MCP 状态失败");
    } finally {
      setSaving(false);
    }
  };

  const handleDeleteServer = async (name: string) => {
    if (saving) return;
    setSaving(true);
    onError("");
    onInfo("");
    try {
      const next = await deleteMcpServer(conn, name, true);
      setSnapshot(next);
      if (editingName === name) {
        setShowForm(false);
        setEditingName(null);
      }
      onInfo(`已删除 MCP 服务「${name}」（独立密钥保留在下方密钥库中，可按需删除）。`);
    } catch (err) {
      onError(err instanceof Error ? err.message : "删除 MCP 服务失败");
    } finally {
      setSaving(false);
    }
  };

  const handleSaveVaultSecret = async (e: React.FormEvent) => {
    e.preventDefault();
    if (savingSecret) return;
    const cleanName = vaultName.trim();
    const cleanVal = vaultValue.trim();
    if (!cleanName || !cleanVal) {
      onError("请填写密钥名称（如 NOTION_TOKEN）和密钥值。");
      return;
    }
    setSavingSecret(true);
    onError("");
    onInfo("");
    try {
      const next = await upsertMcpSecret(conn, {
        name: cleanName,
        value: cleanVal,
        reload: true,
      });
      setSnapshot(next);
      setVaultName("");
      setVaultValue("");
      onInfo(
        next.reload_deferred
          ? `密钥「${cleanName}」已安全存入 mcp_secrets.json（本轮对话结束后点重载生效）。`
          : `密钥「${cleanName}」已安全存入 mcp_secrets.json 并完成 MCP 热重载。`
      );
    } catch (err) {
      onError(err instanceof Error ? err.message : "保存密钥失败");
    } finally {
      setSavingSecret(false);
    }
  };

  const handleDeleteVaultSecret = async (name: string) => {
    if (savingSecret) return;
    setSavingSecret(true);
    onError("");
    onInfo("");
    try {
      const next = await deleteMcpSecret(conn, name, true);
      setSnapshot(next);
      onInfo(`已删除密钥「${name}」。`);
    } catch (err) {
      onError(err instanceof Error ? err.message : "删除密钥失败");
    } finally {
      setSavingSecret(false);
    }
  };

  const servers = snapshot?.servers || [];
  const connectedCount = servers.filter((s) => s.state === "connected").length;
  const totalTools = servers.reduce((acc, s) => acc + s.tool_names.length, 0);
  const presets = snapshot?.presets || [];

  const updateKvRow = (
    setter: React.Dispatch<React.SetStateAction<McpKvRow[]>>,
    index: number,
    field: "key" | "value",
    val: string
  ) => {
    setter((prev) => prev.map((row, idx) => (idx === index ? { ...row, [field]: val } : row)));
  };

  const removeKvRow = (setter: React.Dispatch<React.SetStateAction<McpKvRow[]>>, index: number) => {
    setter((prev) => prev.filter((_, idx) => idx !== index));
  };

  const activeRows = formTransport === "stdio" ? formEnvRows : formHeaderRows;
  const setActiveRows = formTransport === "stdio" ? setFormEnvRows : setFormHeaderRows;

  return (
    <div className="space-y-4">
      {/* Top Security Note + Actions */}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-input)]/90 px-3.5 py-2.5">
        <div className="min-w-0">
          <div className="flex items-center gap-1.5 font-semibold text-[var(--text-primary)]">
            <ShieldCheck className="h-3.5 w-3.5 text-emerald-400" />
            <span>
              已连接 {connectedCount}/{servers.length} 个 MCP · {totalTools} 个工具
            </span>
          </div>
          <p className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
            密钥独立存于受权限保护的 <code className="text-[var(--text-secondary)]">mcp_secrets.json</code>
            ，配置中使用 <code className="text-[var(--text-secondary)]">{"${secret:NAME}"}</code> 占位符，聊天与终端不可读取明文。
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          <button
            type="button"
            disabled={reloading || busy}
            onClick={() => void handleReload()}
            className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--accent-text)] hover:border-[var(--accent-primary)]/60 disabled:opacity-40"
          >
            <RefreshCw className={`h-3 w-3 ${reloading ? "animate-spin" : ""}`} />
            {reloading ? "重载中..." : "重载 MCP"}
          </button>
          <button
            type="button"
            onClick={() => {
              if (presets.length > 0) {
                applyPreset(presets[0]);
              } else {
                setEditingName(null);
                setFormName("");
                setFormTransport("stdio");
                setFormCommand("npx");
                setFormArgsText("");
                setFormCwd("");
                setFormUrl("");
                setFormPrefix("");
                setFormEnabled(true);
                setFormEnvRows([]);
                setFormHeaderRows([]);
                setFormSecretInputs({});
                setActivePresetMeta({});
                setShowForm(true);
              }
            }}
            className="inline-flex items-center gap-1 rounded-lg bg-[var(--accent-primary)] px-2.5 py-1.5 text-[11px] font-medium text-white hover:bg-[var(--accent-primary-hover)]"
          >
            <Plus className="h-3.5 w-3.5" />
            添加 MCP
          </button>
        </div>
      </div>

      {/* Add / Edit MCP Server Form */}
      {showForm && (
        <form
          onSubmit={handleSaveServer}
          className="space-y-3 rounded-xl border border-[var(--accent-primary)]/50 bg-[var(--bg-input)] p-3.5"
        >
          <div className="flex items-center justify-between">
            <span className="font-semibold text-[var(--text-primary)]">
              {editingName ? `编辑 MCP 服务：${editingName}` : "新增 MCP 连接器"}
            </span>
            <button
              type="button"
              onClick={() => {
                setShowForm(false);
                setEditingName(null);
              }}
              className="text-[11px] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
            >
              取消
            </button>
          </div>

          {/* Preset Quick Fill (only when adding new) */}
          {!editingName && presets.length > 0 && (
            <div>
              <div className="mb-1.5 text-[11px] text-[var(--text-secondary)]">常用模板一键填充</div>
              <div className="flex flex-wrap gap-1.5">
                {presets.map((preset) => (
                  <button
                    key={preset.id}
                    type="button"
                    onClick={() => applyPreset(preset)}
                    title={preset.description}
                    className={`rounded-lg border px-2.5 py-1 text-[11px] transition ${
                      formName === preset.name && formTransport === preset.transport
                        ? "border-[var(--accent-primary)] bg-[var(--accent-soft)] text-[var(--text-primary)]"
                        : "border-[var(--border-subtle)] bg-[var(--bg-surface)] text-[var(--text-secondary)] hover:border-[var(--border-strong)] hover:text-[var(--text-primary)]"
                    }`}
                  >
                    {preset.label}
                  </button>
                ))}
              </div>
            </div>
          )}

          {/* Basic Metadata */}
          <div className="grid grid-cols-3 gap-2">
            <div>
              <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">服务名称</label>
              <input
                value={formName}
                disabled={Boolean(editingName)}
                onChange={(e) => setFormName(e.target.value)}
                placeholder="如 notion"
                className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)] disabled:opacity-60"
              />
            </div>
            <div>
              <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">传输方式</label>
              <select
                value={formTransport}
                onChange={(e) => setFormTransport(e.target.value as "stdio" | "http")}
                className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
              >
                <option value="stdio">Stdio（本地进程）</option>
                <option value="http">HTTP（远程地址）</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">工具前缀</label>
              <input
                value={formPrefix}
                onChange={(e) => setFormPrefix(e.target.value)}
                placeholder={formName || "prefix"}
                className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
              />
            </div>
          </div>

          {formTransport === "stdio" ? (
            <>
              <div className="grid grid-cols-2 gap-2">
                <div>
                  <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">启动命令</label>
                  <input
                    value={formCommand}
                    onChange={(e) => setFormCommand(e.target.value)}
                    placeholder="npx / uvx / python / node"
                    className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">工作目录（可选）</label>
                  <input
                    value={formCwd}
                    onChange={(e) => setFormCwd(e.target.value)}
                    placeholder="默认继承当前工作区"
                    className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                  />
                </div>
              </div>
              <div>
                <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                  命令参数（每行一个参数，避免空格转义歧义）
                </label>
                <textarea
                  rows={3}
                  value={formArgsText}
                  onChange={(e) => setFormArgsText(e.target.value)}
                  placeholder={"-y\n@notionhq/notion-mcp-server"}
                  className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                />
              </div>
            </>
          ) : (
            <div>
              <label className="mb-1 block text-[11px] text-[var(--text-secondary)]">远程 MCP URL</label>
              <input
                value={formUrl}
                onChange={(e) => setFormUrl(e.target.value)}
                placeholder="https://example.com/mcp"
                className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
              />
            </div>
          )}

          {/* Env / Headers Key-Value Editor */}
          <div>
            <div className="mb-1 flex items-center justify-between">
              <span className="text-[11px] text-[var(--text-secondary)]">
                {formTransport === "stdio"
                  ? "环境变量（敏感值请写 ${secret:NAME}）"
                  : "HTTP Headers（敏感值请写 Bearer ${secret:NAME}）"}
              </span>
              <button
                type="button"
                onClick={() =>
                  setActiveRows((prev) => [
                    ...prev,
                    formTransport === "stdio"
                      ? { key: "", value: "${secret:MY_API_TOKEN}" }
                      : { key: "Authorization", value: "Bearer ${secret:MY_API_TOKEN}" },
                  ])
                }
                className="inline-flex items-center gap-0.5 text-[11px] text-[var(--accent-text)] hover:text-[var(--text-primary)]"
              >
                <Plus className="h-3 w-3" />
                添加一项
              </button>
            </div>
            {activeRows.length === 0 ? (
              <div className="rounded-lg border border-dashed border-[var(--border-subtle)] px-2.5 py-2 text-[11px] text-[var(--text-muted)]">
                暂无{formTransport === "stdio" ? "环境变量" : "请求头"}；需要 Token 时点右上角「添加一项」。
              </div>
            ) : (
              <div className="space-y-1.5">
                {activeRows.map((row, idx) => (
                  <div key={idx} className="flex items-center gap-1.5">
                    <input
                      value={row.key}
                      onChange={(e) => updateKvRow(setActiveRows, idx, "key", e.target.value)}
                      placeholder={formTransport === "stdio" ? "NOTION_TOKEN" : "Authorization"}
                      className="w-40 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2 py-1.5 font-mono text-[11px] text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                    />
                    <input
                      value={row.value}
                      onChange={(e) => updateKvRow(setActiveRows, idx, "value", e.target.value)}
                      placeholder="${secret:NOTION_TOKEN}"
                      className="min-w-0 flex-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2 py-1.5 font-mono text-[11px] text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
                    />
                    <button
                      type="button"
                      onClick={() => removeKvRow(setActiveRows, idx)}
                      className="rounded-lg p-1.5 text-[var(--text-muted)] hover:bg-rose-500/15 hover:text-rose-300"
                      title="删除此项"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* Automatic Password Inputs for Referenced ${secret:NAME} Placeholders */}
          {referencedSecretsInForm.length > 0 && (
            <div className="space-y-2 rounded-xl border border-emerald-500/25 bg-emerald-500/[0.06] p-3">
              <div className="flex items-center gap-1.5 text-[11px] font-semibold text-emerald-200">
                <KeyRound className="h-3.5 w-3.5" />
                <span>独立密钥录入（将安全写入 mcp_secrets.json，绝不写入 mcp.json）</span>
              </div>
              {referencedSecretsInForm.map((secName) => {
                const alreadySet = configuredSecretSet.has(secName);
                const meta = activePresetMeta[secName];
                return (
                  <div key={secName}>
                    <div className="mb-1 flex items-center justify-between text-[11px]">
                      <span className="font-mono font-medium text-[var(--text-primary)]">
                        {meta ? `${meta.label} (${secName})` : secName}
                      </span>
                      <span
                        className={`rounded px-1.5 py-0.5 text-[10px] ${
                          alreadySet
                            ? "bg-emerald-500/20 text-emerald-300"
                            : "bg-amber-500/20 text-amber-300"
                        }`}
                      >
                        {alreadySet ? "已保存 · 留空保持原值" : "尚未配置"}
                      </span>
                    </div>
                    <input
                      type="password"
                      autoComplete="off"
                      value={formSecretInputs[secName] || ""}
                      onChange={(e) =>
                        setFormSecretInputs((prev) => ({ ...prev, [secName]: e.target.value }))
                      }
                      placeholder={
                        alreadySet
                          ? "如需更新请粘贴新密钥，否则留空"
                          : meta?.placeholder || `粘贴 ${secName} 的密钥值`
                      }
                      className="w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs text-[var(--text-primary)] outline-none focus:border-emerald-500"
                    />
                    {meta?.hint && (
                      <p className="mt-1 text-[11px] text-[var(--text-secondary)]">{meta.hint}</p>
                    )}
                  </div>
                );
              })}
            </div>
          )}

          <div className="flex items-center justify-between pt-1">
            <label className="inline-flex cursor-pointer items-center gap-2 text-[11px] text-[var(--text-secondary)]">
              <input
                type="checkbox"
                checked={formEnabled}
                onChange={(e) => setFormEnabled(e.target.checked)}
                className="rounded border-[var(--border-subtle)] bg-[var(--bg-surface)]"
              />
              <span>启用此 MCP 服务</span>
            </label>
            <button
              type="submit"
              disabled={saving}
              className="inline-flex items-center gap-1.5 rounded-xl bg-[var(--accent-primary)] px-4 py-1.5 text-xs font-medium text-white hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
            >
              <Check className="h-3.5 w-3.5" />
              {saving ? "保存并连接中..." : "保存并热重载"}
            </button>
          </div>
        </form>
      )}

      {/* Configured MCP Servers List */}
      <div>
        <div className="mb-2 font-semibold text-[var(--text-primary)]">已配置的 MCP 连接器</div>
        {loading && !snapshot ? (
          <div className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-input)] px-3.5 py-4 text-center text-[var(--text-secondary)]">
            加载 MCP 配置中...
          </div>
        ) : servers.length === 0 ? (
          <div className="rounded-xl border border-dashed border-[var(--border-subtle)] bg-[var(--bg-input)]/60 px-4 py-5 text-center text-[var(--text-secondary)]">
            <Plug className="mx-auto mb-1.5 h-5 w-5 text-[var(--text-muted)]" />
            <div>还没有配置任何 MCP 连接器</div>
            <div className="mt-1 text-[11px] text-[var(--text-muted)]">
              点右上角「添加 MCP」可一键接入 Notion、GitHub 或任意自定义 MCP 服务。
            </div>
          </div>
        ) : (
          <div className="space-y-2">
            {servers.map((srv) => {
              const isExpanded = Boolean(expandedTools[srv.name]);
              const badgeStyle =
                srv.state === "connected"
                  ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/30"
                  : srv.state === "error"
                    ? "bg-rose-500/15 text-rose-300 border-rose-500/30"
                    : "bg-[var(--bg-badge-subtle)] text-[var(--text-secondary)] border-[var(--border-subtle)]";
              const stateLabel =
                srv.state === "connected"
                  ? `已连接 · ${srv.tool_names.length} 工具`
                  : srv.state === "error"
                    ? "连接失败"
                    : srv.state === "disabled"
                      ? "已禁用"
                      : "未加载";

              return (
                <div
                  key={srv.name}
                  className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-input)] p-3"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-semibold text-[var(--text-primary)]">{srv.name}</span>
                        <span className="rounded bg-[var(--bg-badge-subtle)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-secondary)]">
                          {srv.transport}
                        </span>
                        <span className={`rounded border px-1.5 py-0.5 text-[10px] ${badgeStyle}`}>
                          {stateLabel}
                        </span>
                      </div>
                      <div className="mt-1 truncate font-mono text-[11px] text-[var(--text-secondary)]">
                        {srv.transport === "stdio"
                          ? `${srv.command} ${srv.args.join(" ")}`.trim()
                          : srv.url}
                      </div>

                      {/* Referenced secrets pills */}
                      {srv.secret_refs.length > 0 && (
                        <div className="mt-1.5 flex flex-wrap gap-1">
                          {srv.secret_refs.map((ref) => (
                            <span
                              key={ref.name}
                              className={`inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 font-mono text-[10px] ${
                                ref.configured
                                  ? "bg-emerald-500/10 text-emerald-300"
                                  : "bg-amber-500/15 text-amber-300"
                              }`}
                            >
                              <KeyRound className="h-2.5 w-2.5" />
                              {ref.name}
                              {ref.configured ? " ✓" : " (缺失)"}
                            </span>
                          ))}
                        </div>
                      )}

                      {srv.has_inline_secret && (
                        <div className="mt-1.5 flex items-center gap-1 text-[11px] text-amber-300">
                          <AlertTriangle className="h-3 w-3 shrink-0" />
                          <span>检测到 mcp.json 中含明文密钥，建议编辑并改用 {"${secret:NAME}"} 存入独立密钥库。</span>
                        </div>
                      )}

                      {srv.state === "error" && srv.detail && (
                        <div className="mt-1.5 rounded-lg border border-rose-500/25 bg-rose-500/10 px-2.5 py-1.5 text-[11px] text-rose-200">
                          {srv.detail}
                        </div>
                      )}

                      {srv.tool_names.length > 0 && (
                        <div className="mt-2">
                          <button
                            type="button"
                            onClick={() =>
                              setExpandedTools((prev) => ({ ...prev, [srv.name]: !prev[srv.name] }))
                            }
                            className="inline-flex items-center gap-1 text-[11px] text-[var(--accent-text)] hover:text-[var(--text-primary)]"
                          >
                            {isExpanded ? (
                              <ChevronDown className="h-3 w-3" />
                            ) : (
                              <ChevronRight className="h-3 w-3" />
                            )}
                            <span>查看 {srv.tool_names.length} 个已暴露工具</span>
                          </button>
                          {isExpanded && (
                            <div className="mt-1.5 flex flex-wrap gap-1">
                              {srv.tool_names.map((tName) => (
                                <span
                                  key={tName}
                                  className="rounded bg-[var(--bg-surface)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--text-secondary)]"
                                >
                                  {tName}
                                </span>
                              ))}
                            </div>
                          )}
                        </div>
                      )}
                    </div>

                    <div className="flex shrink-0 items-center gap-1">
                      <button
                        type="button"
                        disabled={saving}
                        onClick={() => void handleToggleEnabled(srv)}
                        className="rounded-lg border border-[var(--border-subtle)] px-2 py-1 text-[11px] text-[var(--text-secondary)] hover:bg-[var(--bg-badge-subtle)] hover:text-[var(--text-primary)] disabled:opacity-40"
                      >
                        {srv.enabled ? "禁用" : "启用"}
                      </button>
                      <button
                        type="button"
                        onClick={() => openEditServer(srv)}
                        className="rounded-lg p-1.5 text-[var(--text-secondary)] hover:bg-[var(--bg-badge-subtle)] hover:text-[var(--text-primary)]"
                        title="编辑配置"
                      >
                        <Pencil className="h-3.5 w-3.5" />
                      </button>
                      <button
                        type="button"
                        disabled={saving}
                        onClick={() => void handleDeleteServer(srv.name)}
                        className="rounded-lg p-1.5 text-[var(--text-muted)] hover:bg-rose-500/15 hover:text-rose-300 disabled:opacity-40"
                        title="删除此 MCP"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Standalone Secret Vault Section */}
      <div className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-input)]/80 p-3.5">
        <div className="mb-2 flex items-center justify-between">
          <span className="inline-flex items-center gap-1.5 font-semibold text-[var(--text-primary)]">
            <KeyRound className="h-3.5 w-3.5 text-emerald-400" />
            <span>MCP 独立密钥库（mcp_secrets.json）</span>
          </span>
          <span className="text-[10px] text-[var(--text-muted)]">只展示键名，永不回显明文</span>
        </div>

        {(snapshot?.secrets || []).length > 0 ? (
          <div className="mb-3 flex flex-wrap gap-1.5">
            {(snapshot?.secrets || []).map((sec) => (
              <div
                key={sec.name}
                className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1 font-mono text-[11px] text-emerald-200"
              >
                <span>{sec.name}</span>
                <button
                  type="button"
                  onClick={() => {
                    setVaultName(sec.name);
                    setVaultValue("");
                  }}
                  className="text-[10px] text-[var(--accent-text)] hover:text-[var(--text-primary)]"
                  title="轮换更新密钥"
                >
                  更新
                </button>
                <button
                  type="button"
                  disabled={savingSecret}
                  onClick={() => void handleDeleteVaultSecret(sec.name)}
                  className="text-[var(--text-muted)] hover:text-rose-300"
                  title="删除密钥"
                >
                  <Trash2 className="h-3 w-3" />
                </button>
              </div>
            ))}
          </div>
        ) : (
          <div className="mb-3 text-[11px] text-[var(--text-muted)]">尚未保存独立密钥。</div>
        )}

        <form onSubmit={handleSaveVaultSecret} className="flex flex-wrap items-center gap-2">
          <input
            value={vaultName}
            onChange={(e) => setVaultName(e.target.value)}
            placeholder="密钥名（如 NOTION_TOKEN）"
            className="w-44 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-[11px] text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
          />
          <input
            type="password"
            autoComplete="off"
            value={vaultValue}
            onChange={(e) => setVaultValue(e.target.value)}
            placeholder="粘贴密钥明文（受限权限文件落盘）"
            className="min-w-[160px] flex-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-[11px] text-[var(--text-primary)] outline-none focus:border-[var(--accent-primary)]"
          />
          <button
            type="submit"
            disabled={savingSecret}
            className="rounded-lg bg-[var(--accent-primary)] px-3 py-1.5 text-[11px] font-medium text-white hover:bg-[var(--accent-primary-hover)] disabled:opacity-40"
          >
            {savingSecret ? "保存中..." : "存入密钥"}
          </button>
        </form>
      </div>

      {/* Optional advanced plugin: silent single-row banner when not installed */}
      <HerdrSettingsCard conn={conn} onError={onError} onInfo={onInfo} />
    </div>
  );
}
