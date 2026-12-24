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

"""Management command: ingest external source documents into the pipeline."""

from __future__ import annotations

import os
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.files import File
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

import extractor.tasks.cloud_tasks as cloud_tasks
from extractor.documents.file_ingest import calculate_file_sha256
from extractor.llm.llm_gateway import BudgetExceededException, enforce_monthly_budget
from extractor.models import DocumentStatus, SourceDocument
from extractor.surreal.surreal_offline_store import is_offline
from extractor.task_state import PROCESS_DOCUMENT_TASK
from extractor.tasks.tasks_entry import process_document_task


class Command(BaseCommand):
    help = "Scan the data/samples directory and ingest supported documents into the KORDA knowledge base."

    def add_arguments(self, parser):
        parser.add_argument(
            "--sources-dir",
            type=str,
            default=os.path.join(settings.BASE_DIR, "data", "samples"),
            help="Directory containing document files to ingest.",
        )
        parser.add_argument(
            "--sync",
            action="store_true",
            help="Run the extraction pipeline synchronously in the terminal with live logs instead of queuing asynchronously.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Force re-ingestion of files even if they already exist in the database with the same hash.",
        )

    def handle(self, *args, **options):
        sources_dir = options["sources_dir"]
        sync_mode = options["sync"]
        force_mode = options["force"]

        self.stdout.write(self.style.SUCCESS("=== Starting Document Ingestion Process ==="))
        self.stdout.write(f"Sources Directory: {sources_dir}")
        self.stdout.write(f"Processing Mode: {'SYNCHRONOUS (Live logs)' if sync_mode else 'ASYNCHRONOUS (Queue)'}")
        self.stdout.write(f"Force Re-ingest: {force_mode}\n")

        if not is_offline():
            raise CommandError(
                "ingest_sources writes through the Django ORM, which is the offline document store. "
                "In production, documents and chunks live in SurrealDB, so this command would create "
                "mirror rows invisible to the application. Run it only with SURREALDB_OFFLINE=True."
            )
        from django.conf import settings as _dj_settings

        if not _dj_settings.DEBUG:
            raise CommandError(
                "ingest_sources requires DJANGO_DEBUG=True alongside SURREALDB_OFFLINE=True: "
                "task enqueue only routes locally in debug mode (audit round 13)."
            )

        if not os.path.exists(sources_dir):
            raise CommandError(f"Sources directory does not exist: {sources_dir}")

        files_to_ingest = self._find_files(sources_dir)
        if not files_to_ingest:
            self.stdout.write(self.style.WARNING("No supported documents found in the data/samples directory."))
            return

        self.stdout.write(self.style.SUCCESS(f"Found {len(files_to_ingest)} candidate document(s) to process.\n"))

        for idx, file_path in enumerate(files_to_ingest, 1):
            self._ingest_one(file_path, idx, len(files_to_ingest), sync_mode, force_mode)

        self.stdout.write(self.style.SUCCESS("=== Document Ingestion Process Completed ==="))

    def _ingest_one(self, file_path, idx, total, sync_mode, force_mode):
        filename = os.path.basename(file_path)
        self.stdout.write(f"[{idx}/{total}] Analyzing: {filename}")

        try:
            with open(file_path, "rb") as f:
                file_hash = calculate_file_sha256(f)
            self.stdout.write(f"   - SHA-256 Hash: {file_hash}")

            existing_doc = SourceDocument.objects.filter(file_hash=file_hash, status=DocumentStatus.COMPLETED).first()
            exact_name_match = SourceDocument.objects.filter(file_hash=file_hash, original_filename=filename).exists()

            if existing_doc and exact_name_match and not force_mode:
                self.stdout.write(
                    self.style.WARNING("   - [SKIPPED] Already fully ingested and indexed in the knowledge base.")
                )
                return

            if existing_doc and not exact_name_match and not force_mode:
                self._handle_duplicate_document(filename, file_hash, existing_doc)
                return

            self.stdout.write("   - Status: Preparing fresh ingestion...")

            try:
                enforce_monthly_budget()
            except BudgetExceededException as budget_err:
                self.stdout.write(
                    self.style.ERROR(f"   - [HALTED] Monthly budget limit reached. Cannot proceed: {budget_err}\n")
                )
                return
            except Exception as check_err:
                # Non-budget failures (ledger outage, SurrealDB errors) must not
                # be mislabeled as a budget halt (AUD-360).
                self.stdout.write(
                    self.style.ERROR(
                        f"   - [HALTED] Budget/spend check failed; cannot verify monthly cap: {check_err}\n"
                    )
                )
                return

            doc = self._create_pending_document(file_path, filename, file_hash, force_mode)
            self._process_document(doc, sync_mode)

        except Exception as exc:
            self.stdout.write(self.style.ERROR(f"   - [ERROR] Failed to ingest {filename}: {exc!s}\n"))

    def _find_files(self, sources_dir):
        """Scan for supported document files."""
        from extractor.documents.file_ingest import ALLOWED_UPLOAD_EXTENSIONS

        supported_extensions = {f".{ext}" for ext in ALLOWED_UPLOAD_EXTENSIONS}
        files_to_ingest = []
        for root, _, files in os.walk(sources_dir):
            for file in files:
                ext = os.path.splitext(file)[1].lower()
                if ext in supported_extensions:
                    files_to_ingest.append(os.path.join(root, file))
        return files_to_ingest

    def _handle_duplicate_document(self, filename, file_hash, existing_doc):
        """
        Deduplication match — clone SurrealDB chunks from existing doc to new record.
        Uses surreal_db.clone_chunks to clone chunks atomically.
        """
        from extractor import surreal_db

        self.stdout.write(
            self.style.SUCCESS(
                f"   - [INSTANT CACHE] Found identical file hash under name '{existing_doc.original_filename}'."
            )
        )
        with transaction.atomic():
            doc = SourceDocument.objects.create(
                file=existing_doc.file,
                original_filename=filename,
                file_hash=file_hash,
                status=DocumentStatus.COMPLETED,
                language=existing_doc.language,
                author=existing_doc.author,
                title=f"{existing_doc.title} (Duplicate Source)",
                document_type=existing_doc.document_type,
                page_count=existing_doc.page_count,
                raw_markdown=existing_doc.raw_markdown,
                refined_markdown=existing_doc.refined_markdown,
                yaml_metadata=existing_doc.yaml_metadata,
                qa_dataset=existing_doc.qa_dataset,
                cost_usd=Decimal("0.00"),
                semantic_signature=existing_doc.semantic_signature,
                # Ingested corpus documents are the explicit shared corpus:
                # non-staff users may read them regardless of owner.
                is_public=True,
                expires_at=timezone.now() + timedelta(days=int(getattr(settings, "DATA_RETENTION_DAYS", 30))),
            )

        # Clone SurrealDB chunks outside transaction (DB has its own atomicity)
        try:
            surreal_db.clone_chunks(str(existing_doc.uuid), str(doc.uuid))
        except Exception as exc:
            doc.status = DocumentStatus.FAILED
            doc.error_message = f"Chunk clone failed: {exc}"
            doc.save(update_fields=["status", "error_message"])
            self.stdout.write(self.style.ERROR(f"   - [ERROR] Chunk clone failed; doc marked FAILED: {exc}"))
            return

        self.stdout.write(self.style.SUCCESS("   - [SUCCESS] Duplicated reference created in DB at $0.00 cost.\n"))

    def _cleanup_force_mode_duplicates(self, file_hash: str) -> None:
        """Deletes existing documents with the same file_hash when force mode is active."""
        old_docs = list(SourceDocument.objects.filter(file_hash=file_hash))
        if not old_docs:
            return
        deleting_pks = [d.pk for d in old_docs]
        for old_doc in old_docs:
            try:
                # Instant-cache clone rows share the original's physical
                # storage path rather than copying it — deleting the blob is
                # only safe when no row OUTSIDE this deletion set references
                # the same path, mirroring the teardown path's shared-reference
                # discipline (audit round 13).
                path = str(old_doc.file.name or "")
                if not path:
                    continue
                remaining_refs = SourceDocument.objects.filter(file=path).exclude(pk__in=deleting_pks).count()
                if remaining_refs == 0 and old_doc.file.storage.exists(path):
                    old_doc.file.delete(save=False)
            except Exception as exc:
                self.stdout.write(self.style.WARNING(f"   - [WARNING] Failed to delete old file: {exc}"))
        SourceDocument.objects.filter(file_hash=file_hash).delete()

    def _create_pending_document(self, file_path, filename, file_hash, force_mode):
        """Create document record and handle force mode deletions."""
        if force_mode:
            self._cleanup_force_mode_duplicates(file_hash)

        with open(file_path, "rb") as f:
            django_file = File(f, name=filename)
            with transaction.atomic():
                return SourceDocument.objects.create(
                    file=django_file,
                    original_filename=filename,
                    file_hash=file_hash,
                    status=DocumentStatus.PENDING,
                    # Ingested corpus documents are the explicit shared corpus.
                    is_public=True,
                )

    def _process_document(self, doc, sync_mode):
        """Process document synchronously or dispatch via Cloud Tasks."""

        if sync_mode:
            self.stdout.write("   - Running extraction pipeline synchronously...")
            process_document_task({"document_id": doc.id})
            doc.refresh_from_db()
            if doc.status == DocumentStatus.COMPLETED:
                self.stdout.write(
                    self.style.SUCCESS(
                        f"   - [SUCCESS] Processed! Title: '{doc.title}', Author: '{doc.author}', "
                        f"Language: '{doc.language}', Cost: ${doc.cost_usd:.4f} USD\n"
                    )
                )
            else:
                self.stdout.write(self.style.ERROR(f"   - [FAILED] Error: {doc.error_message or 'Unknown error'}\n"))
        else:
            self.stdout.write("   - Queueing asynchronous background task...")
            transaction.on_commit(lambda d_id=doc.id: cloud_tasks.enqueue(PROCESS_DOCUMENT_TASK, {"document_id": d_id}))
            self.stdout.write(self.style.SUCCESS("   - [QUEUED] Task dispatched to Cloud Tasks.\n"))
