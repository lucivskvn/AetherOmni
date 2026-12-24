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

"""Management command: backfill missing document metadata fields."""

from __future__ import annotations

import datetime
import logging
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from extractor.models import DocumentStatus, SourceDocument
from extractor.surreal.surreal_offline_store import is_offline
from extractor.task_state import PROCESS_DOCUMENT_TASK
from extractor.tasks.cloud_tasks import enqueue

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Re-queues completed documents that are missing publisher or doi metadata to force LLM backfill extraction."

    def handle(self, *args: Any, **options: Any) -> None:

        if not is_offline():
            raise CommandError(
                "backfill_metadata resets the Django ORM mirror only; production document state lives in "
                "SurrealDB and is untouched by this command. Run it only with SURREALDB_OFFLINE=True."
            )
        # enqueue() routes locally only under DEBUG: SURREALDB_OFFLINE=True
        # with DEBUG=False would dispatch REAL Cloud Tasks for rows that exist
        # only in the local mirror — the production worker cannot resolve them
        # and retries per queue policy (audit round 13).
        from django.conf import settings as _dj_settings

        if not _dj_settings.DEBUG:
            raise CommandError(
                "backfill_metadata requires DJANGO_DEBUG=True alongside SURREALDB_OFFLINE=True: "
                "task enqueue only routes locally in debug mode."
            )

        # Target documents created before the deployment date (e.g., July 16, 2026) to guarantee idempotency
        # and prevent perpetual re-queueing of genuinely missing DOI records.
        cutoff_date = datetime.datetime(2026, 7, 16, tzinfo=datetime.UTC)

        # Find completed legacy documents where publisher is Unknown/empty or doi is empty
        docs = SourceDocument.objects.filter(status=DocumentStatus.COMPLETED, created_at__lt=cutoff_date).filter(
            Q(publisher__in=["", "Unknown"]) | Q(doi="")
        )

        count = docs.count()
        if count == 0:
            self.stdout.write(self.style.SUCCESS("No documents require backfilling!"))
            return

        self.stdout.write(self.style.WARNING(f"Found {count} documents missing metadata. Re-queueing..."))

        # Per-document enqueue-then-update: the pre-fix shape bulk-flipped every
        # row to PENDING before a single dispatch, so an interruption mid-loop
        # stranded all un-enqueued documents in PENDING with no task — and the
        # command's own COMPLETED filter meant no rerun could ever find them
        # again (audit round 13). The enqueue-first ordering keeps a crashed
        # pass resumable: unprocessed rows stay COMPLETED, and at most the one
        # in-flight row can duplicate — which the pipeline's dedupe absorbs.
        # updated_at must be set explicitly: QuerySet.update() bypasses auto_now,
        # and updated_at drives monthly spend attribution (AUD-303/AUD-361).
        enqueued = 0
        for doc in docs.iterator():
            enqueue(PROCESS_DOCUMENT_TASK, payload={"document_uuid": str(doc.uuid)})
            SourceDocument.objects.filter(pk=doc.pk).update(
                status=DocumentStatus.PENDING, error_message="", updated_at=timezone.now()
            )
            enqueued += 1
            self.stdout.write(f"Re-queued document: {doc.uuid} ({doc.title})")

        self.stdout.write(self.style.SUCCESS(f"Successfully re-queued {enqueued} documents for metadata backfill."))
