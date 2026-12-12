"""
KORDA SurrealDB Provenance & Anchor Retrieval Adapter

Lane 1 functions split out of ``surreal_db.py``: source versioning,
anchor persistence with provenance, hybrid (BM25 + HNSW RRF) anchor
search, tombstoning, and crystal creation/listing. Infrastructure
(``run``, result helpers, offline ``_test_korda_*`` stores) is resolved
through ``extractor.surreal_db`` at call time to preserve mock.patch
semantics.
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from typing import Any, cast

from extractor.documents.document_record import AnchorRecord, CrystalRecord, SourceRecord
from extractor.surreal import surreal_offline_store
from extractor.surreal.surreal_offline_store import is_offline

_ANCHOR_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")


@dataclass(frozen=True)
class SourceUpsert:
    """Payload for upsert_source: fields of the canonical owner-scoped source node."""

    source_id: str
    doc_slug: str
    owner_id: str
    title: str
    mime_type: str
    gcs_uri: str
    sha256: str
    gcs_generation: int | None = None
    version: int = 1
    custom_time: str | None = None


@dataclass(frozen=True)
class CrystalGrounding:
    """Payload for create_crystal_with_provenance: crystal fields plus anchor grounding."""

    crystal_id: str
    owner_id: str
    doc_slug: str
    title: str
    summary: str
    anchor_ids: list[str]
    status: str = "verified"
    tags: list[str] | None = None


@dataclass(frozen=True)
class SourceVersionState:
    """Ordering state of a persisted provenance source row.

    ``gcs_generation`` is the Eventarc ordering/idempotency boundary
    (AGENTS.md runtime reliability contract); callers compare generations
    through this projection instead of shaping raw ``SourceRecord`` dicts.
    """

    source_id: str
    version: int
    gcs_generation: int

    def is_stale_for(self, generation: int) -> bool:
        """True when the persisted generation is newer than ``generation``."""
        return self.gcs_generation > generation


def _source_version_state(source: SourceRecord) -> SourceVersionState:
    return SourceVersionState(
        source_id=str(source.get("source_id") or ""),
        version=int(source.get("version") or 1),
        gcs_generation=int(source.get("gcs_generation") or 0),
    )


# ── KORDA Lane 1: Provenance Graph & Hybrid Anchor Retrieval ─────────────────


def _source_version_key(owner_id: str, doc_slug: str) -> str:
    digest = hashlib.sha256(f"{owner_id}\x00{doc_slug}".encode()).hexdigest()
    return f"v{digest}"


def get_next_source_version(owner_id: str, doc_slug: str) -> int:
    """Return the next monotonic integer version for an owner's doc_slug."""
    from extractor import surreal_db

    if is_offline():
        versions = [
            int(src.get("version") or 1)
            for src in surreal_offline_store.offline_korda_sources.values()
            if src.get("owner_id") == str(owner_id) and src.get("doc_slug") == doc_slug
        ]
        return (max(versions) + 1) if versions else 1
    sql = (
        "SELECT math::max(version) AS max_ver FROM source "
        "WHERE owner_id = $owner_id AND doc_slug = $doc_slug GROUP ALL;"
    )
    rows = surreal_db.first_result(surreal_db.run(sql, {"owner_id": str(owner_id), "doc_slug": doc_slug}))
    if rows and isinstance(rows[0], dict) and rows[0].get("max_ver") is not None:
        return int(rows[0]["max_ver"]) + 1
    return 1


def get_source(source_id: str) -> SourceRecord | None:
    """Fetch one provenance source row by its stable source_id."""
    from extractor import surreal_db

    if is_offline():
        row = surreal_offline_store.offline_korda_sources.get(source_id)
        return cast(SourceRecord, row) if isinstance(row, dict) else None
    rows = surreal_db.first_result(
        surreal_db.run("SELECT * FROM source WHERE source_id = $source_id LIMIT 1;", {"source_id": source_id})
    )
    return cast(SourceRecord, rows[0]) if rows and isinstance(rows[0], dict) else None


def get_source_version_state(source_id: str) -> SourceVersionState | None:
    """Ordering state of one provenance source, or None when no row exists."""
    from extractor import surreal_db

    source = surreal_db.get_source(source_id)
    return _source_version_state(source) if source is not None else None


def upsert_source_version_state(source: SourceUpsert) -> SourceVersionState:
    """Persist a source upsert and return its normalized ordering state."""
    from extractor import surreal_db

    return _source_version_state(surreal_db.upsert_source(source))


def _execute_write_transaction(sql: str, variables: dict[str, Any], attempts: int = 5):
    """Run an idempotent write transaction, retrying snapshot commit conflicts."""
    from extractor import surreal_db

    for attempt in range(attempts):
        res = surreal_db.run(sql, variables)
        try:
            surreal_db.check_surreal_error(res)
            return res
        except RuntimeError as exc:
            conflict = "failed transaction" in str(exc).lower()
            if not conflict or attempt == attempts - 1:
                raise
            time.sleep(0.01 * 2**attempt)
    raise RuntimeError("unreachable provenance transaction retry state")


def _offline_same_content(existing: SourceRecord, source: SourceUpsert) -> bool:
    existing_generation = int(existing.get("gcs_generation") or 0)
    incoming_generation = int(source.gcs_generation or 0)
    if existing_generation and incoming_generation:
        return existing_generation == incoming_generation and existing.get("gcs_uri") == source.gcs_uri
    return bool(source.sha256) and existing.get("gcs_uri") == source.gcs_uri and existing.get("sha256") == source.sha256


def _offline_source_version(existing: SourceRecord | None, source: SourceUpsert) -> int:
    if existing is not None and _offline_same_content(existing, source):
        return int(existing.get("version") or 1)
    slug_versions = [
        int(src.get("version") or 1)
        for src in surreal_offline_store.offline_korda_sources.values()
        if src.get("owner_id") == str(source.owner_id) and src.get("doc_slug") == source.doc_slug
    ]
    next_version = max(int(source.version), max(slug_versions, default=0) + 1)
    if existing is not None:
        # Mirror the Surreal floor: a source_id that moved to a new doc_slug
        # must not reuse the old slug's anchor-id version namespace.
        next_version = max(next_version, int(existing.get("version") or 0) + 1)
    return next_version


def _upsert_source_offline(source: SourceUpsert) -> SourceRecord:
    existing = surreal_offline_store.offline_korda_sources.get(source.source_id)
    if existing and existing.get("owner_id") != str(source.owner_id):
        raise PermissionError("Source record belongs to a different owner.")
    existing_generation = int(existing.get("gcs_generation") or 0) if existing else 0
    incoming_generation = int(source.gcs_generation or 0)
    if existing is not None and 0 < incoming_generation < existing_generation:
        return existing
    rec_version = _offline_source_version(existing, source)
    rec: SourceRecord = {
        "source_id": source.source_id,
        "doc_slug": source.doc_slug,
        "owner_id": str(source.owner_id),
        "title": source.title,
        "mime_type": source.mime_type,
        "gcs_uri": source.gcs_uri,
        "gcs_status": "active",
        "sha256": source.sha256,
        "gcs_generation": (
            source.gcs_generation if source.gcs_generation is not None else (existing or {}).get("gcs_generation")
        ),
        "version": rec_version,
        "status": "active",
        "custom_time": source.custom_time,
    }
    surreal_offline_store.offline_korda_sources[source.source_id] = rec
    return rec


def upsert_source(source: SourceUpsert) -> SourceRecord:
    """Create or update a canonical owner-scoped source node in SurrealDB."""
    from extractor import surreal_db

    source_id = source.source_id
    doc_slug = source.doc_slug
    owner_id = source.owner_id
    title = source.title
    mime_type = source.mime_type
    gcs_uri = source.gcs_uri
    sha256 = source.sha256
    version = source.version
    gcs_generation = source.gcs_generation
    custom_time = source.custom_time
    version_key = _source_version_key(str(owner_id), doc_slug)
    if is_offline():
        return _upsert_source_offline(source)

    sql = """
    BEGIN TRANSACTION;
    LET $s = type::record("source", $source_id);
    LET $existing = (SELECT * FROM $s)[0];
    IF $existing != NONE AND $existing.owner_id != $owner_id {
        THROW "Source record belongs to a different owner.";
    };
    // Idempotent re-ingest: an Eventarc retry of the same generation reuses
    // the existing version. Hash comparison is only a legacy fallback because
    // absent/empty object metadata must not collapse distinct generations.
    LET $existing_generation = IF $existing != NONE AND $existing.gcs_generation != NONE THEN $existing.gcs_generation ELSE 0 END;
    LET $incoming_generation = IF $gcs_generation != NONE AND $gcs_generation != NULL THEN $gcs_generation ELSE 0 END;
    LET $same_content = IF $incoming_generation > 0 AND $existing_generation > 0 THEN $incoming_generation = $existing_generation AND $existing.gcs_uri = $gcs_uri ELSE $existing != NONE AND $existing.gcs_uri = $gcs_uri AND $sha256 != "" AND $existing.sha256 = $sha256 END;
    LET $stale_generation = $existing != NONE AND $incoming_generation > 0 AND $existing_generation > 0 AND $incoming_generation < $existing_generation;
    LET $counter = type::record("source_version", $version_key);
    LET $counter_row = (SELECT * FROM $counter)[0];
    LET $counter_version = IF $counter_row != NONE AND $counter_row.version != NONE THEN $counter_row.version ELSE 0 END;
    LET $max_row = (SELECT math::max(version) AS max_ver FROM source WHERE owner_id = $owner_id AND doc_slug = $doc_slug GROUP ALL)[0];
    LET $source_version = IF $max_row != NONE AND $max_row.max_ver != NONE THEN $max_row.max_ver ELSE 0 END;
    LET $base_version = IF $counter_version > $source_version THEN $counter_version ELSE $source_version END;
    LET $allocate_version = IF $existing = NONE THEN true ELSE ($same_content = false AND $stale_generation = false) END;
    // A source_id can move across doc_slugs (caller-influenced Eventarc
    // metadata): the new slug's counter starts empty, so floor the allocation
    // above the existing row's version or anchor ids (source_id:v{ver}:{idx})
    // would collide with and overwrite the old slug's anchors.
    LET $existing_version = IF $existing != NONE AND $existing.version != NONE THEN $existing.version ELSE 0 END;
    LET $version_floor = IF $existing_version + 1 > $base_version + 1 THEN $existing_version + 1 ELSE $base_version + 1 END;
    LET $next_ver = IF $same_content THEN $existing.version ELSE IF $allocate_version THEN (IF $version > $version_floor THEN $version ELSE $version_floor END) ELSE $existing.version END;
    LET $counter_version_next = IF $allocate_version THEN $next_ver ELSE $base_version END;
    UPSERT $counter MERGE {
        owner_id: $owner_id,
        doc_slug: $doc_slug,
        version: $counter_version_next,
        updated_at: time::now()
    };
    LET $saved = IF $stale_generation THEN [$existing] ELSE (UPSERT $s MERGE {
        source_id: $source_id,
        doc_slug: $doc_slug,
        owner_id: $owner_id,
        title: $title,
        mime_type: $mime_type,
        gcs_uri: $gcs_uri,
        gcs_status: "active",
        sha256: $sha256,
        gcs_generation: IF $incoming_generation > 0 THEN $incoming_generation ELSE $existing.gcs_generation END,
        version: $next_ver,
        status: "active",
        custom_time: IF $custom_time != NONE AND $custom_time != NULL THEN type::datetime($custom_time) ELSE NONE END,
        updated_at: time::now()
    }) END;
    RETURN $saved[0];
    COMMIT TRANSACTION;
    """
    res = _execute_write_transaction(
        sql,
        {
            "source_id": source_id,
            "doc_slug": doc_slug,
            "owner_id": str(owner_id),
            "title": title,
            "mime_type": mime_type,
            "gcs_uri": gcs_uri,
            "sha256": sha256,
            "gcs_generation": gcs_generation,
            "version": int(version),
            "custom_time": custom_time,
            "version_key": version_key,
        },
    )
    row = surreal_db.last_non_null_result(res)
    return cast(SourceRecord, row) if isinstance(row, dict) else {"source_id": source_id}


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
        for opt_key in ("page_num", "section_" + "heading", "start_sec", "end_sec", "figure_id", "embedding"):
            if anc.get(opt_key) is not None:
                item[opt_key] = anc[opt_key]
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


def _offline_supersede_prior_anchors(owner_id: str, doc_slug: str, ver: int) -> None:
    for existing_anc in surreal_offline_store.offline_korda_anchors.values():
        if (
            existing_anc.get("owner_id") == str(owner_id)
            and existing_anc.get("doc_slug") == doc_slug
            and int(existing_anc.get("version") or 1) < ver
            and existing_anc.get("status") == "active"
        ):
            existing_anc["status"] = "superseded"


def _persist_offline_anchors(
    source_id: str, doc_slug: str, owner_id: str, ver: int, payload_anchors: list[dict[str, Any]]
) -> int:
    source_rec = surreal_offline_store.offline_korda_sources.get(source_id)
    slug_current = _offline_slug_current_version(owner_id, doc_slug)
    max_existing = _offline_max_anchor_version(owner_id, doc_slug)
    stale_or_superseded = (
        source_rec is None or int(source_rec.get("version") or 1) != ver or ver != slug_current or ver < max_existing
    )
    if stale_or_superseded:
        return 0
    if ver > 1:
        _offline_supersede_prior_anchors(owner_id, doc_slug, ver)
    for item in payload_anchors:
        surreal_offline_store.offline_korda_anchors[item["anchor_id"]] = cast(
            AnchorRecord,
            {
                **item,
                "source_id": source_id,
                "doc_slug": doc_slug,
                "owner_id": str(owner_id),
                "version": ver,
                "status": "active",
            },
        )
    return len(payload_anchors)


def create_anchors_with_provenance(
    *,
    source_id: str,
    doc_slug: str,
    owner_id: str,
    version: int = 1,
    anchors: list[dict[str, Any]],
) -> int:
    """Persist verbatim anchors and RELATE anchored_in edges inside a batched SurrealDB transaction."""
    from extractor import surreal_db

    if not anchors:
        return 0

    ver = max(1, int(version))
    payload_anchors = _build_anchor_payloads(source_id, ver, anchors)

    if is_offline():
        return _persist_offline_anchors(source_id, doc_slug, owner_id, ver, payload_anchors)

    sql = """
    BEGIN TRANSACTION;
    LET $s = type::record("source", $source_id);
    LET $source_row = (SELECT * FROM $s)[0];
    LET $source_current = $source_row != NONE AND $source_row.version = $version;
    // Write-lock the source row: a concurrent purge's DELETE FROM source must
    // conflict at commit. Snapshot reads alone let an in-flight batch recreate
    // anchors and anchored_in edges for a source deleted mid-transaction.
    IF $source_current {
        UPDATE $s SET version = $version;
    };
    LET $counter_row = (SELECT * FROM source_version WHERE owner_id = $owner_id AND doc_slug = $doc_slug LIMIT 1)[0];
    LET $counter_version = IF $counter_row != NONE AND $counter_row.version != NONE THEN $counter_row.version ELSE 0 END;
    // Conditionally write the slug's version counter so anchor batches conflict
    // with source upserts and with each other at commit instead of allowing
    // snapshot-isolated write skew across source_ids that share a doc_slug.
    LET $lock_rows = UPDATE source_version SET updated_at = time::now()
    WHERE owner_id = $owner_id AND doc_slug = $doc_slug;
    LET $max_row = (SELECT math::max(version) AS max_ver FROM anchor WHERE owner_id = $owner_id AND doc_slug = $doc_slug GROUP ALL)[0];
    LET $max_ver = $max_row.max_ver ?? 0;
    LET $accepted = $source_current AND array::len($lock_rows) > 0 AND $version = $counter_version AND $version >= $max_ver;
    IF $accepted {
        // Supersede prior-version anchors for this owner+slug so hybrid search
        // only surfaces quotes from the current version (AUD-367). Same-version
        // re-ingest is unaffected (version < $version is false). Stale batches
        // must not reactivate anchors after a newer version has committed.
        UPDATE anchor SET status = "superseded"
        WHERE owner_id = $owner_id AND doc_slug = $doc_slug
              AND version < $version AND status = "active";
        FOR $anc IN $anchors {
            LET $a = type::record("anchor", $anc.anchor_id);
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
                status: "active",
                quote: $anc.quote,
                page_num: IF $anc.page_num != NONE AND $anc.page_num != NULL THEN $anc.page_num ELSE NONE END,
                section_heading: IF $anc.section_heading != NONE AND $anc.section_heading != NULL THEN $anc.section_heading ELSE NONE END,
                start_sec: IF $anc.start_sec != NONE AND $anc.start_sec != NULL THEN $anc.start_sec ELSE NONE END,
                end_sec: IF $anc.end_sec != NONE AND $anc.end_sec != NULL THEN $anc.end_sec ELSE NONE END,
                figure_id: IF $anc.figure_id != NONE AND $anc.figure_id != NULL THEN $anc.figure_id ELSE NONE END,
                embedding: IF $anc.embedding != NONE AND $anc.embedding != NULL THEN $anc.embedding ELSE NONE END
            };
            RELATE $a->anchored_in->$s;
        };
    };
    RETURN $accepted;
    COMMIT TRANSACTION;
    """
    res = _execute_write_transaction(
        sql,
        {
            "source_id": source_id,
            "doc_slug": doc_slug,
            "owner_id": str(owner_id),
            "version": ver,
            "anchors": payload_anchors,
        },
    )
    accepted = bool(surreal_db.last_non_null_result(res))
    return len(payload_anchors) if accepted else 0


def _offline_search_anchors(query_text: str, owner_id: str, limit: int) -> list[AnchorRecord]:

    terms = [t for t in query_text.lower().split() if t]
    matches: list[AnchorRecord] = []
    for anc in surreal_offline_store.offline_korda_anchors.values():
        if anc.get("owner_id") != str(owner_id) or anc.get("status") != "active":
            continue
        quote_lower = str(anc.get("quote") or "").lower()
        score = sum(1 for t in terms if t in quote_lower) if terms else 1
        if score > 0:
            matches.append(cast(AnchorRecord, {**anc, "rrf_score": float(score)}))
    matches.sort(key=lambda r: r["rrf_score"], reverse=True)
    return matches[:limit]


def search_anchors_hybrid(
    query_text: str,
    *,
    owner_id: str,
    query_embedding: list[float] | None = None,
    limit: int = 12,
    doc_slug: str | None = None,
) -> list[AnchorRecord]:
    """Run BM25 + F16 HNSW search on active anchors and fuse via Reciprocal Rank Fusion (RRF)."""
    from extractor import surreal_db

    k_limit = max(1, min(int(limit), 50))
    if is_offline():
        matches = _offline_search_anchors(query_text, owner_id, k_limit)
        if doc_slug:
            matches = [m for m in matches if m.get("doc_slug") == doc_slug]
        return matches[:k_limit]

    doc_filter = " AND doc_slug = $doc_slug" if doc_slug else ""
    params: dict[str, Any] = {"owner_id": str(owner_id), "limit": k_limit}
    if doc_slug:
        params["doc_slug"] = doc_slug

    bm25_rows: list[AnchorRecord] = []
    if query_text.strip():
        bm25_sql = f"""
        SELECT anchor_id, source_id, doc_slug, quote, page_num, section_heading, start_sec, end_sec, figure_id,
               search::score(1) AS bm25_score, search::highlight('**', '**', 1) AS highlighted_quote
        FROM anchor
        WHERE owner_id = $owner_id AND status = "active"{doc_filter} AND quote @1@ $query_text
        ORDER BY bm25_score DESC
        LIMIT $limit;
        """  # nosec B608 # noqa: S608 -- static doc_filter clause
        bm25_rows = cast(
            list[AnchorRecord], surreal_db.first_result(surreal_db.run(bm25_sql, {**params, "query_text": query_text}))
        )

    hnsw_rows: list[AnchorRecord] = []
    if query_embedding:
        hnsw_k = min(k_limit * 3, 100)
        hnsw_sql = f"""
        SELECT anchor_id, source_id, doc_slug, quote, page_num, section_heading, start_sec, end_sec, figure_id,
               vector::distance::knn() AS dist
        FROM anchor
        WHERE owner_id = $owner_id AND status = "active"{doc_filter} AND embedding != NONE
              AND embedding <|{hnsw_k},40|> $query_embedding
        ORDER BY dist ASC
        LIMIT $limit;
        """  # nosec B608 # noqa: S608 -- hnsw_k is a bounded integer and doc_filter is static
        hnsw_rows = cast(
            list[AnchorRecord],
            surreal_db.first_result(surreal_db.run(hnsw_sql, {**params, "query_embedding": query_embedding})),
        )

    rrf_scores: dict[str, float] = {}
    records: dict[str, AnchorRecord] = {}
    for rank, row in enumerate(bm25_rows, 1):
        aid = str(row.get("anchor_id") or "")
        if not aid:
            continue
        rrf_scores[aid] = rrf_scores.get(aid, 0.0) + (1.0 / (60.0 + rank))
        records[aid] = row
    for rank, row in enumerate(hnsw_rows, 1):
        aid = str(row.get("anchor_id") or "")
        if not aid:
            continue
        rrf_scores[aid] = rrf_scores.get(aid, 0.0) + (1.0 / (60.0 + rank))
        records.setdefault(aid, row)

    ranked_ids = sorted(rrf_scores, key=lambda aid: rrf_scores[aid], reverse=True)[:k_limit]
    return [cast(AnchorRecord, {**records[aid], "rrf_score": rrf_scores[aid]}) for aid in ranked_ids]


def tombstone_source(source_id: str, owner_id: str) -> SourceRecord | None:
    """Mark a purged GCS asset as a Tombstone while preserving sha256 and verbatim anchors.

    Returns the tombstoned source row, or None when no source matches
    (missing record or owner mismatch) — the same not-found/lost-race
    sentinel used by the claim/CAS document helpers.
    """
    from extractor import surreal_db

    if is_offline():
        src = surreal_offline_store.offline_korda_sources.get(source_id)
        if src and src.get("owner_id") == str(owner_id):
            src["gcs_status"] = "purged"
            src["gcs_uri"] = ""
            return src
        return None
    sql = """
    UPDATE source SET gcs_status = "purged", gcs_uri = "", updated_at = time::now()
    WHERE source_id = $source_id AND owner_id = $owner_id RETURN AFTER;
    """
    res = surreal_db.run(sql, {"source_id": source_id, "owner_id": str(owner_id)})
    surreal_db.check_surreal_error(res)
    rows = surreal_db.first_result(res)
    return cast(SourceRecord, rows[0]) if rows else None


def _create_crystal_offline(crystal: CrystalGrounding, dedup_aids: list[str], safe_status: str) -> CrystalRecord:
    crystal_id = crystal.crystal_id
    owner_id = crystal.owner_id
    existing_crystal = surreal_offline_store.offline_korda_crystals.get(crystal_id)
    if existing_crystal is not None and existing_crystal.get("owner_id") != str(owner_id):
        raise PermissionError("Crystal record belongs to a different owner.")
    owned_aids = [
        aid
        for aid in dedup_aids
        if surreal_offline_store.offline_korda_anchors.get(aid, {}).get("owner_id") == str(owner_id)
        and surreal_offline_store.offline_korda_anchors.get(aid, {}).get("status", "active") == "active"
    ]
    effective_status = safe_status if (safe_status != "verified" or owned_aids) else "draft"
    rec: CrystalRecord = {
        "crystal_id": crystal_id,
        "owner_id": str(owner_id),
        "doc_slug": crystal.doc_slug,
        "title": crystal.title,
        "summary": crystal.summary,
        "status": effective_status,
        "tags": list(crystal.tags or []),
        "anchor_ids": owned_aids,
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
    safe_status = status if status in {"draft", "verified", "archived"} else "draft"
    if is_offline():
        return _create_crystal_offline(crystal, dedup_aids, safe_status)
    sql = """
    BEGIN TRANSACTION;
    // Only active anchors may ground a crystal — superseded-version anchors
    // must not validate new "verified" crystals (AUD-327).
    LET $owned_anchors = (SELECT VALUE anchor_id FROM anchor WHERE owner_id = $owner_id AND status = "active" AND anchor_id INSIDE $anchor_ids);
    LET $effective_status = IF $status == "verified" AND array::len($owned_anchors) == 0 THEN "draft" ELSE $status END;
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
    res = surreal_db.run(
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
        },
    )
    surreal_db.check_surreal_error(res)
    return _crystal_record_from_live_result(surreal_db.last_non_null_result(res), dedup_aids, crystal_id)


def list_crystals_for_user(
    owner_id: str,
    *,
    doc_slug: str | None = None,
    status: str = "verified",
    limit: int = 100,
) -> list[CrystalRecord]:
    """Fetch user-owned crystals along with their grounded anchor_ids."""
    from extractor import surreal_db

    k_limit = max(1, min(int(limit), 500))
    if is_offline():
        rows = [
            c
            for c in surreal_offline_store.offline_korda_crystals.values()
            if c.get("owner_id") == str(owner_id)
            and c.get("status") == status
            and (not doc_slug or c.get("doc_slug") == doc_slug)
        ]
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
    sql = (
        f"SELECT *, ->grounded_in->anchor.anchor_id AS anchor_ids "  # nosec B608 # noqa: S608 -- static clause
        f"FROM crystal WHERE owner_id = $owner_id AND status = $status{slug_clause} "
        "ORDER BY updated_at DESC LIMIT $limit;"
    )
    return cast(list[CrystalRecord], surreal_db.first_result(surreal_db.run(sql, params)))


def list_crystals_with_anchors(
    owner_id: str,
    *,
    doc_slug: str | None = None,
    status: str = "verified",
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
    anchors_by_id = get_anchors_by_ids(anchor_ids, owner_id)
    result: list[CrystalRecord] = []
    for crystal in crystals:
        enriched = cast(CrystalRecord, dict(crystal))
        enriched["anchors"] = [anchors_by_id[aid] for aid in (enriched.get("anchor_ids") or []) if aid in anchors_by_id]
        result.append(enriched)
    return result


def list_active_gcs_sources(limit: int = 100) -> list[SourceRecord]:
    """List sources still marked active with a GCS asset, for asset reconciliation."""
    from extractor import surreal_db

    k_limit = max(1, min(int(limit), 500))
    if is_offline():
        return cast(
            list[SourceRecord],
            [
                {
                    "source_id": src.get("source_id"),
                    "owner_id": src.get("owner_id"),
                    "doc_slug": src.get("doc_slug"),
                    "gcs_uri": src.get("gcs_uri", ""),
                }
                for src in surreal_offline_store.offline_korda_sources.values()
                if src.get("gcs_status", "active") == "active" and src.get("gcs_uri")
            ][:k_limit],
        )
    sql = (
        "SELECT source_id, owner_id, doc_slug, gcs_uri FROM source "
        "WHERE gcs_status = 'active' AND gcs_uri != '' "
        "ORDER BY updated_at ASC LIMIT $limit;"
    )
    rows = surreal_db.first_result(surreal_db.run(sql, {"limit": k_limit}))
    return cast(list[SourceRecord], [r for r in rows if isinstance(r, dict) and r.get("source_id")])
