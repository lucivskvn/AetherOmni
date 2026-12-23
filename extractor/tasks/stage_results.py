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
    # monthly budget gate). Retained for orphaned-spend observability; the
    # boundary write no longer depends on it when the baseline is known
    # (round-3 redesign — see baseline_cost_usd).
    flushed_cost_usd: Decimal = Decimal("0.0")
    # Committed-cost baseline read at stage start, before any flush could
    # commit. When present, the boundary write is ABSOLUTE (baseline + stage
    # total) — the self-healing pattern stage 1 already uses: every interim
    # flush increment is part of the stage total, so writing the total
    # over the baseline makes flush verdicts irrelevant to correctness and
    # closes the ambiguous-commit double-count class by construction
    # (CodeRabbit round-3 on #577). None when the baseline read failed —
    # incremental flushing is disabled in that case, so the legacy
    # fresh-read increment remains exactly correct.
    baseline_cost_usd: Decimal | None = None
