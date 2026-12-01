import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const {
  isAllowedAppUrl,
  parseHandshakeLine,
  resolveDefaultWorkspaceCwd,
  resolveStaticAssetPath,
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
});
