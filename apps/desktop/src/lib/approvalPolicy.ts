import type { ApprovalPayload } from "./types";

export type ApprovalDecision = "allow_once" | "allow_session" | "deny";

export interface ApprovalActionOption {
  decision: ApprovalDecision;
  label: string;
}

/**
 * Compute which decision buttons may be offered for a pending approval card.
 * Enforces that tools with `allow_session === false` (e.g. outbound email or
 * browser config changes) never expose session-wide batch approval.
 */
export function getAvailableApprovalActions(
  approval: Pick<ApprovalPayload, "allow_session" | "decision">
): ApprovalActionOption[] {
  if (approval.decision) {
    return [];
  }
  const actions: ApprovalActionOption[] = [
    { decision: "allow_once", label: "批准一次" },
  ];
  if (approval.allow_session) {
    actions.push({ decision: "allow_session", label: "本会话放行" });
  }
  actions.push({ decision: "deny", label: "拒绝" });
  return actions;
}

/**
 * Guard a user click on an approval card so:
 * - already decided or currently submitting cards ignore duplicate clicks,
 * - `"allow_session"` is never emitted when `approval.allow_session` is false,
 * - `"deny"` strictly resolves to `"deny"` and never escalates to batch allow.
 */
export function resolveApprovalClick(
  approval: Pick<ApprovalPayload, "allow_session" | "decision" | "submitting">,
  requested: ApprovalDecision
): ApprovalDecision | null {
  if (approval.submitting || approval.decision) {
    return null;
  }
  if (requested === "allow_session" && !approval.allow_session) {
    return null;
  }
  return requested;
}
