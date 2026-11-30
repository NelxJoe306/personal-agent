import assert from "node:assert/strict";
import test from "node:test";
import {
  SseParser,
  extractArtifactIds,
  formatCompactCount,
  formatDuration,
  formatTelemetryLine,
  isLoopbackHttpUrl,
} from "../sse";

test("SseParser handles split chunks, comments, and multiple events", () => {
  const parser = new SseParser();
  const a = parser.feed(": heartbeat\n\nevent: text_del");
  assert.equal(a.length, 0);

  const b = parser.feed('ta\ndata: {"delta":"hello"}\n\nevent: turn_end\ndata: {"status":"completed"}\n\n');
  assert.equal(b.length, 2);
  assert.equal(b[0].event, "text_delta");
  assert.equal(b[0].data.delta, "hello");
  assert.equal(b[1].event, "turn_end");
  assert.equal(b[1].data.status, "completed");
});

test("extractArtifactIds deduplicates valid 16-hex artifact IDs only", () => {
  const text = "See art_0123456789abcdef and art_0123456789abcdef and invalid art_xyz or art_12345.";
  assert.deepEqual(extractArtifactIds(text), ["art_0123456789abcdef"]);
});

test("formatTelemetryLine matches compact single-line IM footer", () => {
  assert.equal(formatCompactCount(2_200_000), "2.2M");
  assert.equal(formatCompactCount(4_200), "4.2k");
  assert.equal(formatDuration(58_000), "58s");
  const line = formatTelemetryLine({
    duration_ms: 58_000,
    ttft_ms: 820,
    cache_hit_rate: 84.6,
    model_calls: 6,
    estimated_tokens: 318_000,
    context_window: 1_000_000,
    tool_calls: 7,
    provider: "magpie",
    model: "deepseek/deepseek-flash",
    thinking_level: "medium",
  });
  assert.equal(
    line,
    "58s · 首字 820ms · 缓存 85% · tokens 318.0k · magpie/deepseek/deepseek-flash · 轮 6 · ctx 318.0k/1.0M · tools 7"
  );
});

test("isLoopbackHttpUrl allows only loopback http URLs", () => {
  assert.equal(isLoopbackHttpUrl("http://127.0.0.1:8765"), true);
  assert.equal(isLoopbackHttpUrl("http://localhost:8765"), true);
  assert.equal(isLoopbackHttpUrl("http://[::1]:8765"), true);
  assert.equal(isLoopbackHttpUrl("https://127.0.0.1:8765"), false);
  assert.equal(isLoopbackHttpUrl("http://192.168.1.10:8765"), false);
  assert.equal(isLoopbackHttpUrl("http://evil.example.com"), false);
  assert.equal(isLoopbackHttpUrl("not-a-url"), false);
});
