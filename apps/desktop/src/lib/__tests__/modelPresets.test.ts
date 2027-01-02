import assert from "node:assert/strict";
import test from "node:test";
import { getModelPresetById, MODEL_PRESETS, suggestProfileName } from "../modelPresets";
import { getPermissionModeInfo, PERMISSION_MODES_INFO } from "../permissionModes";

const VALID_PROVIDERS = new Set(["magpie", "deepseek", "openai", "anthropic", "openai-compatible"]);

test("MODEL_PRESETS contains valid providers, URLs, and unique IDs", () => {
  const ids = new Set<string>();
  assert.ok(MODEL_PRESETS.length >= 8);
  for (const preset of MODEL_PRESETS) {
    assert.ok(!ids.has(preset.id), `duplicate preset id: ${preset.id}`);
    ids.add(preset.id);
    assert.ok(VALID_PROVIDERS.has(preset.provider), `invalid provider: ${preset.provider}`);
    assert.match(preset.baseUrl, /^https?:\/\//);
    assert.ok(preset.label.trim().length > 0);
    assert.ok(preset.defaultModel.trim().length > 0);
    assert.ok(preset.profileName.trim().length > 0);
  }
  assert.equal(getModelPresetById("deepseek")?.provider, "deepseek");
  assert.equal(getModelPresetById("ollama")?.requiresKey, false);
  assert.equal(getModelPresetById("nonexistent"), undefined);
});

test("suggestProfileName avoids collisions cleanly", () => {
  assert.equal(suggestProfileName("deepseek", []), "deepseek");
  assert.equal(suggestProfileName("deepseek", ["DeepSeek"]), "deepseek-2");
  assert.equal(suggestProfileName("deepseek", ["deepseek", "deepseek-2"]), "deepseek-3");
});

test("getPermissionModeInfo returns plain-language Chinese descriptions", () => {
  assert.equal(PERMISSION_MODES_INFO.length, 4);
  assert.equal(getPermissionModeInfo("default").label, "平衡模式");
  assert.equal(getPermissionModeInfo("turbo").label, "省心自动");
  assert.equal(getPermissionModeInfo("strict").label, "谨慎确认");
  assert.equal(getPermissionModeInfo("plan").label, "只看不改");
  assert.equal(getPermissionModeInfo("unknown").id, "default");
});
