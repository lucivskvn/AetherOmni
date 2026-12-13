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

"""Stage wrappers and provider-facing helpers split out of ``llm_gateway``.

Holds the multimodal OCR / editorial-refinement entry points, Vertex content
preparation and fallback execution, anchor extraction, and query embeddings.
Shared gateway primitives are reached through ``_llm`` module-attribute access
so ``mock.patch("extractor.llm.llm_gateway.<name>")`` targets keep intercepting
calls at runtime. Callers import stage functions from this module directly;
``llm_gateway`` no longer re-exports them.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from google.genai import types
from google.genai.errors import APIError  # noqa: F401

from extractor.llm import llm_gateway as _llm

logger = logging.getLogger(__name__)


def _get_mime_type(file_path: str) -> str:
    """Resolve MIME type from file extension, falling back if mimetypes fails."""
    import mimetypes

    lowered = file_path.lower()
    for ext, mime in _llm.VIDEO_MIME_TYPES.items():
        if lowered.endswith(ext):
            return mime
    mime_type, _ = mimetypes.guess_type(file_path)
    if mime_type:
        return mime_type
    if lowered.endswith(".pdf"):
        return _llm.MIME_PDF
    if lowered.endswith((".png", ".jpg", ".jpeg", ".webp")):
        return "image/" + lowered.split(".")[-1].replace("jpg", "jpeg")
    return _llm.MIME_OCTET_STREAM


def _is_file_ref(item: Any) -> bool:
    """Detect Gemini remote File references: SDK ``types.File``, URI-bearing,
    state-bearing, or ``File``-named duck-typed objects."""
    return (
        hasattr(item, "uri")
        or (hasattr(item, "name") and isinstance(item, types.File))
        or type(item).__name__ == "File"
        or hasattr(item, "state")
    )


def _prepare_vertex_contents(contents: list[Any], file_path_for_vertex: str | None) -> list[Any]:
    if not file_path_for_vertex or not os.path.exists(file_path_for_vertex):
        return contents

    mime_type = _get_mime_type(file_path_for_vertex)

    try:
        with open(file_path_for_vertex, "rb") as f:
            file_bytes = f.read()

        new_contents = []
        for item in contents:
            if _is_file_ref(item):
                logger.info(
                    f"[Gateway] Replacing remote file reference '{getattr(item, 'name', '')}' with inline binary Part for Vertex AI fallback."
                )
                new_contents.append(types.Part.from_bytes(data=file_bytes, mime_type=mime_type))
            else:
                new_contents.append(item)
        return new_contents
    except Exception:
        logger.exception("[Gateway] Failed to load inline file bytes for Vertex fallback.")
        return contents


_VERTEX_NOT_FOUND_SIGNALS = ("not found", "not_found", "404", "does not have access", "not available in")


def _attempt_vertex_model(
    region_client: Any, region: str, attempt_model: str, vertex_contents: list[Any], config: Any
) -> Any:
    logger.info("[Gateway/Vertex] Trying model '%s' in region '%s'.", attempt_model, region)
    response = _llm.execute_with_backoff(
        region_client.models.generate_content,
        model=attempt_model,
        contents=vertex_contents,
        config=config,
    )
    logger.info("[Gateway/Vertex] Success: model '%s' in region '%s'!", attempt_model, region)
    return response


def _log_vertex_model_failure(attempt_model: str, region: str, ve: Exception) -> None:
    err_str = str(ve).lower()
    if any(sig in err_str for sig in _VERTEX_NOT_FOUND_SIGNALS):
        logger.warning(
            "[Gateway/Vertex] Model '%s' not available in '%s' — trying next model.",
            attempt_model,
            region,
        )
    else:
        logger.warning(
            "[Gateway/Vertex] Model '%s' failed in '%s': %s — trying next model.",
            attempt_model,
            region,
            ve,
        )


def _execute_vertex_fallback(fallback_list: list[str], config: Any, vertex_contents: list[Any]) -> tuple[Any, str]:
    """
    Attempts generate_content across both model names AND Vertex AI regions.

    Strategy:
      For each region in VERTEX_REGION_FALLBACK_CHAIN:
        For each model in fallback_list:
          - If the model succeeds → return immediately.
          - If NOT_FOUND / region-unavailable → try next region for that model.
          - Other errors (rate limit, quota) → try next model in same region.
    """
    last_error: Exception | None = None

    for region in _llm._vertex_region_fallback_chain():
        region_client = _llm.get_vertex_client_for_location(region)
        if region_client is None:
            logger.warning("[Gateway/Vertex] Could not initialize client for region %s, skipping.", region)
            continue

        for attempt_model in fallback_list:
            try:
                return _attempt_vertex_model(
                    region_client, region, attempt_model, vertex_contents, config
                ), attempt_model
            except Exception as ve:
                if _llm.is_quota_cap_error(ve):
                    # Every region/model shares the same project quota; stop the
                    # cascade instead of burning task deadline on doomed calls.
                    raise ve
                _log_vertex_model_failure(attempt_model, region, ve)
                last_error = ve

    raise last_error or RuntimeError("All Vertex AI regions and models exhausted.")


class CascadableModelError(Exception):
    """Internal exception to signal that a model failed with a cascadable error."""


class _AiStudioRateLimited(Exception):
    """AI Studio quota exhausted; the cascade must fall through to Vertex AI."""


def _attempt_generate_content(client: Any, attempt_model: str, contents: list[Any], config: Any) -> tuple[Any, str]:
    """
    Attempts to generate content using a single model.
    Returns (response, model) on success.
    Raises _AiStudioRateLimited if rate-limited (stops cascade to trigger Vertex fallback).
    Raises CascadableModelError if model failed with a temporary/cascadable error.
    """
    try:
        logger.info(f"[Gateway] Attempting generate_content using model: {attempt_model}")
        response = _llm.execute_with_backoff(
            client.models.generate_content, model=attempt_model, contents=contents, config=config
        )
        return response, attempt_model
    except Exception as e:
        if _llm.is_rate_limit_error(e):
            logger.warning(f"[Gateway] AI Studio model '{attempt_model}' rate-limited or exhausted: {e}.")
            raise _AiStudioRateLimited(str(e)) from e

        if _llm._is_cascadable_error(e):
            logger.warning(
                f"[Gateway WARNING] Model '{attempt_model}' failed: {e}. Cascading to next available stable model..."
            )
            raise CascadableModelError(e) from e
        raise


def execute_generate_content_with_fallback(
    client: Any,
    model_name: str,
    contents: list[Any],
    config: Any = None,
    file_path_for_vertex: str | None = None,
) -> tuple[Any, str]:
    """
    Executes client.models.generate_content with fallback candidates
    if the main model fails due to deprecation, quota, or network errors.
    If the active client is rate-limited or exhausted (429), it automatically
    attempts Vertex AI fallback.
    Returns a tuple of (response_object, actual_model_used).
    """
    model_name = _llm._resolve_model_name(model_name)
    if model_name == "auto":
        model_name = _llm.MODEL_GEMINI_FLASH

    fallback_list = []
    # Fallback priority: chosen model -> stable Flash -> stable Flash-Lite.
    for candidate in [model_name, _llm.MODEL_GEMINI_FLASH, _llm.MODEL_GEMINI_FLASH_LITE]:
        if candidate not in fallback_list:
            fallback_list.append(candidate)

    last_error = None
    ai_studio_rate_limited = False

    for attempt_model in fallback_list:
        try:
            return _attempt_generate_content(client, attempt_model, contents, config)
        except _AiStudioRateLimited:
            ai_studio_rate_limited = True
            break
        except CascadableModelError as exc:
            last_error = exc.__cause__
    # If AI Studio is rate limited or exhausted, try Vertex AI fallback
    if ai_studio_rate_limited or (isinstance(last_error, Exception) and _llm.is_rate_limit_error(last_error)):
        logger.warning("[Gateway] Attempting Vertex AI fallback due to AI Studio rate limits or resource exhaustion...")
        vertex_contents = _prepare_vertex_contents(contents, file_path_for_vertex)
        return _execute_vertex_fallback(fallback_list, config, vertex_contents)

    if last_error:
        raise last_error
    raise RuntimeError("Multimodal OCR pipeline failed with no specific error.")


# Stage pipelines and anchor helpers live in sibling modules; re-exported
# here so ``extractor.llm.llm_stages`` remains the single import/patch
# surface for callers and tests.
from extractor.llm.llm_stages_anchors import (  # noqa: F401
    _coerce_optional_number,
    _normalize_anchor_entry,
    _parse_anchor_extraction_response,
    extract_anchors_from_gcs_uri,
    generate_query_embedding,
)
from extractor.llm.llm_stages_pipeline import (  # noqa: F401
    _init_refinement_client,
    get_ocr_vertex_client,
    run_stage1_multimodal_ocr,
    run_stage2_editorial_refinement,
)
