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

"""Anchor-extraction and query-embedding helpers split out of ``llm_stages``.

Holds verbatim anchor extraction from generation-pinned GCS URIs, anchor
payload normalization, and query-embedding generation. The OCR Vertex
client accessor is reached through ``llm_stages`` module-attribute access
so ``mock.patch("extractor.llm.llm_stages.get_ocr_vertex_client")`` keeps
intercepting calls at runtime.
"""

from __future__ import annotations

import json
import logging
import math
from typing import Any

from django.conf import settings
from google.genai import types

from extractor.json_security import loads_json_within_budget
from extractor.llm import llm_gateway as _llm
from extractor.llm.llm_pricing import usage_token_counts
from extractor.llm.llm_results import AnchorResult
from extractor.llm.llm_transport import AbnormalFinishError
from extractor.provenance_state import ANCHOR_EMBEDDING_PENDING_KEY, EMBEDDING_DIMENSION

logger = logging.getLogger(__name__)


def _coerce_optional_number(val: Any, caster: type[int] | type[float]) -> int | float | None:
    if val is None:
        return None
    try:
        result = caster(val)
    except TypeError, ValueError:
        return None
    # float() accepts "nan"/"inf"/"1e999" (and json.loads admits the NaN and
    # Infinity literals); non-finite timestamps would fail schemafull anchor
    # writes or render as "nans"/"infs" inside citation coordinates.
    if isinstance(result, float) and not math.isfinite(result):
        return None
    return result


def _normalize_anchor_entry(raw_a: Any) -> dict[str, Any] | None:
    if not isinstance(raw_a, dict) or not raw_a.get("quote"):
        return None
    anc = dict(raw_a)
    # Model-supplied anchor_id is untrusted: a fixed value would collide on
    # idx_anchor_id UNIQUE across re-ingests and poison retries (AUD-263).
    # Deterministic IDs are assigned downstream as {source_id}:v{ver}:{idx}.
    anc.pop("anchor_id", None)
    # Embedding fields are equally untrusted: document-shaped model output
    # could inject an arbitrary-width vector straight into the HNSW-indexed
    # field (the write path validates nothing), or carry embedding_pending
    # state that desynchronizes the sweep. Only the pipeline's own inline
    # embedding pass — downstream of this normalization — may attach vectors.
    anc.pop("embedding", None)
    anc.pop(ANCHOR_EMBEDDING_PENDING_KEY, None)
    anc["quote"] = str(anc["quote"])
    anc["page_num"] = _coerce_optional_number(anc.get("page_num"), int)
    anc["start_sec"] = _coerce_optional_number(anc.get("start_sec"), float)
    anc["end_sec"] = _coerce_optional_number(anc.get("end_sec"), float)
    return anc


def _parse_anchor_extraction_response(
    response: Any,
    model_name: str,
    doc_slug: str,
    gcs_uri: str,
) -> AnchorResult:
    try:
        parsed = loads_json_within_budget(response.text or "{}")
    except json.JSONDecodeError as exc:
        logger.warning("[VertexURI] Invalid JSON from %s for %s: %s", model_name, doc_slug or gcs_uri, exc)
        parsed = {}
    # Envelope drift: the model systematically wraps the extraction object in a
    # single-element array for some content classes (plain-text especially) —
    # the content inside is intact, so unwrap it instead of discarding every
    # anchor as a shape violation.
    if isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], dict):
        parsed = parsed[0]
    if not isinstance(parsed, dict):
        logger.warning(
            "[VertexURI] Anchor extraction for %s returned non-object JSON; treating as empty.",
            doc_slug or gcs_uri,
        )
        parsed = {}
    raw_anchors = parsed.get("anchors")
    anchors: list[dict[str, Any]] = []
    if isinstance(raw_anchors, list):
        anchors = [norm for raw_a in raw_anchors if (norm := _normalize_anchor_entry(raw_a)) is not None]
    elif raw_anchors is not None:
        # A malformed-but-parseable payload (e.g. {"anchors": "none"}) must not
        # be indistinguishable from a legitimately anchor-free document: the
        # eventarc path acknowledges success either way, so log the shape drift.
        logger.warning(
            "[VertexURI] Anchor extraction for %s returned non-list 'anchors'; treating as empty.",
            doc_slug or gcs_uri,
        )
    usage = getattr(response, "usage_metadata", None)
    return AnchorResult(
        title=str(parsed.get("title") or doc_slug or "Untitled"),
        anchors=anchors,
        model_used=model_name,
        input_tokens=usage_token_counts(usage)[0],
        output_tokens=usage_token_counts(usage)[1],
        served_flex=_llm.usage_traffic_type(response) == _llm.TRAFFIC_TYPE_FLEX,
    )


def _attempt_extraction(client: Any, model_name: str, part: Any, prompt: str, config_kwargs: dict[str, Any]) -> Any:
    outcome = _llm.execute_with_backoff(
        lambda: client.models.generate_content(
            model=model_name,
            contents=[part, prompt],
            config=types.GenerateContentConfig(**config_kwargs),
        )
    )
    # Abnormal-finish validation is mandatory on the standard tier exactly as
    # on flex: a MAX_TOKENS/SAFETY termination otherwise flows into
    # _parse_anchor_extraction_response as either an empty extraction (acked
    # as a successful zero-anchor digitalization) or — worse — a structurally
    # valid PARTIAL anchor set that the redelivery witness then seals as the
    # complete provenance for the generation permanently. The rejection is
    # model+config+content-determined, so _extraction_error_is_terminal
    # correctly refuses to rebill it across the region cascade.
    _llm.raise_if_truncated(outcome, f"extraction {model_name}", billed_model=model_name)
    return outcome


def _extraction_error_is_terminal(err: Exception) -> bool:
    """Mirror the transport cascade's early-exit classification: quota-cap
    exhaustion is project-wide, and terminal client errors fail identically in
    every region, so neither should burn the region matrix."""
    if _llm.is_quota_cap_error(err):
        return True
    return not _llm.is_cascadable_error(err)


def _attempt_flex_extraction(model_name: str, part: Any, prompt: str, config_kwargs: dict[str, Any]) -> Any | None:
    """One half-price flex-tier extraction attempt on the global endpoint, or None.

    Exactly one attempt with no internal backoff: shedding presents as the same
    rate-limit signal execute_with_backoff retries in place, but retrying flex
    in place defeats the design — the correct response to a shedded lane is
    falling through to the standard tier fast. Transient flakes costing the
    flex lane are trivially absorbed by the cascade, which carries its own
    backoff. No failure raises from this lane, not even auth/validation
    classes: ADC permission failures can be flex-specific (projects without
    flex access), and genuine request-validation failures re-fail fast in the
    cascade, which applies the correct terminality classification itself — a
    flex-lane raise would kill extractions the standard tier could serve for
    zero benefit beyond one saved fast failure.
    """
    flex_client = _llm.get_vertex_flex_client()
    if flex_client is None:
        return None
    try:
        outcome = flex_client.models.generate_content(
            model=model_name,
            contents=[part, prompt],
            config=types.GenerateContentConfig(**config_kwargs),
        )
        _llm.raise_if_truncated(outcome, f"flex extraction {model_name}", billed_model=model_name)
        logger.info("[VertexURI] Extraction served on flex tier for model %s", model_name)
        return outcome
    except AbnormalFinishError:
        # Same tier-independent determinism as the generation lane: a
        # same-model same-config rejection rebills identically at standard
        # tier, so the rejection propagates rather than cascading (CodeRabbit
        # round-1 on #577).
        raise
    except Exception as flex_exc:
        logger.info("[VertexURI] Flex attempt failed (%s); cascading at standard tier", flex_exc)
        return None


def _generate_with_region_cascade(
    primary_client: Any, model_name: str, part: Any, prompt: str, config_kwargs: dict[str, Any]
) -> Any:
    """Attempt extraction on the primary client, then cascade across the Vertex
    region chain. Model availability is region-dependent — gemini-2.5-flash-lite
    is absent in asia-southeast1 (the default primary), which silently killed
    every production extraction with a 404 once signing was fixed. Cascading
    regions mirrors ``_execute_vertex_fallback`` semantics with the extraction
    model held fixed (cost/shape are deliberate)."""
    # Flex-first: the extraction pipeline is async with a 1740s task deadline,
    # inside flex's minutes-scale latency envelope, so the first attempt rides
    # the half-price tier on the global endpoint. Shedding, unavailability, or
    # any failure falls through to the standard regional cascade unchanged —
    # the worst case adds one fast failure before today's behavior. Terminal
    # client errors (auth/validation) fail identically everywhere and skip the
    # cascade as before.
    flex_outcome = _attempt_flex_extraction(model_name, part, prompt, config_kwargs)
    if flex_outcome is not None:
        return flex_outcome
    try:
        return _attempt_extraction(primary_client, model_name, part, prompt, config_kwargs)
    except Exception as primary_exc:
        if _extraction_error_is_terminal(primary_exc):
            raise
        last_error: Exception = primary_exc
    primary_region = _llm.primary_vertex_region()
    for region in _llm.vertex_region_fallback_chain():
        if region == primary_region:
            # Chain entry zero IS the primary that just failed — re-attempting
            # it is a doomed duplicate call (full latency, zero recovery odds).
            continue
        region_client = _llm.get_vertex_client_for_location(region)
        if region_client is None:
            continue
        try:
            outcome = _attempt_extraction(region_client, model_name, part, prompt, config_kwargs)
            logger.info("[VertexURI] Extraction succeeded in fallback region %s for model %s", region, model_name)
            return outcome
        except Exception as region_exc:
            if _extraction_error_is_terminal(region_exc):
                raise
            last_error = region_exc
    raise last_error


def extract_anchors_from_gcs_uri(
    gcs_uri: str,
    mime_type: str = _llm.MIME_PDF,
    *,
    dense_mode: bool = False,
    doc_slug: str = "",
    access_uri: str | None = None,
) -> AnchorResult:
    """Zero-copy GCS URI extraction returning verbatim anchors with deterministic coordinates."""
    from extractor.llm import llm_stages

    if not str(gcs_uri).startswith("gs://"):
        raise ValueError("gcs_uri must be a valid gs:// URI.")
    if access_uri is not None and not str(access_uri).startswith("https://"):
        raise ValueError("access_uri must use https transport.")

    client = llm_stages.get_ocr_vertex_client()
    if client is None:
        raise RuntimeError(_llm.VAL_ERROR_UNAVAILABLE)

    model_name = settings.GEMINI_MODEL_PRO if dense_mode else settings.GEMINI_MODEL_LITE
    prompt = (
        "Extract verbatim factual quotes from this asset. For every anchor return JSON: "
        '{"title": str, "anchors": [{"quote": str, "page_num": int|null, '
        '"section_heading": str|null, "start_sec": float|null, "end_sec": float|null, "figure_id": str|null}]}.'
    )
    part = types.Part.from_uri(file_uri=access_uri or gcs_uri, mime_type=mime_type)
    config_kwargs: dict[str, Any] = {
        "temperature": 0.1,
        "response_mime_type": _llm.APPLICATION_JSON,
    }
    if not dense_mode:
        # Dense mode is the deliberate uncapped-deliberation lane; everything
        # else caps at the family floor (levels probe-verified 2026-12-20 —
        # the shared helper owns the floor knowledge).
        config_kwargs.update(_llm.capped_thinking_config_kwargs(model_name))

    response = _generate_with_region_cascade(client, model_name, part, prompt, config_kwargs)
    return _parse_anchor_extraction_response(response, model_name, doc_slug, gcs_uri)


# HNSW vector indexes in schema.surql are fixed at 768 dimensions; an
# env-overridden embedding model returning any other width would fail every
# vector write, so mismatched output is rejected here and callers degrade to
# BM25-only instead of poisoning the ingest pipeline. The constant itself lives
# in extractor.provenance_state (leaf module) so the surreal layer can validate
# without a circular import.


def generate_query_embedding(text: str) -> list[float]:
    """Generate a 768-dim embedding for Strict Librarian HNSW queries and anchor indexing."""
    clean = (text or "").strip()
    if not clean:
        return []
    try:
        resp = _llm.execute_embed_content_with_fallback(
            model_name=settings.GEMINI_EMBEDDING_MODEL,
            contents=[clean[:4000]],
        )
        embeddings = getattr(resp, "embeddings", None) or []
        if embeddings and getattr(embeddings[0], "values", None):
            values = [float(x) for x in embeddings[0].values]
            if len(values) != EMBEDDING_DIMENSION:
                logger.warning(
                    "[Embedding] Model returned %d dims, expected %d; falling back to BM25-only. "
                    "Check GEMINI_EMBEDDING_MODEL output dimensionality.",
                    len(values),
                    EMBEDDING_DIMENSION,
                )
                return []
            return values
    except Exception as exc:
        logger.warning("[Embedding] Falling back to BM25-only (embedding unavailable): %s", exc)
    return []
