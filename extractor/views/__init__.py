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

"""KORDA views package barrel.

Re-exports the consumed view-layer surface (CBVs, module-level view
functions, and shared helpers) so existing ``extractor.views.*`` imports —
primarily ``extractor/urls.py`` and test patch targets — keep resolving
after the view modules were split. Only names with demonstrated
package-level consumers are exported; everything else is imported from the
owning ``extractor.views.view_*`` module directly.
Resolution is lazy (PEP 562 ``__getattr__``): ``import extractor.views``
itself stays cheap and safe before Django apps are ready, and each symbol
or submodule is imported on first access.
"""

from __future__ import annotations

import importlib
from typing import Any

from core.public_routes import SENTRY_DEBUG_VIEW_NAME

_SUBMODULES = frozenset(
    {
        "view_currency",
        "view_admin",
        "view_audit",
        "view_auth",
        "view_authz",
        "view_common",
        "view_dashboard",
        "view_deployment",
        "view_document",
        "view_document_bulk",
        "view_document_retry",
        "view_exports",
        "view_guards",
        "view_json",
        "view_logging",
        "view_meta",
        "view_quiz",
        "view_rag",
        "view_upload",
    }
)

_EXPORTS: dict[str, str] = {
    name: module
    for module, names in {
        "view_admin": ("SaveSettingsView",),
        "view_audit": ("AuditLogListView",),
        "view_auth": (
            "KordaLoginView",
            "SupabaseSessionExchangeView",
            "forgot_password_view",
            "register_view",
            "reset_password_confirm_view",
        ),
        "view_common": (
            "get_request_actor_id",
            "parse_datetime",
            "wrap_surreal_doc",
        ),
        "view_dashboard": ("DashboardView", "DocumentStatusAPIView"),
        "view_deployment": ("DeploymentControllerView",),
        "view_document_bulk": ("BulkDocumentActionView", "DocumentPurgeAllView"),
        "view_document_retry": (
            "DocumentCancelView",
            "DocumentRetryView",
        ),
        "view_document": (
            "DocumentDeleteView",
            "DocumentDetailView",
            "DocumentSaveView",
        ),
        "view_exports": (
            "ExportCsvView",
            "ExportSftJsonlView",
            "ExportSqliteView",
            "ExportZipView",
            "SFTDatasetPreviewView",
        ),
        "view_meta": (
            "favicon_view",
            "healthz_view",
            "release_metadata_view",
            SENTRY_DEBUG_VIEW_NAME,
        ),
        "view_json": ("MAX_JSON_BODY_BYTES",),
        "view_quiz": (
            "CrystalSynthesizeAPIView",
            "MarkdownCompileAPIView",
            "QuizExportMarkdownView",
            "QuizGenerateAPIView",
            "QuizRateAPIView",
            "QuizStudioView",
            "QuizSubmitAPIView",
            "StrictLibrarianAPIView",
        ),
        "view_rag": ("DocumentRAGSearchView", "StreamQueryRAGView"),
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
    "MAX_JSON_BODY_BYTES",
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
    "ExportCsvView",
    "ExportSftJsonlView",
    "ExportSqliteView",
    "ExportZipView",
    "KordaLoginView",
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
    "favicon_view",
    "forgot_password_view",
    "get_request_actor_id",
    "healthz_view",
    "parse_datetime",
    "register_view",
    "release_metadata_view",
    "reset_password_confirm_view",
    SENTRY_DEBUG_VIEW_NAME,
    "wrap_surreal_doc",
]
