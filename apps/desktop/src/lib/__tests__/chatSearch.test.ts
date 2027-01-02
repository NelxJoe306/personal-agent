import assert from "node:assert/strict";
import test from "node:test";
import { findMatchingTurnIds } from "../chatSearch";
import type { ChatTurn } from "../types";

function makeTurn(overrides: Partial<ChatTurn>): ChatTurn {
  return {
    id: overrides.id || "t1",
    userText: overrides.userText || "",
    userQuote: overrides.userQuote,
    userTimestamp: 1000,
    steeredMessages: overrides.steeredMessages,
    assistantText: overrides.assistantText || "",
    assistantTimestamp: 2000,
    approvals: [],
    artifactIds: [],
    status: "completed",
  };
}

test("findMatchingTurnIds matches user, quote, steered, and assistant text case-insensitively", () => {
  const turns: ChatTurn[] = [
    makeTurn({ id: "t1", userText: "Hello World", assistantText: "Hi there" }),
    makeTurn({ id: "t2", userQuote: "Special Quote", assistantText: "Got it" }),
    makeTurn({
      id: "t3",
      userText: "Check logs",
      steeredMessages: [{ text: "also check nginx", timestamp: 1500 }],
      assistantText: "All clean",
    }),
    makeTurn({ id: "t4", userText: "unrelated", assistantText: "nothing here" }),
  ];

  assert.deepEqual(findMatchingTurnIds(turns, ""), []);
  assert.deepEqual(findMatchingTurnIds(turns, "   "), []);
  assert.deepEqual(findMatchingTurnIds(turns, "world"), ["t1"]);
  assert.deepEqual(findMatchingTurnIds(turns, "special"), ["t2"]);
  assert.deepEqual(findMatchingTurnIds(turns, "NGINX"), ["t3"]);
  assert.deepEqual(findMatchingTurnIds(turns, "check"), ["t3"]);
});
