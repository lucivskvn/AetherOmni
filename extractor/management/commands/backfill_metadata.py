import logging
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from extractor.cloud_tasks import enqueue
from extractor.models import DocumentStatus, SourceDocument
from extractor.task_state import PROCESS_DOCUMENT_TASK

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Re-queues completed documents that are missing publisher or doi metadata to force LLM backfill extraction."

    def handle(self, *args: Any, **options: Any) -> None:
        import datetime

        from django.conf import settings

        if not getattr(settings, "SURREALDB_OFFLINE", False):
            raise CommandError(
                "backfill_metadata resets the Django ORM mirror only; production document state lives in "
                "SurrealDB and is untouched by this command. Run it only with SURREALDB_OFFLINE=True."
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

        doc_list = list(docs)
        # Optimization: Perform single batch update instead of individual doc.save() calls.
        # updated_at must be set explicitly: QuerySet.update() bypasses auto_now,
        # and updated_at drives monthly spend attribution (AUD-303/AUD-361).
        docs.update(status=DocumentStatus.PENDING, error_message="", updated_at=timezone.now())

        for doc in doc_list:
            # Send to background worker queue with canonical task name and payload
            enqueue(PROCESS_DOCUMENT_TASK, payload={"document_uuid": str(doc.uuid)})
            self.stdout.write(f"Re-queued document: {doc.uuid} ({doc.title})")

        self.stdout.write(self.style.SUCCESS(f"Successfully re-queued {count} documents for metadata backfill."))
