"""Named result contracts for pipeline stage boundaries.

Stage functions previously returned anonymous positional tuples; these
NamedTuples keep tuple unpacking/indexing compatibility while giving each
field a name so consumers stop depending on positional order.
"""

from __future__ import annotations

from decimal import Decimal
from typing import NamedTuple


class Stage1Result(NamedTuple):
    """Stage 1 acquisition output: markdown plus detected metadata and spend."""

    raw_markdown: str
    doc_type: str
    page_count: int
    cost_usd: Decimal
    input_tokens: int
    output_tokens: int


class Stage2Result(NamedTuple):
    """Stage 2 editorial refinement output."""

    refined_markdown: str
    yaml_metadata: str
    qa_dataset: list
    cost_usd: float
    input_tokens: int
    output_tokens: int
