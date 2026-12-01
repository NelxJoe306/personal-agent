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
 *   3. `INIT_CWD` (the directory where the user invoked `npm --prefix apps/desktop run ...`),
 *      unless it is inside `desktopRoot`
 *   4. `processCwd`, falling back to `repoRoot` (the clone/install root) whenever launched
 *      from inside `apps/desktop` so cloning anywhere makes that install directory the cwd.
 */
function resolveDefaultWorkspaceCwd({
  explicitCwd = "",
  envCwd = "",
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
  if (initCwd && String(initCwd).trim() && !isInsideDesktop(initCwd)) {
    return norm(initCwd);
  }
  if (processCwd && !isInsideDesktop(processCwd)) {
    return norm(processCwd);
  }
  return norm(repoRoot || processCwd || ".");
}

module.exports = {
  MIME_TYPES,
  parseHandshakeLine,
  resolveStaticAssetPath,
  isAllowedAppUrl,
  resolveDefaultWorkspaceCwd,
};
