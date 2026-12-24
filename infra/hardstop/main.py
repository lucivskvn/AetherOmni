"""Billing hardstop Cloud Function — hardened reference implementation.

Audited against the live production function (hardstop-billing, python311,
deployed 2026-09-13 from the console). This copy exists so the shield's logic
is version-controlled, reviewable, and diff-able; deployment remains a manual
operator action — see README.md for the design tension and the runbook.

Hardening delta vs. the deployed original:
  1. Defensive envelope parsing: a malformed/oversized or schema-drifted
     notification is acknowledged (return) rather than crashing — a poison
     message must not consume retries forever, and a crash is indistinguishable
     from a transient failure for monitoring purposes.
  2. Numeric coercion of cost/budget amounts: budget notifications carry
     JSON numbers, but schema drift is handled explicitly instead of TypeError.
  3. Transient billing-API failures re-raise so the trigger retry policy can
     redeliver — disable-billing is idempotent and safe to retry.
  4. Exact dependency pins (requirements.txt) replacing the floating `1.*`.
"""

import base64
import json
import math
import os

# Vendored from extractor/json_security.py (the hardstop deploys standalone, so the
# shared helper cannot be imported): the AGENTS.md contract forbids relying on
# RecursionError because CPython's JSON failure depth depends on the C-stack size.
# A lexical scan ignores brackets inside strings and stops at the budget.
_MAX_JSON_NESTING_DEPTH = 64


_QUOTE = 0x22
_BACKSLASH = 0x5C
_OUTSIDE_STRING = 0
_IN_STRING = 1
_ESCAPED = 2
_CONTAINER_DELTAS = {
    0x5B: 1,  # [
    0x7B: 1,  # {
    0x5D: -1,  # ]
    0x7D: -1,  # }
}


def _next_lexer_state(state: int, byte: int) -> int:
    if state == _ESCAPED:
        return _IN_STRING
    if state == _IN_STRING:
        if byte == _BACKSLASH:
            return _ESCAPED
        if byte == _QUOTE:
            return _OUTSIDE_STRING
        return _IN_STRING
    return _IN_STRING if byte == _QUOTE else _OUTSIDE_STRING


def _json_nesting_within_budget(raw: str, max_depth: int = _MAX_JSON_NESTING_DEPTH) -> bool:
    # State-machine shape matches extractor/json_security.py exactly: the zero-floor
    # on depth means unmatched closers cannot create negative-depth headroom that a
    # deep-nesting payload could spend against the budget.
    depth = 0
    state = _OUTSIDE_STRING
    for byte in raw.encode("utf-8"):
        state = _next_lexer_state(state, byte)
        if state != _OUTSIDE_STRING:
            continue
        delta = _CONTAINER_DELTAS.get(byte)
        if delta is None:
            continue
        depth = max(0, depth + delta)
        if depth > max_depth:
            return False
    return True


import functions_framework
import google.auth
from google.api_core import exceptions as api_exceptions
from google.cloud import billing_v1


def _resolve_project_id() -> str:
    """Resolve the target project without ever defaulting to a literal id.

    A hardstop that hardcodes a project targets the wrong blast radius in any
    deployment that forgets configuration — either it mutates a stranger
    project (unthinkable for a billing kill-switch) or permission-fails
    against it forever. Explicit operator env wins first; otherwise the
    runtime's own identity project is correct BY CONSTRUCTION because the
    shield must kill billing for the project it executes in. ``GCP_PROJECT``
    is NOT auto-populated on the gen2 runtime contract (gen1-only, removed
    deliberately by the platform), so env-only resolution would silently
    deaden the shield on the documented deploy path; google.auth falls back
    to the metadata server, which every GCP compute runtime serves. Missing
    resolution is permanent operator state that trigger retries cannot fix,
    so the entrypoint acknowledges with an error log rather than looping
    poison redeliveries.
    """
    explicit = os.environ.get("GCP_PROJECT", "").strip()
    if explicit:
        return explicit
    try:
        _, auth_project = google.auth.default()
    except Exception as exc:
        print(f"Hardstop cannot resolve any credentials project (acknowledging permanently): {type(exc).__name__}")
        return ""
    return str(auth_project or "").strip()


PROJECT_ID = _resolve_project_id()
PROJECT_NAME = f"projects/{PROJECT_ID}" if PROJECT_ID else ""


def _parse_budget_message(cloud_event) -> dict | None:
    """Decode the Pub/Sub budget payload, or None when unparseable.

    Returning None means the message is permanently malformed — the caller
    acknowledges it so a poison notification does not loop retries. Only a
    schema-valid budget notification proceeds to the threshold decision.
    """
    try:
        raw = cloud_event.data["message"]["data"]
        decoded = base64.b64decode(raw).decode("utf-8")
        if not _json_nesting_within_budget(decoded):
            print("Budget notification exceeds the container-depth budget (acknowledging, not retrying).")
            return None
        payload = json.loads(decoded)
    except (KeyError, TypeError, ValueError) as exc:  # ValueError covers malformed-base64 binascii.Error
        print(f"Unparseable budget notification (acknowledging, not retrying): {type(exc).__name__}")
        return None
    if not isinstance(payload, dict):
        print("Budget notification is not a JSON object (acknowledging, not retrying).")
        return None
    return payload


def _as_finite_amount(value, field: str) -> float | None:
    # python311 runtime target: PEP 758 parenthesis-less except is a syntax error there;
    # the parenthesized tuple is mandatory even though repo-wide ruff targets 3.14.
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):  # fmt: skip
        print(f"Budget notification field {field} is not numeric (acknowledging).")
        return None
    if not math.isfinite(amount):
        print(f"Budget notification field {field} is not finite (acknowledging).")
        return None
    return amount


def _threshold_decision(cost_amount: float, budget_amount: float) -> bool:
    """True when observed cost crosses the budget and the kill-switch must fire."""
    if budget_amount <= 0:
        print("Budget amount is invalid or 0. Exiting.")
        return False

    if cost_amount < budget_amount:
        percentage = (cost_amount / budget_amount) * 100
        print(f"Cost is at {percentage:.1f}% of budget. No hardstop action required.")
        return False
    return True


# Permanent API errors — the project does not exist, the caller can never
# read it, or the request shape is invalid — cannot be fixed by redelivery:
# re-raising them loops the poison notification for the full retry window
# while billing stays enabled anyway. Genuinely transient classes (overload,
# deadline, internal) keep the re-raise-and-redeliver contract because this
# function is the shield of last resort and a missed invocation has no
# second chance.
_PERMANENT_BILLING_ERRORS = (
    api_exceptions.NotFound,
    api_exceptions.PermissionDenied,
    api_exceptions.InvalidArgument,
    api_exceptions.Unauthenticated,
    api_exceptions.FailedPrecondition,
)


def _disable_project_billing() -> None:
    """Execute the billing-disable mutation and confirm the post-mutation state.

    Transient failures deliberately re-raise: the trigger retry policy must
    redeliver. Permanent failures (``_PERMANENT_BILLING_ERRORS``) are logged
    and swallowed by the caller — retrying them burns the full retry window
    for an outcome that can never change.
    """
    client = billing_v1.CloudBillingClient()
    project_billing_info = client.get_project_billing_info(name=PROJECT_NAME)
    if not project_billing_info.billing_enabled:
        print("Billing is already disabled.")
        return

    project_billing_info.billing_account_name = ""
    updated_info = client.update_project_billing_info(
        name=PROJECT_NAME,
        project_billing_info=project_billing_info,
    )
    # Branch on the post-mutation state but log only constants: interpolating
    # the billing-API response object trips clear-text-sensitive-data scanning,
    # and the operator needs confirmation semantics, not echoed payloads.
    if updated_info.billing_enabled:
        print("WARNING: billing still enabled after the disable mutation — investigate immediately.")
    else:
        print("Hardstop executed. Billing disable confirmed.")


@functions_framework.cloud_event
def stop_billing(cloud_event):
    """Disable project billing when observed cost reaches the budget amount."""
    payload = _parse_budget_message(cloud_event)
    if payload is None:
        return

    cost_amount = _as_finite_amount(payload.get("costAmount"), "costAmount")
    budget_amount = _as_finite_amount(payload.get("budgetAmount"), "budgetAmount")
    if cost_amount is None or budget_amount is None:
        return
    currency_code = str(payload.get("currencyCode") or "IDR")
    print(f"Received budget alert: Cost={cost_amount} {currency_code}, Budget={budget_amount} {currency_code}")

    if not _threshold_decision(cost_amount, budget_amount):
        return

    if not PROJECT_ID:
        # Permanent operator-config state — no retry can fix a missing env
        # var, and the pre-fallback design would have mutated or hammered a
        # hardcoded stranger project here. Acknowledge with the error visible
        # rather than looping redeliveries until the retention window ends.
        print("ERROR: GCP_PROJECT is not configured; hardstop cannot act. Redeploy with the variable set.")
        return

    print(f"Cost ({cost_amount}) reached budget ({budget_amount}). DISABLING BILLING on project {PROJECT_ID}...")
    try:
        _disable_project_billing()
    except _PERMANENT_BILLING_ERRORS as permanent_err:
        # Acknowledged, not retried: redelivering a permanently failing
        # mutation loops the poison notification for the full retry window
        # while changing nothing — the operator needs the loud log line and
        # the dead letter, not retry noise.
        print(
            f"ERROR: billing disable failed permanently ({type(permanent_err).__name__}) — manual intervention required."
        )
