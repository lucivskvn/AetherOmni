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

"""Provider-facing generation helpers and the stage re-export surface.

Owns Vertex content preparation, model fallback execution, and
``execute_generate_content_with_fallback``. The stage pipelines
(``run_stage1_multimodal_ocr``, ``run_stage2_editorial_refinement``) and
anchor/embedding helpers are re-exported from ``llm_stages_pipeline`` and
``llm_stages_anchors`` so this module remains the single import/patch
surface for callers and tests; ``llm_gateway`` no longer re-exports them.
Shared gateway primitives are reached through ``_llm`` module-attribute
access so ``mock.patch("extractor.llm.llm_gateway.<name>")`` targets keep
intercepting calls at runtime.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from google.genai import types
from google.genai.errors import APIError  # noqa: F401

from extractor.llm import llm_gateway as _llm
from extractor.llm.llm_results import GenerateContentOutcome
from extractor.llm.llm_transport import AbnormalFinishError

logger = logging.getLogger(__name__)


def get_mime_type(file_path: str) -> str:
    """Resolve MIME type from file extension, falling back if mimetypes fails."""
    import mimetypes

    lowered = file_path.lower()
    for ext, mime in _llm.VIDEO_MIME_TYPES.items():
        if lowered.endswith(ext):
            return mime
    mime_type, _ = mimetypes.guess_type(file_path)
    return mime_type or _llm.MIME_OCTET_STREAM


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

    mime_type = get_mime_type(file_path_for_vertex)

    try:
        with open(file_path_for_vertex, "rb") as f:
            file_bytes = f.read()

        new_contents = []
        for item in contents:
            if _is_file_ref(item):
                logger.info(
                    "[Gateway] Replacing remote file reference '%s' with inline binary Part for Vertex AI fallback.",
                    getattr(item, "name", ""),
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
    _llm.raise_if_truncated(response, f"Vertex {region} {attempt_model}", billed_model=attempt_model)
    logger.info("[Gateway/Vertex] Success: model '%s' in region '%s'", attempt_model, region)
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


def _vertex_error_is_terminal(err: Exception) -> bool:
    """Return whether ``err`` must end the region-by-model cascade immediately.

    Quota-cap exhaustion is project-wide, and terminal client errors (auth,
    validation, oversized payload) fail identically in every region and
    model — mirroring the transport layer's early-exit classification.
    """
    if _llm.is_quota_cap_error(err):
        return True
    return not _llm.is_cascadable_error(err)


def _execute_vertex_fallback(
    fallback_list: list[str], config: Any, vertex_contents: list[Any]
) -> GenerateContentOutcome:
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

    for region in _llm.vertex_region_fallback_chain():
        region_client = _llm.get_vertex_client_for_location(region)
        if region_client is None:
            logger.warning("[Gateway/Vertex] Could not initialize client for region %s, skipping.", region)
            continue

        for attempt_model in fallback_list:
            try:
                return GenerateContentOutcome(
                    _attempt_vertex_model(region_client, region, attempt_model, vertex_contents, config),
                    attempt_model,
                )
            except Exception as ve:
                if _vertex_error_is_terminal(ve):
                    # Doomed calls must not burn task deadline across the full
                    # region-by-model matrix.
                    raise ve
                _log_vertex_model_failure(attempt_model, region, ve)
                last_error = ve

    raise last_error or RuntimeError("All Vertex AI regions and models exhausted.")


class CascadableModelError(Exception):
    """Internal exception to signal that a model failed with a cascadable error."""


class _AiStudioRateLimited(Exception):
    """AI Studio quota exhausted; the cascade must fall through to Vertex AI."""


def _attempt_generate_content(
    client: Any, attempt_model: str, contents: list[Any], config: Any
) -> GenerateContentOutcome:
    """
    Attempts to generate content using a single model.
    Returns GenerateContentOutcome(response, model) on success.
    Raises _AiStudioRateLimited if rate-limited (stops cascade to trigger Vertex fallback).
    Raises CascadableModelError if model failed with a temporary/cascadable error.
    """
    try:
        logger.info("[Gateway] Attempting generate_content using model: %s", attempt_model)
        response = _llm.execute_with_backoff(
            client.models.generate_content, model=attempt_model, contents=contents, config=config
        )
    except Exception as e:
        if _llm.is_rate_limit_error(e):
            logger.warning("[Gateway] AI Studio model '%s' rate-limited or exhausted: %s.", attempt_model, e)
            raise _AiStudioRateLimited(str(e)) from e

        if _llm.is_cascadable_error(e):
            logger.warning(
                "[Gateway WARNING] Model '%s' failed: %s. Cascading to next available stable model...", attempt_model, e
            )
            raise CascadableModelError(e) from e
        raise
    # Truncation is input-deterministic — validating here, outside the cascade
    # failure handling, so a MAX_TOKENS-terminated partial never masquerades as
    # a complete generation or feeds permanent caches (audit round 9 R9-5).
    _llm.raise_if_truncated(response, f"generate_content {attempt_model}", billed_model=attempt_model)
    return GenerateContentOutcome(response, attempt_model)


def _attempt_flex_first(
    model_name: str, contents: list[Any], config: Any, file_path_for_vertex: str | None
) -> GenerateContentOutcome | None:
    """One half-price flex-tier attempt on the global endpoint, or None to fall through.

    Flex trades minutes-scale latency and sheddable availability for the 50%
    discount — tolerable inside async pipeline task deadlines, never correct
    for interactive lanes (RAG, quiz), which is why callers opt in explicitly.
    Exactly one attempt with no in-place retry: shedding presents as the same
    rate-limit signal backoff would retry, but retrying a shedded lane defeats
    the design — the correct response is falling through fast, and the standard
    cascade below carries its own backoff. No failure raises from this lane,
    not even auth/validation classes: ADC permission failures can be
    flex-specific (projects without flex access), the configured standard
    client may carry independent credentials the flex lane does not (the AI
    Studio API-key shape outside Cloud Run — a flex 403 must not kill a path
    that would have succeeded), and genuine request-validation failures re-fail
    fast in the cascade, which applies the correct per-backend terminality
    classification itself.
    """
    flex_client = _llm.get_vertex_flex_client()
    if flex_client is None:
        return None
    try:
        # Vertex cannot resolve AI Studio file references — apply the same
        # inline-bytes conversion the regional fallback uses so a future lane
        # passing upload handles does not fail the flex attempt for a reason
        # unrelated to flex capacity.
        flex_contents = _prepare_vertex_contents(contents, file_path_for_vertex)
        flex_response = flex_client.models.generate_content(model=model_name, contents=flex_contents, config=config)
        logger.info("[Gateway] Generation served on flex tier for model %s", model_name)
        _llm.raise_if_truncated(flex_response, f"flex {model_name}", billed_model=model_name)
        return GenerateContentOutcome(flex_response, model_name)
    except AbnormalFinishError:
        # Input-shaped rejections (truncation, safety) reproduce at the same
        # model and generation config regardless of service tier — falling
        # through converts one rejection into a second billed failure at full
        # price (CodeRabbit round-1 on #577). Propagate terminally.
        raise
    except Exception as flex_exc:
        logger.info("[Gateway] Flex attempt failed (%s); continuing at standard tier", flex_exc)
        return None


def execute_generate_content_with_fallback(
    client: Any,
    model_name: str,
    contents: list[Any],
    config: Any = None,
    file_path_for_vertex: str | None = None,
    flex_first: bool = False,
) -> GenerateContentOutcome:
    """
    Executes client.models.generate_content with fallback candidates
    if the main model fails due to deprecation, quota, or network errors.
    If the active client is rate-limited or exhausted (429), it automatically
    attempts Vertex AI fallback.
    Returns GenerateContentOutcome(response_object, actual_model_used).
    """
    model_name = _llm.resolve_model_name(model_name)
    if model_name == "auto":
        model_name = _llm.MODEL_GEMINI_FLASH

    # Fallback priority: chosen model -> stable Flash -> stable Flash-Lite.
    fallback_list = list(dict.fromkeys([model_name, _llm.MODEL_GEMINI_FLASH, _llm.MODEL_GEMINI_FLASH_LITE]))

    if flex_first:
        flex_outcome = _attempt_flex_first(model_name, contents, config, file_path_for_vertex)
        if flex_outcome is not None:
            return flex_outcome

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
    extract_anchors_from_gcs_uri,
    generate_query_embedding,
)
from extractor.llm.llm_stages_pipeline import (  # noqa: F401
    get_ocr_vertex_client,
    init_refinement_client,
    run_stage1_multimodal_ocr,
    run_stage2_editorial_refinement,
)
