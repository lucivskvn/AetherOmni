# Copyright (c) 2026 KORDA Contributors.
#
# This file is part of KORDA.
#
# KORDA is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# KORDA is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with KORDA.  If not, see <https://www.gnu.org/licenses/>.

"""CSP violation report ingestion: unauthenticated browser telemetry endpoint.

Strict CSP enforcement without telemetry is half a system: a browser,
extension, or third-party interaction the policy blocks silently degrades
the user experience unless violations surface somewhere operators look.
This endpoint accepts both report shapes browsers send:

- legacy ``report-uri`` payloads: ``{"csp-report": {...}}`` with kebab-case keys
- Reporting API ``report-to`` batches: ``[{type: "csp-violation", body: {...}}]``
  with camelCase keys inside ``body``

Design contracts:

- unauthenticated and CSRF-exempt by necessity: browsers cannot attach CSRF
  tokens to violation reports. The endpoint mutates nothing — it only logs —
  so the abuse surface is log spam, bounded by the per-IP distributed rate
  limit, the byte cap, and the per-request batch cap.
- privacy: document/referrer/blocked URIs are stripped of query strings and
  fragments before logging because auth-redirect URLs can carry tokens in
  query parameters. Script samples are truncated.
- noise filtering: reports whose source or blocked resource is a browser
  extension scheme are dropped; extension-injected scripts are the dominant
  source of violation noise on the internet and carry no signal about this
  application.
- failure modes: malformed payloads get a 400 (operability signal), rate
  limiting drops silently with a 204 (do not signal the limit to abuse), and
  accepted reports — including filtered ones — get a 204. Nothing in the
  response reveals internals beyond trivially observable validation.
"""

from __future__ import annotations

import logging
import re
import urllib.parse
from typing import Any

from django.http import HttpRequest, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

import extractor.views.view_common as view_common
from extractor.json_security import loads_json_within_budget
from extractor.request_utils import get_client_ip

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)

CSP_REPORT_MAX_BODY_BYTES = 16 * 1024
CSP_REPORT_BATCH_CAP = 10
CSP_REPORT_RATE_LIMIT_PER_MINUTE = 60
CSP_REPORT_SAMPLE_MAX_CHARS = 120
CSP_REPORT_URI_MAX_CHARS = 300

_EXTENSION_SCHEMES = (
    "chrome-extension:",
    "moz-extension:",
    "safari-web-extension:",
    "ms-browser-extension:",
    "edge-extension:",
    "opera-extension:",
)

# blocked-uri values browsers use as enum-like sentinels rather than URLs.
_SPECIAL_BLOCKED_VALUES = frozenset({"inline", "eval", "self"})


def _sanitize_uri(value: Any) -> str:
    """Strip query/fragment and cap length; pass through non-URL sentinel values."""
    if not isinstance(value, str):
        return ""
    text: str = value.strip()
    if not text:
        return ""
    if text in _SPECIAL_BLOCKED_VALUES:
        return text
    stripped = text[: CSP_REPORT_URI_MAX_CHARS * 2]
    try:
        parts = urllib.parse.urlsplit(stripped)
    except ValueError:
        # Malformed URIs must fail closed: dropping query/fragment is the whole
        # point of the sanitizer, so the error path strips them too rather than
        # returning raw attacker-influenced text into the logs.
        return stripped.split("?", 1)[0].split("#", 1)[0][:CSP_REPORT_URI_MAX_CHARS]
    if parts.netloc:
        # userinfo (user:password@) never belongs in logs; keep host[:port] only.
        # Network-path references (//host/x) parse a netloc with empty scheme and
        # reassemble correctly through the same branch.
        safe_netloc = parts.netloc.split("@", 1)[-1]
        rebuilt = urllib.parse.urlunsplit((parts.scheme, safe_netloc, parts.path, "", ""))
    else:
        # Relative or opaque values keep no query/fragment either.
        rebuilt = stripped.split("?", 1)[0].split("#", 1)[0]
    return rebuilt[:CSP_REPORT_URI_MAX_CHARS]


def _is_extension_noise(report: dict[str, str]) -> bool:
    for key in ("blocked_uri", "source_file"):
        value = report.get(key, "")
        if value.lower().startswith(_EXTENSION_SCHEMES):
            return True
    return False


def _first_present(report: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in report:
            return report[key]
    return None


# CWE-117: attacker-controlled report fields reach log lines verbatim — embedded
# newlines forge additional log entries. Whitespace control chars escape visibly;
# all remaining C0/C1/DEL control characters are dropped.
_CONTROL_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _logsafe(text: str) -> str:
    """Neutralize control characters so one report field can never span log lines."""

    def _replace(match: re.Match[str]) -> str:
        return _CONTROL_ESCAPES.get(match.group(0), "")

    return _CONTROL_CHAR_RE.sub(_replace, text)


def _normalize_report(raw: dict[str, Any], fallback_document_uri: str) -> dict[str, str]:
    """Normalize one report accepting both kebab-case (report-uri) and
    camelCase (Reporting API body) key spellings."""
    directive = _first_present(raw, "effectiveDirective", "effective-directive")
    if not isinstance(directive, str) or not directive.strip():
        violated = _first_present(raw, "violatedDirective", "violated-directive")
        if isinstance(violated, str):
            directive = violated.split(None, 1)[0] if violated.strip() else ""
    sample = _first_present(raw, "sample", "script-sample")
    return {
        "document_uri": _logsafe(
            _sanitize_uri(_first_present(raw, "documentURL", "document-uri") or fallback_document_uri)
        ),
        "blocked_uri": _logsafe(_sanitize_uri(_first_present(raw, "blockedURL", "blocked-uri"))),
        "directive": _logsafe(directive.strip()[:80] if isinstance(directive, str) else ""),
        "disposition": _logsafe(str(_first_present(raw, "disposition") or "")[:20]),
        "source_file": _logsafe(_sanitize_uri(_first_present(raw, "sourceFile", "source-file"))),
        "line_number": _logsafe(str(_first_present(raw, "lineNumber", "line-number") or "")[:10]),
        "sample": _logsafe(sample[:CSP_REPORT_SAMPLE_MAX_CHARS] if isinstance(sample, str) else ""),
    }


def _normalize_batch_entry(entry: Any) -> dict[str, Any] | None:
    """Extract one Reporting API batch entry's body, folding the top-level url
    into documentURL when the body omits it (some browsers only set the former)."""
    if not isinstance(entry, dict) or entry.get("type") != "csp-violation":
        return None
    body = entry.get("body")
    if not isinstance(body, dict):
        return None
    top_url = entry.get("url")
    body = dict(body)
    if isinstance(top_url, str) and "documentURL" not in body:
        body["documentURL"] = top_url
    return body


def _extract_reports(payload: Any) -> list[dict[str, Any]]:
    """Pull normalized candidate report dicts out of either browser payload shape.

    The batch cap is enforced here — at most CSP_REPORT_BATCH_CAP entries are
    ever returned — so downstream processing is bounded regardless of payload size.
    """
    if isinstance(payload, dict):
        inner = payload.get("csp-report")
        return [inner] if isinstance(inner, dict) else []
    if isinstance(payload, list):
        return [body for entry in payload[:CSP_REPORT_BATCH_CAP] if (body := _normalize_batch_entry(entry)) is not None]
    return []


def _read_capped_body(request: HttpRequest) -> bytes | None:
    """Read the request body under the byte cap; None means the cap was exceeded."""
    content_length = request.META.get("CONTENT_LENGTH", "")
    if content_length.isdigit():
        if int(content_length) > CSP_REPORT_MAX_BODY_BYTES:
            return None
        body: bytes = request.body
        return body
    streamed: bytes = request.read(CSP_REPORT_MAX_BODY_BYTES + 1)
    if len(streamed) > CSP_REPORT_MAX_BODY_BYTES:
        return None
    return streamed


def _rate_limit_allows(request: HttpRequest) -> bool:
    client_ip = get_client_ip(request)
    rate_key = f"csp-report:{client_ip}"
    return bool(
        view_common.consume_distributed_rate_limit_slot(
            surreal_key=rate_key,
            cache_key=rate_key,
            max_requests=CSP_REPORT_RATE_LIMIT_PER_MINUTE,
            window_seconds=60,
        )
    )


def _log_report(raw_report: dict[str, Any]) -> bool:
    """Normalize, filter, and log one report; returns True when it was logged."""
    report = _normalize_report(raw_report, "")
    if not report["directive"] and not report["blocked_uri"]:
        return False
    if _is_extension_noise(report):
        return False
    logger.warning(
        "[CSPViolation] directive=%s blocked=%s document=%s disposition=%s source=%s line=%s sample=%s",
        report["directive"] or "?",
        report["blocked_uri"] or "?",
        report["document_uri"] or "?",
        report["disposition"] or "?",
        report["source_file"] or "-",
        report["line_number"] or "-",
        report["sample"] or "-",
    )
    return True


# nosemgrep: python.django.security.audit.csrf-exempt.no-csrf-exempt -- browsers cannot attach CSRF tokens to CSP violation reports; the endpoint mutates nothing (telemetry-only logging), is byte-capped, batch-capped, and per-IP rate-limited, so the abuse surface is bounded log spam.
@csrf_exempt  # NOSONAR python:S4502 -- browsers cannot attach CSRF tokens to CSP violation reports; endpoint is telemetry-only (no mutation), byte-capped, batch-capped, per-IP rate-limited
@require_http_methods(["POST"])
def csp_report_view(request: HttpRequest) -> HttpResponse:
    """Ingest browser CSP violation reports into structured logs.

    Rate limiting fails closed in production per the reliability contract:
    when the distributed backend is indeterminate the report is dropped, which
    is the correct failure mode for telemetry — never block, never error.
    """
    raw_body = _read_capped_body(request)
    if raw_body is None:
        return HttpResponse(status=400)

    try:
        payload = loads_json_within_budget(raw_body)
    except ValueError, RecursionError:  # UnicodeDecodeError is a ValueError subclass; json.JSONDecodeError likewise
        return HttpResponse(status=400)

    raw_reports = _extract_reports(payload)
    # A parseable payload with no violation entries is not an error worth
    # signaling to the sender; browsers do not read these responses. The batch
    # cap is enforced in _extract_reports, so processing here is already bounded.
    if raw_reports and _rate_limit_allows(request):
        for raw_report in raw_reports:
            _log_report(raw_report)
    return HttpResponse(status=204)
