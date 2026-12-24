"use strict";

const { spawn, execFile, execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const zlib = require("node:zlib");
const {
  app,
  BrowserWindow,
  Menu,
  Notification,
  Tray,
  dialog,
  globalShortcut,
  ipcMain,
  nativeImage,
  powerMonitor,
  protocol,
  session,
  shell,
} = require("electron");

const {
  isAllowedAppUrl,
  parseHandshakeLine,
  resolveDefaultWorkspaceCwd,
  resolveStaticAssetPath,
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
let tray = null;
let backendProcess = null;
let connectionInfo = { url: "", token: "", workspace: "" };
let isQuitting = false;
let wakeupTimer = null;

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
  opts.cwd = resolveDefaultWorkspaceCwd({
    explicitCwd: opts.cwd,
    envCwd: process.env.PERSONAL_AGENT_CWD || "",
    initCwd: process.env.INIT_CWD || "",
    processCwd: process.cwd(),
    desktopRoot: DESKTOP_ROOT,
    repoRoot: REPO_ROOT,
  });
  return opts;
}

const CLI_OPTS = parseCliArgs(process.argv.slice(1));

function findBackendExecutable() {
  if (process.env.PERSONAL_AGENT_BIN && fs.existsSync(process.env.PERSONAL_AGENT_BIN)) {
    return process.env.PERSONAL_AGENT_BIN;
  }

  const venvCandidate =
    process.platform === "win32"
      ? path.join(REPO_ROOT, ".venv", "Scripts", "personal-agent.exe")
      : path.join(REPO_ROOT, ".venv", "bin", "personal-agent");
  if (fs.existsSync(venvCandidate)) {
    return venvCandidate;
  }

  return "personal-agent";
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
      } else if (!isQuitting) {
        const tail = stderrLines.slice(-6).join("\n");
        if (Notification.isSupported()) {
          new Notification({
            title: "Piro-bot 后端已退出",
            body: `后台服务意外终止 (code=${code ?? "null"}, signal=${signal ?? "none"})，请重启应用。`,
          }).show();
        }
        if (mainWindow && !mainWindow.isDestroyed()) {
          dialog.showErrorBox(
            "Piro-bot Backend Stopped",
            `Background server exited unexpectedly (code=${code}, signal=${signal}).\n${tail}`
          );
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

function loadAppIcon(forTray = false) {
  const icoPath = path.join(__dirname, "piro-icon.ico");
  const pngPath = path.join(__dirname, "piro-icon.png");
  const candidate = !forTray && process.platform === "win32" && fs.existsSync(icoPath)
    ? icoPath
    : fs.existsSync(pngPath)
      ? pngPath
      : null;
  if (candidate) {
    const img = nativeImage.createFromPath(candidate);
    if (!img.isEmpty()) {
      return forTray ? img.resize({ width: 20, height: 20, quality: "best" }) : img;
    }
  }
  return createTrayIcon();
}

function setupTray() {
  const icon = loadAppIcon(true);
  tray = new Tray(icon);
  tray.setToolTip("Piro Bot");

  const menu = Menu.buildFromTemplate([
    {
      label: "打开窗口 / Show",
      click: () => showAndFocusWindow(),
    },
    {
      label: "快捷键: Ctrl+Shift+A",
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
  protocol.handle("app", async (request) => {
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
  const win = new BrowserWindow({
    width: 1080,
    height: 800,
    minWidth: 560,
    minHeight: 540,
    title: "Piro Bot",
    backgroundColor: "#0c1118",
    icon: loadAppIcon(false),
    autoHideMenuBar: true,
    titleBarStyle: "hidden",
    ...(process.platform !== "darwin"
      ? {
          titleBarOverlay: {
            color: "#0c1118",
            symbolColor: "#94a3b8",
            height: 34,
          },
        }
      : {}),
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webSecurity: true,
    },
  });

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
    if (!isQuitting && tray) {
      event.preventDefault();
      win.hide();
    }
  });

  win.on("closed", () => {
    mainWindow = null;
  });

  const entryUrl = CLI_OPTS.dev
    ? "http://127.0.0.1:3000"
    : "app://personal-agent/";
  void win.loadURL(entryUrl);
  return win;
}

function isTrustedIpcEvent(event) {
  if (!mainWindow || event.sender !== mainWindow.webContents) {
    return false;
  }
  const frameUrl = event.senderFrame?.url || "";
  return Boolean(frameUrl && isAllowedAppUrl(frameUrl, CLI_OPTS.dev));
}

ipcMain.handle("pa:get-connection", (event) => {
  if (!isTrustedIpcEvent(event)) {
    return { url: "", token: "", workspace: "" };
  }
  return { ...connectionInfo };
});

ipcMain.handle("pa:get-system-location", async (event) => {
  if (!isTrustedIpcEvent(event)) {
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

let evalProc = null;

async function isEvalServerAlive(url) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 600);
  try {
    const resp = await fetch(url, { method: "GET", signal: controller.signal });
    return resp.ok;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

function stopEvalWorkbench() {
  if (evalProc && !evalProc.killed) {
    try {
      evalProc.kill();
    } catch {
      // ignore
    }
  }
  evalProc = null;
}

ipcMain.handle("pa:open-eval-workbench", async (event) => {
  if (!isTrustedIpcEvent(event)) {
    return { ok: false, error: "Untrusted IPC sender." };
  }
  const evalUrl = "http://127.0.0.1:8787";
  if (await isEvalServerAlive(evalUrl)) {
    await shell.openExternal(evalUrl);
    return { ok: true, url: evalUrl };
  }

  const evalDir = (process.env.PERSONAL_AGENT_EVAL_DIR || "").trim()
    || path.resolve(REPO_ROOT, "..", "personal-agent-eval");
  const serverScript = path.join(evalDir, "server.py");
  if (!fs.existsSync(serverScript)) {
    return { ok: false, error: `未找到独立 Eval 服务脚本：${serverScript}` };
  }

  const venvPy = process.platform === "win32"
    ? path.join(REPO_ROOT, ".venv", "Scripts", "python.exe")
    : path.join(REPO_ROOT, ".venv", "bin", "python");
  const pythonBin = fs.existsSync(venvPy) ? venvPy : (process.platform === "win32" ? "python" : "python3");

  try {
    evalProc = spawn(pythonBin, [serverScript, "8787"], {
      cwd: evalDir,
      stdio: "ignore",
      windowsHide: true,
      env: { ...process.env, PERSONAL_AGENT_REPO: REPO_ROOT },
    });
    evalProc.on("exit", () => {
      evalProc = null;
    });
  } catch (err) {
    return { ok: false, error: `启动 Eval 服务失败：${err instanceof Error ? err.message : String(err)}` };
  }

  for (let i = 0; i < 18; i += 1) {
    await new Promise((r) => setTimeout(r, 200));
    if (await isEvalServerAlive(evalUrl)) {
      await shell.openExternal(evalUrl);
      return { ok: true, url: evalUrl };
    }
  }
  await shell.openExternal(evalUrl);
  return { ok: true, url: evalUrl };
});

ipcMain.on("pa:notify", (event, payload) => {
  if (!isTrustedIpcEvent(event)) {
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

if (process.platform === "win32") {
  app.setAppUserModelId("com.pirobot.desktop");
}

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on("second-instance", () => {
    showAndFocusWindow();
  });

  app.whenReady().then(async () => {
    if (!CLI_OPTS.dev && !fs.existsSync(path.join(OUT_DIR, "index.html"))) {
      dialog.showErrorBox(
        "Piro-bot Desktop",
        `Static UI bundle not found at:\n${OUT_DIR}\n\nPlease run "npm run build" in apps/desktop first.`
      );
      app.quit();
      return;
    }

    registerStaticProtocol();

    // Allow browser geolocation permission strictly for our trusted local Desktop app origin.
    session.defaultSession.setPermissionRequestHandler((webContents, permission, callback) => {
      if (permission === "geolocation" && isAllowedAppUrl(webContents.getURL(), CLI_OPTS.dev)) {
        callback(true);
        return;
      }
      callback(false);
    });

    try {
      connectionInfo = await startPythonBackend(CLI_OPTS);
    } catch (err) {
      dialog.showErrorBox(
        "Piro-bot Backend Error",
        err instanceof Error ? err.message : String(err)
      );
      stopPythonBackend();
      app.quit();
      return;
    }

    setupTray();
    mainWindow = createMainWindow();

    // Trigger daily-first-open / cooldown-gated wakeup briefing on startup, resume, and screen unlock.
    scheduleLifecycleWakeup("app_start", 2500);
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
  });

  app.on("before-quit", () => {
    isQuitting = true;
    if (wakeupTimer) {
      clearTimeout(wakeupTimer);
      wakeupTimer = null;
    }
    globalShortcut.unregisterAll();
    stopEvalWorkbench();
    stopPythonBackend();
  });

  app.on("window-all-closed", () => {
    if (isQuitting) {
      stopEvalWorkbench();
      stopPythonBackend();
      app.quit();
    }
  });
}
