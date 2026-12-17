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

"""Provenance record status vocabulary — single source for Python guards.

``schema.surql`` DEFINE FIELD comments are the wire-schema source of truth;
these constants mirror them so Python comparisons, offline-store writes, and
SurrealQL ``$param`` bindings share one spelling. Embedded SurrealQL that
cannot take a bound param (schema DDL, ``schema.surql`` itself) keeps the
literal and must be updated in lockstep.
"""

from __future__ import annotations

from typing import Literal

# anchor.status — schema.surql: DEFINE FIELD anchor.status (active | superseded)
AnchorStatus = Literal["active", "superseded"]
ANCHOR_STATUS_ACTIVE: AnchorStatus = "active"
ANCHOR_STATUS_SUPERSEDED: AnchorStatus = "superseded"

# source.status — schema.surql: DEFINE FIELD source.status
# (active | superseded | erased)
SourceStatus = Literal["active", "superseded", "erased"]
SOURCE_STATUS_ACTIVE: SourceStatus = "active"
SOURCE_STATUS_SUPERSEDED: SourceStatus = "superseded"
SOURCE_STATUS_ERASED: SourceStatus = "erased"

# anchor embedding-coverage deferral marker — cap/budget-skipped anchors
# carry this key until the hourly backfill sweep re-embeds them.
ANCHOR_EMBEDDING_PENDING_KEY = "embedding_pending"

# source.gcs_status — schema.surql: DEFINE FIELD source.gcs_status (active | purged)
GcsStatus = Literal["active", "purged"]
GCS_STATUS_ACTIVE: GcsStatus = "active"
GCS_STATUS_PURGED: GcsStatus = "purged"

# crystal.status — schema.surql: DEFINE FIELD crystal.status
# ASSERT $value IN ["draft", "verified", "archived"]
CrystalStatus = Literal["draft", "verified", "archived"]
CRYSTAL_STATUS_DRAFT: CrystalStatus = "draft"
CRYSTAL_STATUS_VERIFIED: CrystalStatus = "verified"
CRYSTAL_STATUS_ARCHIVED: CrystalStatus = "archived"

# HNSW vector indexes in schema.surql are fixed at 768 dimensions. The constant
# lives in this leaf module because both the embedding producer (llm layer) and
# the store-layer validators (surreal layer) need it — importing across those
# layers directly is circular.
EMBEDDING_DIMENSION = 768
