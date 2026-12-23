import test from "node:test";
import assert from "node:assert/strict";
import {
  formatQuotedPayload,
  formatUserMessagePayload,
  parseQuotedMessage,
  parseUserMessagePayload,
  splitAssistantReplyBubbles,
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

test("formatUserMessagePayload and parseUserMessagePayload round-trip attachments with and without body", () => {
  const atts = [
    { filename: "shot.png", artifact_id: "art_0123456789abcdef" },
    { filename: "notes.md", artifact_id: "art_fedcba9876543210" },
  ];

  // Attachments + quote + body
  const full = formatUserMessagePayload("引用段落", atts, "帮我分析这两份文件");
  const parsedFull = parseUserMessagePayload(full);
  assert.deepEqual(parsedFull.attachments, atts);
  assert.equal(parsedFull.quote, "引用段落");
  assert.equal(parsedFull.body, "帮我分析这两份文件");

  // Attachments-only (no body text)
  const imgOnly = formatUserMessagePayload("", [atts[0]], "");
  const parsedImgOnly = parseUserMessagePayload(imgOnly);
  assert.deepEqual(parsedImgOnly.attachments, [atts[0]]);
  assert.equal(parsedImgOnly.quote, "");
  assert.equal(parsedImgOnly.body, "");

  // Stored history preserves userAttachments cleanly
  const turns = storedMessagesToTurns([
    { id: "u1", role: "user", text: imgOnly, timestamp: 1000 },
    { id: "a1", role: "assistant", text: "这张图里是简历内容。", timestamp: 2000 },
  ]);
  assert.equal(turns.length, 1);
  assert.equal(turns[0].userText, "");
  assert.deepEqual(turns[0].userAttachments, [atts[0]]);
});

test("splitAssistantReplyBubbles keeps short replies intact and splits long multi-section replies safely", () => {
  // Short reply (<= 260 chars) stays in 1 bubble
  const shortReply = "第一段内容简短清晰。\n\n第二段也很短。";
  assert.deepEqual(splitAssistantReplyBubbles(shortReply), [shortReply]);

  // Long reply with headings and fenced code blocks splits along section boundaries without breaking fences
  const longReply = [
    "先给你讲清楚核心原因：现在的渲染模型把每一轮对话强绑定成一个卡片，导致连续插话时顺序错乱，而且长回复会堆成一个巨型气泡影响阅读体验，我们需要在前端按语义块自动切分，既不增加额外模型轮次，又能保持流式输出顺滑。",
    "## 具体实现方案",
    "我们按顶层 Markdown 块（普通段落、标题、代码块、表格）解析回复，只在安全边界处切分气泡。下面给出核心示例：",
    "```ts\nfunction demo() {\n  const a = 1;\n\n  const b = 2;\n  return a + b;\n}\n```",
    "## 边界保护与上限",
    "单轮最多拆成 5 个气泡，超过上限时合并到最后一个气泡里避免刷屏；同时流式输出阶段不会把刚起头的新段落强行合回去，等整轮结束后再顺手收口过短的尾句。",
  ].join("\n\n");

  const bubbles = splitAssistantReplyBubbles(longReply);
  assert.ok(bubbles.length >= 2 && bubbles.length <= 5, `expected 2..5 bubbles, got ${bubbles.length}`);
  // Code block containing an internal blank line must stay completely intact inside a single bubble
  const codeBubble = bubbles.find((b) => b.includes("function demo()"));
  assert.ok(codeBubble, "expected code block bubble");
  assert.ok(codeBubble.includes("```ts") && codeBubble.includes("return a + b;\n}\n```"));
});

test("splitAssistantReplyBubbles respects maxBubbles cap", () => {
  const sections = Array.from({ length: 10 }, (_, idx) => {
    return `## 第 ${idx + 1} 节\n\n${"这是用来测试多段回复上限的一段正文内容。".repeat(8)}`;
  }).join("\n\n");
  const bubbles = splitAssistantReplyBubbles(sections);
  assert.equal(bubbles.length, 5);
});
