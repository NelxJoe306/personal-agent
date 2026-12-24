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
  getConnection: () => ipcRenderer.invoke("pa:get-connection"),

  getSystemLocation: () => ipcRenderer.invoke("pa:get-system-location"),

  openEvalWorkbench: () => ipcRenderer.invoke("pa:open-eval-workbench"),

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
});
