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

"""Document-processing LLM stage wrappers split out of ``llm_stages``.

Holds the multimodal OCR (stage 1) and editorial-refinement (stage 2)
pipelines plus the shared OCR Vertex client accessor. Provider fallback
execution and mime helpers are reached through ``llm_stages`` module-
attribute access so ``mock.patch("extractor.llm.llm_stages.<name>")``
targets keep intercepting calls at runtime.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any, NamedTuple

from django.conf import settings
from google import genai
from google.genai import types

from extractor.documents.file_ingest import VIDEO_FILE_EXTENSIONS
from extractor.llm import llm_gateway as _llm
from extractor.llm.llm_pricing import calculate_gemini_cost, usage_token_counts
from extractor.llm.llm_response_parsing import parse_refinement_output
from extractor.llm.llm_results import GenerateContentOutcome, OcrResult, RefinementResult
from extractor.llm.llm_transport import AbnormalFinishError

logger = logging.getLogger(__name__)

_OCR_VIDEO_PROMPT = """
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

_OCR_DOCUMENT_PROMPT = """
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

_REFINEMENT_PROMPT = """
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


class LlmClientHandle(NamedTuple):
    """Bootstrapped stage client: the genai client plus whether it is Vertex-backed.

    ``is_vertex`` selects the Files-API upload path versus direct
    ``generate_content`` routing in the OCR stage.
    """

    client: Any
    is_vertex: bool


def _init_llm_client(stage_label: str) -> LlmClientHandle:
    """Bootstrap the stage LLM client: Vertex ADC on Cloud Run, else AI Studio key, else Vertex."""
    if os.getenv("K_SERVICE"):
        logger.info("[%s] Running on GCP Cloud Run. Initializing Vertex AI via ADC.", stage_label)
        client = _llm.get_vertex_client()
        if client:
            return LlmClientHandle(client, True)

    api_key = settings.GEMINI_API_KEY
    if api_key:
        try:
            return LlmClientHandle(genai.Client(api_key=api_key), False)
        except Exception as ce:
            logger.warning("[%s] Failed to initialize AI Studio client: %s. Trying Vertex.", stage_label, ce)

    client = _llm.get_vertex_client()
    if not client:
        raise ValueError(_llm.VAL_ERROR_UNAVAILABLE)
    return LlmClientHandle(client, True)


def init_ocr_client_handle() -> LlmClientHandle:
    """Return the OCR stage client handle; ``is_vertex`` gates the Files-API path."""
    return _init_llm_client("OCR Stage 1")


def run_ocr_vertex(client: Any, file_path: str, model_name: str, ocr_prompt: str) -> GenerateContentOutcome:
    from extractor.llm import llm_stages

    mime_type = llm_stages.get_mime_type(file_path)

    with open(file_path, "rb") as f:
        file_bytes = f.read()

    contents = [types.Part.from_bytes(data=file_bytes, mime_type=mime_type), ocr_prompt]
    return llm_stages.execute_generate_content_with_fallback(
        client, model_name, contents=contents, file_path_for_vertex=file_path, flex_first=True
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


def _run_ocr_with_upload(client: Any, file_path: str, model_name: str, ocr_prompt: str) -> GenerateContentOutcome:
    """Uploads the file to Gemini Files API and runs OCR, with Vertex AI fallback on rate limits."""
    from extractor.llm import llm_stages

    file_ref = None
    try:
        logger.info("[OCR Stage 1] Uploading %s to Gemini Files API...", os.path.basename(file_path))
        file_ref = client.files.upload(file=file_path, config={"mime_type": llm_stages.get_mime_type(file_path)})

        # Poll file processing status
        logger.info("[OCR Stage 1] Polling processing state for %s...", file_ref.name)
        file_ref = _poll_gemini_file(client, file_ref, file_path)

        logger.info("[OCR Stage 1] File ready. Processing with %s...", model_name)

        return llm_stages.execute_generate_content_with_fallback(
            client, model_name, contents=[file_ref, ocr_prompt], file_path_for_vertex=file_path
        )
    except AbnormalFinishError:
        # Input-shaped rejections reproduce at the same model/config on every
        # backend — the Vertex hop would rebill the same doomed generation
        # (CodeRabbit round-1 on #577). The finally leg still reclaims the
        # uploaded file reference.
        raise
    except Exception as e:
        logger.warning(
            "[OCR Stage 1] AI Studio file upload or generation failed: %s. Attempting Vertex AI direct fallback...",
            e,
        )
        try:
            vertex_client = _llm.get_vertex_client()
            if vertex_client:
                return run_ocr_vertex(vertex_client, file_path, model_name, ocr_prompt)
        except AbnormalFinishError:
            # The fallback's own rejection is the terminal signal, not the
            # upload failure that opened the fallback: re-raising the original
            # error here would strip the billed-usage carriage and misclassify
            # an input-deterministic rejection as a transient upload failure
            # (CodeRabbit round-2 on #577).
            raise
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


def run_stage1_multimodal_ocr(file_path: str, model_name: str = _llm.MODEL_GEMINI_FLASH_LITE) -> OcrResult:
    """
    Pass 1 Multimodal OCR. Uploads the target PDF/Image using Gemini Files API
    to handle heavy payloads (up to 170+ pages) without timeouts or memory crashes,
    runs structure-aware optical character recognition, and monitors execution.
    Defaults to _llm.MODEL_GEMINI_FLASH_LITE for high-speed,
    cost-optimized batch ingestion.
    If Gemini API Key is missing or rate-limited/exhausted, falls back to Vertex AI inline bytes.
    """
    model_name = _llm.resolve_model_name(model_name)
    if model_name == "auto":
        model_name = _llm.MODEL_GEMINI_FLASH_LITE

    client, use_vertex_directly = init_ocr_client_handle()

    ocr_prompt = _OCR_VIDEO_PROMPT if file_path.lower().endswith(VIDEO_FILE_EXTENSIONS) else _OCR_DOCUMENT_PROMPT

    if use_vertex_directly:
        logger.info("[OCR Stage 1/Vertex] Running OCR via Vertex AI (inline bytes)...")
        response, actual_model = run_ocr_vertex(client, file_path, model_name, ocr_prompt)
    else:
        response, actual_model = _run_ocr_with_upload(client, file_path, model_name, ocr_prompt)

    input_toks, output_toks = usage_token_counts(getattr(response, "usage_metadata", None))
    cost = calculate_gemini_cost(
        actual_model, input_toks, output_toks, served_flex=_llm.usage_traffic_type(response) == _llm.TRAFFIC_TYPE_FLEX
    )

    raw_markdown = response.text or ""
    if not raw_markdown:
        logger.warning("[OCR Stage 1] LLM returned empty/None text. Document may have no extractable content.")

    return OcrResult(raw_markdown=raw_markdown, input_tokens=input_toks, output_tokens=output_toks, cost_usd=cost)


def init_refinement_client() -> Any:
    """Return the raw genai client for the refinement stage (Vertex flag unused)."""
    return _init_llm_client("Refinement Pass 2").client


def run_stage2_editorial_refinement(
    raw_markdown: str, model_name: str = _llm.MODEL_GEMINI_FLASH, *, flex_first: bool = True
) -> RefinementResult:
    """
    Pass 2 Reasoning Curation Engine. Removes headers, footers, page numbering,
    re-joins sentences, structures metadata YAML Front-matter block, and
    compiles a high-quality SFT Q&A dataset of 3-10 question/answer pairs in JSON.
    ``flex_first`` is per-call because the chunk loop adapts it: once serving
    degrades slow enough to threaten the whole-delivery deadline, remaining
    chunks stop probing the minutes-scale tier.
    """
    from extractor.llm import llm_stages

    model_name = _llm.resolve_model_name(model_name)
    if model_name == "auto":
        model_name = _llm.MODEL_GEMINI_FLASH

    client = llm_stages.init_refinement_client()

    response, actual_model = llm_stages.execute_generate_content_with_fallback(
        client, model_name, contents=[_REFINEMENT_PROMPT, raw_markdown], flex_first=flex_first
    )

    input_toks, output_toks = usage_token_counts(getattr(response, "usage_metadata", None))
    cost = calculate_gemini_cost(
        actual_model, input_toks, output_toks, served_flex=_llm.usage_traffic_type(response) == _llm.TRAFFIC_TYPE_FLEX
    )

    refined_markdown, yaml_metadata, qa_dataset = parse_refinement_output(response.text)

    return RefinementResult(
        refined_markdown=refined_markdown,
        yaml_metadata=yaml_metadata,
        qa_dataset=qa_dataset,
        input_tokens=input_toks,
        output_tokens=output_toks,
        cost_usd=cost,
    )


def get_ocr_vertex_client() -> Any | None:
    """Return the Vertex-backed OCR client, or None for non-Vertex OCR backends."""
    handle = init_ocr_client_handle()
    if not handle.is_vertex:
        return None
    return handle.client
