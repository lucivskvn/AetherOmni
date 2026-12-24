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

from django.contrib.auth import views as auth_views
from django.urls import path, reverse_lazy

import extractor.tasks.task_handlers as task_handlers
from extractor import views
from extractor.forms import TurnstileAuthenticationForm
from extractor.gcp import eventarc_gcs
from extractor.utils import ROUTE_PW_CHANGE_DONE

urlpatterns = [
    path("favicon.ico", views.favicon_view, name="favicon"),
    path("livez", views.livez_view, name="livez"),
    path("csp-report/", views.csp_report_view, name="csp_report"),
    path("release/", views.release_metadata_view, name="release_metadata"),
    path(
        "login/",
        views.KordaLoginView.as_view(
            template_name="extractor/login.html", authentication_form=TurnstileAuthenticationForm
        ),
        name="login",
    ),
    path("logout/", auth_views.LogoutView.as_view(next_page="login"), name="logout"),
    path("register/", views.register_view, name="register"),
    path("forgot-password/", views.forgot_password_view, name="forgot_password"),
    path("reset-password-confirm/", views.reset_password_confirm_view, name="reset_password_confirm"),
    path("", views.DashboardView.as_view(), name="dashboard"),
    path("upload/", views.UploadView.as_view(), name="upload_document"),
    path("audit-logs/", views.AuditLogListView.as_view(), name="audit_logs"),
    path("document/<uuid:doc_uuid>/", views.DocumentDetailView.as_view(), name="document_detail"),
    path("document/<uuid:doc_uuid>/save/", views.DocumentSaveView.as_view(), name="save_document"),
    path("document/<uuid:doc_uuid>/delete/", views.DocumentDeleteView.as_view(), name="delete_document"),
    path("document/<uuid:doc_uuid>/retry/", views.DocumentRetryView.as_view(), name="retry_document"),
    path("document/<uuid:doc_uuid>/cancel/", views.DocumentCancelView.as_view(), name="cancel_document"),
    path("purge-all/", views.DocumentPurgeAllView.as_view(), name="purge_all_documents"),
    path("rag-search/", views.DocumentRAGSearchView.as_view(), name="rag_search"),
    path("export/", views.ExportZipView.as_view(), name="export_zip"),
    path("export/sft-jsonl/", views.ExportSftJsonlView.as_view(), name="export_sft_jsonl"),
    path("export/sqlite/", views.ExportSqliteView.as_view(), name="export_sqlite"),
    path("export/csv/", views.ExportCsvView.as_view(), name="export_csv"),
    path("document/<uuid:doc_uuid>/sft-preview/", views.SFTDatasetPreviewView.as_view(), name="sft_dataset_preview"),
    path("bulk-action/", views.BulkDocumentActionView.as_view(), name="bulk_action"),
    path("save-settings/", views.SaveSettingsView.as_view(), name="save_settings"),
    path("api/documents/status/", views.DocumentStatusAPIView.as_view(), name="document_status_api"),
    path("api/v1/stream-query/", views.StreamQueryRAGView.as_view(), name="stream_query_rag"),
    path("api/v1/librarian-search/", views.StrictLibrarianAPIView.as_view(), name="strict_librarian_search"),
    path("api/v1/crystals/synthesize/", views.CrystalSynthesizeAPIView.as_view(), name="crystal_synthesize"),
    path("api/v1/compile-markdown/", views.MarkdownCompileAPIView.as_view(), name="compile_markdown"),
    path("quiz-studio/", views.QuizStudioView.as_view(), name="quiz_studio"),
    path("api/v1/quiz/generate/", views.QuizGenerateAPIView.as_view(), name="quiz_generate"),
    path("api/v1/quiz/submit/", views.QuizSubmitAPIView.as_view(), name="quiz_submit"),
    path("api/v1/quiz/rate/", views.QuizRateAPIView.as_view(), name="quiz_rate"),
    path("quiz-studio/export/", views.QuizExportMarkdownView.as_view(), name="quiz_export_markdown"),
    path("deployment-controller/", views.DeploymentControllerView.as_view(), name="deployment_controller"),
    path(
        "password-change/",
        auth_views.PasswordChangeView.as_view(
            template_name="extractor/password_change.html", success_url=reverse_lazy(ROUTE_PW_CHANGE_DONE)
        ),
        name="password_change",
    ),
    path(
        "password-change/done/",
        auth_views.PasswordChangeDoneView.as_view(template_name="extractor/password_change_done.html"),
        name=ROUTE_PW_CHANGE_DONE,
    ),
    # Cloud Tasks internal webhook receiver (CSRF-exempt, OIDC-verified)
    path("internal/tasks/<str:task_name>/", task_handlers.CloudTaskHandlerView.as_view(), name="cloud_task_handler"),
    # Eventarc GCS raw/ object finalization receiver (CSRF-exempt, OIDC-verified)
    path("internal/events/gcs-raw/", eventarc_gcs.EventarcGCSRawView.as_view(), name="eventarc_gcs_raw"),
    # Client-side Supabase OAuth session exchange endpoint
    path(
        "api/auth/supabase-session/",
        views.SupabaseSessionExchangeView.as_view(),
        name="supabase_session_exchange",
    ),
    # Heartbeat revalidation: the client posts its live GoTrue access token so
    # Supabase-side revocation propagates into Django sessions (Auth-1).
    path(
        "api/auth/supabase-session-refresh/",
        views.SupabaseSessionRefreshView.as_view(),
        name="supabase_session_refresh",
    ),
    # Sentry verification debug endpoint (development / superuser restricted)
    path("sentry-debug/", views.sentry_debug_view, name="sentry_debug"),
]
