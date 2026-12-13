"""KORDA views package barrel.

Re-exports the full view-layer surface (CBVs, module-level view functions,
and shared helpers) so existing ``extractor.views.*`` imports and
``mock.patch`` targets keep resolving after the view modules were split.
Resolution is lazy (PEP 562 ``__getattr__``): ``import extractor.views``
itself stays cheap and safe before Django apps are ready, and each symbol
or submodule is imported on first access. New code should import from the
owning ``extractor.views.view_*`` module directly; this barrel exists for
compatibility, not as the preferred import path.
"""

from __future__ import annotations

import importlib
from typing import Any

_SUBMODULES = frozenset(
    {
        "currency",
        "view_admin",
        "view_audit",
        "view_auth",
        "view_authz",
        "view_common",
        "view_dashboard",
        "view_deployment",
        "view_document_bulk",
        "view_document_retry",
        "view_documents",
        "view_exports",
        "view_guards",
        "view_json",
        "view_logging",
        "view_misc",
        "view_quiz",
        "view_rag",
        "view_upload",
    }
)

_EXPORTS: dict[str, str] = {
    name: module
    for module, names in {
        "view_admin": ("SaveSettingsView",),
        "view_audit": (
            "AUDIT_ACTION_ALIASES",
            "AUDIT_ACTION_CHOICES",
            "AuditLogListView",
            "normalize_audit_action",
        ),
        "view_auth": (
            "TEMPLATE_FORGOT_PASSWORD",
            "TEMPLATE_REGISTER",
            "SupabaseSessionExchangeView",
            "forgot_password_view",
            "register_view",
            "reset_password_confirm_view",
        ),
        "view_common": (
            "DOCUMENT_NOT_FOUND_MSG",
            "ERR_INVALID_JSON_PAYLOAD",
            "ERR_RATE_LIMIT",
            "ERR_SERVICE_UNAVAILABLE",
            "ISO_8601_FORMAT",
            "MAX_JSON_BODY_BYTES",
            "ROUTE_DOCUMENT_DETAIL",
            "AetherJSONEncoder",
            "DocumentView",
            "build_synthetic_surreal_doc",
            "build_users_map",
            "doc_owner_id",
            "extract_clean_doc_uuid",
            "format_datetime",
            "get_offline_surreal_doc",
            "get_request_actor_id",
            "parse_datetime",
            "parse_user_query_ids",
            "wrap_surreal_doc",
        ),
        "view_dashboard": ("SNAPSHOT_CAPPED", "DashboardView", "DocumentStatusAPIView"),
        "view_deployment": ("DeploymentControllerView",),
        "view_document_bulk": ("BulkDocumentActionView", "DocumentPurgeAllView"),
        "view_document_retry": (
            "CANCEL_PERM_DENIED_MSG",
            "DOCUMENT_CANCEL_FAILURE_MSG",
            "DocumentCancelView",
            "DocumentRetryView",
        ),
        "view_documents": (
            "DOCUMENT_DELETE_FAILURE_MSG",
            "DocumentDeleteView",
            "DocumentDetailView",
            "DocumentSaveView",
        ),
        "view_exports": (
            "EXPORT_FAILURE_MSG",
            "EXPORT_RATE_LIMIT_MSG",
            "SFT_PREVIEW_RATE_LIMIT_MSG",
            "ExportCsvView",
            "ExportSftJsonlView",
            "ExportSqliteView",
            "ExportZipView",
            "SFTDatasetPreviewView",
        ),
        "view_logging": ("VIEWS_LOGGER_NAME",),
        "view_misc": (
            "favicon_view",
            "healthz_view",
            "release_metadata_view",
            "sentry_debug_view",
        ),
        "view_quiz": (
            "CONTENT_DISPOSITION_ATTACHMENT",
            "CrystalSynthesizeAPIView",
            "MarkdownCompileAPIView",
            "QuizExportMarkdownView",
            "QuizGenerateAPIView",
            "QuizRateAPIView",
            "QuizStudioView",
            "QuizSubmitAPIView",
            "StrictLibrarianAPIView",
        ),
        "view_rag": ("RAG_RATE_LIMIT_MSG", "DocumentRAGSearchView", "StreamQueryRAGView"),
        "view_upload": ("ALLOWED_UPLOAD_EXTENSIONS", "UploadView"),
    }.items()
    for name in names
}


def __getattr__(name: str) -> Any:
    module_name = _EXPORTS.get(name)
    if module_name is None and name not in _SUBMODULES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    # nosemgrep: python.lang.security.audit.non-literal-import.non-literal-import -- module_name/name can only be literal view_* modules listed in the _EXPORTS/_SUBMODULES whitelists.
    module = importlib.import_module(f"{__name__}.{module_name or name}")
    value = getattr(module, name) if module_name is not None else module
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__) | _SUBMODULES)


__all__ = [
    "ALLOWED_UPLOAD_EXTENSIONS",
    "AUDIT_ACTION_ALIASES",
    "AUDIT_ACTION_CHOICES",
    "CANCEL_PERM_DENIED_MSG",
    "CONTENT_DISPOSITION_ATTACHMENT",
    "DOCUMENT_CANCEL_FAILURE_MSG",
    "DOCUMENT_DELETE_FAILURE_MSG",
    "DOCUMENT_NOT_FOUND_MSG",
    "ERR_INVALID_JSON_PAYLOAD",
    "ERR_RATE_LIMIT",
    "ERR_SERVICE_UNAVAILABLE",
    "EXPORT_FAILURE_MSG",
    "EXPORT_RATE_LIMIT_MSG",
    "ISO_8601_FORMAT",
    "MAX_JSON_BODY_BYTES",
    "RAG_RATE_LIMIT_MSG",
    "ROUTE_DOCUMENT_DETAIL",
    "SFT_PREVIEW_RATE_LIMIT_MSG",
    "SNAPSHOT_CAPPED",
    "TEMPLATE_FORGOT_PASSWORD",
    "TEMPLATE_REGISTER",
    "VIEWS_LOGGER_NAME",
    "AetherJSONEncoder",
    "AuditLogListView",
    "BulkDocumentActionView",
    "CrystalSynthesizeAPIView",
    "DashboardView",
    "DeploymentControllerView",
    "DocumentCancelView",
    "DocumentDeleteView",
    "DocumentDetailView",
    "DocumentPurgeAllView",
    "DocumentRAGSearchView",
    "DocumentRetryView",
    "DocumentSaveView",
    "DocumentStatusAPIView",
    "DocumentView",
    "ExportCsvView",
    "ExportSftJsonlView",
    "ExportSqliteView",
    "ExportZipView",
    "MarkdownCompileAPIView",
    "QuizExportMarkdownView",
    "QuizGenerateAPIView",
    "QuizRateAPIView",
    "QuizStudioView",
    "QuizSubmitAPIView",
    "SFTDatasetPreviewView",
    "SaveSettingsView",
    "StreamQueryRAGView",
    "StrictLibrarianAPIView",
    "SupabaseSessionExchangeView",
    "UploadView",
    "build_synthetic_surreal_doc",
    "build_users_map",
    "doc_owner_id",
    "extract_clean_doc_uuid",
    "favicon_view",
    "forgot_password_view",
    "format_datetime",
    "get_offline_surreal_doc",
    "get_request_actor_id",
    "healthz_view",
    "normalize_audit_action",
    "parse_datetime",
    "parse_user_query_ids",
    "register_view",
    "release_metadata_view",
    "reset_password_confirm_view",
    "sentry_debug_view",
    "wrap_surreal_doc",
]
