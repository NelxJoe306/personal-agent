import type { ChatTurn } from "./types";

export function findMatchingTurnIds(turns: ChatTurn[], query: string): string[] {
  const needle = query.trim().toLowerCase();
  if (!needle) return [];
  const matches: string[] = [];
  for (const turn of turns) {
    const haystackParts: string[] = [];
    if (turn.userText) haystackParts.push(turn.userText);
    if (turn.userQuote) haystackParts.push(turn.userQuote);
    if (turn.assistantText) haystackParts.push(turn.assistantText);
    if (turn.steeredMessages) {
      for (const s of turn.steeredMessages) {
        if (s.text) haystackParts.push(s.text);
        if (s.quote) haystackParts.push(s.quote);
      }
    }
    if (haystackParts.some((part) => part.toLowerCase().includes(needle))) {
      matches.push(turn.id);
    }
  }
  return matches;
}
