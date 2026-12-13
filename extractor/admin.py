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

from __future__ import annotations

from django.contrib import admin

from extractor.models import AuditLog, MonthlySpendLog, SourceDocument, SystemSettings
from extractor.request_utils import KEY_CSRF_TRUSTED_ORIGINS


@admin.register(SourceDocument)
class SourceDocumentAdmin(admin.ModelAdmin):
    list_display = ("title", "language", "author", "document_type", "status", "is_public", "cost_usd", "created_at")
    list_filter = ("status", "language", "document_type", "is_public", "created_at")
    search_fields = ("title", "original_filename", "author", "file_hash", "semantic_signature")
    readonly_fields = (
        "uuid",
        "file_hash",
        "retry_count",
        "created_at",
        "updated_at",
        "expires_at",
        # Content-derived and spend fields must flow through the edit/reprocess
        # pipeline so chunks, embeddings, versions, and audit stay consistent.
        "raw_markdown",
        "refined_markdown",
        "yaml_metadata",
        "qa_dataset",
        "input_tokens",
        "output_tokens",
        "cost_usd",
    )
    fieldsets = (
        (
            "General Information",
            {"fields": ("uuid", "file", "original_filename", "file_hash", "status", "is_public", "error_message")},
        ),
        (
            "Taxonomy & Curation Metadata",
            {"fields": ("title", "author", "language", "document_type", "page_count", "semantic_signature")},
        ),
        (
            "LLM Outputs & Costs",
            {
                "fields": (
                    "raw_markdown",
                    "refined_markdown",
                    "yaml_metadata",
                    "qa_dataset",
                    "input_tokens",
                    "output_tokens",
                    "cost_usd",
                    "retry_count",
                )
            },
        ),
        ("GDPR & Lifecycle Auditing", {"fields": ("created_at", "updated_at", "expires_at")}),
    )


@admin.register(SystemSettings)
class SystemSettingsAdmin(admin.ModelAdmin):
    list_display = ("id", "monthly_budget_usd", "selected_model")
    # Settings must flow through SaveSettingsView, which enforces the model
    # whitelist, budget bounds, and HTTPS-only CSRF origin validation. Direct
    # admin edits would bypass those guards.
    readonly_fields = ("monthly_budget_usd", "selected_model", "currency", KEY_CSRF_TRUSTED_ORIGINS)


@admin.register(MonthlySpendLog)
class MonthlySpendLogAdmin(admin.ModelAdmin):
    list_display = ("year", "month", "accumulated_cost_usd", "accumulated_input_tokens", "accumulated_output_tokens")
    list_filter = ("year", "month")
    readonly_fields = ("year", "month", "accumulated_cost_usd", "accumulated_input_tokens", "accumulated_output_tokens")


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "user", "action", "document", "ip_address")
    list_filter = ("action", "created_at", "user")
    search_fields = ("details", "ip_address", "document__original_filename", "user__username")
    readonly_fields = ("created_at", "user", "action", "document", "ip_address", "details")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
