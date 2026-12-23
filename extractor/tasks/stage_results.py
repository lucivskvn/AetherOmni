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

"""Named result contracts for pipeline stage boundaries.

Stage functions previously returned anonymous positional tuples; these
NamedTuples keep tuple unpacking/indexing compatibility while giving each
field a name so consumers stop depending on positional order.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, NamedTuple


class Stage1Result(NamedTuple):
    """Stage 1 acquisition output: markdown plus detected metadata and spend."""

    raw_markdown: str
    doc_type: str
    page_count: int
    cost_usd: Decimal
    input_tokens: int
    output_tokens: int
    # Portion of cost_usd already committed to the document row by the
    # production-time flush (spend commits before its result becomes
    # cacheable — audit round 9 review on #577). The offline boundary
    # increments, so it must add only the unflushed remainder; the live
    # boundary writes preread+total absolutely and needs no adjustment.
    flushed_cost_usd: Decimal = Decimal("0.0")


class Stage2Result(NamedTuple):
    """Stage 2 editorial refinement output."""

    refined_markdown: str
    yaml_metadata: str
    qa_dataset: list[Any]
    cost_usd: Decimal
    input_tokens: int
    output_tokens: int
    # False when a budget/liveness halt or per-chunk failure left raw-filled
    # chunks in the output. Cached refinements are complete by construction
    # (partial results are never cached), so the default is correct there.
    all_refined: bool = True
    # Portion of cost_usd already flushed to the document row mid-loop (the
    # per-chunk incremental commit that keeps in-flight spend visible to the
    # monthly budget gate). The boundary persist must add only the unflushed
    # remainder or the flushed chunks double-count.
    flushed_cost_usd: Decimal = Decimal("0.0")
