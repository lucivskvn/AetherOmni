# Billing Hardstop Cloud Function

Reference implementation of the `hardstop-billing` Cloud Function — the
shield of last resort that disables project billing when observed cost
reaches the configured budget amount.

## Why this copy exists

The production function was created from the console (2026-09-13) and until
now had no version-controlled source: the one component that must be most
trustworthy was the least auditable. This directory makes the logic
reviewable, diff-able, and testable. **Deployment remains a deliberate manual
operator action** — see the design tension below.

## Relationship to the main deployment pipeline (design tension)

The hardstop deliberately stays **outside** the Cloud Build pipeline it
protects against: if a runaway pipeline is the cost-accident scenario, the
shield must not depend on that same pipeline for its own deployment or
configuration. This directory is version control only — nothing here is
applied by Pulumi or Cloud Build. The tradeoff accepted: drift between this
reference and the console-deployed function is possible; mitigations are the
small surface area (one file) and the audit runbook below.

## Hardening delta vs. the console-deployed original (audit of 2026-12-15)

| # | Issue in deployed original | Resolution here |
| --- | --- | --- |
| 1 | `json.loads`/`base64` failures crash the invocation — a permanently malformed notification loop-retries or is silently dropped | Unparseable envelopes are acknowledged with a log line (poison messages must not consume retries) |
| 2 | Non-numeric/NaN cost or budget amounts crash with TypeError | Explicit finite-number coercion, acknowledged when invalid |
| 3 | `requirements.txt` floats (`functions-framework==3.*`, `google-cloud-billing==1.*`) | Exact pins |
| 4 | **Trigger retry policy is `RETRY_POLICY_DO_NOT_RETRY`** — a transient cold-start or billing-API failure consumes the threshold's single shot | Transient billing-API failures deliberately re-raise so retries are meaningful — but **the trigger must be flipped**, see below |
| 5 | Hardcoded fallback project id + permanent API errors (NotFound/PermissionDenied) re-raised into infinite retry loops once `--retry` is on | Project resolves env-first then from the runtime's own identity (metadata server — correct by construction because the shield must kill the project it executes in; `GCP_PROJECT` is NOT auto-set on the gen2 contract), never a committed literal. Resolution is per-invocation (never import-cached) and resolution failure re-raises as retryable — a kill-switch favors late action over permanent silence, and a transient cold-start metadata blip must not deaden the warm instance forever. Every billing-API failure likewise re-raises into the trigger retry policy: even plausibly-immutable classes (PermissionDenied/NotFound) are often IAM or billing-link propagation minutes after deployment, operator fixes propagate through redeploy while redeliveries land on the latest revision, and budget notifications re-publish at regular intervals regardless — so no error is ever acknowledged away. Screaming logs for days ARE the alarm; the noise floor stays at zero in the safe state because the already-disabled early-return acks immediately, making noise exactly coextensive with 'billing is enabled and unkillable' |

## Operator action items (not automated, by design)

1. **Flip the trigger retry policy** — the single highest-value change.
   Do **not** use a bare `gcloud functions deploy` for this: omitting
   `--source` makes gcloud upload the *current working directory* as the
   function source, silently replacing the shield with non-function code.
   Flip the toggle in the Console (Cloud Functions → hardstop-billing
   → Edit → trigger → retry on failure) or deploy the hardened copy in
   item 3, which includes `--retry` in the same command. **Ordering
   constraint:** retries are only safe once the hardened copy is live —
   the console-deployed original crashes on malformed notifications, so
   enabling retries on it first would loop-invoke a message that can
   never succeed. Deploy item 3 first (or simultaneously). Disabling billing
   is idempotent (verified: the function checks `billing_enabled` first),
   so retries are safe, and budget notifications effectively arrive once
   per threshold.

2. **Verify budget wiring in the console** (requires billing-account access):
   the budget's notification rule must publish to
   `projects/esbpcs-lab-un/topics/billing-budget-topic`. Topic publish access
   was audited 2026-12-15: only the Google-managed billing publisher and
   project owner/editor users hold it — no workload identity can
   sabotage-trigger the shield.

3. **Deploy this hardened copy** (optional but recommended):

   Run from the repository root — `--source` is a relative path:

   ```bash
   gcloud functions deploy hardstop-billing \
     --gen2 --runtime=python311 --region=asia-southeast1 \
     --project=esbpcs-lab-un --source=infra/hardstop \
     --entry-point=stop_billing \
     --trigger-topic=billing-budget-topic \
     --service-account=billing-hardstop@esbpcs-lab-un.iam.gserviceaccount.com \
     --retry
   ```

   The service account is least-privilege (audited): `roles/billing.projectManager`
   + `roles/logging.logWriter` only.

4. **Consider a post-execution notification channel** — the function currently
   only logs after disabling billing. GCP budget emails cover threshold
   crossings, but an explicit hardstop-fired notification (e.g. a second
   Pub/Sub topic wired to email/webhook) closes the loop. Deliberately not
   implemented here — channel choice is an operator decision.
