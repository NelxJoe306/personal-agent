import test from "node:test";
import assert from "node:assert/strict";
import {
  formatQuotedPayload,
  parseQuotedMessage,
  storedMessagesToTurns,
} from "../chatHistory";

test("formatQuotedPayload and parseQuotedMessage round-trip multi-line quotes", () => {
  const payload = formatQuotedPayload("第一行\n第二行", "请解释这段");
  assert.equal(payload, "[引用]\n> 第一行\n> 第二行\n\n请解释这段");
  const parsed = parseQuotedMessage(payload);
  assert.deepEqual(parsed, { quote: "第一行\n第二行", body: "请解释这段" });
});

test("storedMessagesToTurns groups mid-turn steers and preserves standalone pushes", () => {
  const turns = storedMessagesToTurns([
    {
      id: "m_push",
      role: "assistant",
      text: "新邮件摘要：生产报警",
      timestamp: 1000,
    },
    {
      id: "m_u1",
      role: "user",
      text: "帮我看一下日志",
      timestamp: 2000,
    },
    {
      id: "m_u2",
      role: "user",
      text: "顺便检查端口",
      timestamp: 5000,
    },
    {
      id: "m_a1",
      role: "assistant",
      text: "已排查完成，发现 8080 端口占用。",
      timestamp: 9000,
      telemetry: {
        duration_ms: 7000,
        ttft_ms: 420,
        model_calls: 1,
        estimated_tokens: 1200,
        context_window: 1_000_000,
        tool_calls: 0,
        cache_hit_rate: 80.0,
        provider: "deepseek",
        model: "deepseek-chat",
        thinking_level: "off",
      },
    },
  ]);

  assert.equal(turns.length, 2);
  assert.equal(turns[0].isPush, true);
  assert.equal(turns[1].userText, "帮我看一下日志");
  assert.equal(turns[1].steeredMessages?.length, 1);
  assert.equal(turns[1].steeredMessages?.[0].text, "顺便检查端口");
  assert.equal(turns[1].telemetry?.ttft_ms, 420);
  assert.equal(turns[1].telemetry?.cache_hit_rate, 80.0);
});
