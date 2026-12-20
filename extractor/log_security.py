"""Shared log-injection hardening (CWE-117).

Attacker-controlled strings (upload filenames, document titles, webhook path
segments) reach log records verbatim unless neutralized. Embedded newlines let
a crafted value forge additional physical log lines — in Cloud Logging a forged
``[ERROR]``-prefixed line is indistinguishable from a real event and can mask
genuine incidents or implicate other tenants.

The escaping contract preserves forensic readability: whitespace control
characters become their visible two-character escapes (``\\n``/``\\r``/``\\t``
as literal text) and all remaining C0/C1/DEL control characters are dropped.
Printable content is never altered — for violation telemetry and filenames the
content itself is the diagnostic value, unlike identifiers where the
``re.sub(r"\\W", "_", ...)`` SEC-LOG pattern already applies.
"""

import re

_CONTROL_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def logsafe(text: object) -> str:
    """Neutralize control characters so one logged value can never span lines."""

    def _replace(match: re.Match[str]) -> str:
        return _CONTROL_ESCAPES.get(match.group(0), "")

    return _CONTROL_CHAR_RE.sub(_replace, str(text))
