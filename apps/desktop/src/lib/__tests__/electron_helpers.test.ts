import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const {
  clampWindowBounds,
  computeTitleBarOverlay,
  diagnoseBackendStartupError,
  isAllowedAppUrl,
  isValidWorkspaceDirectory,
  parseHandshakeLine,
  resolveDefaultWorkspaceCwd,
  resolvePackagedBackendPath,
  resolveStaticAssetPath,
  validateHerdrAttachParams,
  computeVoiceCapsuleBounds,
  isAllowedMediaPermission,
} = require("../../../electron/helpers.cjs");

test("parseHandshakeLine extracts valid ready handshake and ignores logs", () => {
  assert.equal(parseHandshakeLine(""), null);
  assert.equal(parseHandshakeLine("INFO:     Uvicorn running on http://127.0.0.1:5000"), null);
  assert.equal(parseHandshakeLine('{"ready": false, "url": "http://127.0.0.1:5000", "token": "abc"}'), null);

  const parsed = parseHandshakeLine(
    '{"ready": true, "url": "http://127.0.0.1:54321/", "token": "secret123", "workspace": "D:\\\\PA-Workspace"}'
  );
  assert.deepEqual(parsed, {
    url: "http://127.0.0.1:54321",
    token: "secret123",
    workspace: "D:\\PA-Workspace",
  });
});

test("resolveStaticAssetPath serves static export and rejects traversal", () => {
  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "pa-desktop-out-"));
  try {
    fs.writeFileSync(path.join(tmpRoot, "index.html"), "<html>ok</html>");
    fs.mkdirSync(path.join(tmpRoot, "_next", "static"), { recursive: true });
    fs.writeFileSync(path.join(tmpRoot, "_next", "static", "app.js"), "console.log(1);");

    const rootIndex = resolveStaticAssetPath(tmpRoot, "app://personal-agent/");
    assert.ok(rootIndex);
    assert.equal(path.basename(rootIndex.filePath), "index.html");
    assert.match(rootIndex.contentType, /text\/html/);

    const jsAsset = resolveStaticAssetPath(tmpRoot, "app://personal-agent/_next/static/app.js");
    assert.ok(jsAsset);
    assert.equal(path.basename(jsAsset.filePath), "app.js");
    assert.match(jsAsset.contentType, /javascript/);

    // Traversal and foreign host/scheme must be blocked
    assert.equal(resolveStaticAssetPath(tmpRoot, "app://personal-agent/../secret.txt"), null);
    assert.equal(resolveStaticAssetPath(tmpRoot, "app://personal-agent/%2e%2e/secret.txt"), null);
    assert.equal(resolveStaticAssetPath(tmpRoot, "app://evil-host/index.html"), null);
    assert.equal(resolveStaticAssetPath(tmpRoot, "http://personal-agent/index.html"), null);

    // Missing asset with extension returns null; SPA route falls back to index.html
    assert.equal(resolveStaticAssetPath(tmpRoot, "app://personal-agent/missing.png"), null);
    const spaFallback = resolveStaticAssetPath(tmpRoot, "app://personal-agent/sessions/abc");
    assert.ok(spaFallback);
    assert.equal(path.basename(spaFallback.filePath), "index.html");
  } finally {
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
});

test("isAllowedAppUrl restricts renderer navigation origins", () => {
  assert.equal(isAllowedAppUrl("app://personal-agent/", false), true);
  assert.equal(isAllowedAppUrl("app://evil.local/", false), false);
  assert.equal(isAllowedAppUrl("http://127.0.0.1:3000/", false), false);
  assert.equal(isAllowedAppUrl("http://127.0.0.1:3000/", true), true);
  assert.equal(isAllowedAppUrl("https://example.com/", true), false);
});

test("resolveDefaultWorkspaceCwd defaults to clone root when launched from apps/desktop", () => {
  const repoRoot = path.resolve(os.tmpdir(), "my-cloned-agent");
  const desktopRoot = path.join(repoRoot, "apps", "desktop");
  const customDir = path.resolve(os.tmpdir(), "other-project");

  // Running `cd apps/desktop && npm run electron:start` resolves to the clone root, not apps/desktop
  assert.equal(
    resolveDefaultWorkspaceCwd({
      processCwd: desktopRoot,
      desktopRoot,
      repoRoot,
    }),
    repoRoot
  );

  // Running `npm --prefix apps/desktop run electron:start` from another dir honors INIT_CWD
  assert.equal(
    resolveDefaultWorkspaceCwd({
      initCwd: customDir,
      processCwd: desktopRoot,
      desktopRoot,
      repoRoot,
    }),
    customDir
  );

  // Explicit --cwd always wins over env and INIT_CWD
  assert.equal(
    resolveDefaultWorkspaceCwd({
      explicitCwd: customDir,
      envCwd: repoRoot,
      initCwd: desktopRoot,
      processCwd: desktopRoot,
      desktopRoot,
      repoRoot,
    }),
    customDir
  );

  // savedWorkspace overrides initCwd and repoRoot, but yields to explicit --cwd
  assert.equal(
    resolveDefaultWorkspaceCwd({
      savedWorkspace: customDir,
      initCwd: repoRoot,
      processCwd: desktopRoot,
      desktopRoot,
      repoRoot,
    }),
    customDir
  );
  assert.equal(
    resolveDefaultWorkspaceCwd({
      explicitCwd: repoRoot,
      savedWorkspace: customDir,
      processCwd: desktopRoot,
      desktopRoot,
      repoRoot,
    }),
    repoRoot
  );
});

test("isValidWorkspaceDirectory validates absolute existing directories only", () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "pa-ws-valid-"));
  const tmpFile = path.join(tmpDir, "file.txt");
  try {
    fs.writeFileSync(tmpFile, "hi");
    assert.equal(isValidWorkspaceDirectory(tmpDir), true);
    assert.equal(isValidWorkspaceDirectory(tmpFile), false);
    assert.equal(isValidWorkspaceDirectory("relative/path"), false);
    assert.equal(isValidWorkspaceDirectory(path.join(tmpDir, "does-not-exist")), false);
    assert.equal(isValidWorkspaceDirectory(""), false);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("resolvePackagedBackendPath honors env, packaged resources, venv, and fallback", () => {
  const existing = new Set([
    "C:\\custom\\pa.exe",
    "C:\\app\\resources\\backend\\personal-agent.exe",
    "C:\\repo\\.venv\\Scripts\\personal-agent.exe",
  ]);
  const exists = (p: string) => existing.has(p);

  assert.equal(
    resolvePackagedBackendPath({
      isPackaged: true,
      resourcesPath: "C:\\app\\resources",
      repoRoot: "C:\\repo",
      platform: "win32",
      envBin: "C:\\custom\\pa.exe",
      existsSync: exists,
    }),
    "C:\\custom\\pa.exe"
  );

  assert.equal(
    resolvePackagedBackendPath({
      isPackaged: true,
      resourcesPath: "C:\\app\\resources",
      repoRoot: "C:\\repo",
      platform: "win32",
      existsSync: exists,
    }),
    "C:\\app\\resources\\backend\\personal-agent.exe"
  );

  assert.equal(
    resolvePackagedBackendPath({
      isPackaged: false,
      resourcesPath: "C:\\app\\resources",
      repoRoot: "C:\\repo",
      platform: "win32",
      existsSync: exists,
    }),
    "C:\\repo\\.venv\\Scripts\\personal-agent.exe"
  );

  assert.equal(
    resolvePackagedBackendPath({
      isPackaged: false,
      resourcesPath: "",
      repoRoot: "C:\\missing",
      platform: "win32",
      existsSync: () => false,
    }),
    "personal-agent"
  );
});

test("diagnoseBackendStartupError maps raw errors to friendly Chinese guidance", () => {
  const missing = diagnoseBackendStartupError("Failed to launch: ENOENT");
  assert.equal(missing.title, "找不到本地引擎文件");
  assert.equal(missing.canResetConfig, false);

  const timeout = diagnoseBackendStartupError("Timed out waiting for handshake");
  assert.equal(timeout.title, "本地引擎启动超时");

  const cfgErr = diagnoseBackendStartupError("JSONDecodeError in config.json");
  assert.equal(cfgErr.title, "配置文件异常");
  assert.equal(cfgErr.canResetConfig, true);

  const portErr = diagnoseBackendStartupError("OSError: EADDRINUSE bind failed");
  assert.equal(portErr.title, "本地端口访问受限");
});

test("computeTitleBarOverlay switches symbol colors cleanly by theme", () => {
  assert.deepEqual(computeTitleBarOverlay("dark"), {
    color: "#00000000",
    symbolColor: "#94a3b8",
    height: 42,
  });
  assert.deepEqual(computeTitleBarOverlay("light"), {
    color: "#00000000",
    symbolColor: "#334155",
    height: 42,
  });
});

test("clampWindowBounds enforces minimums and drops off-screen positions", () => {
  const displays = [{ workArea: { x: 0, y: 0, width: 1920, height: 1040 } }];

  assert.deepEqual(clampWindowBounds({ width: 1200, height: 820, x: 100, y: 80, isMaximized: true }, displays), {
    width: 1200,
    height: 820,
    x: 100,
    y: 80,
    isMaximized: true,
  });

  // Off-screen coordinates are dropped so Electron centers on primary display
  assert.deepEqual(clampWindowBounds({ width: 400, height: 300, x: 5000, y: 3000 }, displays), {
    width: 1080,
    height: 800,
    isMaximized: false,
  });

  assert.deepEqual(clampWindowBounds(null, displays), {
    width: 1080,
    height: 800,
    isMaximized: false,
  });
});

test("validateHerdrAttachParams enforces safe target and hc binary names", () => {
  assert.deepEqual(validateHerdrAttachParams({ target: "dev-web" }, "win32"), {
    ok: true,
    target: "dev-web",
    hcBin: "hc.exe",
  });
  assert.deepEqual(
    validateHerdrAttachParams({ target: "pane_1:main", hcPath: "C:\\herdr\\bin\\hc.exe" }, "win32"),
    {
      ok: true,
      target: "pane_1:main",
      hcBin: "C:\\herdr\\bin\\hc.exe",
    }
  );
  assert.equal(validateHerdrAttachParams({ target: "" }, "win32").ok, false);
  assert.equal(validateHerdrAttachParams({ target: "--all" }, "win32").ok, false);
  assert.equal(validateHerdrAttachParams({ target: "web & calc" }, "win32").ok, false);
  assert.equal(validateHerdrAttachParams({ target: "web", hcPath: "cmd.exe" }, "win32").ok, false);
  assert.equal(validateHerdrAttachParams({ target: "web", hcPath: "C:\\foo&calc&\\hc.exe" }, "win32").ok, false);
  assert.equal(validateHerdrAttachParams({ target: "web", hcPath: "C:\\a|b\\hc.exe" }, "win32").ok, false);
  assert.equal(validateHerdrAttachParams({ target: "web", hcPath: "C:\\a%PATH%\\hc.exe" }, "win32").ok, false);
});

test("computeVoiceCapsuleBounds centers near bottom of workArea", () => {
  const bounds = computeVoiceCapsuleBounds({ x: 0, y: 0, width: 1920, height: 1040 }, { width: 400, height: 88 });
  assert.deepEqual(bounds, {
    x: 760,
    y: 920,
    width: 400,
    height: 88,
  });
});

test("isAllowedMediaPermission allows audio-only media and blocks video (fail-closed)", () => {
  assert.equal(isAllowedMediaPermission("media", { mediaTypes: ["audio"] }), true);
  assert.equal(isAllowedMediaPermission("media", { mediaType: "audio" }), true);
  assert.equal(isAllowedMediaPermission("media", { mediaType: "video" }), false);
  assert.equal(isAllowedMediaPermission("media", { mediaType: "unknown" }), false);
  assert.equal(isAllowedMediaPermission("media", {}), false);
  assert.equal(isAllowedMediaPermission("media", { mediaTypes: ["video"] }), false);
  assert.equal(isAllowedMediaPermission("media", { mediaTypes: ["audio", "video"] }), false);
  assert.equal(isAllowedMediaPermission("notifications", {}), false);
});
