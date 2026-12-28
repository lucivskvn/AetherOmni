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

"""KORDA SurrealDB Provenance Source-Versioning Adapter

Lane 1 source functions split out of ``surreal_db.py``: source
versioning, owner-scoped upsert with generation ordering, tombstoning,
GCS-source listing, and the ``SourceVersionState`` ordering read model.
Infrastructure (``run``, result helpers, offline ``offline_korda_*``
stores) is resolved through ``extractor.surreal_db`` at call time to
preserve mock.patch semantics.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from extractor.document_record import SourceRecord
from extractor.provenance_state import (
    GCS_STATUS_ACTIVE,
    GCS_STATUS_PURGED,
    SOURCE_STATUS_ACTIVE,
    SourceStatus,
)
from extractor.surreal import surreal_offline_store
from extractor.surreal.surreal_offline_store import is_offline

_PARAM_GCS_STATUS_ACTIVE = "gcs_status_active"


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
class SourceVersionState:
    """Ordering state of a persisted provenance source row.

    ``gcs_generation`` is the Eventarc ordering/idempotency boundary
    (AGENTS.md runtime reliability contract); callers compare generations
    through this projection instead of shaping raw ``SourceRecord`` dicts.
    """

    source_id: str
    version: int
    gcs_generation: int
    gcs_uri: str = ""
    gcs_status: str = ""

    def is_stale_for(self, generation: int) -> bool:
        """True when the persisted generation is newer than ``generation``."""
        return self.gcs_generation > generation


def _finite_coerced_int(value: Any, field: str, source: SourceRecord) -> int:
    """Coerce a store numeric field, raising ValueError on corrupt shapes.

    Round-18 EVENTARC-F1: a store row carrying a non-finite float, dict, or
    list in version/gcs_generation raised OverflowError/TypeError — outside
    every terminal vocabulary at the ingestion boundary, so Pub/Sub
    redelivery re-billed the full extraction against the identical corrupt
    row forever. Non-finite values are not theoretical: the production
    incident documented below at get_next_source_version observed +inf
    aggregation output. Corrupt row state is permanent with respect to
    redelivery — the immutable event cannot change it — so the correct
    disposition is the terminal ValueError vocabulary, exactly like the
    event-shape validation contract.
    """
    import math as _math

    candidate = value if value is not None else 0
    try:
        if isinstance(candidate, float) and not _math.isfinite(candidate):
            raise ValueError(f"non-finite {field} in store row")
        return int(candidate)
    except (TypeError, OverflowError) as exc:
        raise ValueError(f"corrupt {field} in store row: {candidate!r} on {source.get('source_id')!r}") from exc


def _source_version_state(source: SourceRecord) -> SourceVersionState:
    return SourceVersionState(
        source_id=str(source.get("source_id") or ""),
        version=_finite_coerced_int(source.get("version") or 1, "version", source),
        gcs_generation=_finite_coerced_int(source.get("gcs_generation") or 0, "gcs_generation", source),
        gcs_uri=str(source.get("gcs_uri") or ""),
        gcs_status=str(source.get("gcs_status") or ""),
    )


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
    if rows and isinstance(rows[0], dict):
        max_ver = rows[0].get("max_ver")
        # Empty-table aggregation is engine-version-dependent: some SurrealDB
        # builds yield NONE, others +/-inf (observed in production as
        # "cannot convert float infinity to integer" on the first-ever source
        # for an owner/slug — no document could digitalize). A non-finite
        # aggregate carries no ordering information, so it must collapse to
        # the initial version exactly like NONE does.
        if isinstance(max_ver, (int, float)) and math.isfinite(max_ver):
            return int(max_ver) + 1
    return 1


def get_source_version_counter(owner_id: str, doc_slug: str) -> int | None:
    """Read the writer's authoritative owner/slug version counter, or None.

    The ``source_version`` counter row is monotonic and survives source rows
    moving to other slugs — unlike ``max(source.version)``, which can regress.
    The anchor writer's acceptance predicate compares against THIS counter, so
    rejection adjudication must read the same value rather than reconstructing
    it from source rows (CodeRabbit thread on #481). ``None`` means the read
    was indeterminate; callers choose their own fail direction.

    Offline mode cannot express counter divergence (it reconstructs versions
    from source rows), so the offline leg mirrors that reconstruction — the
    test double stays faithful to what the offline engine can represent.
    """
    from extractor import surreal_db

    if is_offline():
        versions = [
            int(src.get("version") or 1)
            for src in surreal_offline_store.offline_korda_sources.values()
            if src.get("owner_id") == str(owner_id) and src.get("doc_slug") == doc_slug
        ]
        return max(versions) if versions else 0
    try:
        key = _source_version_key(owner_id, doc_slug)
        rows = surreal_db.first_result(
            surreal_db.run(
                "SELECT version FROM source_version WHERE id = type::record('source_version', $key) LIMIT 1;",
                {"key": key},
            )
        )
    except Exception:
        return None
    if rows and isinstance(rows[0], dict):
        ver = rows[0].get("version")
        if isinstance(ver, int) and not isinstance(ver, bool):
            return ver
        if isinstance(ver, float) and ver.is_integer():
            return int(ver)
    return 0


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


def _offline_purge_tombstoned(existing: SourceRecord, incoming_generation: int, existing_generation: int) -> bool:
    """Purge-tombstone terminality, parity with the live transaction.

    An equal-or-older generation can never be evidence of a live object (GCS
    generations never recur), so the extraction-success/purge/upsert race must
    not reactivate the row. Only a strictly newer positive generation proves a
    genuine re-upload.
    """
    return bool(
        existing.get("gcs_status") == GCS_STATUS_PURGED
        and not (incoming_generation > 0 and incoming_generation > existing_generation)
    )


def _offline_build_source_record(source: SourceUpsert, existing: SourceRecord | None, rec_version: int) -> SourceRecord:
    """Construct the offline source row, mirroring the live UPSERT field list.

    The reconciliation watermark is not part of an ingest write — the live
    UPSERT ... MERGE never names it — so it survives re-ingestion rather than
    resetting the row's rotation position."""
    # Tombstone preservation parity with the live path: an equal-generation
    # replay must not resurrect a deletion tombstone; only a newer generation
    # (which allocates a fresh version) reactivates evidence.
    same_content = existing is not None and _offline_same_content(existing, source)
    tombstoned = bool(same_content and existing is not None and existing.get("status") in ("superseded", "erased"))
    rec: SourceRecord = {
        "source_id": source.source_id,
        "doc_slug": source.doc_slug,
        "owner_id": str(source.owner_id),
        "title": source.title,
        "mime_type": source.mime_type,
        "gcs_uri": source.gcs_uri,
        "gcs_status": GCS_STATUS_ACTIVE,
        "sha256": source.sha256,
        "gcs_generation": (
            source.gcs_generation if source.gcs_generation is not None else (existing or {}).get("gcs_generation")
        ),
        "version": rec_version,
        "status": cast(SourceStatus, (existing or {}).get("status")) if tombstoned else SOURCE_STATUS_ACTIVE,
        "custom_time": source.custom_time,
    }
    if existing is not None and existing.get("reconciled_at") is not None:
        rec["reconciled_at"] = existing["reconciled_at"]
    return rec


def _upsert_source_offline(source: SourceUpsert) -> SourceRecord:
    existing = surreal_offline_store.offline_korda_sources.get(source.source_id)
    if existing and existing.get("owner_id") != str(source.owner_id):
        # ValueError is the permanent-failure vocabulary shared with the
        # online THROW path (see permanent_owner_mismatch).
        raise ValueError("Source record belongs to a different owner.")
    existing_generation = int(existing.get("gcs_generation") or 0) if existing else 0
    incoming_generation = int(source.gcs_generation or 0)
    if existing is not None and 0 < incoming_generation < existing_generation:
        return existing
    if existing is not None and _offline_purge_tombstoned(existing, incoming_generation, existing_generation):
        return existing
    rec = _offline_build_source_record(source, existing, _offline_source_version(existing, source))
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
    // Purge-tombstone terminality: a purged row means the object generation is
    // gone — and GCS generations never recur, so no delivery carrying an
    // equal-or-older generation can be evidence of a live object. Without this
    // suppression the extraction-success/purge/upsert ordering race (object
    // fetched at T1, purged at T2, upserted at T3) reactivates the row —
    // restoring gcs_uri and allocating a fresh version for an asset that no
    // longer exists — and every later reconciliation sweep re-tombstones it,
    // flapping forever with version inflation per cycle. Only a strictly
    // newer generation proves a genuine re-upload and may reactivate, which
    // is the documented tombstone contract. A generation-less legacy replay
    // cannot prove newness and is suppressed as well.
    LET $purge_tombstoned = $existing != NONE AND $existing.gcs_status = "purged" AND NOT ($incoming_generation > 0 AND $incoming_generation > $existing_generation);
    LET $counter = type::record("source_version", $version_key);
    LET $counter_row = (SELECT * FROM $counter)[0];
    LET $counter_version = IF $counter_row != NONE AND $counter_row.version != NONE THEN $counter_row.version ELSE 0 END;
    LET $max_row = (SELECT math::max(version) AS max_ver FROM source WHERE owner_id = $owner_id AND doc_slug = $doc_slug GROUP ALL)[0];
    LET $source_version = IF $max_row != NONE AND $max_row.max_ver != NONE THEN $max_row.max_ver ELSE 0 END;
    LET $base_version = IF $counter_version > $source_version THEN $counter_version ELSE $source_version END;
    LET $allocate_version = IF $existing = NONE THEN true ELSE ($same_content = false AND $stale_generation = false AND $purge_tombstoned = false) END;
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
    LET $saved = IF $stale_generation OR $purge_tombstoned THEN [$existing] ELSE (UPSERT $s MERGE {
        source_id: $source_id,
        doc_slug: $doc_slug,
        owner_id: $owner_id,
        title: $title,
        mime_type: $mime_type,
        gcs_uri: $gcs_uri,
        gcs_status: $gcs_status_active,
        sha256: $sha256,
        gcs_generation: IF $incoming_generation > 0 THEN $incoming_generation ELSE $existing.gcs_generation END,
        version: $next_ver,
        // Tombstone preservation: an equal-generation replay (same object
        // redelivered) must not resurrect a deletion tombstone. Only a newer
        // generation — which allocates a fresh version — reactivates evidence.
        status: IF $existing != NONE AND $same_content AND ($existing.status = "superseded" OR $existing.status = "erased") THEN $existing.status ELSE $source_status_active END,
        custom_time: IF $custom_time != NONE AND $custom_time != NULL THEN type::datetime($custom_time) ELSE NONE END,
        updated_at: time::now()
    }) END;
    RETURN $saved[0];
    COMMIT TRANSACTION;
    """
    with surreal_db.permanent_owner_mismatch("Source record belongs to a different owner."):
        res = surreal_db.execute_write_transaction(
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
                _PARAM_GCS_STATUS_ACTIVE: GCS_STATUS_ACTIVE,
                "source_status_active": SOURCE_STATUS_ACTIVE,
            },
        )
    row = surreal_db.last_non_null_result(res)
    if not isinstance(row, dict) or row.get("source_id") != source_id:
        # Fail closed: the committed transaction must return the upserted
        # source row. Any other shape — a non-record result, or the
        # source_version counter row when RETURN yields NONE — would
        # fabricate ordering state (version=1/gcs_generation=0) and defeat
        # the stale-generation fence; surface it as retryable instead.
        raise RuntimeError(f"Source upsert returned unexpected result for {source_id}")
    return cast(SourceRecord, row)


def tombstone_source(
    owner_id: str,
    source_id: str,
    *,
    expected_gcs_uri: str | None = None,
    expected_generation: int | None = None,
) -> SourceRecord | None:
    """Mark a purged GCS asset as a Tombstone while preserving sha256 and verbatim anchors.

    Returns the tombstoned source row, or None when no source matches
    (missing record or owner mismatch) — the same not-found/lost-race
    sentinel used by the claim/CAS document helpers.

    When the caller passes the generation and URI it observed before probing,
    the update carries them as a compare-and-swap predicate: a re-upload that
    reactivates the row between the sweep's read and its write allocates a
    strictly newer generation, so the CAS misses and the tombstone does not
    land — without it the sweep would purge the live re-uploaded object
    reference, and the purge-tombstone terminality contract then blocks every
    equal-generation recovery path permanently (CodeRabbit major on #571).
    """
    from extractor import surreal_db

    cas = expected_gcs_uri is not None or expected_generation is not None
    if is_offline():
        return _offline_tombstone_source(owner_id, source_id, expected_gcs_uri, expected_generation, cas)
    sql, params = _tombstone_sql(owner_id, source_id, expected_gcs_uri, expected_generation, cas)
    res = surreal_db.run(sql, params)
    surreal_db.check_surreal_error(res)
    rows = surreal_db.first_result(res)
    return cast(SourceRecord, rows[0]) if rows else None


def _offline_tombstone_source(
    owner_id: str,
    source_id: str,
    expected_gcs_uri: str | None,
    expected_generation: int | None,
    cas: bool,
) -> SourceRecord | None:
    """Offline mirror leg of tombstone_source, including the compare-and-swap predicate."""
    src = surreal_offline_store.offline_korda_sources.get(source_id)
    if not src or src.get("owner_id") != str(owner_id):
        return None
    if cas:
        if expected_gcs_uri is not None and src.get("gcs_uri", "") != expected_gcs_uri:
            return None
        if expected_generation is not None and (src.get("gcs_generation") or 0) != expected_generation:
            return None
        if expected_generation is None and src.get("gcs_generation"):
            # Parity with the live CAS: a generation-less expectation matches
            # only generation-less rows (gcs_generation = NONE in the engine),
            # so a row carrying a real generation must reject the tombstone —
            # skipping the check here would purge a live object reference the
            # online leg provably keeps.
            return None
    src["gcs_status"] = GCS_STATUS_PURGED
    src["gcs_uri"] = ""
    return src


def _tombstone_sql(
    owner_id: str,
    source_id: str,
    expected_gcs_uri: str | None,
    expected_generation: int | None,
    cas: bool,
) -> tuple[str, dict]:
    """Statement and bindings for the live tombstone write.

    With compare-and-swap expectations, only the exact state the probe observed
    may be tombstoned: still active, same URI, same generation. A generation-less
    legacy row matches only a generation-less expectation (NONE = NONE in the
    engine), so callers must pass the observed value faithfully. The statement
    templates are static strings — every runtime value binds through params.
    """
    params: dict = {
        "source_id": source_id,
        "owner_id": str(owner_id),
        "gcs_status_purged": GCS_STATUS_PURGED,
    }
    if not cas:
        return (
            """
            UPDATE source SET gcs_status = $gcs_status_purged, gcs_uri = "", updated_at = time::now()
            WHERE source_id = $source_id AND owner_id = $owner_id RETURN AFTER;
            """,
            params,
        )
    params[_PARAM_GCS_STATUS_ACTIVE] = GCS_STATUS_ACTIVE
    params["expected_uri"] = expected_gcs_uri or ""
    params["expected_gen"] = expected_generation
    params["expected_gen_is_none"] = expected_generation is None
    return (
        """
        UPDATE source SET gcs_status = $gcs_status_purged, gcs_uri = "", updated_at = time::now()
        WHERE source_id = $source_id AND owner_id = $owner_id
          AND gcs_status = $gcs_status_active AND gcs_uri = $expected_uri
          AND (gcs_generation = $expected_gen OR (gcs_generation = NONE AND $expected_gen_is_none))
        RETURN AFTER;
        """,
        params,
    )


def _reconciled_watermark_key(source: SourceRecord) -> tuple[bool, Any]:
    """Sort never-examined rows first, then oldest watermark — the offline
    parity of the live ``ORDER BY reconciled_at ASC`` (NONE sorts first in
    SurrealDB ascending order). The boolean guard keeps absent watermarks
    homogeneous so datetime comparison never mixes types."""
    watermark = source.get("reconciled_at")
    return (watermark is not None, watermark if watermark is not None else 0)


def list_active_gcs_sources(limit: int = 100) -> list[SourceRecord]:
    """List sources still marked active with a GCS asset, for asset reconciliation.

    Ordered by the ``reconciled_at`` rotation watermark ascending: rows never
    examined (NONE, including everything predating the field) sort first, and
    the sweep batch-advances the watermark on every row it selects, so a row
    whose object still exists rotates to the back of the queue. Ordering by
    ``updated_at`` instead starved every row beyond the scan limit — examined
    survivors were never rewritten, kept the oldest timestamps forever, and
    were re-probed every single sweep while deeper rows never got a turn."""
    from extractor import surreal_db

    k_limit = max(1, min(int(limit), 500))
    if is_offline():
        actives = sorted(
            (
                src
                for src in surreal_offline_store.offline_korda_sources.values()
                if src.get("gcs_status", GCS_STATUS_ACTIVE) == GCS_STATUS_ACTIVE and src.get("gcs_uri")
            ),
            key=_reconciled_watermark_key,
        )
        return cast(
            list[SourceRecord],
            [
                {
                    "source_id": src.get("source_id"),
                    "owner_id": src.get("owner_id"),
                    "doc_slug": src.get("doc_slug"),
                    "gcs_uri": src.get("gcs_uri", ""),
                    "gcs_generation": src.get("gcs_generation") or 0,
                }
                for src in actives[:k_limit]
            ],
        )
    sql = (
        "SELECT source_id, owner_id, doc_slug, gcs_uri, gcs_generation FROM source "
        "WHERE gcs_status = $gcs_status_active AND gcs_uri != '' "
        "ORDER BY reconciled_at ASC LIMIT $limit;"
    )
    rows = surreal_db.first_result(surreal_db.run(sql, {"limit": k_limit, _PARAM_GCS_STATUS_ACTIVE: GCS_STATUS_ACTIVE}))
    return cast(list[SourceRecord], [r for r in rows if isinstance(r, dict) and r.get("source_id")])


def mark_sources_reconciled(source_ids: list[str]) -> None:
    """Batch-advance the reconciliation watermark for the rows a sweep selected.

    Written for every selected row — including probes that error or come back
    indeterminate — because the watermark means "has had its turn this cycle",
    not "verified present": strict rotation is what makes starvation
    impossible, and a row skipped on error is re-examined after one full
    corpus cycle rather than never. Tombstoned rows leave the active set
    anyway, so their watermark is irrelevant. The write is not correctness-
    bearing (a lost watermark only re-examines a row early), so it needs no
    CAS and must not gate the sweep's probe work."""
    ids = [str(sid) for sid in source_ids if sid]
    if not ids:
        return
    if is_offline():
        now = datetime.now(UTC)
        for sid in ids:
            row = surreal_offline_store.offline_korda_sources.get(sid)
            if row is not None:
                row["reconciled_at"] = now
        return
    from extractor import surreal_db

    surreal_db.check_surreal_error(
        surreal_db.run("UPDATE source SET reconciled_at = time::now() WHERE source_id IN $ids;", {"ids": ids})
    )
