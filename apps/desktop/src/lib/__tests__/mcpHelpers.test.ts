import test from "node:test";
import assert from "node:assert/strict";
import {
  extractPlaceholderSecretNames,
  kvRowsToMap,
  mapToKvRows,
} from "../mcpHelpers";

test("extractPlaceholderSecretNames extracts unique sorted secret placeholders from env and headers", () => {
  const names = extractPlaceholderSecretNames([
    { key: "NOTION_TOKEN", value: "${secret:NOTION_TOKEN}" },
    {
      key: "Authorization",
      value: "Bearer ${secret:API_KEY} ${secret:NOTION_TOKEN}",
    },
    { key: "EMPTY_KEY", value: "" },
    { key: "   ", value: "${secret:IGNORED_BLANK_KEY}" },
    { key: "INVALID", value: "${secret:123_BAD}" },
  ]);
  assert.deepEqual(names, ["API_KEY", "NOTION_TOKEN"]);
});

test("mapToKvRows and kvRowsToMap round-trip while skipping blank keys", () => {
  const rows = mapToKvRows({
    NOTION_TOKEN: "${secret:NOTION_TOKEN}",
    LOG_LEVEL: "info",
  });
  assert.equal(rows.length, 2);
  const rebuilt = kvRowsToMap([...rows, { key: "   ", value: "ignored" }]);
  assert.deepEqual(rebuilt, {
    NOTION_TOKEN: "${secret:NOTION_TOKEN}",
    LOG_LEVEL: "info",
  });
});
