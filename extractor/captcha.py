"""Shared CAPTCHA verification helpers.

Leaf module with no extractor imports so both the auth backend
(``extractor.auth``) and the auth views (``extractor.views.view_auth``) can use it
without a view<->backend cycle.
"""

from __future__ import annotations

import json
import logging

from django.conf import settings

logger = logging.getLogger(__name__)


def verify_turnstile_token(captcha_token: str) -> bool:
    """Verify a Turnstile token against Cloudflare siteverify (AUD-296).

    Returns True when verification succeeds or no secret is configured (the
    presence check already ran and GoTrue captcha remains the verifier).
    Fails closed on transport/parse errors so a forged token cannot pass.
    """
    secret = getattr(settings, "CF_TURNSTILE_SECRET_KEY", "")
    if not secret:
        return True
    import urllib.parse
    import urllib.request

    try:
        data = urllib.parse.urlencode({"secret": secret, "response": captcha_token}).encode()
        req = urllib.request.Request(
            "https://challenges.cloudflare.com/turnstile/v0/siteverify",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310 nosemgrep
            result = json.loads(resp.read().decode("utf-8"))
        return bool(result.get("success"))
    except Exception as exc:
        logger.warning("[Auth] Turnstile siteverify request failed: %s", exc)
        return False
