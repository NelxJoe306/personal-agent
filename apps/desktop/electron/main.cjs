"use strict";

const { spawn, execFile, execFileSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const zlib = require("node:zlib");
const {
  app,
  BrowserWindow,
  Menu,
  Notification,
  Tray,
  clipboard,
  dialog,
  globalShortcut,
  ipcMain,
  nativeImage,
  powerMonitor,
  protocol,
  screen,
  session,
  shell,
} = require("electron");

const {
  clampWindowBounds,
  computeTitleBarOverlay,
  computeVoiceCapsuleBounds,
  diagnoseBackendStartupError,
  isAllowedAppUrl,
  isAllowedMediaPermission,
  isValidWorkspaceDirectory,
  parseHandshakeLine,
  resolveDefaultWorkspaceCwd,
  resolvePackagedBackendPath,
  resolveStaticAssetPath,
  validateHerdrAttachParams,
} = require("./helpers.cjs");

// Register custom static-export scheme before app.whenReady().
protocol.registerSchemesAsPrivileged([
  {
    scheme: "app",
    privileges: {
      standard: true,
      secure: true,
      supportFetchAPI: true,
      corsEnabled: true,
    },
  },
]);

const DESKTOP_ROOT = path.resolve(__dirname, "..");
const OUT_DIR = path.join(DESKTOP_ROOT, "out");
const REPO_ROOT = path.resolve(DESKTOP_ROOT, "..", "..");

let mainWindow = null;
let voiceCapsuleWindow = null;
let capsulePhase = "idle"; // "idle" | "recording" | "busy" | "prompt"
let pendingCapsuleCommand = null;
let capsuleLoadListenerAttached = false;
let tray = null;
let backendProcess = null;
let connectionInfo = { url: "", token: "", workspace: "" };
let isQuitting = false;
let isRestartingBackend = false;
let wakeupTimer = null;
let windowStateTimer = null;
let lastBootState = { phase: "booting", message: "正在唤醒 Piro-bot 本地引擎…" };
let bootingInFlight = false;

function getDataDir() {
  const envHome = (process.env.PERSONAL_AGENT_HOME || "").trim();
  return envHome && path.isAbsolute(envHome)
    ? envHome
    : path.join(os.homedir(), ".personal-agent");
}

function sendBootState(state) {
  lastBootState = state;
  if (mainWindow && !mainWindow.isDestroyed()) {
    try {
      mainWindow.webContents.send("pa:boot-state", state);
    } catch {
      // Ignore if renderer is navigating
    }
  }
}

function getDesktopPrefsPath() {
  return path.join(app.getPath("userData"), "desktop-prefs.json");
}

function loadDesktopPrefs() {
  try {
    const raw = fs.readFileSync(getDesktopPrefsPath(), "utf8");
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

function saveDesktopPrefs(patch) {
  try {
    const current = loadDesktopPrefs();
    const next = { ...current, ...(patch || {}) };
    const prefsPath = getDesktopPrefsPath();
    fs.mkdirSync(path.dirname(prefsPath), { recursive: true });
    fs.writeFileSync(prefsPath, JSON.stringify(next, null, 2), "utf8");
  } catch {
    // Ignore non-critical desktop preference persistence failures
  }
}

function getWindowStatePath() {
  return path.join(app.getPath("userData"), "window-state.json");
}

function loadWindowState() {
  try {
    const raw = fs.readFileSync(getWindowStatePath(), "utf8");
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

function saveWindowState(win) {
  if (!win || win.isDestroyed()) {
    return;
  }
  try {
    const isMaximized = win.isMaximized();
    const bounds = isMaximized ? win.getNormalBounds() : win.getBounds();
    const payload = {
      width: bounds.width,
      height: bounds.height,
      x: bounds.x,
      y: bounds.y,
      isMaximized,
    };
    const statePath = getWindowStatePath();
    fs.mkdirSync(path.dirname(statePath), { recursive: true });
    fs.writeFileSync(statePath, JSON.stringify(payload, null, 2), "utf8");
  } catch {
    // Ignore non-critical window-state persistence failures
  }
}

function scheduleSaveWindowState(win) {
  if (windowStateTimer) {
    clearTimeout(windowStateTimer);
  }
  windowStateTimer = setTimeout(() => {
    windowStateTimer = null;
    saveWindowState(win);
  }, 250);
}

function scheduleLifecycleWakeup(reason, delayMs = 3500) {
  if (isQuitting || !connectionInfo.url || !connectionInfo.token) {
    return;
  }
  if (wakeupTimer) {
    clearTimeout(wakeupTimer);
    wakeupTimer = null;
  }
  wakeupTimer = setTimeout(() => {
    wakeupTimer = null;
    if (isQuitting || !connectionInfo.url || !connectionInfo.token) {
      return;
    }
    const controller = new AbortController();
    const abortTimer = setTimeout(() => controller.abort(), 60_000);
    fetch(`${connectionInfo.url}/api/lifecycle/wakeup`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${connectionInfo.token}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ reason, force: false }),
      signal: controller.signal,
    })
      .catch(() => {
        // Ignore transient offline/network errors during sleep/resume transitions
      })
      .finally(() => {
        clearTimeout(abortTimer);
      });
  }, Math.max(0, delayMs));
}

function parseCliArgs(argv) {
  const opts = {
    dev: false,
    noBackend: false,
    hidden: false,
    cwd: "",
    host: "127.0.0.1",
    port: "0",
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--dev") {
      opts.dev = true;
    } else if (arg === "--no-backend") {
      opts.noBackend = true;
    } else if (arg === "--hidden") {
      opts.hidden = true;
    } else if (arg === "--cwd" && argv[i + 1]) {
      opts.cwd = argv[i + 1];
      i += 1;
    } else if (arg === "--host" && argv[i + 1]) {
      opts.host = argv[i + 1];
      i += 1;
    } else if (arg === "--port" && argv[i + 1]) {
      opts.port = argv[i + 1];
      i += 1;
    }
  }
  const explicitCwd = opts.cwd;
  const envCwd = process.env.PERSONAL_AGENT_CWD || "";
  opts.hasExplicitCwd = Boolean((explicitCwd && explicitCwd.trim()) || (envCwd && envCwd.trim()));
  opts.cwd = resolveDefaultWorkspaceCwd({
    explicitCwd,
    envCwd,
    initCwd: process.env.INIT_CWD || "",
    processCwd: process.cwd(),
    desktopRoot: DESKTOP_ROOT,
    repoRoot: REPO_ROOT,
  });
  return opts;
}

const CLI_OPTS = parseCliArgs(process.argv.slice(1));

function findBackendExecutable() {
  return resolvePackagedBackendPath({
    isPackaged: app.isPackaged,
    resourcesPath: process.resourcesPath || "",
    repoRoot: REPO_ROOT,
    platform: process.platform,
    envBin: process.env.PERSONAL_AGENT_BIN || "",
  });
}

function startPythonBackend(opts) {
  return new Promise((resolve, reject) => {
    if (opts.noBackend || (process.env.PERSONAL_AGENT_URL && process.env.PERSONAL_AGENT_TOKEN)) {
      resolve({
        url: (process.env.PERSONAL_AGENT_URL || "").replace(/\/+$/, ""),
        token: process.env.PERSONAL_AGENT_TOKEN || "",
        workspace: opts.cwd,
      });
      return;
    }

    const bin = findBackendExecutable();
    const args = [
      "--serve",
      "--host",
      opts.host,
      "--port",
      String(opts.port),
      "--cwd",
      opts.cwd,
    ];

    const child = spawn(bin, args, {
      cwd: opts.cwd,
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
      env: {
        ...process.env,
        PYTHONUNBUFFERED: "1",
      },
    });
    backendProcess = child;

    let stdoutBuffer = "";
    const stderrLines = [];
    let settled = false;

    const timer = setTimeout(() => {
      if (!settled) {
        settled = true;
        reject(
          new Error(
            `Timed out waiting for personal-agent --serve handshake.\n${stderrLines.slice(-8).join("\n")}`
          )
        );
      }
    }, 25_000);

    child.stdout.setEncoding("utf8");
    child.stdout.on("data", (chunk) => {
      if (settled) {
        stdoutBuffer = "";
        return;
      }
      stdoutBuffer += chunk;
      if (stdoutBuffer.length > 65_536) {
        stdoutBuffer = stdoutBuffer.slice(-8192);
      }
      let newlineIdx;
      while ((newlineIdx = stdoutBuffer.indexOf("\n")) !== -1) {
        const line = stdoutBuffer.slice(0, newlineIdx);
        stdoutBuffer = stdoutBuffer.slice(newlineIdx + 1);
        const handshake = parseHandshakeLine(line);
        if (handshake) {
          settled = true;
          stdoutBuffer = "";
          clearTimeout(timer);
          resolve(handshake);
          break;
        }
      }
    });

    child.stderr.setEncoding("utf8");
    child.stderr.on("data", (chunk) => {
      for (const line of String(chunk).split(/\r?\n/)) {
        if (line.trim()) {
          stderrLines.push(line);
          if (stderrLines.length > 40) {
            stderrLines.shift();
          }
        }
      }
    });

    child.on("error", (err) => {
      if (!settled) {
        settled = true;
        clearTimeout(timer);
        reject(new Error(`Failed to launch "${bin}": ${err.message}`));
      }
    });

    child.on("exit", (code, signal) => {
      if (backendProcess === child) {
        backendProcess = null;
      }
      if (!settled) {
        settled = true;
        clearTimeout(timer);
        reject(
          new Error(
            `personal-agent --serve exited early (code=${code}, signal=${signal}).\n${stderrLines.slice(-8).join("\n")}`
          )
        );
      } else if (!isQuitting && !isRestartingBackend && !child._intentionalStop) {
        const tail = stderrLines.slice(-6).join("\n");
        const rawError = `Background server exited unexpectedly (code=${code}, signal=${signal}).\n${tail}`;
        const diagnosis = diagnoseBackendStartupError(rawError);
        sendBootState({ phase: "error", diagnosis, rawError });
        if (Notification.isSupported()) {
          new Notification({
            title: "Piro-bot 本地引擎已退出",
            body: diagnosis.summary,
          }).show();
        }
        if (mainWindow && !mainWindow.isDestroyed()) {
          void mainWindow.loadURL("app://personal-agent/__boot.html");
          showAndFocusWindow();
        }
      }
    });
  });
}

function stopPythonBackend() {
  const child = backendProcess;
  backendProcess = null;
  if (!child || child.killed) {
    return;
  }
  child._intentionalStop = true;
  try {
    if (process.platform === "win32" && child.pid) {
      execFileSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], {
        stdio: "ignore",
        windowsHide: true,
      });
    } else {
      child.kill("SIGTERM");
    }
  } catch {
    try {
      child.kill("SIGKILL");
    } catch {
      // Ignore already-exited backend process
    }
  }
}

/**
 * Synthesize a minimal 32x32 RGBA PNG tray icon (Telegram-blue circle badge)
 * using built-in zlib so no external image asset is required at runtime.
 */
function createTrayIcon() {
  const size = 32;
  const raw = Buffer.alloc((size * 4 + 1) * size);
  const cx = (size - 1) / 2;
  const cy = (size - 1) / 2;

  for (let y = 0; y < size; y += 1) {
    const rowStart = y * (size * 4 + 1);
    raw[rowStart] = 0; // PNG filter type 0 (None)
    for (let x = 0; x < size; x += 1) {
      const dx = x - cx;
      const dy = y - cy;
      const dist = Math.sqrt(dx * dx + dy * dy);
      const px = rowStart + 1 + x * 4;
      if (dist <= 14.5) {
        // Outer circle: #5288c1, inner spark ring: #eaf3fb
        const isInner =
          (dist >= 5.2 && dist <= 7.8 && dx >= -1.5) ||
          (Math.abs(dx + 3.5) <= 1.8 && Math.abs(dy) <= 6.5);
        if (isInner) {
          raw[px] = 0xea;
          raw[px + 1] = 0xf3;
          raw[px + 2] = 0xfb;
          raw[px + 3] = 0xff;
        } else {
          raw[px] = 0x52;
          raw[px + 1] = 0x88;
          raw[px + 2] = 0xc1;
          raw[px + 3] = 0xff;
        }
      } else {
        raw[px] = 0;
        raw[px + 1] = 0;
        raw[px + 2] = 0;
        raw[px + 3] = 0;
      }
    }
  }

  const crcTable = new Uint32Array(256);
  for (let n = 0; n < 256; n += 1) {
    let c = n;
    for (let k = 0; k < 8; k += 1) {
      c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    }
    crcTable[n] = c >>> 0;
  }

  function crc32(buf) {
    let c = 0xffffffff;
    for (let i = 0; i < buf.length; i += 1) {
      c = crcTable[(c ^ buf[i]) & 0xff] ^ (c >>> 8);
    }
    return (c ^ 0xffffffff) >>> 0;
  }

  function makeChunk(type, data) {
    const lenBuf = Buffer.alloc(4);
    lenBuf.writeUInt32BE(data.length, 0);
    const typeBuf = Buffer.from(type, "ascii");
    const crcBuf = Buffer.alloc(4);
    crcBuf.writeUInt32BE(crc32(Buffer.concat([typeBuf, data])), 0);
    return Buffer.concat([lenBuf, typeBuf, data, crcBuf]);
  }

  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(size, 0);
  ihdr.writeUInt32BE(size, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 6; // RGBA
  ihdr[10] = 0;
  ihdr[11] = 0;
  ihdr[12] = 0;

  const idat = zlib.deflateSync(raw);
  const png = Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    makeChunk("IHDR", ihdr),
    makeChunk("IDAT", idat),
    makeChunk("IEND", Buffer.alloc(0)),
  ]);

  return nativeImage.createFromBuffer(png);
}

function showAndFocusWindow() {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  if (mainWindow.isMinimized()) {
    mainWindow.restore();
  }
  mainWindow.show();
  mainWindow.focus();
}

function toggleWindow() {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  if (mainWindow.isVisible() && mainWindow.isFocused()) {
    mainWindow.hide();
  } else {
    showAndFocusWindow();
  }
}

function getAppIcon() {
  const iconPng = path.join(DESKTOP_ROOT, "assets", "icon.png");
  if (fs.existsSync(iconPng)) {
    try {
      const img = nativeImage.createFromPath(iconPng);
      if (img && !img.isEmpty()) {
        return img;
      }
    } catch {
      // Fallback to synthesized icon
    }
  }
  return createTrayIcon();
}

function setupTray() {
  const icon = getAppIcon();
  tray = new Tray(icon);
  tray.setToolTip("Piro-bot");

  const menu = Menu.buildFromTemplate([
    {
      label: "打开窗口 / Show",
      click: () => showAndFocusWindow(),
    },
    {
      label: "语音胶囊 (Ctrl+Shift+V)",
      click: () => toggleVoiceCapsule(),
    },
    {
      label: "呼出主窗: Ctrl+Shift+A",
      enabled: false,
    },
    { type: "separator" },
    {
      label: "退出 / Quit",
      click: () => {
        isQuitting = true;
        stopPythonBackend();
        app.quit();
      },
    },
  ]);

  tray.setContextMenu(menu);
  tray.on("click", () => toggleWindow());
}

function registerStaticProtocol() {
  const BOOT_HTML_PATH = path.join(__dirname, "boot.html");
  const CAPSULE_HTML_PATH = path.join(__dirname, "voice-capsule.html");
  protocol.handle("app", async (request) => {
    try {
      const parsed = new URL(request.url);
      if (
        parsed.protocol === "app:" &&
        parsed.hostname === "personal-agent" &&
        parsed.pathname === "/__boot.html"
      ) {
        const bootData = await fs.promises.readFile(BOOT_HTML_PATH);
        return new Response(bootData, {
          status: 200,
          headers: {
            "Content-Type": "text/html; charset=utf-8",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
            "Content-Security-Policy":
              "default-src 'self' app:; script-src 'self' 'unsafe-inline' app:; style-src 'self' 'unsafe-inline' app:; object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
          },
        });
      }
      if (
        parsed.protocol === "app:" &&
        parsed.hostname === "personal-agent" &&
        parsed.pathname === "/__voice-capsule.html"
      ) {
        const capsuleData = await fs.promises.readFile(CAPSULE_HTML_PATH);
        return new Response(capsuleData, {
          status: 200,
          headers: {
            "Content-Type": "text/html; charset=utf-8",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
            "Content-Security-Policy":
              "default-src 'self' app:; script-src 'self' 'unsafe-inline' app:; style-src 'self' 'unsafe-inline' app:; media-src 'self' blob:; connect-src 'self' http://127.0.0.1:* http://[::1]:* http://localhost:*; object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
          },
        });
      }
    } catch {
      // fall through
    }
    const resolved = resolveStaticAssetPath(OUT_DIR, request.url);
    if (!resolved) {
      return new Response("Not Found", { status: 404 });
    }
    try {
      const data = await fs.promises.readFile(resolved.filePath);
      const headers = {
        "Content-Type": resolved.contentType,
        "X-Content-Type-Options": "nosniff",
      };
      if (resolved.filePath.endsWith(".html")) {
        headers["Cache-Control"] = "no-store";
        headers["Content-Security-Policy"] =
          "default-src 'self' app: blob: data:; script-src 'self' 'unsafe-inline' app:; style-src 'self' 'unsafe-inline' app:; img-src 'self' app: blob: data: https:; font-src 'self' app: data:; connect-src 'self' http://127.0.0.1:* http://[::1]:* http://localhost:*; object-src 'none'; base-uri 'self'; frame-ancestors 'none'";
      }
      return new Response(data, { status: 200, headers });
    } catch {
      return new Response("Internal Server Error", { status: 500 });
    }
  });
}

function createMainWindow() {
  const savedState = loadWindowState();
  const displays = screen.getAllDisplays();
  const bounds = clampWindowBounds(savedState, displays, {
    width: 1080,
    height: 800,
    minWidth: 640,
    minHeight: 540,
  });

  const windowOptions = {
    width: bounds.width,
    height: bounds.height,
    minWidth: 640,
    minHeight: 540,
    title: "Piro-bot",
    backgroundColor: "#0b1017",
    show: !CLI_OPTS.hidden,
    icon: getAppIcon(),
    autoHideMenuBar: true,
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webSecurity: true,
    },
  };
  if (typeof bounds.x === "number" && typeof bounds.y === "number") {
    windowOptions.x = bounds.x;
    windowOptions.y = bounds.y;
  }
  if (process.platform === "win32") {
    windowOptions.titleBarStyle = "hidden";
    windowOptions.titleBarOverlay = computeTitleBarOverlay("dark");
  }

  const win = new BrowserWindow(windowOptions);
  if (bounds.isMaximized) {
    win.maximize();
  }

  win.on("resize", () => scheduleSaveWindowState(win));
  win.on("move", () => scheduleSaveWindowState(win));
  win.on("maximize", () => saveWindowState(win));
  win.on("unmaximize", () => saveWindowState(win));

  // Never allow Electron child windows; open external http(s) URLs in OS browser.
  win.webContents.setWindowOpenHandler(({ url }) => {
    try {
      const parsed = new URL(url);
      if (parsed.protocol === "http:" || parsed.protocol === "https:") {
        void shell.openExternal(url);
      }
    } catch {
      // Ignore malformed URLs
    }
    return { action: "deny" };
  });

  // Restrict top-level navigation strictly to our local app origin.
  win.webContents.on("will-navigate", (event, targetUrl) => {
    if (!isAllowedAppUrl(targetUrl, CLI_OPTS.dev)) {
      event.preventDefault();
      try {
        const parsed = new URL(targetUrl);
        if (parsed.protocol === "http:" || parsed.protocol === "https:") {
          void shell.openExternal(targetUrl);
        }
      } catch {
        // Ignore
      }
    }
  });

  win.on("close", (event) => {
    saveWindowState(win);
    if (!isQuitting && tray) {
      event.preventDefault();
      win.hide();
      const prefs = loadDesktopPrefs();
      if (!prefs.trayHintShown && Notification.isSupported()) {
        saveDesktopPrefs({ trayHintShown: true });
        new Notification({
          title: "Piro-bot 已最小化到右下角托盘",
          body: "按 Ctrl+Shift+A 或点击托盘图标随时呼出，右键托盘可彻底退出。",
        }).show();
      }
    }
  });

  win.on("closed", () => {
    mainWindow = null;
  });

  void win.loadURL("app://personal-agent/__boot.html");
  return win;
}

async function bootBackendAndNavigate() {
  if (bootingInFlight) {
    return { ok: false };
  }
  bootingInFlight = true;
  sendBootState({ phase: "booting", message: "正在唤醒 Piro-bot 本地引擎…" });

  if (!CLI_OPTS.dev && !fs.existsSync(path.join(OUT_DIR, "index.html"))) {
    const rawError = `Static UI bundle not found at: ${OUT_DIR}`;
    sendBootState({
      phase: "error",
      diagnosis: {
        title: "界面资源缺失",
        summary: "未找到桌面界面构建文件，请重新安装或构建客户端。",
        hints: ["如果是源码运行，请先在 apps/desktop 目录执行 npm run build。"],
        canResetConfig: false,
      },
      rawError,
    });
    showAndFocusWindow();
    bootingInFlight = false;
    return { ok: false };
  }

  try {
    connectionInfo = await startPythonBackend(CLI_OPTS);
    sendBootState({ phase: "ready" });
    const entryUrl = CLI_OPTS.dev ? "http://127.0.0.1:3000" : "app://personal-agent/";
    if (mainWindow && !mainWindow.isDestroyed()) {
      await mainWindow.loadURL(entryUrl);
    }
    scheduleLifecycleWakeup("app_start", 2500);
    return { ok: true };
  } catch (err) {
    const rawError = err instanceof Error ? err.message : String(err);
    const diagnosis = diagnoseBackendStartupError(rawError);
    sendBootState({ phase: "error", diagnosis, rawError });
    showAndFocusWindow();
    return { ok: false };
  } finally {
    bootingInFlight = false;
  }
}

function isMainIpcEvent(event) {
  const isMain = Boolean(
    mainWindow && !mainWindow.isDestroyed() && event.sender === mainWindow.webContents
  );
  if (!isMain) {
    return false;
  }
  const frameUrl = event.senderFrame?.url || "";
  return Boolean(frameUrl && isAllowedAppUrl(frameUrl, CLI_OPTS.dev));
}

function isCapsuleIpcEvent(event) {
  const isCapsule = Boolean(
    voiceCapsuleWindow &&
      !voiceCapsuleWindow.isDestroyed() &&
      event.sender === voiceCapsuleWindow.webContents
  );
  if (!isCapsule) {
    return false;
  }
  const frameUrl = event.senderFrame?.url || "";
  return Boolean(frameUrl && isAllowedAppUrl(frameUrl, CLI_OPTS.dev));
}

function isTrustedIpcEvent(event) {
  return isMainIpcEvent(event) || isCapsuleIpcEvent(event);
}

function ensureVoiceCapsuleWindow() {
  if (voiceCapsuleWindow && !voiceCapsuleWindow.isDestroyed()) {
    return voiceCapsuleWindow;
  }
  const cursorPoint = screen.getCursorScreenPoint();
  const display = screen.getDisplayNearestPoint(cursorPoint);
  const bounds = computeVoiceCapsuleBounds(display.workArea, { width: 400, height: 88 });

  voiceCapsuleWindow = new BrowserWindow({
    width: bounds.width,
    height: bounds.height,
    x: bounds.x,
    y: bounds.y,
    frame: false,
    transparent: true,
    alwaysOnTop: true,
    skipTaskbar: true,
    resizable: false,
    movable: false,
    focusable: false,
    show: false,
    hasShadow: false,
    backgroundColor: "#00000000",
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webSecurity: true,
    },
  });
  voiceCapsuleWindow.setAlwaysOnTop(true, "floating");
  capsuleLoadListenerAttached = false;
  pendingCapsuleCommand = null;
  voiceCapsuleWindow.on("closed", () => {
    voiceCapsuleWindow = null;
    capsulePhase = "idle";
    pendingCapsuleCommand = null;
    capsuleLoadListenerAttached = false;
  });
  void voiceCapsuleWindow.loadURL("app://personal-agent/__voice-capsule.html");
  return voiceCapsuleWindow;
}

function sendCapsuleCommand(action) {
  const win = ensureVoiceCapsuleWindow();
  if (win.webContents.isLoading()) {
    pendingCapsuleCommand = action;
    if (!capsuleLoadListenerAttached) {
      capsuleLoadListenerAttached = true;
      win.webContents.once("did-finish-load", () => {
        capsuleLoadListenerAttached = false;
        const cmd = pendingCapsuleCommand;
        pendingCapsuleCommand = null;
        if (cmd && !win.isDestroyed()) {
          win.webContents.send("pa:capsule-command", { action: cmd });
        }
      });
    }
  } else {
    win.webContents.send("pa:capsule-command", { action });
  }
}

function toggleVoiceCapsule() {
  const win = ensureVoiceCapsuleWindow();
  if (win.isVisible()) {
    if (capsulePhase === "recording") {
      sendCapsuleCommand("stop");
      return { active: false };
    }
    if (capsulePhase === "busy") {
      return { active: true };
    }
    if (capsulePhase === "prompt") {
      capsulePhase = "idle";
      pendingCapsuleCommand = null;
      win.hide();
      return { active: false };
    }
  }
  const cursorPoint = screen.getCursorScreenPoint();
  const display = screen.getDisplayNearestPoint(cursorPoint);
  const bounds = computeVoiceCapsuleBounds(display.workArea, { width: 400, height: 88 });
  win.setBounds(bounds, false);
  if (typeof win.showInactive === "function") {
    win.showInactive();
  } else {
    win.show();
  }
  sendCapsuleCommand("start");
  return { active: true };
}

ipcMain.handle("pa:toggle-voice-capsule", (event) => {
  if (!isMainIpcEvent(event)) {
    return { active: false };
  }
  return toggleVoiceCapsule();
});

ipcMain.on("pa:close-voice-capsule", (event) => {
  if (!isCapsuleIpcEvent(event) && !isMainIpcEvent(event)) {
    return;
  }
  capsulePhase = "idle";
  pendingCapsuleCommand = null;
  if (voiceCapsuleWindow && !voiceCapsuleWindow.isDestroyed()) {
    voiceCapsuleWindow.hide();
  }
});

ipcMain.on("pa:capsule-state", (event, payload) => {
  if (!isCapsuleIpcEvent(event) && !isMainIpcEvent(event)) {
    return;
  }
  const phase = typeof payload?.phase === "string" ? payload.phase : "";
  if (phase === "idle" || phase === "recording" || phase === "busy" || phase === "prompt") {
    capsulePhase = phase;
  } else {
    capsulePhase = payload?.recording ? "recording" : "idle";
  }
});

ipcMain.handle("pa:voice-capsule-deliver", (event, payload) => {
  if (!isCapsuleIpcEvent(event) && !isMainIpcEvent(event)) {
    return { ok: false };
  }
  const mode = String(payload?.mode || "");
  const text = String(payload?.text || "").trim();
  if (mode === "copy" && text) {
    clipboard.writeText(text);
    return { ok: true };
  }
  if (mode === "fill_main" && text) {
    showAndFocusWindow();
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send("pa:voice-insert-text", text);
    }
    return { ok: true };
  }
  if (mode === "open_settings") {
    showAndFocusWindow();
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send("pa:open-settings-tab", "voice");
    }
    return { ok: true };
  }
  if (mode === "chief_sent" && text) {
    if (Notification.isSupported()) {
      const n = new Notification({
        title: "Piro-bot 已接收语音指令",
        body: text.slice(0, 120),
      });
      n.on("click", () => showAndFocusWindow());
      n.show();
    }
    return { ok: true };
  }
  return { ok: false };
});

ipcMain.handle("pa:get-connection", (event) => {
  if (!isTrustedIpcEvent(event)) {
    return { url: "", token: "", workspace: "" };
  }
  return { ...connectionInfo };
});

ipcMain.handle("pa:get-workspace-info", (event) => {
  if (!isMainIpcEvent(event)) {
    return { currentWorkspace: "", suggestedDefaultWorkspace: "" };
  }
  const suggested = path.join(app.getPath("documents"), "Piro-bot 工作区");
  return {
    currentWorkspace: connectionInfo.workspace || CLI_OPTS.cwd || "",
    suggestedDefaultWorkspace: suggested,
  };
});

ipcMain.handle("pa:pick-workspace", async (event) => {
  if (!isMainIpcEvent(event)) {
    return { canceled: true, path: "" };
  }
  const defaultPath =
    connectionInfo.workspace && isValidWorkspaceDirectory(connectionInfo.workspace)
      ? connectionInfo.workspace
      : app.getPath("documents");
  const res = await dialog.showOpenDialog(mainWindow || undefined, {
    title: "选择 Piro-bot 工作文件夹",
    defaultPath,
    properties: ["openDirectory", "createDirectory"],
  });
  if (res.canceled || !res.filePaths || res.filePaths.length === 0) {
    return { canceled: true, path: "" };
  }
  return { canceled: false, path: res.filePaths[0] };
});

ipcMain.handle("pa:switch-workspace", async (event, payload) => {
  if (!isMainIpcEvent(event)) {
    return { ok: false, error: "Untrusted IPC origin." };
  }
  const rawPath = typeof payload?.workspacePath === "string" ? payload.workspacePath.trim() : "";
  const createIfMissing = Boolean(payload?.createIfMissing);
  if (!rawPath || !path.isAbsolute(rawPath)) {
    return { ok: false, error: "请选择有效的绝对路径文件夹。" };
  }
  const resolved = path.resolve(rawPath);
  try {
    if (createIfMissing && !fs.existsSync(resolved)) {
      fs.mkdirSync(resolved, { recursive: true });
    }
  } catch (err) {
    return { ok: false, error: `无法创建工作文件夹：${err?.message || err}` };
  }
  if (!isValidWorkspaceDirectory(resolved)) {
    return { ok: false, error: "目标路径不存在或不是有效的文件夹。" };
  }

  const currentResolved = connectionInfo.workspace ? path.resolve(connectionInfo.workspace) : "";
  if (currentResolved && currentResolved.toLowerCase() === resolved.toLowerCase()) {
    saveDesktopPrefs({ workspace: resolved });
    return { ok: true, connection: { ...connectionInfo } };
  }

  isRestartingBackend = true;
  try {
    stopPythonBackend();
    const nextConn = await startPythonBackend({ ...CLI_OPTS, cwd: resolved });
    CLI_OPTS.cwd = resolved;
    connectionInfo = { ...nextConn, workspace: nextConn.workspace || resolved };
    saveDesktopPrefs({ workspace: resolved });
    return { ok: true, connection: { ...connectionInfo } };
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  } finally {
    isRestartingBackend = false;
  }
});

ipcMain.handle("pa:get-system-location", async (event) => {
  if (!isMainIpcEvent(event)) {
    return { ok: false, error: "Untrusted IPC origin." };
  }
  if (process.platform !== "win32") {
    return { ok: false, error: "System geolocation IPC is only implemented on Windows; fallback to browser geolocation." };
  }
  const psScript = [
    "$ErrorActionPreference = 'Stop'",
    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
    "Add-Type -AssemblyName System.Device",
    "$w = New-Object System.Device.Location.GeoCoordinateWatcher([System.Device.Location.GeoPositionAccuracy]::Default)",
    "$w.Start($false)",
    "$sw = [Diagnostics.Stopwatch]::StartNew()",
    "while ($w.Status -ne 'Ready' -and $w.Permission -ne 'Denied' -and $sw.ElapsedMilliseconds -lt 5500) { Start-Sleep -Milliseconds 150 }",
    "$loc = $w.Position.Location",
    "$perm = [string]$w.Permission",
    "$st = [string]$w.Status",
    "$w.Stop()",
    "if ($perm -eq 'Denied') { Write-Output '{\"ok\":false,\"code\":\"denied\"}'; exit 0 }",
    "if ($loc.IsUnknown) { Write-Output ('{\"ok\":false,\"code\":\"unknown\",\"status\":\"' + $st + '\"}'); exit 0 }",
    "@{ ok = $true; latitude = [math]::Round($loc.Latitude, 4); longitude = [math]::Round($loc.Longitude, 4) } | ConvertTo-Json -Compress",
  ].join("; ");

  return new Promise((resolve) => {
    execFile(
      "powershell.exe",
      ["-NoProfile", "-NonInteractive", "-Command", psScript],
      { timeout: 7500, windowsHide: true },
      (err, stdout) => {
        if (err) {
          resolve({ ok: false, error: "系统定位服务暂不可用，请确认已开启 Windows 位置权限或手动输入城市名。" });
          return;
        }
        try {
          const line = String(stdout || "").trim().split(/\r?\n/).pop() || "";
          const parsed = JSON.parse(line);
          if (parsed && parsed.ok && typeof parsed.latitude === "number" && typeof parsed.longitude === "number") {
            resolve({ ok: true, latitude: parsed.latitude, longitude: parsed.longitude });
            return;
          }
          if (parsed?.code === "denied") {
            resolve({
              ok: false,
              error: "Windows 位置权限未开启，请在系统设置 -> 隐私和安全性 -> 位置 中开启定位并允许桌面应用访问，或直接手动添加城市。",
            });
            return;
          }
          if (parsed?.code === "unknown") {
            resolve({
              ok: false,
              error: `未能从系统定位服务获取坐标（${String(parsed.status || "Unknown")}），请确认系统位置服务已开启或手动添加城市。`,
            });
            return;
          }
          resolve({ ok: false, error: "系统定位未返回坐标，请手动输入城市名。" });
        } catch {
          resolve({ ok: false, error: "系统定位输出解析失败，请手动输入城市名。" });
        }
      }
    );
  });
});

ipcMain.on("pa:set-titlebar-theme", (event, theme) => {
  if (!isMainIpcEvent(event) || !mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  const resolved = theme === "light" ? "light" : "dark";
  try {
    mainWindow.setBackgroundColor(resolved === "light" ? "#f5f7fa" : "#0b1017");
  } catch {
    // Ignore on platforms that do not support dynamic background color updates
  }
  if (process.platform === "win32" && typeof mainWindow.setTitleBarOverlay === "function") {
    try {
      mainWindow.setTitleBarOverlay(computeTitleBarOverlay(resolved));
    } catch {
      // Ignore if overlay is not active
    }
  }
});

ipcMain.handle("pa:get-boot-state", (event) => {
  if (!isMainIpcEvent(event)) {
    return { phase: "booting", message: "正在唤醒 Piro-bot 本地引擎…" };
  }
  return lastBootState;
});

ipcMain.handle("pa:retry-backend", async (event) => {
  if (!isMainIpcEvent(event)) {
    return { ok: false };
  }
  return bootBackendAndNavigate();
});

ipcMain.handle("pa:reset-corrupt-config", async (event) => {
  if (!isMainIpcEvent(event)) {
    return { ok: false };
  }
  const dataDir = getDataDir();
  const cfgPath = path.join(dataDir, "config.json");
  try {
    if (fs.existsSync(cfgPath)) {
      const stamp = new Date().toISOString().replace(/[:.]/g, "-");
      fs.renameSync(cfgPath, path.join(dataDir, `config.json.reset.${stamp}`));
    }
  } catch {
    // Continue to retry even if rename fails
  }
  return bootBackendAndNavigate();
});

ipcMain.handle("pa:open-data-dir", async (event) => {
  if (!isMainIpcEvent(event)) {
    return { ok: false, path: "" };
  }
  const dataDir = getDataDir();
  try {
    fs.mkdirSync(dataDir, { recursive: true });
    await shell.openPath(dataDir);
    return { ok: true, path: dataDir };
  } catch {
    return { ok: false, path: dataDir };
  }
});

ipcMain.handle("pa:open-herdr-attach", async (event, payload) => {
  if (!isMainIpcEvent(event)) {
    return { ok: false, error: "未授权的调用来源。" };
  }
  const check = validateHerdrAttachParams(payload, process.platform);
  if (!check.ok) {
    return { ok: false, error: check.error };
  }
  if (path.isAbsolute(check.hcBin) && !fs.existsSync(check.hcBin)) {
    return { ok: false, error: "找不到指定的 hc 可执行文件。" };
  }
  if (process.platform !== "win32") {
    return { ok: false, error: `请在终端中运行：hc attach ${check.target}` };
  }

  const spawnDetached = (cmd, args) =>
    new Promise((resolve) => {
      try {
        const child = spawn(cmd, args, {
          detached: true,
          stdio: "ignore",
          windowsHide: false,
        });
        let settled = false;
        child.once("error", () => {
          if (!settled) {
            settled = true;
            resolve(false);
          }
        });
        child.once("spawn", () => {
          if (!settled) {
            settled = true;
            child.unref();
            resolve(true);
          }
        });
      } catch {
        resolve(false);
      }
    });

  const openedWt = await spawnDetached("wt.exe", [
    "new-tab",
    "--",
    check.hcBin,
    "attach",
    check.target,
  ]);
  if (openedWt) {
    return { ok: true };
  }

  const openedCmd = await spawnDetached("cmd.exe", [
    "/c",
    "start",
    "Herdr Attach",
    check.hcBin,
    "attach",
    check.target,
  ]);
  if (openedCmd) {
    return { ok: true };
  }
  return { ok: false, error: `无法自动拉起终端，请手动运行：hc attach ${check.target}` };
});

ipcMain.handle("pa:get-app-settings", (event) => {
  if (!isMainIpcEvent(event)) {
    return {
      openAtLogin: false,
      startMinimizedToTray: true,
      dataDir: "",
      appVersion: app.getVersion(),
      isPackaged: app.isPackaged,
    };
  }
  const prefs = loadDesktopPrefs();
  let openAtLogin = Boolean(prefs.openAtLogin);
  try {
    const login = app.getLoginItemSettings();
    if (typeof login?.openAtLogin === "boolean" && app.isPackaged) {
      openAtLogin = login.openAtLogin;
    }
  } catch {
    // Fallback to persisted pref
  }
  return {
    openAtLogin,
    startMinimizedToTray: prefs.startMinimizedToTray !== false,
    dataDir: getDataDir(),
    appVersion: app.getVersion(),
    isPackaged: app.isPackaged,
  };
});

ipcMain.handle("pa:set-app-settings", (event, patch) => {
  if (!isMainIpcEvent(event)) {
    return {
      openAtLogin: false,
      startMinimizedToTray: true,
      dataDir: "",
      appVersion: app.getVersion(),
      isPackaged: app.isPackaged,
    };
  }
  const current = loadDesktopPrefs();
  const openAtLogin =
    typeof patch?.openAtLogin === "boolean" ? patch.openAtLogin : Boolean(current.openAtLogin);
  const startMinimizedToTray =
    typeof patch?.startMinimizedToTray === "boolean"
      ? patch.startMinimizedToTray
      : current.startMinimizedToTray !== false;
  saveDesktopPrefs({ openAtLogin, startMinimizedToTray });
  try {
    app.setLoginItemSettings({
      openAtLogin,
      args: startMinimizedToTray ? ["--hidden"] : [],
    });
  } catch {
    // Ignore unsupported platform or unpackaged login-item errors
  }
  return {
    openAtLogin,
    startMinimizedToTray,
    dataDir: getDataDir(),
    appVersion: app.getVersion(),
    isPackaged: app.isPackaged,
  };
});

ipcMain.on("pa:notify", (event, payload) => {
  if (!isMainIpcEvent(event)) {
    return;
  }
  if (!Notification.isSupported()) {
    return;
  }
  const title = String(payload?.title || "Piro-bot").slice(0, 140);
  const body = String(payload?.body || "").slice(0, 400);
  const sessionId = String(payload?.sessionId || "").slice(0, 128);

  const notification = new Notification({ title, body });
  notification.on("click", () => {
    showAndFocusWindow();
    if (sessionId && mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send("pa:focus-session", sessionId);
    }
  });
  notification.show();
});

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on("second-instance", () => {
    showAndFocusWindow();
  });

  app.whenReady().then(async () => {
    registerStaticProtocol();

    // Allow geolocation and audio-only microphone permission strictly for our trusted local Desktop app origin.
    session.defaultSession.setPermissionRequestHandler((webContents, permission, callback, details) => {
      const allowedOrigin = isAllowedAppUrl(webContents.getURL(), CLI_OPTS.dev);
      if (allowedOrigin && permission === "geolocation") {
        callback(true);
        return;
      }
      if (allowedOrigin && isAllowedMediaPermission(permission, details)) {
        callback(true);
        return;
      }
      callback(false);
    });
    session.defaultSession.setPermissionCheckHandler((webContents, permission, requestingOrigin, details) => {
      const url = requestingOrigin || (webContents ? webContents.getURL() : "");
      const allowedOrigin = isAllowedAppUrl(url, CLI_OPTS.dev);
      if (!allowedOrigin) {
        return false;
      }
      if (permission === "geolocation") {
        return true;
      }
      return isAllowedMediaPermission(permission, details);
    });

    if (!CLI_OPTS.hasExplicitCwd) {
      const prefs = loadDesktopPrefs();
      if (prefs.workspace && isValidWorkspaceDirectory(prefs.workspace)) {
        CLI_OPTS.cwd = path.resolve(prefs.workspace);
      }
    }

    setupTray();
    mainWindow = createMainWindow();
    void bootBackendAndNavigate();

    powerMonitor.on("resume", () => {
      scheduleLifecycleWakeup("resume", 4500);
    });
    powerMonitor.on("unlock-screen", () => {
      scheduleLifecycleWakeup("unlock", 3500);
    });

    try {
      globalShortcut.register("CommandOrControl+Shift+A", () => {
        toggleWindow();
      });
    } catch {
      // Ignore shortcut registration failure if claimed by OS/another app
    }

    try {
      globalShortcut.register("CommandOrControl+Shift+V", () => {
        toggleVoiceCapsule();
      });
    } catch {
      // Ignore shortcut registration failure if claimed by OS/another app
    }
  });

  app.on("before-quit", () => {
    isQuitting = true;
    if (windowStateTimer) {
      clearTimeout(windowStateTimer);
      windowStateTimer = null;
    }
    if (wakeupTimer) {
      clearTimeout(wakeupTimer);
      wakeupTimer = null;
    }
    globalShortcut.unregisterAll();
    if (voiceCapsuleWindow && !voiceCapsuleWindow.isDestroyed()) {
      voiceCapsuleWindow.destroy();
      voiceCapsuleWindow = null;
    }
    stopPythonBackend();
  });

  app.on("window-all-closed", () => {
    if (isQuitting) {
      stopPythonBackend();
      app.quit();
    }
  });
}
