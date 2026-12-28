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

"""KORDA SurrealDB Provenance Crystal Synthesis Adapter

Lane 1 crystal functions split out of ``surreal_db.py``: crystal
creation with atomic grounded_in edge replacement, owner-scoped listing,
and anchor enrichment for synthesis review.
Infrastructure (``run``, result helpers, offline ``offline_korda_*``
stores) is resolved through ``extractor.surreal_db`` at call time to
preserve mock.patch semantics.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from extractor.document_record import CrystalRecord
from extractor.provenance_state import (
    ANCHOR_STATUS_ACTIVE,
    CRYSTAL_STATUS_ARCHIVED,
    CRYSTAL_STATUS_DRAFT,
    CRYSTAL_STATUS_VERIFIED,
    CrystalStatus,
)
from extractor.surreal import surreal_offline_store
from extractor.surreal.surreal_offline_store import is_offline


@dataclass(frozen=True)
class CrystalGrounding:
    """Payload for create_crystal_with_provenance: crystal fields plus anchor grounding."""

    crystal_id: str
    owner_id: str
    doc_slug: str
    title: str
    summary: str
    anchor_ids: list[str]
    status: CrystalStatus = CRYSTAL_STATUS_VERIFIED
    tags: list[str] | None = None


def _create_crystal_offline(
    crystal: CrystalGrounding, dedup_aids: list[str], safe_status: CrystalStatus
) -> CrystalRecord:
    crystal_id = crystal.crystal_id
    owner_id = crystal.owner_id
    existing_crystal = surreal_offline_store.offline_korda_crystals.get(crystal_id)
    if existing_crystal is not None and existing_crystal.get("owner_id") != str(owner_id):
        # ValueError is the permanent-failure vocabulary shared with the
        # online THROW path (see permanent_owner_mismatch).
        raise ValueError("Crystal record belongs to a different owner.")
    owned_any_status = [
        aid
        for aid in dedup_aids
        if surreal_offline_store.offline_korda_anchors.get(aid, {}).get("owner_id") == str(owner_id)
    ]
    owned_aids = [
        aid
        for aid in owned_any_status
        if surreal_offline_store.offline_korda_anchors.get(aid, {}).get("status", ANCHOR_STATUS_ACTIVE)
        == ANCHOR_STATUS_ACTIVE
    ]
    # Parity with the live rule: verified requires COMPLETE active grounding —
    # at least one active owned citation AND every owned citation still active.
    # Owned-but-superseded citations downgrade to draft even when other active
    # anchors remain; foreign anchors are silently excluded in both legs.
    complete_active_grounding = bool(owned_aids) and len(owned_aids) >= len(owned_any_status)
    effective_status = (
        safe_status if (safe_status != CRYSTAL_STATUS_VERIFIED or complete_active_grounding) else CRYSTAL_STATUS_DRAFT
    )
    rec: CrystalRecord = {
        "crystal_id": crystal_id,
        "owner_id": str(owner_id),
        "doc_slug": crystal.doc_slug,
        "title": crystal.title,
        "summary": crystal.summary,
        "status": effective_status,
        "tags": list(crystal.tags or []),
        "anchor_ids": owned_aids,
        # The live UPSERT writes updated_at on every mutation; the offline
        # record must carry it or the recency-ordered list leg below has
        # nothing to sort on (round-16 HARNES-H5b).
        "updated_at": datetime.now(UTC),
    }
    surreal_offline_store.offline_korda_crystals[crystal_id] = rec
    return rec


def _crystal_record_from_live_result(last: Any, dedup_aids: list[str], crystal_id: str) -> CrystalRecord:
    if isinstance(last, dict) and isinstance(last.get("crystal"), dict):
        record = cast(CrystalRecord, dict(last["crystal"]))
        owned = {str(a) for a in (last.get("anchor_ids") or []) if a}
        record["anchor_ids"] = [aid for aid in dedup_aids if aid in owned]
        return record
    if isinstance(last, dict):
        return cast(CrystalRecord, last)
    raise RuntimeError(f"Failed to persist crystal {crystal_id}")


def create_crystal_with_provenance(crystal: CrystalGrounding) -> CrystalRecord:
    """Create a crystal record and RELATE grounded_in edges to owner-verified supporting anchors."""
    from extractor import surreal_db

    crystal_id = crystal.crystal_id
    owner_id = crystal.owner_id
    doc_slug = crystal.doc_slug
    title = crystal.title
    summary = crystal.summary
    anchor_ids = crystal.anchor_ids
    status = crystal.status
    tags = crystal.tags
    dedup_aids = list(dict.fromkeys(str(a) for a in (anchor_ids or []) if a))
    safe_status = (
        status
        if status in {CRYSTAL_STATUS_DRAFT, CRYSTAL_STATUS_VERIFIED, CRYSTAL_STATUS_ARCHIVED}
        else CRYSTAL_STATUS_DRAFT
    )
    if is_offline():
        return _create_crystal_offline(crystal, dedup_aids, safe_status)
    sql = """
    BEGIN TRANSACTION;
    // Only active anchors may ground a crystal — superseded-version anchors
    // must not validate new verified crystals (AUD-327).
    LET $owned_anchors = (SELECT VALUE anchor_id FROM anchor WHERE owner_id = $owner_id AND status = $anchor_status_active AND anchor_id INSIDE $anchor_ids);
    // Verified means completely grounded as cited: an owned citation that has
    // gone superseded is stale evidence and must not wear the verified label.
    // Foreign anchors are ownership-filtered silently (the long-standing
    // contract) and do not count toward completeness; anchorless verification
    // remains meaningless.
    LET $owned_any_status = (SELECT VALUE anchor_id FROM anchor WHERE owner_id = $owner_id AND anchor_id INSIDE $anchor_ids);
    LET $effective_status = IF $status == $crystal_status_verified AND (array::len($owned_anchors) == 0 OR array::len($owned_anchors) < array::len($owned_any_status)) THEN $crystal_status_draft ELSE $status END;
    LET $c = type::record("crystal", $crystal_id);
    LET $existing_crystal = (SELECT * FROM $c)[0];
    IF $existing_crystal != NONE AND $existing_crystal.owner_id != $owner_id {
        THROW "Crystal record belongs to a different owner.";
    };
    LET $created = (UPSERT $c MERGE {
        crystal_id: $crystal_id,
        owner_id: $owner_id,
        doc_slug: $doc_slug,
        title: $title,
        summary: $summary,
        status: $effective_status,
        tags: $tags,
        updated_at: time::now()
    });
    // Write-skew closure against document deletion: the deletion cascade
    // supersedes this lineage's source rows inside its transaction. Crystal
    // creation otherwise writes disjoint records (new crystal + edges), so
    // snapshot isolation cannot reject the pair — a crystal could commit
    // verified on a snapshot of anchors the deletion has since superseded.
    // Touch-writing the grounding sources forces the write-write conflict:
    // whichever transaction commits second sees the correct anchor states.
    LET $grounding_sources = array::distinct((SELECT VALUE source_id FROM anchor WHERE owner_id = $owner_id AND anchor_id INSIDE $owned_anchors));
    UPDATE source SET updated_at = time::now() WHERE source_id INSIDE $grounding_sources AND owner_id = $owner_id;
    // Replace grounding edges on re-synthesis: UPSERT updates the crystal but
    // stale grounded_in edges would otherwise accumulate and keep superseded
    // anchors reachable (AUD-368).
    DELETE grounded_in WHERE in = $c;
    FOR $aid IN $owned_anchors {
        LET $a = type::record("anchor", $aid);
        RELATE $c->grounded_in->$a;
    };
    RETURN { crystal: $created[0], anchor_ids: $owned_anchors };
    COMMIT TRANSACTION;
    """
    # execute_write_transaction is mandatory here, not optional: the touch-write
    # on grounding source rows deliberately manufactures write-write conflicts
    # against the deletion cascade (and concurrent syntheses/anchor batches
    # citing the same sources) — the conflict is the detection mechanism, and
    # without retry the detected loser always 503s despite the write being
    # fully idempotent (content-derived id + convergent UPSERT).
    with surreal_db.permanent_owner_mismatch("Crystal record belongs to a different owner."):
        res = surreal_db.execute_write_transaction(
            sql,
            {
                "crystal_id": crystal_id,
                "owner_id": str(owner_id),
                "doc_slug": doc_slug,
                "title": title,
                "summary": summary,
                "status": safe_status,
                "tags": list(tags or []),
                "anchor_ids": dedup_aids,
                "anchor_status_active": ANCHOR_STATUS_ACTIVE,
                "crystal_status_verified": CRYSTAL_STATUS_VERIFIED,
                "crystal_status_draft": CRYSTAL_STATUS_DRAFT,
            },
        )
    return _crystal_record_from_live_result(surreal_db.last_non_null_result(res), dedup_aids, crystal_id)


def list_crystals_for_user(
    owner_id: str,
    *,
    doc_slug: str | None = None,
    status: CrystalStatus = CRYSTAL_STATUS_VERIFIED,
    limit: int = 100,
    crystal_ids: list[str] | None = None,
) -> list[CrystalRecord]:
    """Fetch user-owned crystals along with their grounded anchor_ids.

    ``crystal_ids`` targets an explicit id set instead of the recency window:
    the top-N scan + intersect pattern dropped valid selected crystals that
    aged past the window, producing false empty-selection failures.
    """
    from extractor import surreal_db

    k_limit = max(1, min(int(limit), 500))
    id_set = [str(c) for c in crystal_ids if c] if crystal_ids else None
    if is_offline():
        rows = [
            c
            for c in surreal_offline_store.offline_korda_crystals.values()
            if c.get("owner_id") == str(owner_id)
            and c.get("status") == status
            and (not doc_slug or c.get("doc_slug") == doc_slug)
            and (id_set is None or str(c.get("crystal_id") or "") in id_set)
        ]
        # Recency parity with the live ORDER BY updated_at DESC — rows whose
        # legacy records predate the stamp sort last rather than crashing.
        rows.sort(key=lambda c: c.get("updated_at") or datetime.min.replace(tzinfo=UTC), reverse=True)
        return rows[:k_limit]
    params: dict[str, Any] = {
        "owner_id": str(owner_id),
        "status": status,
        "limit": k_limit,
    }
    slug_clause = ""
    if doc_slug:
        slug_clause = " AND doc_slug = $doc_slug"
        params["doc_slug"] = doc_slug
    ids_clause = ""
    if id_set is not None:
        ids_clause = " AND crystal_id INSIDE $crystal_ids"
        params["crystal_ids"] = id_set
    sql = (
        f"SELECT *, ->grounded_in->anchor.anchor_id AS anchor_ids "  # nosec B608 # noqa: S608 -- static clause
        f"FROM crystal WHERE owner_id = $owner_id AND status = $status{slug_clause}{ids_clause} "
        "ORDER BY updated_at DESC LIMIT $limit;"
    )
    return cast(list[CrystalRecord], surreal_db.first_result(surreal_db.run(sql, params)))


def list_crystals_with_anchors(
    owner_id: str,
    *,
    doc_slug: str | None = None,
    status: CrystalStatus = CRYSTAL_STATUS_VERIFIED,
    limit: int = 100,
) -> list[CrystalRecord]:
    """Fetch user crystals with grounded ``anchors`` records attached in one read.

    Returns copies so offline-store rows are never mutated by callers, and keeps
    the anchor-id collection, batch fetch, and map-back join inside the store
    boundary.
    """
    from extractor.surreal.surreal_exam import get_anchors_by_ids

    crystals = list_crystals_for_user(owner_id, doc_slug=doc_slug, status=status, limit=limit)
    anchor_ids = list({aid for c in crystals for aid in (c.get("anchor_ids") or []) if aid})
    anchors_by_id = get_anchors_by_ids(owner_id, anchor_ids)
    result: list[CrystalRecord] = []
    for crystal in crystals:
        enriched = cast(CrystalRecord, dict(crystal))
        joined = [anchors_by_id[aid] for aid in (enriched.get("anchor_ids") or []) if aid in anchors_by_id]
        # Superseded anchors are excluded from the evidence join: exporting
        # them as "Verbatim Evidence" presents outdated quotes as current
        # ground truth. The count lets consumers surface the staleness instead.
        active = [a for a in joined if a.get("status", ANCHOR_STATUS_ACTIVE) == ANCHOR_STATUS_ACTIVE]
        enriched["anchors"] = active
        enriched["superseded_anchor_count"] = len(joined) - len(active)
        result.append(enriched)
    return result
