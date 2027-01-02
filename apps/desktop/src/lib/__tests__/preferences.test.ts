import assert from "node:assert/strict";
import test from "node:test";
import {
  DEFAULT_PREFERENCES,
  FONT_SCALE_VALUES,
  nextThemePreference,
  parsePreferences,
  resolveTheme,
} from "../preferences";

test("parsePreferences handles missing, invalid, and partial JSON safely", () => {
  assert.deepEqual(parsePreferences(null), DEFAULT_PREFERENCES);
  assert.deepEqual(parsePreferences(""), DEFAULT_PREFERENCES);
  assert.deepEqual(parsePreferences("{bad json"), DEFAULT_PREFERENCES);
  assert.deepEqual(parsePreferences('{"theme":"neon","fontScale":"huge"}'), DEFAULT_PREFERENCES);
  assert.deepEqual(
    parsePreferences('{"theme":"light","fontScale":"comfortable","sidebarCollapsed":true}'),
    {
      theme: "light",
      fontScale: "comfortable",
      sidebarCollapsed: true,
    }
  );
  assert.deepEqual(parsePreferences('{"theme":"system"}'), {
    theme: "system",
    fontScale: "default",
    sidebarCollapsed: false,
  });
});

test("resolveTheme and nextThemePreference follow expected transitions", () => {
  assert.equal(resolveTheme("dark", false), "dark");
  assert.equal(resolveTheme("light", true), "light");
  assert.equal(resolveTheme("system", true), "dark");
  assert.equal(resolveTheme("system", false), "light");

  assert.equal(nextThemePreference("dark"), "light");
  assert.equal(nextThemePreference("light"), "system");
  assert.equal(nextThemePreference("system"), "dark");

  assert.equal(FONT_SCALE_VALUES.compact, 0.93);
  assert.equal(FONT_SCALE_VALUES.default, 1);
  assert.equal(FONT_SCALE_VALUES.comfortable, 1.08);
});
