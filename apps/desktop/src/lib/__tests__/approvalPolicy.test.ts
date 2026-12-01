import assert from "node:assert/strict";
import test from "node:test";
import {
  getAvailableApprovalActions,
  resolveApprovalClick,
} from "../approvalPolicy";

test("denying an approval locks the card and never triggers allow_session", () => {
  const pending = { allow_session: true, decision: undefined, submitting: false };
  const firstClick = resolveApprovalClick(pending, "deny");
  assert.equal(firstClick, "deny");

  // Once denied, subsequent clicks (including allow_session) are completely blocked
  const afterDeny = { allow_session: true, decision: "deny" as const, submitting: false };
  assert.deepEqual(getAvailableApprovalActions(afterDeny), []);
  assert.equal(resolveApprovalClick(afterDeny, "allow_session"), null);
  assert.equal(resolveApprovalClick(afterDeny, "allow_once"), null);
});

test("tools with allow_session=false (e.g. send_email) hide and block batch approval", () => {
  const outbound = { allow_session: false, decision: undefined, submitting: false };
  const actions = getAvailableApprovalActions(outbound).map((a) => a.decision);
  assert.deepEqual(actions, ["allow_once", "deny"]);
  assert.equal(resolveApprovalClick(outbound, "allow_session"), null);
  assert.equal(resolveApprovalClick(outbound, "allow_once"), "allow_once");
  assert.equal(resolveApprovalClick(outbound, "deny"), "deny");
});

test("submitting state blocks duplicate clicks while in flight", () => {
  const inFlight = { allow_session: true, decision: undefined, submitting: true };
  assert.equal(resolveApprovalClick(inFlight, "allow_once"), null);
  assert.equal(resolveApprovalClick(inFlight, "allow_session"), null);
  assert.equal(resolveApprovalClick(inFlight, "deny"), null);
});
