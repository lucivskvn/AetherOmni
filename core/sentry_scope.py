"""Sentry user-scope enrichment (T8-OBS1).

Production error events previously carried no user identity, so incident
triage could not distinguish "one tenant's malformed upload" from a
fleet-wide regression — per-tenant blast radius was invisible in Sentry
even though capture itself was live.

The enrichment contract is deliberately minimal: only the opaque tenant
UUID (Supabase subject in production, Django pk offline) is attached —
never email, username, or IP address. This is the controlled
identification pattern the Sentry docs recommend in place of automatic
PII collection; the v3 SDK applies explicit ``set_user`` to error events
independently of the restrictive ``data_collection.user_info = False``
posture (verified against sentry-sdk 3.0.2 scope.py — the ``user_info``
gate covers only automatic instrumentation collection and telemetry
attributes, not explicit scope user on error events).
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def enrich_sentry_user_scope(actor_id: object) -> None:
    """Tag the current Sentry scope with the opaque tenant UUID only.

    No-ops when the id is empty, Sentry is not configured, or the SDK is
    unavailable — enrichment must never break the request it decorates.
    """
    if not actor_id:
        return
    try:
        from django.conf import settings

        if not getattr(settings, "SENTRY_DSN", None):
            return
        import sentry_sdk

        sentry_sdk.get_current_scope().set_user({"id": str(actor_id)})
    except Exception as exc:  # enrichment is decoration, never a failure mode
        logger.debug("[Observability] Sentry user-scope enrichment skipped: %s", type(exc).__name__)
