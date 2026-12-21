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

"""Named result contracts for LLM provider stage calls.

Provider functions return these TypedDicts instead of ``dict[str, Any]`` so
key presence and value types are checked at the boundary. The document
pipeline translates them into the stage-level NamedTuples in
``extractor.tasks.stage_results`` (which carry pipeline-only fields like
``doc_type``/``page_count`` that providers do not produce).

Layering rule: TypedDicts model provider/JSON-shaped payloads constructed as
dicts at the transport boundary; NamedTuples model task-layer named results
consumed by attribute. Provider results stay dict-shaped because they mirror
the wire payload; the task layer promotes them to attribute access once.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, NamedTuple, TypedDict


class GenerateContentOutcome(NamedTuple):
    """Result of a ``generate_content`` cascade: provider response plus the model that produced it."""

    response: Any
    model_used: str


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
    # True only when usage metadata reported the flex tier actually served the
    # call — spend accounting halves rates on this signal alone, never on the
    # request shape, because downgraded flex bills standard.
    served_flex: bool


class StreamUsageSink(TypedDict, total=False):
    """Mutable sink threaded through streaming provider calls.

    ``usage`` carries the latest provider-reported usage metadata observed on a
    stream chunk; ``truncated`` is set when the stream ends before the provider
    signals completion.
    """

    usage: Any
    truncated: bool
    # Real provider spend observed on failover-abandoned legs: a leg that
    # streams zero text still consumes input tokens, and the next leg's
    # usage capture overwrites the sink — without the carry that spend
    # would never reach the monthly budget ledger.
    carry_input_tokens: int
    carry_output_tokens: int
