# Personal Agent Desktop (`apps/desktop`)

Lightweight Telegram-style dark IM desktop client built with **Next.js Static Export (`output: "export"`) + TypeScript + Tailwind CSS + Electron**.

## Architecture

- **Static UI (`src/`)**: Pure static bundle built into `out/` (zero Node SSR process at runtime). Served by Electron over `app://personal-agent` with strict path-traversal containment.
- **Electron Thin Shell (`electron/`)**:
  - `contextIsolation: true`, `nodeIntegration: false`, `sandbox: true`.
  - Spawns `personal-agent --serve --host 127.0.0.1 --port 0 --cwd <workspace>` and parses the single-line JSON handshake from stdout.
  - System tray (`Ctrl+Shift+A` global toggle) and OS desktop notifications on `/api/events` SSE notifications.
  - Cleans up the Python backend cleanly on exit.

## Commands

```bash
cd apps/desktop
npm install
npm run typecheck
npm run test
npm run build
npm run electron:start -- --cwd D:\PA-Workspace
```

### Live UI development

Terminal 1:
```bash
npm run dev
```

Terminal 2:
```bash
npm run electron:dev -- --cwd D:\PA-Workspace
```
