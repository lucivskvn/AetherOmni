"""Stage wrappers and provider-facing helpers split out of ``llm_gateway``.

Holds the multimodal OCR / editorial-refinement entry points, Vertex content
preparation and fallback execution, anchor extraction, and query embeddings.
Shared gateway primitives are reached through ``_llm`` module-attribute access
so ``mock.patch("extractor.llm_gateway.<name>")`` targets keep intercepting
calls at runtime. ``llm_gateway`` re-exports this module's public surface via
module ``__getattr__`` (PEP 562), so ``extractor.llm_gateway.<name>`` lookups
and ``from extractor.llm_gateway import <name>`` both keep working.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import UTC, datetime
from typing import Any

from django.conf import settings

from extractor import llm_gateway as _llm
from extractor.llm_pricing import calculate_gemini_cost, usage_token_counts
from extractor.llm_response_parsing import _parse_refinement_output

logger = logging.getLogger(__name__)

# Google GenAI imports
try:
    from google import genai
    from google.genai import types
    from google.genai.errors import APIError
except ImportError:

    class APIError(Exception):  # type: ignore[no-redef]
        pass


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
    """Helper to detect if an item represents a Gemini remote File reference."""
    try:
        if hasattr(item, "uri") or (hasattr(item, "name") and isinstance(item, types.File)):
            return True
    except (AttributeError, TypeError) as exc:
        logger.debug("[LLM Gateway] Item is not a standard File reference: %s", exc)
    try:
        if type(item).__name__ == "File" or hasattr(item, "state"):
            return True
    except (AttributeError, TypeError) as exc:
        logger.debug("[LLM Gateway] Item state check failed: %s", exc)
    return False


def _prepare_vertex_contents(contents: list[Any], file_path_for_vertex: str | None) -> list[Any]:
    if not file_path_for_vertex or not os.path.exists(file_path_for_vertex):
        return contents

    mime_type = _llm._get_mime_type(file_path_for_vertex)

    try:
        with open(file_path_for_vertex, "rb") as f:
            file_bytes = f.read()

        new_contents = []
        for item in contents:
            if _llm._is_file_ref(item):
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
                return _llm._attempt_vertex_model(
                    region_client, region, attempt_model, vertex_contents, config
                ), attempt_model
            except Exception as ve:
                if _llm.is_quota_cap_error(ve):
                    # Every region/model shares the same project quota; stop the
                    # cascade instead of burning task deadline on doomed calls.
                    raise ve
                _llm._log_vertex_model_failure(attempt_model, region, ve)
                last_error = ve

    raise last_error or RuntimeError("All Vertex AI regions and models exhausted.")


class CascadableModelError(Exception):
    """Internal exception to signal that a model failed with a cascadable error."""


def _attempt_generate_content(
    client: Any, attempt_model: str, contents: list[Any], config: Any
) -> tuple[Any, str] | None:
    """
    Attempts to generate content using a single model.
    Returns (response, model) on success.
    Returns None if rate-limited (stops cascade to trigger Vertex fallback).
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
            return None

        if _llm._is_cascadable_error(e):
            logger.warning(
                f"[Gateway WARNING] Model '{attempt_model}' failed: {e}. Cascading to next available stable model..."
            )
            raise _llm.CascadableModelError(e) from e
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
            result = _llm._attempt_generate_content(client, attempt_model, contents, config)
            if result is None:
                ai_studio_rate_limited = True
                break
            return result
        except CascadableModelError as exc:
            last_error = exc.__cause__
        except Exception as exc:
            last_error = exc
            raise
    # If AI Studio is rate limited or exhausted, try Vertex AI fallback
    if ai_studio_rate_limited or (isinstance(last_error, Exception) and _llm.is_rate_limit_error(last_error)):
        logger.warning("[Gateway] Attempting Vertex AI fallback due to AI Studio rate limits or resource exhaustion...")
        vertex_contents = _llm._prepare_vertex_contents(contents, file_path_for_vertex)
        return _llm._execute_vertex_fallback(fallback_list, config, vertex_contents)

    if last_error:
        raise last_error
    raise RuntimeError("Multimodal OCR pipeline failed with no specific error.")


def _init_ocr_client() -> tuple[Any, bool]:
    if os.getenv("K_SERVICE"):
        logger.info("[OCR Stage 1] Running on GCP Cloud Run. Initializing Vertex AI via ADC.")
        client = _llm.get_vertex_client()
        if client:
            return client, True

    api_key = settings.GEMINI_API_KEY
    client = None
    if api_key:
        try:
            client = genai.Client(api_key=api_key)
            return client, False
        except Exception as ce:
            logger.warning(f"[OCR Stage 1] Failed to initialize AI Studio client: {ce}. Trying Vertex directly.")

    client = _llm.get_vertex_client()
    if not client:
        raise ValueError(_llm.VAL_ERROR_UNAVAILABLE)
    return client, True


def _run_ocr_vertex(client: Any, file_path: str, model_name: str, ocr_prompt: str) -> tuple[Any, str]:
    mime_type = _llm._get_mime_type(file_path)

    with open(file_path, "rb") as f:
        file_bytes = f.read()

    contents = [types.Part.from_bytes(data=file_bytes, mime_type=mime_type), ocr_prompt]
    return _llm.execute_generate_content_with_fallback(
        client, model_name, contents=contents, file_path_for_vertex=file_path
    )


def _poll_gemini_file(client: Any, file_ref: Any, file_path: str) -> Any:
    max_polls = 60
    poll_count = 0
    while file_ref.state.name == "PROCESSING":
        poll_count += 1
        if poll_count > max_polls:
            try:
                client.files.delete(name=file_ref.name)
            except Exception as cleanup_err:
                logger.warning(
                    "[OCR Stage 1] Failed to delete remote file %s on timeout: %s", file_ref.name, cleanup_err
                )
            raise _llm.GeminiProcessingError(f"Gemini Files API file processing timed out for file: {file_path}")
        time.sleep(5)
        file_ref = client.files.get(name=file_ref.name)

    if file_ref.state.name == "FAILED":
        raise _llm.GeminiProcessingError(f"Gemini Files API file processing failed for file: {file_path}")
    return file_ref


def _run_ocr_with_upload(client: Any, file_path: str, model_name: str, ocr_prompt: str) -> tuple[Any, str]:
    """Uploads the file to Gemini Files API and runs OCR, with Vertex AI fallback on rate limits."""
    file_ref = None
    try:
        logger.info("[OCR Stage 1] Uploading %s to Gemini Files API...", os.path.basename(file_path))
        file_ref = client.files.upload(file=file_path, config={"mime_type": _llm._get_mime_type(file_path)})

        # Poll file processing status
        logger.info("[OCR Stage 1] Polling processing state for %s...", file_ref.name)
        file_ref = _llm._poll_gemini_file(client, file_ref, file_path)

        logger.info("[OCR Stage 1] File ready. Processing with %s...", model_name)

        return _llm.execute_generate_content_with_fallback(
            client, model_name, contents=[file_ref, ocr_prompt], file_path_for_vertex=file_path
        )
    except Exception as e:
        logger.warning(
            "[OCR Stage 1] AI Studio file upload or generation failed: %s. Attempting Vertex AI direct fallback...",
            e,
        )
        try:
            vertex_client = _llm.get_vertex_client()
            if vertex_client:
                return _llm._run_ocr_vertex(vertex_client, file_path, model_name, ocr_prompt)
        except Exception as v_err:
            logger.warning("[OCR Stage 1] Vertex AI direct fallback also encountered: %s", v_err)
        raise
    finally:
        if file_ref:
            try:
                client.files.delete(name=file_ref.name)
                logger.info("[OCR Stage 1] Cleaned up file %s from Gemini servers.", file_ref.name)
            except Exception as cleanup_err:
                logger.warning("[OCR Stage 1] Failed to delete remote file %s: %s", file_ref.name, cleanup_err)


def run_stage1_multimodal_ocr(file_path: str, model_name: str = _llm.MODEL_GEMINI_FLASH_LITE) -> dict[str, Any]:
    """
    Pass 1 Multimodal OCR. Uploads the target PDF/Image using Gemini Files API
    to handle heavy payloads (up to 170+ pages) without timeouts or memory crashes,
    runs structure-aware optical character recognition, and monitors execution.
    Defaults to _llm.MODEL_GEMINI_FLASH_LITE (gemini-2.5-flash-lite) for high-speed,
    cost-optimized batch ingestion.
    If Gemini API Key is missing or rate-limited/exhausted, falls back to Vertex AI inline bytes.
    """
    model_name = _llm._resolve_model_name(model_name)
    if model_name == "auto":
        model_name = _llm.MODEL_GEMINI_FLASH_LITE

    client, use_vertex_directly = _llm._init_ocr_client()

    if file_path.lower().endswith(_llm.VIDEO_FILE_EXTENSIONS):
        ocr_prompt = """
    You are an expert video transcription and lecture indexing engine.
    Your task is to convert the attached video into clean, readable Markdown
    with precise temporal provenance.

    Rules:
    1. Transcribe all spoken content verbatim, preserving the original language
       and any diacritics. Do not translate or summarize.
    2. Segment the transcript by topic. Prefix EVERY segment with its start
       timestamp in [HH:MM:SS] format (e.g. [00:12:34]).
    3. For each segment add a short Markdown heading describing the topic.
    4. Briefly note relevant visuals (slides, diagrams, code on screen) in
       italics on their own line, with the timestamp they appear at.
    5. Do NOT invent timestamps — only mark boundaries you can ground in the
       audio/visual stream.
    6. Output ONLY the Markdown transcript. No commentary.
    """
    else:
        ocr_prompt = """
    You are an expert OCR and document layout conversion engine.
    Your task is to transcribe the attached document into clean, readable Markdown.

    Rules:
    1. Transcribe the document page-by-page. Preserve ALL linguistic characters EXACTLY as written.
       Arabic text with full vowel diacritics (Harakat: ًٌٍَُِِّْ) MUST be preserved verbatim with NFC Unicode normalisation.
       Never strip diacritics, never reorder characters, never replace Arabic letters with ASCII approximations.
    2. Maintain layout structures, tables, lists, and indentation. Preserve headers, section numbers, and blockquotes.
    3. If there are tables, output them in clean Markdown table formatting.
    4. Do NOT paraphrase, summarize, or truncate any part of the text. Keep all contents.
    5. If a page contains decorative borders, drawings, or calligraphy background containing no text, ignore the background graphic but transcribe all readable textual scripts.
    6. For bilingual side-by-side structures, render them in appropriate layout (such as consecutive paragraphs, or tables if aligned).
    7. Output ONLY the transcribed Markdown. Do not add commentary or explanations about the document.
    """

    if use_vertex_directly:
        logger.info("[OCR Stage 1/Vertex] Running OCR via Vertex AI (inline bytes)...")
        response, actual_model = _llm._run_ocr_vertex(client, file_path, model_name, ocr_prompt)
    else:
        response, actual_model = _llm._run_ocr_with_upload(client, file_path, model_name, ocr_prompt)

    input_toks, output_toks = usage_token_counts(getattr(response, "usage_metadata", None))
    cost = calculate_gemini_cost(actual_model, input_toks, output_toks)

    raw_markdown = response.text or ""
    if not raw_markdown:
        logger.warning("[OCR Stage 1] LLM returned empty/None text. Document may have no extractable content.")

    return {"raw_markdown": raw_markdown, "input_tokens": input_toks, "output_tokens": output_toks, "cost_usd": cost}


def _init_refinement_client() -> Any:
    if os.getenv("K_SERVICE"):
        logger.info("[Refinement Pass 2] Running on GCP Cloud Run. Initializing Vertex AI via ADC.")
        client = _llm.get_vertex_client()
        if client:
            return client

    api_key = settings.GEMINI_API_KEY
    if api_key:
        try:
            return genai.Client(api_key=api_key)
        except Exception as ce:
            logger.warning(f"[Refinement Pass 2] Failed to initialize AI Studio client: {ce}. Trying Vertex.")

    client = _llm.get_vertex_client()
    if not client:
        raise ValueError(_llm.VAL_ERROR_UNAVAILABLE)
    return client


def run_stage2_editorial_refinement(raw_markdown: str, model_name: str = _llm.MODEL_GEMINI_FLASH) -> dict[str, Any]:
    """
    Pass 2 Reasoning Curation Engine. Removes headers, footers, page numbering,
    re-joins sentences, structures metadata YAML Front-matter block, and
    compiles a high-quality SFT Q&A dataset of 3-10 question/answer pairs in JSON.
    """
    model_name = _llm._resolve_model_name(model_name)
    if model_name == "auto":
        model_name = _llm.MODEL_GEMINI_FLASH

    client = _llm._init_refinement_client()

    refinement_prompt = """
    You are a Digital Preservation Librarian and Archival Scholar.
    Review the following raw transcribed Markdown text. Perform the following actions:
    
    1. Strip all redundant headers, footers, page margins, and page numbers from the output text.
    2. Fix sentences or words that were awkwardly split across page margins or lines (e.g. joining split words, restoring hyphenations).
    3. Organize the layout with neat, clean hierarchy headings (#, ##, ###). Ensure list formatting, bold markers, and italic annotations are consistent.
    4. You MUST preserve the author's original meaning, intent, and writing style. Do NOT summarize, rewrite, or alter the original points or text body. You are only converting the knowledge format.
    5. At the very top of your response, output a structured YAML Front-matter block wrapped in `---` lines. The YAML block MUST contain the following keys:
       - `title`: The document title in English. If the original is non-Latin, provide an English transliteration or translation. NEVER output "Unknown" — derive the best English title from the content or filename.
       - `author`: The author or publisher name in English. Transliterate non-Latin names using common English spellings. NEVER output "Unknown" — if unsure, write "Anonymous" or the publisher name.
       - `language`: Primary language of the source text (e.g. "Arabic", "English", "Indonesian", etc.).
       - `document_type`: Type of document (e.g. "Treatise", "Academic Paper", "Book", "Lecture Notes").
       - `subject`: A concise English summary subject or theme (MUST be in English).
       - `semantic_signature`: A 64-character hex-like unique signature based on major concepts in the text.
       - `isbn`: International Standard Book Number (ISBN) if present in the text. If not found, write "".
       - `source_link`: The source URL, QR code reference link, or publisher website link if found in the text. If not found, write "".
       - `translator`: Translator or editor name in English if the document is translated. If not found, write "".
       - `publisher`: The publisher of the document, if available. Write "Unknown" if not found.
       - `publication_year`: The year of publication (4 digits). Write "" if not found.
       - `license_type`: The license or copyright status (e.g., "Public Domain", "Copyrighted", "CC-BY"). Write "Unknown" if not explicitly stated.
       - `doi`: Digital Object Identifier if present. Write "" if not found.
       CRITICAL: Every YAML value MUST be a properly quoted string. Use double quotes around ALL values.
       CRITICAL: NEVER leave title, author, language, document_type, or subject fields as "Unknown" or empty — always make a best-effort inference from the document content. For isbn, source_link, translator, publisher, publication_year, license_type, and doi, use empty strings or "Unknown" as specified if truly not mentioned.
    6. At the very bottom of your response, build an interactive Q&A training dataset based on the knowledge in this text.
       This dataset is for Supervised Fine-Tuning (SFT) or Archival Research.
       It must contain between 3 to 10 question-answer pairs of high complexity.
       IMPORTANT: The questions and answers in this training dataset MUST be written in English by default, regardless of the primary language of the input text.
       Format this dataset in an explicit fenced code block labeled ````json ... ```` containing a JSON list of objects:
       [{"question": "...", "answer": "..."}]

    Input Text:
    """

    # We wrap models call with robust model-fallback chain
    response, actual_model = _llm.execute_generate_content_with_fallback(
        client, model_name, contents=[refinement_prompt, raw_markdown]
    )

    input_toks, output_toks = usage_token_counts(getattr(response, "usage_metadata", None))
    cost = calculate_gemini_cost(actual_model, input_toks, output_toks)

    refined_markdown, yaml_metadata, qa_dataset = _parse_refinement_output(response.text)

    return {
        "refined_markdown": refined_markdown,
        "yaml_metadata": yaml_metadata,
        "qa_dataset": qa_dataset,
        "input_tokens": input_toks,
        "output_tokens": output_toks,
        "cost_usd": cost,
    }


def generate_multimodal_vision_ocr(
    image_bytes: bytes,
    mime_type: str = "image/jpeg",
    prompt: str = "Describe this diagram, schema, or flowchart in detailed structured Markdown.",
) -> str:
    """
    Invokes Gemini 3.6 Flash / Vertex AI Vision to perform Multi-Modal Diagram & Schema OCR.
    Extracts embedded flowcharts, architectural diagrams, tables, and handwritten notes.
    """
    if not image_bytes:
        return ""
    try:
        client, _is_vertex = _llm._init_ocr_client()
        if client:
            part = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)
            response, actual_model = _llm.execute_generate_content_with_fallback(
                client, _llm.MODEL_GEMINI_FLASH, contents=[part, prompt]
            )
            _llm._record_vision_ocr_spend(actual_model, response)
            if response and response.text:
                return response.text.strip()
    except Exception as exc:
        logger.warning("[Vision OCR] Multi-Modal Diagram OCR failed: %s", exc)
    return ""


def _record_vision_ocr_spend(model_used: str, response: Any) -> None:
    """Persist token spend for a vision-OCR call; never breaks the caller."""
    try:
        usage = getattr(response, "usage_metadata", None)
        in_tok, out_tok = usage_token_counts(usage)
        if in_tok <= 0 and out_tok <= 0:
            return
        from extractor.models import MonthlySpendLog

        cost = calculate_gemini_cost(str(model_used or ""), in_tok, out_tok)
        if not MonthlySpendLog.add_cost(datetime.now(UTC), cost, in_tok=in_tok, out_tok=out_tok):
            logger.warning("[Vision OCR] Spend ledger write returned False.")
    except Exception as exc:
        logger.warning("[Vision OCR] Failed to record spend: %s", exc)


def _get_vertex_client():
    client, is_vertex = _llm._init_ocr_client()
    if not is_vertex:
        return None
    return client


def _coerce_optional_number(val: Any, caster: type[int] | type[float]) -> int | float | None:
    if val is None:
        return None
    try:
        return caster(val)
    except TypeError, ValueError:
        return None


def _normalize_anchor_entry(raw_a: Any) -> dict[str, Any] | None:
    if not isinstance(raw_a, dict) or not raw_a.get("quote"):
        return None
    anc = dict(raw_a)
    # Model-supplied anchor_id is untrusted: a fixed value would collide on
    # idx_anchor_id UNIQUE across re-ingests and poison retries (AUD-263).
    # Deterministic IDs are assigned downstream as {source_id}:v{ver}:{idx}.
    anc.pop("anchor_id", None)
    anc["quote"] = str(anc["quote"])
    anc["page_num"] = _llm._coerce_optional_number(anc.get("page_num"), int)
    anc["start_sec"] = _llm._coerce_optional_number(anc.get("start_sec"), float)
    anc["end_sec"] = _llm._coerce_optional_number(anc.get("end_sec"), float)
    return anc


def _parse_anchor_extraction_response(
    response: Any,
    model_name: str,
    doc_slug: str,
    gcs_uri: str,
) -> dict[str, Any]:
    try:
        parsed = json.loads(response.text or "{}")
    except json.JSONDecodeError as exc:
        logger.warning("[VertexURI] Invalid JSON from %s for %s: %s", model_name, doc_slug or gcs_uri, exc)
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    raw_anchors = parsed.get("anchors")
    anchors: list[dict[str, Any]] = []
    if isinstance(raw_anchors, list):
        anchors = [norm for raw_a in raw_anchors if (norm := _llm._normalize_anchor_entry(raw_a)) is not None]
    usage = getattr(response, "usage_metadata", None)
    return {
        "title": str(parsed.get("title") or doc_slug or "Untitled"),
        "anchors": anchors,
        "model_used": model_name,
        "input_tokens": usage_token_counts(usage)[0],
        "output_tokens": usage_token_counts(usage)[1],
    }


def extract_anchors_from_gcs_uri(
    gcs_uri: str,
    mime_type: str = _llm.MIME_PDF,
    *,
    dense_mode: bool = False,
    doc_slug: str = "",
) -> dict[str, Any]:
    """Zero-copy GCS URI extraction returning verbatim anchors with deterministic coordinates."""
    if not str(gcs_uri).startswith("gs://"):
        raise ValueError("gcs_uri must be a valid gs:// URI.")

    client = _llm._get_vertex_client()
    if client is None:
        raise RuntimeError(_llm.VAL_ERROR_UNAVAILABLE)

    model_name = settings.GEMINI_MODEL_PRO if dense_mode else settings.GEMINI_MODEL_LITE
    prompt = (
        "Extract verbatim factual quotes from this asset. For every anchor return JSON: "
        '{"title": str, "anchors": [{"quote": str, "page_num": int|null, '
        '"section_heading": str|null, "start_sec": float|null, "end_sec": float|null, "figure_id": str|null}]}.'
    )
    part = types.Part.from_uri(file_uri=gcs_uri, mime_type=mime_type)
    config_kwargs: dict[str, Any] = {
        "temperature": 0.1,
        "response_mime_type": _llm.APPLICATION_JSON,
    }
    if not dense_mode and "gemini-3" in model_name and hasattr(types, "ThinkingConfig"):
        thinking_val = getattr(types, "ThinkingLevel", None)
        config_kwargs["thinking_config"] = types.ThinkingConfig(
            thinking_level=thinking_val.MINIMAL if thinking_val else "MINIMAL"  # type: ignore[arg-type]
        )

    response = _llm.execute_with_backoff(
        lambda: client.models.generate_content(
            model=model_name,
            contents=[part, prompt],
            config=types.GenerateContentConfig(**config_kwargs),
        )
    )
    return _llm._parse_anchor_extraction_response(response, model_name, doc_slug, gcs_uri)


# HNSW vector indexes in schema.surql are fixed at 768 dimensions; an
# env-overridden embedding model returning any other width would fail every
# vector write, so mismatched output is rejected here and callers degrade to
# BM25-only instead of poisoning the ingest pipeline.
EMBEDDING_DIMENSION = 768


def generate_query_embedding(text: str) -> list[float]:
    """Generate a 768-dim embedding for Strict Librarian HNSW queries and anchor indexing."""
    clean = (text or "").strip()
    if not clean:
        return []
    try:
        resp = _llm.execute_embed_content_with_fallback(
            model_name=os.getenv("GEMINI_EMBEDDING_MODEL", "text-embedding-004"),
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
