"""KORDA views package barrel.

Re-exports the full view-layer surface (CBVs, module-level view functions,
and shared helpers) so existing ``extractor.views.*`` imports and
``mock.patch`` targets keep resolving after the view modules were split.
New code should import from the owning ``extractor.views.view_*`` module
directly; this barrel exists for compatibility, not as the preferred
import path.
"""

from __future__ import annotations

from extractor.views.view_admin import SaveSettingsView
from extractor.views.view_audit import (
    AUDIT_ACTION_ALIASES,
    AUDIT_ACTION_CHOICES,
    AuditLogListView,
    normalize_audit_action,
)
from extractor.views.view_auth import (
    TEMPLATE_FORGOT_PASSWORD,
    TEMPLATE_REGISTER,
    SupabaseSessionExchangeView,
    forgot_password_view,
    register_view,
    reset_password_confirm_view,
)
from extractor.views.view_common import (
    DOCUMENT_NOT_FOUND_MSG,
    ERR_INVALID_JSON_PAYLOAD,
    ERR_RATE_LIMIT,
    ERR_SERVICE_UNAVAILABLE,
    ISO_8601_FORMAT,
    MAX_JSON_BODY_BYTES,
    ROUTE_DOCUMENT_DETAIL,
    AetherJSONEncoder,
    DocumentView,
    build_synthetic_surreal_doc,
    build_users_map,
    doc_owner_id,
    extract_clean_doc_uuid,
    format_datetime,
    get_offline_surreal_doc,
    get_request_actor_id,
    parse_datetime,
    parse_user_query_ids,
    wrap_surreal_doc,
)
from extractor.views.view_dashboard import (
    SNAPSHOT_CAPPED,
    DashboardView,
    DocumentStatusAPIView,
)
from extractor.views.view_deployment import DeploymentControllerView
from extractor.views.view_document_bulk import BulkDocumentActionView, DocumentPurgeAllView
from extractor.views.view_document_retry import (
    CANCEL_PERM_DENIED_MSG,
    DOCUMENT_CANCEL_FAILURE_MSG,
    DocumentCancelView,
    DocumentRetryView,
)
from extractor.views.view_documents import (
    DOCUMENT_DELETE_FAILURE_MSG,
    DocumentDeleteView,
    DocumentDetailView,
    DocumentSaveView,
)
from extractor.views.view_exports import (
    EXPORT_FAILURE_MSG,
    EXPORT_RATE_LIMIT_MSG,
    SFT_PREVIEW_RATE_LIMIT_MSG,
    ExportCsvView,
    ExportSftJsonlView,
    ExportSqliteView,
    ExportZipView,
    SFTDatasetPreviewView,
)

# Shared logger name for the whole view layer lives in the leaf module
# view_logging so view_authz/view_guards/view_common can import it without
# cycling through this barrel; re-exported here for compatibility.
from extractor.views.view_logging import VIEWS_LOGGER_NAME
from extractor.views.view_misc import (
    favicon_view,
    healthz_view,
    release_metadata_view,
    sentry_debug_view,
)
from extractor.views.view_quiz import (
    CONTENT_DISPOSITION_ATTACHMENT,
    CrystalSynthesizeAPIView,
    MarkdownCompileAPIView,
    QuizExportMarkdownView,
    QuizGenerateAPIView,
    QuizRateAPIView,
    QuizStudioView,
    QuizSubmitAPIView,
    StrictLibrarianAPIView,
)
from extractor.views.view_rag import (
    RAG_RATE_LIMIT_MSG,
    DocumentRAGSearchView,
    StreamQueryRAGView,
)
from extractor.views.view_upload import (
    ALLOWED_UPLOAD_EXTENSIONS,
    UploadView,
)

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
