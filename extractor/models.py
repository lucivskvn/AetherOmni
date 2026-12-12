from __future__ import annotations

import logging
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from django.contrib.auth.models import User
from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.db import models
from django.db.models import JSONField
from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver

from extractor.request_utils import KEY_CSRF_TRUSTED_ORIGINS
from extractor.surreal.surreal_offline_store import is_offline
from extractor.task_state import (
    STATUS_COMPLETED,
    STATUS_EMBEDDING,
    STATUS_EXTRACTING,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_REFINING,
)

logger = logging.getLogger(__name__)

_RAG_CACHE_INVALIDATION_FAILED = "[Cache] Failed to invalidate RAG cache for %s: %s"


class SafeVectorField(models.Field):
    """Legacy field stub to prevent Django migration import errors."""

    def __init__(self, *args, **kwargs):
        kwargs.pop("dimensions", 768)
        super().__init__(*args, **kwargs)

    def db_type(self, connection):
        return "TEXT"


class DocumentStatus(models.TextChoices):
    """Canonical document lifecycle statuses (SurrealDB + ORM share these values)."""

    # Members are annotated Any because mypy (without django-stubs) infers the
    # (value, label) tuple literal as tuple[str, str] rather than a TextChoices
    # member; the annotation is erased at runtime and does not affect Django.
    PENDING: Any = STATUS_PENDING, "Queued"
    EXTRACTING: Any = STATUS_EXTRACTING, "OCR & Layout Analysis"
    REFINING: Any = STATUS_REFINING, "Semantic Curation"
    EMBEDDING: Any = STATUS_EMBEDDING, "Vector Indexing"
    COMPLETED: Any = STATUS_COMPLETED, "Completed"
    FAILED: Any = STATUS_FAILED, "Failed"


class SourceDocument(models.Model):
    """
    Primary document record stored in SQLite.
    Vector chunks, semantic cache, and user memories live in SurrealDB.
    """

    STATUS_CHOICES = DocumentStatus.choices

    # Secure identifier for URL routing to prevent IDOR / enumeration attacks.
    # BUG-04: unique=True added to match SurrealDB's idx_documents_uuid UNIQUE.
    # Migration 0021 backfills any pre-existing NULL uuid rows before this constraint applies.
    uuid = models.UUIDField(default=uuid.uuid4, editable=False, db_index=True, unique=True)

    uploaded_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="uploaded_documents"
    )

    # File storage
    file = models.FileField(upload_to="documents/%Y/%m/%d/", max_length=500, db_index=True)
    original_filename = models.CharField(max_length=255)
    file_hash = models.CharField(max_length=64, db_index=True)  # SHA-256 content address

    # Metadata extracted or analyzed
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=DocumentStatus.PENDING)
    error_message = models.TextField(blank=True, default="")
    cloud_task_name = models.CharField(max_length=512, blank=True, default="")
    cancel_requested = models.BooleanField(default=False)

    # Curated taxonomy fields for Digital Preservation exports
    language = models.CharField(max_length=50, blank=True, default="Unknown")
    author = models.CharField(max_length=255, blank=True, default="Unknown")
    title = models.CharField(max_length=255, blank=True, default="Untitled")
    document_type = models.CharField(max_length=50, blank=True, default="PDF")
    page_count = models.IntegerField(default=0)

    # Legal and Provenance Tracking
    publisher = models.CharField(max_length=255, blank=True, default="Unknown")
    publication_year = models.CharField(max_length=4, blank=True, default="")
    license_type = models.CharField(max_length=100, blank=True, default="Unknown")
    doi = models.CharField(max_length=255, blank=True, default="")

    # Processing outputs
    raw_markdown = models.TextField(blank=True)  # Stage 1 OCR output
    refined_markdown = models.TextField(blank=True)  # Stage 2 editorial output (editor edits this)
    yaml_metadata = models.TextField(blank=True)  # Extracted YAML metadata block
    qa_dataset = JSONField(default=list, blank=True)  # Extracted Q&A dataset pairs for SFT

    # Operational metrics & budget auditing
    input_tokens = models.IntegerField(default=0)
    output_tokens = models.IntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=10, decimal_places=6, default=0.0)

    # Deduplication & cross-lingual translation linkages
    semantic_signature = models.CharField(max_length=64, blank=True, default="", db_index=True)

    # Operational metrics & budget auditing — BUG-17: PositiveIntegerField
    # enforces retry_count >= 0 at the DB level, preventing negative values
    # that could bypass the retry_count >= 3 limit guard.
    retry_count = models.PositiveIntegerField(default=0)
    # Mirrors the Surreal documents.pending_operation marker: "reembed" means
    # the PENDING state awaits re-embedding (edited markdown), not full
    # extraction, so the stale-task reaper picks the right task type.
    pending_operation = models.CharField(max_length=32, blank=True, default="")

    # Lifespans and GDPR auditing
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)  # GDPR auto-cleanup target

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.title} ({self.language})"


class SystemSettings(models.Model):
    CURRENCY_CHOICES = [
        ("auto", "Detected by Browser Locale"),
        ("USD", "USD ($)"),
        ("IDR", "IDR (Rp)"),
        ("SAR", "SAR (SR)"),
    ]
    monthly_budget_usd = models.DecimalField(max_digits=10, decimal_places=2, default=10.00)
    selected_model = models.CharField(max_length=100, default="auto")
    currency = models.CharField(max_length=10, choices=CURRENCY_CHOICES, default="auto")
    csrf_trusted_origins = models.TextField(
        blank=True,
        default="",
        help_text="Comma-separated list of custom domains/origins to trust for CSRF (e.g. https://my-custom-domain.com).",
    )

    @classmethod
    def get_or_create_settings(cls):

        if not is_offline():
            from decimal import Decimal

            from extractor import surreal_db

            class SurrealSettings:
                def __init__(self, raw_data):
                    self.id = 1
                    self.pk = 1
                    self.monthly_budget_usd = Decimal(str(raw_data.get("monthly_budget_usd", 10.0)))
                    self.selected_model = raw_data.get("selected_model", "auto")
                    self.currency = raw_data.get("currency", "auto")
                    self.csrf_trusted_origins = raw_data.get(KEY_CSRF_TRUSTED_ORIGINS, "")

                def save(self, *args, **kwargs):
                    raise RuntimeError("SurrealSettings is a read-only proxy; persist settings via SaveSettingsView.")

                def delete(self, *args, **kwargs):
                    raise RuntimeError(
                        "SurrealSettings is a read-only proxy; deletion is unsupported for remote settings."
                    )

                def __str__(self):
                    return f"SystemSettings(Budget=${self.monthly_budget_usd}, Model={self.selected_model})"

            try:
                raw = surreal_db.get_system_settings()
            except Exception as e:
                logger.exception("[SystemSettings] Failed to fetch settings from SurrealDB.")
                raise RuntimeError(
                    "System settings backend is unavailable; refusing to fall back to local defaults."
                ) from e

            if raw is not None:
                try:
                    return SurrealSettings(raw)
                except Exception as e:
                    # A malformed remote payload must not silently degrade to
                    # Django defaults (e.g. the $10 budget fallback) in prod.
                    logger.exception("[SystemSettings] Malformed SurrealDB settings payload: %s", e)
                    if not is_offline():
                        raise RuntimeError(
                            "System settings payload is malformed; refusing to fall back to local defaults."
                        ) from e

        obj, _ = cls.objects.get_or_create(id=1)
        return obj

    def __str__(self):
        return f"SystemSettings(Budget=${self.monthly_budget_usd}, Model={self.selected_model})"


class AuditAction:
    """Shared string constants for AuditLog.action to eliminate magic strings."""

    LOGIN = "LOGIN"
    LOGOUT = "LOGOUT"
    UPLOAD = "UPLOAD"
    UPLOAD_CACHED = "UPLOAD_CACHED"
    EXTRACTION_START = "EXTRACTION_START"
    EXTRACTION_COMPLETED = "EXTRACTION_COMPLETED"
    EXTRACTION_FAILED = "EXTRACTION_FAILED"
    DELETE = "DELETE"
    PURGE_ALL = "PURGE_ALL"
    DOCUMENT_EDITED = "DOCUMENT_EDITED"
    DOCUMENT_REQUEUED = "DOCUMENT_REQUEUED"
    DOCUMENT_CANCELLED = "DOCUMENT_CANCELLED"
    SYSTEM_CONTROL = "SYSTEM_CONTROL"
    EXPORT = "EXPORT"


class AuditLog(models.Model):
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="audit_logs")
    action = models.CharField(max_length=50, db_index=True)  # Use AuditAction constants for all action values
    document = models.ForeignKey(
        SourceDocument, on_delete=models.SET_NULL, null=True, blank=True, related_name="audit_logs"
    )
    details = models.TextField(blank=True, default="")
    ip_address = models.GenericIPAddressField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    # SEC-06 fix: expose `timestamp` as a property alias for `created_at` so that
    # audit_log_to_dict() serialising key "timestamp" does not cause AttributeError
    # in consumers. The underlying DB column remains `created_at`.
    @property
    def timestamp(self):
        return self.created_at

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        # SET_NULL cascades on user/document deletion arrive as update_fields
        # subsets; every other mutation path is rejected.
        is_cascade_null = update_fields and set(update_fields).issubset({"user", "document"})
        if self.pk and not is_cascade_null:
            raise PermissionError("AuditLog records are immutable append-only ledgers and cannot be modified.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionError("AuditLog records are immutable append-only ledgers and cannot be deleted.")

    def __str__(self):
        return f"{self.created_at} - {self.user} - {self.action}"


class UserMemory(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="memories")
    memory_text = models.TextField()
    embedding = models.JSONField()  # 768-dim float vector
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user.username} - {self.memory_text[:30]}"


class MonthlySpendLog(models.Model):
    """
    Persistent accumulator for AI compute spend, keyed by calendar month.
    Stores offline-mode spend when a Django SourceDocument is deleted. In the
    production SurrealDB mode, the document deletion path is the sole spend
    accounting authority.
    """

    year = models.SmallIntegerField(db_index=True)
    month = models.SmallIntegerField()  # 1-12
    accumulated_cost_usd = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    accumulated_input_tokens = models.BigIntegerField(default=0)
    accumulated_output_tokens = models.BigIntegerField(default=0)

    class Meta:
        unique_together = (("year", "month"),)
        ordering = ["-year", "-month"]

    @classmethod
    def _add_cost_surreal(cls, year: int, month: int, cost: Decimal, in_tok: int, out_tok: int) -> bool:
        from extractor import surreal_db

        # Append-only ledger INSERT: concurrent spend events cannot lose
        # increments through a read-modify-write on a shared KV value.
        return surreal_db.monthly_spend_ledger_add(
            year, month, cost_usd=float(cost), input_tokens=in_tok, output_tokens=out_tok
        )

    @classmethod
    def _add_cost_django(cls, year: int, month: int, cost: Decimal, in_tok: int, out_tok: int) -> bool:
        from decimal import Decimal as D

        from django.db import IntegrityError

        try:
            try:
                cls.objects.get_or_create(year=year, month=month)
            except IntegrityError:
                # A concurrent writer won the insert race; the row exists now.
                logger.warning("[MonthlyLog] get_or_create raced for %s-%s", year, month)

            updated = cls.objects.filter(year=year, month=month).update(
                accumulated_cost_usd=models.F("accumulated_cost_usd") + D(str(cost)),
                accumulated_input_tokens=models.F("accumulated_input_tokens") + in_tok,
                accumulated_output_tokens=models.F("accumulated_output_tokens") + out_tok,
            )
            if updated != 1:
                # The racing transaction rolled back between get_or_create and
                # update — the bucket row is gone and the increment was lost.
                logger.warning("[MonthlyLog] spend update matched no row for %s-%s", year, month)
                return False
            return True
        except Exception as exc:  # pragma: no cover
            logger.warning("[MonthlyLog] add_cost skipped: %s", exc)
            return False

    @classmethod
    def add_cost(cls, date: datetime, cost: Decimal, in_tok: int = 0, out_tok: int = 0) -> bool:
        """Thread-safe upsert: add cost to the specified year/month bucket."""

        year, month = date.year, date.month
        if not is_offline():
            return cls._add_cost_surreal(year, month, cost, in_tok, out_tok)
        return cls._add_cost_django(year, month, cost, in_tok, out_tok)

    @classmethod
    def total_for_month(cls, year: int, month: int) -> Decimal:
        """Return the total spend for the given calendar month."""
        return cls.total_for_month_detail(year, month)[0]

    @classmethod
    def total_for_month_detail(cls, year: int, month: int) -> tuple[Decimal, bool]:
        """Return ``(total, complete)`` for the given calendar month.

        ``complete`` is False when a spend leg could not be read, so display
        callers can flag an under-reported total instead of presenting it as
        verified. Enforcement callers (``enforce_monthly_budget``,
        ``is_budget_exceeded``) must fail closed when ``complete`` is False
        rather than treating the partial total as authoritative.
        """
        from decimal import Decimal as D

        if not is_offline():
            return cls._surreal_month_total(year, month)

        try:
            row = cls.objects.filter(year=year, month=month).first()
            return (row.accumulated_cost_usd if row else D("0.0")), True
        except Exception:  # pragma: no cover — handles pre-migration state
            return D("0.0"), False

    @staticmethod
    def _surreal_month_total(year: int, month: int) -> tuple[Decimal, bool]:
        """Return ``(total, complete)`` summed across production spend backends.

        The legacy KV aggregate is frozen at cutover while new spend appends to
        monthly_spend_ledger, so summing both never double-counts. Any leg that
        cannot be read — or yields a malformed payload — marks the total
        incomplete so enforcement callers fail closed.
        """
        import json
        from decimal import Decimal as D

        from extractor import surreal_db

        total = D("0.0")
        complete = True
        key = f"monthly_spend_log:{year}:{month}"
        try:
            existing = surreal_db.kv_cache_get(key)
            if existing:
                data = json.loads(existing) if isinstance(existing, str) else existing
                total += D(str(data.get("accumulated_cost_usd", 0.0)))
        except Exception as exc:
            complete = False
            logger.warning("[SurrealDB] Failed to read cost from KV cache monthly log: %s", exc)
        try:
            ledger = surreal_db.monthly_spend_ledger_total(year, month)
        except Exception as exc:
            complete = False
            ledger = None
            logger.warning("[SurrealDB] Failed to read monthly spend ledger total: %s", exc)
        if ledger is None:
            complete = False
        else:
            try:
                # `or 0.0` covers a present-but-null cost_usd; any other
                # malformed payload must fail closed via complete=False
                # rather than raise and 500 the budget check.
                total += D(str(ledger.get("cost_usd") or 0.0))
            except Exception as exc:
                complete = False
                logger.warning("[SurrealDB] Malformed monthly spend ledger total: %s", exc)
        return total, complete


# ── Signal Receivers for Auth Event Auditing ──────────────────────────────────


@receiver(user_logged_in)
def log_user_login(sender, request, user, **kwargs):
    ip = None
    if request:
        from extractor.request_utils import get_client_ip

        ip = get_client_ip(request)
    from extractor.utils import AuditEvent, log_audit_event

    log_audit_event(
        AuditEvent(
            action=AuditAction.LOGIN,
            user=user,
            actor_id=getattr(request, "session", {}).get("supabase_user_id") if request else None,
            details=f"User '{user.username}' authenticated successfully.",
            ip_address=ip,
        )
    )


@receiver(user_logged_out)
def log_user_logout(sender, request, user, **kwargs):
    if user:
        ip = None
        if request:
            from extractor.request_utils import get_client_ip

            ip = get_client_ip(request)
        from extractor.utils import AuditEvent, log_audit_event

        log_audit_event(
            AuditEvent(
                action=AuditAction.LOGOUT,
                user=user,
                actor_id=getattr(request, "session", {}).get("supabase_user_id") if request else None,
                details=f"User '{user.username}' logged out.",
                ip_address=ip,
            )
        )


# ── Signal Receivers for SurrealDB RAG Cache Invalidation ────────────────────


def purge_rag_cache():
    """
    Purges all cached query/answer pairs from the SurrealDB rag_cache table
    and wipes exact-match KV cache entries with the 'rag_search_cache:' prefix.
    """

    if is_offline():
        return
    try:
        from extractor import surreal_db

        surreal_db.kv_cache_delete_pattern(surreal_db.RAG_SEARCH_CACHE_PREFIX)
        surreal_db.purge_all_rag_cache()
    except Exception as exc:
        logger.warning("[Cache] Failed to purge SurrealDB RAG cache: %s", exc)


@receiver(pre_delete, sender=SourceDocument)
def flush_cost_to_monthly_log(sender, instance, **kwargs):
    """
    Persist offline-mode document spend before its Django row is removed.

    Online deletion already records the SurrealDB document cost before removing
    the mirrored Django row. Keeping this signal offline-only prevents one
    production deletion from incrementing the monthly ledger twice.
    """

    if not is_offline():
        return
    if instance.cost_usd and instance.cost_usd > 0:
        # Attribute to last pipeline activity, matching the live-spend budget
        # convention — created_at would misfile cross-month processing spend.
        ts = instance.updated_at or instance.created_at
        try:
            if not MonthlySpendLog.add_cost(
                date=ts,
                cost=instance.cost_usd,
                in_tok=instance.input_tokens or 0,
                out_tok=instance.output_tokens or 0,
            ):
                logger.warning("[MonthlyLog] Spend flush returned failure for document %s", instance.pk)
        except Exception as exc:  # pragma: no cover
            logger.warning("[MonthlyLog] Failed to flush cost before delete: %s", exc)


def _delete_orphaned_document_blob(instance) -> None:
    """Remove the backing storage object when no surviving document shares it.

    Dedup clones reference the same blob, so deletion is refcounted on
    file_hash against the authoritative SurrealDB store in production.
    """
    file_field = getattr(instance, "file", None)
    object_name = getattr(file_field, "name", None) or (str(file_field) if file_field else "")
    if not object_name:
        return
    try:
        from extractor import surreal_db

        if is_offline():
            still_referenced = (
                SourceDocument.objects.filter(file_hash=instance.file_hash).exclude(pk=instance.pk).exists()
            )
        else:
            rows = surreal_db.first_result(
                surreal_db.run(
                    "SELECT count() AS n FROM documents WHERE file_hash = $h AND doc_uuid != $u GROUP ALL;",
                    {"h": instance.file_hash, "u": str(instance.uuid)},
                )
            )
            still_referenced = bool(rows and rows[0].get("n", 0))
        if still_referenced:
            return
        from django.core.files.storage import default_storage

        if default_storage.exists(object_name):
            default_storage.delete(object_name)
    except Exception as exc:
        logger.warning("[Cleanup] Failed to delete orphaned file for %s: %s", instance.uuid, exc)


@receiver(post_save, sender=SourceDocument)
def invalidate_rag_cache_on_save(sender, instance, **kwargs):
    """Invalidate only the semantic-cache rows derived from this document.

    The previous implementation purged the entire multi-tenant rag_cache and
    every actor's KV prefix on each COMPLETED save; per-document deletion keeps
    other tenants' cached answers warm.
    """
    if instance.status != DocumentStatus.COMPLETED:
        return

    if is_offline():
        return
    try:
        from extractor import surreal_db

        try:
            surreal_db.delete_rag_cache_for_document(str(instance.uuid))
        except Exception as exc:
            logger.warning(_RAG_CACHE_INVALIDATION_FAILED, instance.uuid, exc)
        # KV entries are keyed per actor (rag_search_cache:{actor}:{scope}:{hash}).
        # Scope the wipe to the owning actor; unowned docs feed every tenant's
        # scope, so only the global prefix invalidates them correctly.
        actor_id = getattr(instance, "uploaded_by_id", None)
        prefix = f"{surreal_db.RAG_SEARCH_CACHE_PREFIX}{actor_id}:" if actor_id else surreal_db.RAG_SEARCH_CACHE_PREFIX
        surreal_db.kv_cache_delete_pattern(prefix)
    except Exception as exc:
        logger.warning(_RAG_CACHE_INVALIDATION_FAILED, instance.uuid, exc)


@receiver(post_delete, sender=SourceDocument)
def invalidate_rag_cache_on_delete(sender, instance, **kwargs):

    if is_offline():
        return
    surreal_deleted = False
    try:
        from extractor import surreal_db

        try:
            surreal_db.delete_document(str(instance.uuid))
            surreal_deleted = True
        except Exception as exc:
            logger.warning("[Cleanup] Failed to delete SurrealDB document: %s", exc)
        try:
            surreal_db.delete_rag_cache_for_document(str(instance.uuid))
        except Exception as exc:
            logger.warning(_RAG_CACHE_INVALIDATION_FAILED, instance.uuid, exc)
        actor_id = getattr(instance, "uploaded_by_id", None)
        prefix = f"{surreal_db.RAG_SEARCH_CACHE_PREFIX}{actor_id}:" if actor_id else surreal_db.RAG_SEARCH_CACHE_PREFIX
        surreal_db.kv_cache_delete_pattern(prefix)
    except Exception as exc:
        logger.warning("[Cleanup] Failed to invalidate caches for %s: %s", instance.uuid, exc)
    if surreal_deleted:
        _delete_orphaned_document_blob(instance)
