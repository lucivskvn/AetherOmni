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

"""Shared stubs for tests that patch ``extractor.http_utils.request``.

Production outbound HTTP funnels through ``extractor.http_utils.request`` /
``request_json``; tests patch that single seam and return real
``httpx.Response`` objects (or raise real ``httpx`` exceptions) so status
codes, bodies, and error semantics match production.
"""

from __future__ import annotations

import httpx

_DEFAULT_URL = "https://example.test/"


def ok_response(
    *,
    status_code: int = 200,
    content: bytes = b"",
    method: str = "POST",
    url: str = _DEFAULT_URL,
) -> httpx.Response:
    """A successful ``httpx.Response`` for stubbing ``http_utils.request``."""
    return httpx.Response(status_code, content=content, request=httpx.Request(method, url))


def json_response(
    payload: object,
    *,
    status_code: int = 200,
    method: str = "POST",
    url: str = _DEFAULT_URL,
) -> httpx.Response:
    """A 2xx ``httpx.Response`` carrying a JSON body (for ``request_json`` paths)."""
    return httpx.Response(status_code, json=payload, request=httpx.Request(method, url))


def status_error(
    status_code: int,
    *,
    body: bytes | str = b"",
    method: str = "POST",
    url: str = _DEFAULT_URL,
) -> httpx.HTTPStatusError:
    """A real ``httpx.HTTPStatusError`` carrying the status code and body."""
    content = body.encode("utf-8") if isinstance(body, str) else body
    response = httpx.Response(status_code, content=content, request=httpx.Request(method, url))
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        return exc
    raise AssertionError(f"HTTP {status_code} is not an error status")


def transport_error(message: str = "network unreachable") -> httpx.RequestError:
    """A transport-level ``httpx.RequestError`` (connect/read failure)."""
    return httpx.ConnectError(message, request=httpx.Request("GET", _DEFAULT_URL))
