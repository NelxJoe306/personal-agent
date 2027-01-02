"use strict";

const fs = require("node:fs");
const path = require("node:path");

const MIME_TYPES = {
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".mjs": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".gif": "image/gif",
  ".ico": "image/x-icon",
  ".woff": "font/woff",
  ".woff2": "font/woff2",
  ".txt": "text/plain; charset=utf-8",
  ".map": "application/json; charset=utf-8",
};

/**
 * Parse a single stdout line from `personal-agent --serve`.
 * Returns `{ url, token, workspace }` when a valid ready handshake is found,
 * or `null` for non-handshake log lines.
 */
function parseHandshakeLine(line) {
  const trimmed = String(line || "").trim();
  if (!trimmed.startsWith("{") || !trimmed.endsWith("}")) {
    return null;
  }
  try {
    const parsed = JSON.parse(trimmed);
    if (
      parsed &&
      parsed.ready === true &&
      typeof parsed.url === "string" &&
      parsed.url.startsWith("http") &&
      typeof parsed.token === "string" &&
      parsed.token.length > 0
    ) {
      return {
        url: parsed.url.replace(/\/+$/, ""),
        token: parsed.token,
        workspace: typeof parsed.workspace === "string" ? parsed.workspace : "",
      };
    }
  } catch {
    return null;
  }
  return null;
}

/**
 * Resolve a request URL path from `app://personal-agent/<path>` strictly
 * inside `outDir`, preventing `..` or symlink traversal.
 *
 * Returns `{ filePath, contentType }` or `null` if blocked / not found.
 */
function resolveStaticAssetPath(outDir, requestUrl) {
  let parsed;
  try {
    parsed = new URL(requestUrl);
  } catch {
    return null;
  }

  if (parsed.protocol !== "app:" || parsed.hostname !== "personal-agent") {
    return null;
  }

  let decodedPath;
  try {
    decodedPath = decodeURIComponent(parsed.pathname || "/");
  } catch {
    return null;
  }

  if (decodedPath.includes("\0") || decodedPath.includes("\\")) {
    return null;
  }

  const rawSegments = decodedPath.split("/").filter((s) => s.length > 0);
  if (rawSegments.some((s) => s === "." || s === "..")) {
    return null;
  }

  let rootReal;
  try {
    rootReal = fs.realpathSync(outDir);
  } catch {
    return null;
  }

  const candidate =
    rawSegments.length === 0
      ? path.join(rootReal, "index.html")
      : path.join(rootReal, ...rawSegments);

  const tryFile = (target) => {
    const resolved = path.resolve(target);
    if (resolved !== rootReal && !resolved.startsWith(rootReal + path.sep)) {
      return null;
    }
    if (!fs.existsSync(resolved)) {
      return null;
    }
    let real;
    try {
      real = fs.realpathSync(resolved);
    } catch {
      return null;
    }
    if (real !== rootReal && !real.startsWith(rootReal + path.sep)) {
      return null;
    }
    let stat;
    try {
      stat = fs.statSync(real);
    } catch {
      return null;
    }
    if (stat.isFile()) {
      const ext = path.extname(real).toLowerCase();
      return {
        filePath: real,
        contentType: MIME_TYPES[ext] || "application/octet-stream",
      };
    }
    if (stat.isDirectory()) {
      return tryFile(path.join(real, "index.html"));
    }
    return null;
  };

  const direct = tryFile(candidate);
  if (direct) {
    return direct;
  }

  // Next.js static export route fallback (only when URL has no file extension)
  const lastSegment = rawSegments[rawSegments.length - 1] || "";
  if (!lastSegment.includes(".")) {
    const htmlCandidate = tryFile(candidate + ".html");
    if (htmlCandidate) {
      return htmlCandidate;
    }
    return tryFile(path.join(rootReal, "index.html"));
  }

  return null;
}

/**
 * Determine whether a navigation URL is allowed inside the Electron BrowserWindow.
 */
function isAllowedAppUrl(targetUrl, devMode) {
  try {
    const parsed = new URL(targetUrl);
    if (parsed.protocol === "app:" && parsed.hostname === "personal-agent") {
      return true;
    }
    if (
      devMode &&
      parsed.protocol === "http:" &&
      (parsed.hostname === "127.0.0.1" || parsed.hostname === "localhost") &&
      parsed.port === "3000"
    ) {
      return true;
    }
  } catch {
    return false;
  }
  return false;
}

/**
 * Resolve the default workspace directory when launching the Desktop app.
 *
 * Priority:
 *   1. Explicit `--cwd` CLI argument
 *   2. `PERSONAL_AGENT_CWD` environment variable
 *   3. Persisted `savedWorkspace` chosen previously inside the Desktop UI
 *   4. `INIT_CWD` (the directory where the user invoked `npm --prefix apps/desktop run ...`),
 *      unless it is inside `desktopRoot`
 *   5. `processCwd`, falling back to `repoRoot` (the clone/install root) whenever launched
 *      from inside `apps/desktop` so cloning anywhere makes that install directory the cwd.
 */
function resolveDefaultWorkspaceCwd({
  explicitCwd = "",
  envCwd = "",
  savedWorkspace = "",
  initCwd = "",
  processCwd = process.cwd(),
  desktopRoot,
  repoRoot,
}) {
  const norm = (p) => path.resolve(String(p));
  const isInsideDesktop = (candidate) => {
    if (!desktopRoot) return false;
    const dRoot = norm(desktopRoot);
    const c = norm(candidate);
    if (process.platform === "win32") {
      const dl = dRoot.toLowerCase();
      const cl = c.toLowerCase();
      return cl === dl || cl.startsWith(dl + path.sep);
    }
    return c === dRoot || c.startsWith(dRoot + path.sep);
  };

  if (explicitCwd && String(explicitCwd).trim()) {
    return norm(explicitCwd);
  }
  if (envCwd && String(envCwd).trim()) {
    return norm(envCwd);
  }
  if (savedWorkspace && String(savedWorkspace).trim()) {
    return norm(savedWorkspace);
  }
  if (initCwd && String(initCwd).trim() && !isInsideDesktop(initCwd)) {
    return norm(initCwd);
  }
  if (processCwd && !isInsideDesktop(processCwd)) {
    return norm(processCwd);
  }
  return norm(repoRoot || processCwd || ".");
}

/**
 * Validate that a workspace path is an absolute path pointing to an existing directory.
 */
function isValidWorkspaceDirectory(dirPath) {
  if (typeof dirPath !== "string") {
    return false;
  }
  const trimmed = dirPath.trim();
  if (!trimmed || !path.isAbsolute(trimmed)) {
    return false;
  }
  try {
    return fs.statSync(trimmed).isDirectory();
  } catch {
    return false;
  }
}

/**
 * Compute Windows titleBarOverlay styling for the resolved desktop theme.
 */
function computeTitleBarOverlay(theme) {
  const isLight = theme === "light";
  return {
    color: "#00000000",
    symbolColor: isLight ? "#334155" : "#94a3b8",
    height: 42,
  };
}

/**
 * Validate and clamp saved window bounds against currently connected displays.
 * Drops x/y if the saved rectangle does not intersect any display workArea so
 * Electron centers the window cleanly on the primary display.
 */
function clampWindowBounds(saved, displays, defaults) {
  const def = {
    width: defaults?.width ?? 1080,
    height: defaults?.height ?? 800,
    minWidth: defaults?.minWidth ?? 640,
    minHeight: defaults?.minHeight ?? 540,
  };
  const src = saved && typeof saved === "object" ? saved : {};
  const rawW = Number(src.width);
  const rawH = Number(src.height);
  const width =
    Number.isFinite(rawW) && rawW >= def.minWidth ? Math.round(rawW) : def.width;
  const height =
    Number.isFinite(rawH) && rawH >= def.minHeight ? Math.round(rawH) : def.height;
  const isMaximized = Boolean(src.isMaximized);

  const rawX = Number(src.x);
  const rawY = Number(src.y);
  const hasCoords = Number.isFinite(rawX) && Number.isFinite(rawY);
  if (!hasCoords) {
    return { width, height, isMaximized };
  }

  const x = Math.round(rawX);
  const y = Math.round(rawY);
  const list = Array.isArray(displays) ? displays : [];
  if (list.length === 0) {
    return { width, height, x, y, isMaximized };
  }

  const intersectsAny = list.some((disp) => {
    const area = disp?.workArea || disp?.bounds;
    if (!area) return false;
    const right = x + width;
    const bottom = y + height;
    const areaRight = area.x + area.width;
    const areaBottom = area.y + area.height;
    return right > area.x + 60 && x < areaRight - 60 && bottom > area.y + 40 && y < areaBottom - 40;
  });

  return intersectsAny ? { width, height, x, y, isMaximized } : { width, height, isMaximized };
}

/**
 * Resolve the backend executable path across env override, packaged bundle,
 * local .venv checkout, and PATH fallback.
 */
function resolvePackagedBackendPath({
  isPackaged = false,
  resourcesPath = "",
  repoRoot = "",
  platform = process.platform,
  envBin = "",
  existsSync = fs.existsSync,
}) {
  if (envBin && existsSync(envBin)) {
    return envBin;
  }

  const exeName = platform === "win32" ? "personal-agent.exe" : "personal-agent";
  if (isPackaged && resourcesPath) {
    const packagedCandidate = path.join(resourcesPath, "backend", exeName);
    if (existsSync(packagedCandidate)) {
      return packagedCandidate;
    }
  }

  if (repoRoot) {
    const venvCandidate =
      platform === "win32"
        ? path.join(repoRoot, ".venv", "Scripts", exeName)
        : path.join(repoRoot, ".venv", "bin", exeName);
    if (existsSync(venvCandidate)) {
      return venvCandidate;
    }
  }

  return "personal-agent";
}

/**
 * Translate raw backend startup or crash errors into plain-Chinese recovery info.
 */
function diagnoseBackendStartupError(rawError) {
  const msg = String(rawError || "").trim();
  const lower = msg.toLowerCase();

  if (lower.includes("enoent") || lower.includes("failed to launch") || lower.includes("not found")) {
    return {
      title: "找不到本地引擎文件",
      summary: "桌面客户端无法启动内置的 Piro-bot 本地引擎。",
      hints: [
        "如果是安装版，请检查是否被杀毒软件或 Windows 安全中心误删/隔离。",
        "尝试重新运行安装包进行覆盖修复安装（不会丢失聊天记录与记忆）。",
      ],
      canResetConfig: false,
    };
  }

  if (lower.includes("timed out")) {
    return {
      title: "本地引擎启动超时",
      summary: "首次启动或电脑负载较高时，本地引擎可能需要更长时间初始化。",
      hints: [
        "请点击下方「重试启动」，通常第二次会快很多。",
        "如安装了安全软件，首次扫描本地引擎文件也可能导致启动变慢。",
      ],
      canResetConfig: false,
    };
  }

  if (
    lower.includes("config.json") ||
    lower.includes("jsondecodeerror") ||
    lower.includes("validationerror")
  ) {
    return {
      title: "配置文件异常",
      summary: "本地配置文件可能已损坏或格式不兼容，导致引擎未能启动。",
      hints: [
        "点击「重置配置并重试」会备份旧配置并恢复默认设置（不会删除聊天记录与记忆）。",
        "完成后只需在向导里重新填入 API Key 即可继续使用。",
      ],
      canResetConfig: true,
    };
  }

  if (lower.includes("eaddrinuse") || lower.includes("bind") || lower.includes("socket")) {
    return {
      title: "本地端口访问受限",
      summary: "本机回环端口被占用或被防火墙/安全软件拦截。",
      hints: [
        "点击「重试启动」会自动尝试分配新的空闲端口。",
        "如果仍然失败，请检查是否有其他安全软件阻止应用监听 127.0.0.1。",
      ],
      canResetConfig: false,
    };
  }

  return {
    title: "本地引擎启动遇到问题",
    summary: "后台服务未能正常完成初始化或意外退出。",
    hints: [
      "可先点击「重试启动」尝试恢复。",
      "若反复出现，可尝试「重置配置并重试」或打开数据目录查看文件，并展开下方日志用于排查。",
    ],
    canResetConfig: true,
  };
}

/**
 * Validate parameters before launching an external terminal running `hc attach <target>`.
 */
function validateHerdrAttachParams(payload, platform = process.platform) {
  const target = String(payload?.target || "").trim();
  if (!target || target.length > 128 || target.startsWith("-") || !/^[A-Za-z0-9._:@/-]+$/.test(target)) {
    return { ok: false, error: "无效的 Herdr 终端名称。" };
  }
  const rawHc = String(payload?.hcPath || "").trim();
  if (rawHc) {
    const base = path.basename(rawHc).toLowerCase();
    if (base !== "hc" && base !== "hc.exe") {
      return { ok: false, error: "无效的 hc 可执行文件路径。" };
    }
    if (/[\x00-\x1f\x7f&|<>^%"'`;$]/.test(rawHc)) {
      return { ok: false, error: "hc 路径包含非法字符。" };
    }
    return { ok: true, target, hcBin: rawHc };
  }
  return { ok: true, target, hcBin: platform === "win32" ? "hc.exe" : "hc" };
}

/**
 * Compute bounds for the non-stealing-focus floating voice capsule near the bottom
 * center of the given display workArea.
 */
function computeVoiceCapsuleBounds(displayWorkArea, size = { width: 400, height: 88 }) {
  const width = Math.max(240, Math.round(size?.width || 400));
  const height = Math.max(64, Math.round(size?.height || 88));
  const area = displayWorkArea || { x: 0, y: 0, width: 1280, height: 720 };
  const x = Math.round(area.x + (area.width - width) / 2);
  const rawY = Math.round(area.y + area.height - height - 32);
  const y = Math.max(area.y + 8, Math.min(rawY, area.y + area.height - height - 8));
  return { x, y, width, height };
}

/**
 * Allow Electron "media" permission ONLY for audio-only microphone access (never camera/video).
 * Handles both singular `details.mediaType` (setPermissionCheckHandler) and plural
 * `details.mediaTypes` (setPermissionRequestHandler), failing closed when unspecified.
 */
function isAllowedMediaPermission(permission, details) {
  if (permission !== "media") {
    return false;
  }
  if (typeof details?.mediaType === "string" && details.mediaType.length > 0) {
    return details.mediaType === "audio";
  }
  const mediaTypes = details?.mediaTypes;
  if (Array.isArray(mediaTypes) && mediaTypes.length > 0) {
    return mediaTypes.every((t) => t === "audio");
  }
  return false;
}

module.exports = {
  MIME_TYPES,
  parseHandshakeLine,
  resolveStaticAssetPath,
  isAllowedAppUrl,
  resolveDefaultWorkspaceCwd,
  isValidWorkspaceDirectory,
  computeTitleBarOverlay,
  clampWindowBounds,
  resolvePackagedBackendPath,
  diagnoseBackendStartupError,
  validateHerdrAttachParams,
  computeVoiceCapsuleBounds,
  isAllowedMediaPermission,
};
