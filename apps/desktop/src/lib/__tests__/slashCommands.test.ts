import assert from "node:assert/strict";
import test from "node:test";
import { matchSlashCommands, resolveExactSlashCommand, SLASH_COMMANDS } from "../slashCommands";

test("matchSlashCommands lists all commands for '/' and filters cleanly", () => {
  assert.equal(matchSlashCommands("hello").length, 0);
  assert.equal(matchSlashCommands("/new\nline").length, 0);
  assert.equal(matchSlashCommands("/").length, SLASH_COMMANDS.length);

  const turboMatches = matchSlashCommands("/mode t");
  assert.deepEqual(
    turboMatches.map((m) => m.id),
    ["mode-turbo"]
  );

  const zhMatches = matchSlashCommands("/深色");
  assert.ok(zhMatches.some((m) => m.id === "theme-dark"));
});

test("resolveExactSlashCommand matches exact commands case-insensitively", () => {
  const cmd = resolveExactSlashCommand("  /MODE   TURBO ");
  assert.ok(cmd);
  assert.deepEqual(cmd.action, { type: "set_mode", mode: "turbo" });
  const voiceCmd = resolveExactSlashCommand("/voice");
  assert.ok(voiceCmd);
  assert.deepEqual(voiceCmd.action, { type: "open_settings", tab: "voice" });
  assert.equal(resolveExactSlashCommand("/mode"), null);
  assert.equal(resolveExactSlashCommand("/unknown"), null);
});
