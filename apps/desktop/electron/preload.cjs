"use strict";

const { contextBridge, ipcRenderer } = require("electron");

/**
 * Minimal, hardened preload bridge exposed as `window.paDesktop`.
 *
 * Security boundaries:
 * - contextIsolation: true
 * - nodeIntegration: false
 * - sandbox: true
 * - No arbitrary filesystem, shell, or Node module exposure.
 */
contextBridge.exposeInMainWorld("paDesktop", {
  hasCustomTitleBar: process.platform === "win32",

  getConnection: () => ipcRenderer.invoke("pa:get-connection"),

  getBootState: () => ipcRenderer.invoke("pa:get-boot-state"),

  onBootState: (callback) => {
    if (typeof callback !== "function") {
      return () => {};
    }
    const listener = (_event, state) => {
      if (state && typeof state === "object") {
        callback(state);
      }
    };
    ipcRenderer.on("pa:boot-state", listener);
    return () => {
      ipcRenderer.removeListener("pa:boot-state", listener);
    };
  },

  retryBackend: () => ipcRenderer.invoke("pa:retry-backend"),

  resetCorruptConfig: () => ipcRenderer.invoke("pa:reset-corrupt-config"),

  openDataDir: () => ipcRenderer.invoke("pa:open-data-dir"),

  openHerdrAttach: (target, hcPath = "") =>
    ipcRenderer.invoke("pa:open-herdr-attach", {
      target: typeof target === "string" ? target : "",
      hcPath: typeof hcPath === "string" ? hcPath : "",
    }),

  getAppSettings: () => ipcRenderer.invoke("pa:get-app-settings"),

  setAppSettings: (patch) =>
    ipcRenderer.invoke("pa:set-app-settings", patch && typeof patch === "object" ? patch : {}),

  getWorkspaceInfo: () => ipcRenderer.invoke("pa:get-workspace-info"),

  pickWorkspace: () => ipcRenderer.invoke("pa:pick-workspace"),

  switchWorkspace: (workspacePath, createIfMissing = false) =>
    ipcRenderer.invoke("pa:switch-workspace", {
      workspacePath: typeof workspacePath === "string" ? workspacePath : "",
      createIfMissing: Boolean(createIfMissing),
    }),

  getSystemLocation: () => ipcRenderer.invoke("pa:get-system-location"),

  setTitleBarTheme: (theme) => {
    ipcRenderer.send("pa:set-titlebar-theme", theme === "light" ? "light" : "dark");
  },

  notify: (title, body, sessionId) => {
    ipcRenderer.send("pa:notify", {
      title: typeof title === "string" ? title : "",
      body: typeof body === "string" ? body : "",
      sessionId: typeof sessionId === "string" ? sessionId : "",
    });
  },

  onFocusSession: (callback) => {
    if (typeof callback !== "function") {
      return () => {};
    }
    const listener = (_event, sessionId) => {
      if (typeof sessionId === "string") {
        callback(sessionId);
      }
    };
    ipcRenderer.on("pa:focus-session", listener);
    return () => {
      ipcRenderer.removeListener("pa:focus-session", listener);
    };
  },

  toggleVoiceCapsule: () => ipcRenderer.invoke("pa:toggle-voice-capsule"),

  closeVoiceCapsule: () => ipcRenderer.send("pa:close-voice-capsule"),

  setCapsuleRecordingState: (recording, phase) => {
    ipcRenderer.send("pa:capsule-state", {
      recording: Boolean(recording),
      phase: typeof phase === "string" ? phase : undefined,
    });
  },

  deliverVoiceCapsule: (payload) =>
    ipcRenderer.invoke("pa:voice-capsule-deliver", payload && typeof payload === "object" ? payload : {}),

  onCapsuleCommand: (callback) => {
    if (typeof callback !== "function") {
      return () => {};
    }
    const listener = (_event, cmd) => {
      if (cmd && typeof cmd === "object") {
        callback(cmd);
      }
    };
    ipcRenderer.on("pa:capsule-command", listener);
    return () => {
      ipcRenderer.removeListener("pa:capsule-command", listener);
    };
  },

  onVoiceInsertText: (callback) => {
    if (typeof callback !== "function") {
      return () => {};
    }
    const listener = (_event, text) => {
      if (typeof text === "string") {
        callback(text);
      }
    };
    ipcRenderer.on("pa:voice-insert-text", listener);
    return () => {
      ipcRenderer.removeListener("pa:voice-insert-text", listener);
    };
  },

  onOpenSettingsTab: (callback) => {
    if (typeof callback !== "function") {
      return () => {};
    }
    const listener = (_event, tabId) => {
      if (typeof tabId === "string") {
        callback(tabId);
      }
    };
    ipcRenderer.on("pa:open-settings-tab", listener);
    return () => {
      ipcRenderer.removeListener("pa:open-settings-tab", listener);
    };
  },
});
