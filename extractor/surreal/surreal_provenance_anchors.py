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

"""KORDA SurrealDB Provenance Anchor Persistence & Search Adapter

Lane 1 anchor functions split out of ``surreal_db.py``: anchor
payload construction, batched anchor persistence with provenance edges,
offline mirrors, and hybrid (BM25 + HNSW RRF) anchor search.
Infrastructure (``run``, result helpers, offline ``offline_korda_*``
stores) is resolved through ``extractor.surreal_db`` at call time to
preserve mock.patch semantics.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, cast

from extractor.document_record import AnchorRecord
from extractor.provenance_state import (
    ANCHOR_EMBEDDING_PENDING_KEY,
    ANCHOR_STATUS_ACTIVE,
    ANCHOR_STATUS_SUPERSEDED,
    CRYSTAL_STATUS_DRAFT,
    CRYSTAL_STATUS_VERIFIED,
    EMBEDDING_DIMENSION,
    GCS_STATUS_ACTIVE,
)
from extractor.surreal import surreal_offline_store
from extractor.surreal.surreal_embedding_identity import EMBEDDING_MODEL_FIELD, current_embedding_model
from extractor.surreal.surreal_offline_store import is_offline
from extractor.surreal.surreal_provenance_sources import _source_version_key

logger = logging.getLogger(__name__)

_ANCHOR_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")


@dataclass(frozen=True)
class AnchorBatchWrite:
    """Payload for create_anchors_with_provenance: one anchor batch plus its provenance scope.

    Groups the same owner/doc_slug/version identity fields SourceUpsert carries
    so the provenance persistence family is uniformly object-in.
    """

    source_id: str
    doc_slug: str
    owner_id: str
    anchors: list[dict[str, Any]]
    version: int = 1


def _resolve_anchor_id(source_id: str, ver: int, idx: int, raw: Any, seen_ids: set[str]) -> str:
    """Return a globally unique, record-id-safe anchor id for this batch slot.

    anchor_id doubles as the SurrealDB record id and the lookup key used by
    crystals/exam items. Model-supplied ids are namespaced under this source;
    anything unsafe or duplicated within the batch falls back to the
    deterministic default.
    """
    raw_aid = str(raw or "").strip()[:200]
    if raw_aid and not raw_aid.startswith(f"{source_id}:"):
        raw_aid = f"{source_id}:{raw_aid}"
    aid = raw_aid if raw_aid and _ANCHOR_ID_SAFE_RE.fullmatch(raw_aid) else ""
    if not aid or aid in seen_ids:
        aid = f"{source_id}:v{ver}:{idx}"
    seen_ids.add(aid)
    return aid


def _build_anchor_payloads(source_id: str, ver: int, anchors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    payload_anchors = []
    seen_ids: set[str] = set()
    for idx, anc in enumerate(anchors):
        item: dict[str, Any] = {
            "anchor_id": _resolve_anchor_id(source_id, ver, idx, anc.get("anchor_id"), seen_ids),
            "quote": str(anc.get("quote") or ""),
        }
        for opt_key in ("page_num", "section_heading", "start_sec", "end_sec", "figure_id", "embedding"):
            if anc.get(opt_key) is not None:
                item[opt_key] = anc[opt_key]
        if item.get("embedding") is not None:
            # Stamp the producing model unless the payload carries an explicit one
            # (mirrors the chunks write funnel): strict retrieval never serves
            # vectors across model generations, and the backfill sweep's
            # cross-model adoption keys on this stamp. The UPSERT MERGE must
            # persist this field — dropping it stamps the row "" so the strict
            # HNSW filter never serves the fresh vector and the adoption sweep
            # clears it for re-embed, wasting the inline spend every pass.
            item.setdefault(EMBEDDING_MODEL_FIELD, current_embedding_model())
        if anc.get(ANCHOR_EMBEDDING_PENDING_KEY) is True:
            item[ANCHOR_EMBEDDING_PENDING_KEY] = True
        payload_anchors.append(item)
    return payload_anchors


def _offline_slug_current_version(owner_id: str, doc_slug: str) -> int:
    return max(
        (
            int(src.get("version") or 1)
            for src in surreal_offline_store.offline_korda_sources.values()
            if src.get("owner_id") == str(owner_id) and src.get("doc_slug") == doc_slug
        ),
        default=0,
    )


def _offline_max_anchor_version(owner_id: str, doc_slug: str) -> int:
    return max(
        (
            int(anchor.get("version") or 1)
            for anchor in surreal_offline_store.offline_korda_anchors.values()
            if anchor.get("owner_id") == str(owner_id) and anchor.get("doc_slug") == doc_slug
        ),
        default=0,
    )


def _offline_supersede_prior_anchors(owner_id: str, doc_slug: str, ver: int) -> set[str]:
    superseded_ids: set[str] = set()
    for existing_anc in surreal_offline_store.offline_korda_anchors.values():
        if (
            existing_anc.get("owner_id") == str(owner_id)
            and existing_anc.get("doc_slug") == doc_slug
            and int(existing_anc.get("version") or 1) < ver
            and existing_anc.get("status") == ANCHOR_STATUS_ACTIVE
        ):
            existing_anc["status"] = ANCHOR_STATUS_SUPERSEDED
            superseded_ids.add(str(existing_anc.get("anchor_id") or ""))
    return superseded_ids


def _offline_downgrade_crystals_citing(owner_id: str, superseded_ids: set[str]) -> None:
    """Mirror the live downgrade exactly: verified status is bound to the
    extraction the crystal grounded on, so a citation entering the superseded
    set drops the crystal to draft even when its anchor id is about to be
    re-written active by the new batch — the evaluation must observe the
    post-supersession state before those rewrites land.
    """
    if not superseded_ids:
        return
    for crystal in surreal_offline_store.offline_korda_crystals.values():
        if crystal.get("owner_id") != str(owner_id) or crystal.get("status") != CRYSTAL_STATUS_VERIFIED:
            continue
        if any(str(aid) in superseded_ids for aid in (crystal.get("anchor_ids") or [])):
            crystal["status"] = CRYSTAL_STATUS_DRAFT


def _apply_offline_vector_state(item: dict[str, Any], prior: dict[str, Any], merged: dict[str, Any]) -> None:
    """Resolve embedding/embedding_pending for an offline anchor write.

    Parity with the live MERGE: a flagless replay converges onto the stored
    vector state instead of wiping it, and a vectorless anchor is never left
    unmarked — the sweep can only heal pending=true rows. Preservation is
    quote-conditional: positional anchor ids can map to different quotes
    across overlapping equal-generation deliveries, and keeping the earlier
    quote's vector under the later quote's text manufactures a misaligned
    embedding invisible to the backfill (which selects embedding = NONE).
    """
    quote_matches_prior = bool(prior) and prior.get("quote") == item.get("quote")
    if item.get("embedding") is None and quote_matches_prior and prior.get("embedding") is not None:
        merged["embedding"] = prior["embedding"]
        if prior.get(EMBEDDING_MODEL_FIELD):
            merged[EMBEDDING_MODEL_FIELD] = prior[EMBEDDING_MODEL_FIELD]
    elif item.get("embedding") is None:
        # Mismatched or absent prior quote: the stored vector (if the **item
        # spread carried one forward) does not describe this quote — drop it
        # so the row is visible to the backfill sweep.
        merged["embedding"] = None
        merged[EMBEDDING_MODEL_FIELD] = ""
    if item.get("embedding") is not None:
        merged[ANCHOR_EMBEDDING_PENDING_KEY] = False
    elif item.get(ANCHOR_EMBEDDING_PENDING_KEY) is True:
        merged[ANCHOR_EMBEDDING_PENDING_KEY] = True
    elif merged.get("embedding") is not None:
        merged[ANCHOR_EMBEDDING_PENDING_KEY] = False
    else:
        merged[ANCHOR_EMBEDDING_PENDING_KEY] = True


def _persist_offline_anchors(
    source_id: str, doc_slug: str, owner_id: str, ver: int, payload_anchors: list[dict[str, Any]]
) -> int:
    source_rec = surreal_offline_store.offline_korda_sources.get(source_id)
    slug_current = _offline_slug_current_version(owner_id, doc_slug)
    max_existing = _offline_max_anchor_version(owner_id, doc_slug)
    # Status gates parity with the live path: a deletion tombstone holds its
    # version, so version-matching alone would let a redelivered batch write
    # active anchors over the tombstone.
    stale_or_superseded = (
        source_rec is None
        or int(source_rec.get("version") or 1) != ver
        or source_rec.get("status", ANCHOR_STATUS_ACTIVE) != ANCHOR_STATUS_ACTIVE
        # Purge-tombstone parity with the live gate: preserve pre-purge anchors
        # but never write new active evidence over a purged row. Missing key
        # reads as active — pre-schema/fixture rows may honestly lack it.
        or (source_rec.get("gcs_status") or "active") != "active"
        or ver != slug_current
        or ver < max_existing
    )
    if stale_or_superseded:
        return 0
    if ver > 1:
        superseded_ids = _offline_supersede_prior_anchors(owner_id, doc_slug, ver)
        _offline_downgrade_crystals_citing(owner_id, superseded_ids)
    for item in payload_anchors:
        prior: dict[str, Any] = dict(surreal_offline_store.offline_korda_anchors.get(item["anchor_id"]) or {})
        merged: dict[str, Any] = {
            **item,
            "source_id": source_id,
            "doc_slug": doc_slug,
            "owner_id": str(owner_id),
            "version": ver,
            "status": ANCHOR_STATUS_ACTIVE,
        }
        _apply_offline_vector_state(item, prior, merged)
        surreal_offline_store.offline_korda_anchors[item["anchor_id"]] = cast(AnchorRecord, merged)
    return len(payload_anchors)


def anchors_exist_for_version(source_id: str, version: int) -> bool:
    """True when any anchor row already exists for ``source_id`` at ``version``.

    Existence is a completion witness, not a statistical guess: the batch write
    is a single transaction, so even one row at the version implies the whole
    batch committed. Powers the equal-generation replay short-circuit — without
    it, a redelivered Eventarc event whose original delivery completed but
    whose ack was lost re-runs the paid extraction end to end.
    """
    from extractor import surreal_db

    ver = max(1, int(version))
    if is_offline():
        return any(
            str(anc.get("source_id") or "") == source_id and int(anc.get("version") or 0) == ver
            for anc in surreal_offline_store.offline_korda_anchors.values()
        )
    rows = surreal_db.first_result(
        surreal_db.run(
            "SELECT VALUE anchor_id FROM anchor WHERE source_id = $source_id AND version = $version LIMIT 1;",
            {"source_id": source_id, "version": ver},
        )
    )
    return bool(rows)


def create_anchors_with_provenance(batch: AnchorBatchWrite) -> int:
    """Persist verbatim anchors and RELATE anchored_in edges inside a batched SurrealDB transaction."""
    from extractor import surreal_db

    if not batch.anchors:
        return 0

    ver = max(1, int(batch.version))
    payload_anchors = _build_anchor_payloads(batch.source_id, ver, batch.anchors)

    if is_offline():
        return _persist_offline_anchors(batch.source_id, batch.doc_slug, batch.owner_id, ver, payload_anchors)

    sql = """
    BEGIN TRANSACTION;
    LET $s = type::record("source", $source_id);
    LET $source_row = (SELECT * FROM $s)[0];
    // Status is part of currency: a deletion tombstone holds its version, so
    // a redelivered extraction batch matching that version would otherwise
    // overwrite the tombstoned anchor ids with active rows. Only an active
    // source at the matching version may accept anchors.
    // gcs_status is part of currency too: a purge tombstone keeps status='active'
    // and holds its version, so without this predicate a batch racing the purge
    // (upsert committed before it, batch after — W2) writes fresh active anchors
    // for a dead object, re-firing the supersession cascade and crystal downgrade
    // over evidence the tombstone deliberately only *preserves*. Pre-schema rows
    // may honestly lack the field — NONE-tolerance mirrors the embedding_pending
    // rationale; only an explicit non-active gcs_status rejects.
    LET $source_current = $source_row != NONE AND $source_row.version = $version AND $source_row.status = $anchor_status_active AND ($source_row.gcs_status = $gcs_status_active OR $source_row.gcs_status = NONE);
    // Write-lock the source row: a concurrent purge's DELETE FROM source must
    // conflict at commit. Snapshot reads alone let an in-flight batch recreate
    // anchors and anchored_in edges for a source deleted mid-transaction.
    IF $source_current {
        UPDATE $s SET version = $version;
    };
    LET $counter_row = (SELECT * FROM source_version WHERE owner_id = $owner_id AND doc_slug = $doc_slug LIMIT 1)[0];
    // Slug-wide evidence ceiling for counter recovery: multiple source ids
    // share a doc_slug by design, so seeding from the batch's own version
    // alone would accept older evidence as the counter and then strand the
    // slug's LATEST source — a B/v2 batch rejected behind a counter seeded
    // to A/v1 (CodeRabbit PRRT_kwDOTRHqtc7H57D8). Tombstoned rows count too:
    // the counter must never regress below evidence a tombstone deliberately
    // holds. Anchor versions are evidence of the same slug history.
    LET $slug_source_max_row = (SELECT math::max(version) AS mv FROM source WHERE owner_id = $owner_id AND doc_slug = $doc_slug GROUP ALL)[0];
    LET $slug_source_max = $slug_source_max_row.mv ?? 0;
    LET $anchor_max_row = (SELECT math::max(version) AS mv FROM anchor WHERE owner_id = $owner_id AND doc_slug = $doc_slug GROUP ALL)[0];
    LET $slug_evidence_max = math::max([$slug_source_max, $anchor_max_row.mv ?? 0]);
    // Legacy/restored sources can lack their counter row (it is only created
    // inside upsert_source's transaction). Rejecting then strands every batch
    // for the slug forever — the webhook reads write-contention and loops a
    // poison delivery. When the source is otherwise current the correct
    // counter value is the slug-wide evidence ceiling, so seed it and treat
    // it as the effective counter (audit round 8); the seed is keyed on the
    // same deterministic record id upsert_source uses, so concurrent
    // allocations still conflict at commit instead of double-seeding. An
    // existing counter stays authoritative — it is the allocation log.
    LET $seed_version = math::max([$slug_evidence_max, $version]);
    LET $counter_version = IF $counter_row != NONE AND $counter_row.version != NONE THEN $counter_row.version ELSE (IF $source_current THEN $seed_version ELSE 0 END) END;
    IF $counter_row = NONE AND $source_current {
        UPSERT type::record("source_version", $version_key) MERGE {
            owner_id: $owner_id,
            doc_slug: $doc_slug,
            version: $seed_version,
            updated_at: time::now()
        };
    };
    // Conditionally write the slug's version counter so anchor batches conflict
    // with source upserts and with each other at commit instead of allowing
    // snapshot-isolated write skew across source_ids that share a doc_slug.
    LET $lock_rows = UPDATE source_version SET updated_at = time::now()
    WHERE owner_id = $owner_id AND doc_slug = $doc_slug;
    LET $max_ver = $anchor_max_row.mv ?? 0;
    LET $accepted = $source_current AND array::len($lock_rows) > 0 AND $version = $counter_version AND $version >= $max_ver;
    IF $accepted {
        // Supersede prior-version anchors for this owner+slug so hybrid search
        // only surfaces quotes from the current version (AUD-367). Same-version
        // re-ingest is unaffected (version < $version is false). Stale batches
        // must not reactivate anchors after a newer version has committed.
        UPDATE anchor SET status = $anchor_status_superseded
        WHERE owner_id = $owner_id AND doc_slug = $doc_slug
              AND version < $version AND status = $anchor_status_active;
        // Verified status is bound to the extraction the crystal grounded on:
        // once that extraction's anchors supersede, the crystal can no longer
        // claim complete active grounding, and the deletion cascade already
        // downgrades for the same invariant. The net must be cast HERE — after
        // the supersession flip and before the FOR loop below re-upserts —
        // because anchor record ids can be reused across versions: a citation
        // whose id survives into the new batch still referenced the superseded
        // extraction's content at synthesis time. Waiting until after the
        // re-upserts would miss exactly those crystals.
        UPDATE crystal SET status = 'draft'
        WHERE status = 'verified' AND owner_id = $owner_id
        AND id INSIDE (
            SELECT VALUE in FROM grounded_in
            WHERE out INSIDE (
                SELECT VALUE id FROM anchor
                WHERE owner_id = $owner_id AND doc_slug = $doc_slug
                      AND version < $version AND status = $anchor_status_superseded
            )
        );
        FOR $anc IN $anchors {
            LET $a = type::record("anchor", $anc.anchor_id);
            // Snapshot the stored vector state before merging: an idempotent
            // replay whose payload omits embedding keys must converge, not
            // overwrite — forcing embedding NONE with pending false would
            // manufacture exactly the unmarked, vector-invisible anchor the
            // healing sweep can never find (audit round 8).
            LET $prior_anchor = (SELECT embedding, embedding_model, embedding_pending, quote FROM $a)[0];
            // UPSERT + edge cleanup keeps re-ingest idempotent: a retried Eventarc
            // delivery converges instead of colliding on idx_anchor_id or
            // duplicating anchored_in edges (AUD-263).
            DELETE anchored_in WHERE in = $a AND out = $s;
            UPSERT $a MERGE {
                anchor_id: $anc.anchor_id,
                source_id: $source_id,
                doc_slug: $doc_slug,
                owner_id: $owner_id,
                version: $version,
                status: $anchor_status_active,
                quote: $anc.quote,
                page_num: IF $anc.page_num != NONE AND $anc.page_num != NULL THEN $anc.page_num ELSE NONE END,
                section_heading: IF $anc.section_heading != NONE AND $anc.section_heading != NULL THEN $anc.section_heading ELSE NONE END,
                start_sec: IF $anc.start_sec != NONE AND $anc.start_sec != NULL THEN $anc.start_sec ELSE NONE END,
                end_sec: IF $anc.end_sec != NONE AND $anc.end_sec != NULL THEN $anc.end_sec ELSE NONE END,
                figure_id: IF $anc.figure_id != NONE AND $anc.figure_id != NULL THEN $anc.figure_id ELSE NONE END,
                // Vector preservation is quote-conditional: positional anchor ids
                // can map to DIFFERENT quotes across overlapping equal-generation
                // deliveries, and retaining the earlier quote's vector under the
                // later quote's text manufactures a misaligned embedding the
                // backfill never repairs (it selects only embedding = NONE rows
                // and this row would carry a vector). Mismatched-quote rows drop
                // the vector and go pending so the healing sweep re-embeds the
                // quote actually stored (CodeRabbit PRRT_kwDOTRHqtc7H1GcZ).
                embedding: IF $anc.embedding != NONE AND $anc.embedding != NULL THEN $anc.embedding ELSE (IF $prior_anchor.quote = $anc.quote THEN $prior_anchor.embedding ELSE NONE END) END,
                embedding_model: IF $anc.embedding_model != NONE AND $anc.embedding_model != NULL THEN $anc.embedding_model ELSE (IF $anc.embedding != NONE AND $anc.embedding != NULL THEN "" ELSE (IF $prior_anchor.quote = $anc.quote THEN (IF $prior_anchor.embedding_model != NONE AND $prior_anchor.embedding_model != NULL THEN $prior_anchor.embedding_model ELSE "" END) ELSE "" END) END) END,
                embedding_pending: IF $anc.embedding != NONE AND $anc.embedding != NULL THEN false ELSE (IF $anc.embedding_pending = true THEN true ELSE (IF $prior_anchor.quote = $anc.quote AND $prior_anchor.embedding != NONE AND $prior_anchor.embedding != NULL THEN false ELSE true END) END) END
            };
            RELATE $a->anchored_in->$s;
        };
    };
    RETURN $accepted;
    COMMIT TRANSACTION;
    """
    res = surreal_db.execute_write_transaction(
        sql,
        {
            "source_id": batch.source_id,
            "doc_slug": batch.doc_slug,
            "owner_id": str(batch.owner_id),
            "version": ver,
            "anchors": payload_anchors,
            "version_key": _source_version_key(str(batch.owner_id), batch.doc_slug),
            "anchor_status_active": ANCHOR_STATUS_ACTIVE,
            "gcs_status_active": GCS_STATUS_ACTIVE,
            "anchor_status_superseded": ANCHOR_STATUS_SUPERSEDED,
        },
    )
    accepted = bool(surreal_db.last_non_null_result(res))
    return len(payload_anchors) if accepted else 0


def _offline_search_anchors(
    query_text: str, owner_id: str, limit: int, doc_slug: str | None = None
) -> list[AnchorRecord]:

    terms = [t for t in query_text.lower().split() if t]
    matches: list[AnchorRecord] = []
    for anc in surreal_offline_store.offline_korda_anchors.values():
        if anc.get("owner_id") != str(owner_id) or anc.get("status") != ANCHOR_STATUS_ACTIVE:
            continue
        # Mirror the Surreal leg's WHERE clause: the doc_slug scope must apply
        # before ranking and limiting, or a global top-N can crowd out every
        # anchor of the requested document.
        if doc_slug and anc.get("doc_slug") != doc_slug:
            continue
        quote_lower = str(anc.get("quote") or "").lower()
        score = sum(1 for t in terms if t in quote_lower) if terms else 1
        if score > 0:
            matches.append(cast(AnchorRecord, {**anc, "rrf_score": float(score)}))
    matches.sort(key=lambda r: r["rrf_score"], reverse=True)
    return matches[:limit]


def _bm25_anchor_leg(query_text: str, doc_filter: str, params: dict[str, Any]) -> list[AnchorRecord]:
    """Lexical leg with fault isolation — failure degrades to vector-only."""
    if not query_text.strip():
        return []
    from extractor import surreal_db

    bm25_sql = f"""
    SELECT anchor_id, source_id, doc_slug, quote, page_num, section_heading, start_sec, end_sec, figure_id,
           search::score(1) AS bm25_score, search::highlight('**', '**', 1) AS highlighted_quote
    FROM anchor
    WHERE owner_id = $owner_id AND status = "{ANCHOR_STATUS_ACTIVE}"{doc_filter} AND quote @1@ $query_text
    ORDER BY bm25_score DESC
    LIMIT $limit;
    """  # nosec B608 # noqa: S608 -- static doc_filter clause
    try:
        return cast(
            list[AnchorRecord],
            surreal_db.first_result(surreal_db.run(bm25_sql, {**params, "query_text": query_text})),
        )
    except Exception as bm25_exc:
        # Per-leg fault isolation: a lexical-leg failure must not kill the
        # vector leg — degraded hybrid search beats no search at all.
        logger.warning("[Anchors] BM25 leg failed, degrading to vector-only: %s", bm25_exc)
        return []


def _hnsw_anchor_leg(
    query_embedding: list[float] | None, doc_filter: str, params: dict[str, Any], k_limit: int
) -> list[AnchorRecord]:
    """Vector leg with fault isolation + dimension defense in depth."""
    if not query_embedding:
        return []
    if len(query_embedding) != EMBEDDING_DIMENSION:
        # Defense in depth: the generation path validates dimensionality,
        # but a wrong-dim vector reaching the store layer fails the whole
        # query — degrade to BM25 instead.
        logger.warning(
            "[Anchors] Query embedding dimension %d != %d; degrading to BM25-only",
            len(query_embedding),
            EMBEDDING_DIMENSION,
        )
        return []
    from extractor import surreal_db

    hnsw_k = min(k_limit * 3, 100)
    hnsw_sql = f"""
    SELECT anchor_id, source_id, doc_slug, quote, page_num, section_heading, start_sec, end_sec, figure_id,
           vector::distance::knn() AS dist
    FROM anchor
    WHERE owner_id = $owner_id AND status = "{ANCHOR_STATUS_ACTIVE}"{doc_filter} AND embedding != NONE
          AND embedding_model = $emb_model
          AND embedding <|{hnsw_k},40|> $query_embedding
    ORDER BY dist ASC
    LIMIT $limit;
    """  # nosec B608 # noqa: S608 -- hnsw_k is a bounded integer and doc_filter is static
    try:
        return cast(
            list[AnchorRecord],
            surreal_db.first_result(
                surreal_db.run(
                    hnsw_sql, {**params, "query_embedding": query_embedding, "emb_model": current_embedding_model()}
                )
            ),
        )
    except Exception as hnsw_exc:
        logger.warning("[Anchors] HNSW leg failed, degrading to BM25-only: %s", hnsw_exc)
        return []


def _fuse_rrf(bm25_rows: list[AnchorRecord], hnsw_rows: list[AnchorRecord], k_limit: int) -> list[AnchorRecord]:
    """Reciprocal Rank Fusion over the surviving legs' rows."""
    rrf_scores: dict[str, float] = {}
    records: dict[str, AnchorRecord] = {}
    for leg_rows in (bm25_rows, hnsw_rows):
        for rank, row in enumerate(leg_rows, 1):
            aid = str(row.get("anchor_id") or "")
            if not aid:
                continue
            rrf_scores[aid] = rrf_scores.get(aid, 0.0) + (1.0 / (60.0 + rank))
            records.setdefault(aid, row)
    ranked_ids = sorted(rrf_scores, key=lambda aid: rrf_scores[aid], reverse=True)[:k_limit]
    return [cast(AnchorRecord, {**records[aid], "rrf_score": rrf_scores[aid]}) for aid in ranked_ids]


def search_anchors_hybrid(
    query_text: str,
    *,
    owner_id: str,
    query_embedding: list[float] | None = None,
    limit: int = 12,
    doc_slug: str | None = None,
) -> list[AnchorRecord]:
    """Run BM25 + F16 HNSW search on active anchors and fuse via Reciprocal Rank Fusion (RRF)."""
    k_limit = max(1, min(int(limit), 50))
    if is_offline():
        return _offline_search_anchors(query_text, owner_id, k_limit, doc_slug)

    doc_filter = " AND doc_slug = $doc_slug" if doc_slug else ""
    params: dict[str, Any] = {"owner_id": str(owner_id), "limit": k_limit}
    if doc_slug:
        params["doc_slug"] = doc_slug

    bm25_rows = _bm25_anchor_leg(query_text, doc_filter, params)
    hnsw_rows = _hnsw_anchor_leg(query_embedding, doc_filter, params, k_limit)
    return _fuse_rrf(bm25_rows, hnsw_rows, k_limit)
