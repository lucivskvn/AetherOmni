"""Named result contracts for LLM provider stage calls.

Provider functions return these TypedDicts instead of ``dict[str, Any]`` so
key presence and value types are checked at the boundary. The document
pipeline translates them into the stage-level NamedTuples in
``extractor.tasks.stage_results`` (which carry pipeline-only fields like
``doc_type``/``page_count`` that providers do not produce).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, TypedDict


class OcrResult(TypedDict):
    """Stage-1 multimodal OCR provider output."""

    raw_markdown: str
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal


class RefinementResult(TypedDict):
    """Stage-2 editorial refinement provider output."""

    refined_markdown: str
    yaml_metadata: str
    qa_dataset: list[Any]
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal


class AnchorResult(TypedDict):
    """GCS-URI anchor extraction provider output."""

    title: str
    anchors: list[dict[str, Any]]
    model_used: str
    input_tokens: int
    output_tokens: int
