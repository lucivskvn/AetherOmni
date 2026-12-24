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

"""Shared synchronous outbound-HTTP helper for external API calls.

All production outbound requests (Supabase Auth/Realtime, the exchange-rate
feed, GCP REST endpoints) route through :func:`request`/:func:`request_json`
so TLS verification, timeouts, and HTTP error semantics live in one place.
Non-2xx responses raise ``httpx.HTTPStatusError`` — the status code and
response body remain available on ``.response`` — and transport failures
raise ``httpx.RequestError``; callers keep their own error policy.

TLS certificate verification is always enabled (the httpx default); the
signature deliberately exposes no ``verify`` escape hatch. Redirects are
followed automatically — ``httpx`` defaults to ``follow_redirects=False``
while the ``urllib.request`` call sites this helper replaced followed them,
so following preserves the prior cross-stack contract. The Google
metadata-server probes in ``extractor/gcp/deployment.py`` are the documented
exception and intentionally remain on ``urllib.request``.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from extractor.json_security import loads_json_within_budget

_DEFAULT_TIMEOUT_SECONDS = 5.0
# Decoded-body cap for the bounded-decompression posture: every consumer of
# this helper parses small JSON API payloads, so 16 MiB is far above any
# legitimate response and far below container memory. CVE-2026-142228 /
# CVE-2026-142229 (unbounded response decompression and unlimited
# content-encoding chains in every httpx release through at least 0.29.0 —
# no fixed release exists) make a compromised upstream able to memory-kill
# the worker through the auto-decode path; the decoded stream is therefore
# measured and cut (round-12 D1).
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_MISSING = object()


def request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any = _MISSING,
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
) -> httpx.Response:
    """Issue a synchronous HTTP request and return the response.

    ``json_body`` is serialized as the request JSON payload; the default
    sentinel means "no request body" so a literal JSON ``null`` remains
    expressible. Raises ``httpx.HTTPStatusError`` on non-2xx responses and
    ``httpx.RequestError`` on transport failures.
    """
    request_headers = dict(headers or {})
    # Ask compliant servers for an uncompressed body; hostile servers may
    # ignore this, which is why the decoded read below is also capped —
    # the header is the cheap first line, the cap is the enforcement.
    request_headers.setdefault("Accept-Encoding", "identity")
    kwargs: dict[str, Any] = {"headers": request_headers, "timeout": timeout, "follow_redirects": True}
    if json_body is not _MISSING:
        kwargs["json"] = json_body
    with httpx.stream(method, url, **kwargs) as stream_response:
        # iter_bytes yields DECODED chunks, so the accumulation measures the
        # decompressed size — the resource that actually exhausts memory.
        # Exceeding the cap aborts before allocation rather than after.
        chunks: list[bytes] = []
        total = 0
        for chunk in stream_response.iter_bytes(chunk_size=65536):
            total += len(chunk)
            if total > _MAX_RESPONSE_BYTES:
                raise httpx.DecodingError(
                    f"Response from {url} exceeded the {_MAX_RESPONSE_BYTES}-byte decoded cap; "
                    "aborting as a decompression-bomb guard",
                    request=stream_response.request,
                )
            chunks.append(chunk)
        response = httpx.Response(
            status_code=stream_response.status_code,
            headers=stream_response.headers,
            content=b"".join(chunks),
            request=stream_response.request,
        )
    response.raise_for_status()
    return response


def request_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any = _MISSING,
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
) -> Any:
    """Like :func:`request` but returns the decoded JSON response body.

    Decoding runs through the shared container-depth budget: ``response.json()``
    is ``json.loads`` underneath, and upstream envelopes — LLM provider payloads
    shaped by document content included — must not wedge a worker thread in
    C-level recursion. No legitimate upstream response nests anywhere near the
    64-level budget, so the guard is invisible to healthy traffic.

    The raw ``content`` bytes are parsed rather than ``.text`` because
    ``response.json()`` is exactly ``json.loads(response.content)`` — the
    stdlib decoder performs its own BOM/UTF-16/UTF-32 detection on bytes,
    while httpx's text decoding applies charset-normalizer heuristics that
    keep a BOM or mishandle UTF-16 when the content-type header omits the
    charset. An empty body raises ``JSONDecodeError`` as ``response.json()``
    would: the loader's empty-input ``{}`` convention serves request-body
    callers, and upstream callers rely on the raise to detect a broken
    upstream (an empty password-grant response is service-unavailable, not
    an empty object).
    """
    body = request(method, url, headers=headers, json_body=json_body, timeout=timeout).content
    if not body:
        raise json.JSONDecodeError("Expecting value", "", 0)
    return loads_json_within_budget(body)
