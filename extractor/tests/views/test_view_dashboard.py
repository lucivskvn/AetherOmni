from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from extractor.models import SourceDocument


class UserIsolationDashboardAndRAGTestCase(TestCase):
    """Verifies that dashboard stats, document lists, and RAG searches enforce user isolation."""

    def setUp(self):

        self.user_a = User.objects.create_user(username="user_a", password="password123")
        self.user_b = User.objects.create_user(username="user_b", password="password123")

        # User A's document
        self.doc_a = SourceDocument.objects.create(
            original_filename="doc_a.txt",
            file_hash="hash-a",
            title="User A's Sacred Document",
            status="COMPLETED",
            uploaded_by=self.user_a,
            cost_usd=Decimal("0.02"),
            input_tokens=100,
            output_tokens=50,
            page_count=1,
        )

        # User B's document
        self.doc_b = SourceDocument.objects.create(
            original_filename="doc_b.txt",
            file_hash="hash-b",
            title="User B's Private Document",
            status="COMPLETED",
            uploaded_by=self.user_b,
            cost_usd=Decimal("0.05"),
            input_tokens=200,
            output_tokens=100,
            page_count=2,
        )

        # System/Shared document (is_public=True, no owner)
        self.doc_system = SourceDocument.objects.create(
            original_filename="doc_system.txt",
            file_hash="hash-system",
            title="System Wide Shared Document",
            status="COMPLETED",
            uploaded_by=None,
            is_public=True,
            cost_usd=Decimal("0.01"),
            input_tokens=50,
            output_tokens=20,
            page_count=1,
        )

        # No pgvector chunks to create (now stored in SurrealDB)

    def test_shared_rows_hide_mutation_controls_for_non_owner(self):
        """AUD-H3 regression pin: cancel/restart/delete are owner-or-staff
        controls. Rendering them on shared-corpus rows was a UX deception —
        the backend correctly rejected the mutation and the user discovered
        it only through a silent no-op."""
        # In-flight statuses render the cancel control, so pin all three
        # mutation buttons in a single pass.
        self.doc_a.status = "PENDING"
        self.doc_a.save()
        self.doc_system.status = "PENDING"
        self.doc_system.save()
        self.client.force_login(self.user_a)

        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        # user_a sees two rows (doc_a + doc_system); only the owned row may
        # carry mutation controls.
        self.assertEqual(html.count("btn-cancel-doc"), 1)
        self.assertEqual(html.count("btn-retry-doc"), 1)
        self.assertEqual(html.count("btn-delete-doc"), 1)
        # The shared-corpus badge still marks the read-only row.
        self.assertIn("badge-shared", html)

    def test_staff_sees_mutation_controls_on_all_rows(self):
        """The rule is owner-OR-STAFF: staff rows keep every control."""
        staff = User.objects.create_user(username="staffviewer", password="password123", is_staff=True)
        self.client.force_login(staff)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        # Staff sees all three documents (doc_a, doc_b, doc_system) with
        # restart/delete controls on every row.
        self.assertEqual(html.count("btn-retry-doc"), 3)
        self.assertEqual(html.count("btn-delete-doc"), 3)

    def test_dashboard_stats_and_document_list_are_user_isolated(self):
        self.client.force_login(self.user_a)

        # 1. Check Dashboard View
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)

        # Dashboard docs should contain doc_a and doc_system, but NOT doc_b
        docs_in_context = [item["obj"] for item in response.context["documents"]]
        self.assertIn(self.doc_a, docs_in_context)
        self.assertIn(self.doc_system, docs_in_context)
        self.assertNotIn(self.doc_b, docs_in_context)

        # Total spent statistics for user_a should be doc_a + doc_system = 0.02 + 0.01 = 0.03
        self.assertEqual(response.context["total_spent_usd"], Decimal("0.03"))

        # 2. Check DocumentStatusAPIView
        response = self.client.get(reverse("document_status_api"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        doc_ids = [d["id"] for d in data["documents"]]
        self.assertIn(self.doc_a.id, doc_ids)
        self.assertIn(self.doc_system.id, doc_ids)
        self.assertNotIn(self.doc_b.id, doc_ids)
        # monthly_spent feeds the global budget cap: it sums live spend across
        # ALL documents (0.02 + 0.05 + 0.01 = 0.08), matching the worker gate
        # and is_budget_exceeded — not the actor-scoped display aggregates.
        self.assertEqual(data["stats"]["monthly_spent"], 0.08)

    @patch("extractor.rag.core.generate_llm_content_unified")
    @patch("extractor.llm.llm_gateway.execute_embed_content_with_fallback")
    @patch("extractor.surreal_db.search_chunks_hnsw")
    def test_rag_search_user_isolated(self, mock_search_chunks, mock_execute, mock_generate):
        self.client.force_login(self.user_a)

        # Mock the embedding call response for search query
        mock_emb_val = MagicMock()
        mock_emb_val.values = [1.0, 0.0] * 384
        mock_query_resp = MagicMock()
        mock_query_resp.embeddings = [mock_emb_val]
        mock_execute.return_value = mock_query_resp

        mock_search_chunks.return_value = [
            {"doc_uuid": str(self.doc_a.uuid), "content": "sacred-content-a: User A text", "chunk_index": 0}
        ]

        mock_unified_resp = MagicMock()
        mock_unified_resp.text = "Answer generated using user A context only."
        mock_generate.return_value = mock_unified_resp

        with self.settings(GEMINI_API_KEY="mock-api-key"):
            response = self.client.get(reverse("rag_search"), {"q": "sacred-content-a"}, HTTP_X_REQUESTED_WITH="fetch")
            self.assertEqual(response.status_code, 200)
            data = response.json()

            # Ensure answer is correct and sources only contain User A's doc / system doc, but NOT User B's doc
            self.assertEqual(data["answer"], "Answer generated using user A context only.")
            source_ids = [s["id"] for s in data["sources"]]
            self.assertIn(str(self.doc_a.id), source_ids)
            self.assertNotIn(str(self.doc_b.id), source_ids)

    @patch("extractor.rag.core.generate_llm_content_unified")
    @patch("extractor.llm.llm_gateway.execute_embed_content_with_fallback")
    @patch("extractor.surreal_db.search_rag_cache_hnsw")
    def test_rag_search_semantic_cache_hit_returns_hydrated_sources(
        self, mock_search_cache, mock_execute, mock_generate
    ):
        self.client.force_login(self.user_a)

        mock_emb_val = MagicMock()
        mock_emb_val.values = [1.0, 0.0] * 384
        mock_query_resp = MagicMock()
        mock_query_resp.embeddings = [mock_emb_val]
        mock_execute.return_value = mock_query_resp

        # Return a semantic cache hit containing raw UUID strings in 'sources'
        mock_search_cache.return_value = [
            {
                "answer_text": "Cached answer from semantic cache.",
                "sources": [str(self.doc_a.uuid)],
                "score": 0.05,
            }
        ]

        with self.settings(GEMINI_API_KEY="mock-api-key"):
            response = self.client.get(reverse("rag_search"), {"q": "cached-query"}, HTTP_X_REQUESTED_WITH="fetch")
            self.assertEqual(response.status_code, 200)
            data = response.json()

            self.assertEqual(data["answer"], "Cached answer from semantic cache.")
            self.assertTrue(len(data["sources"]) > 0)
            src = data["sources"][0]
            # Ensure the raw UUID string was hydrated into full dictionary schema
            self.assertIsInstance(src, dict)
            self.assertEqual(src["uuid"], str(self.doc_a.uuid))
            self.assertIn("title", src)
            self.assertIn("language", src)
            self.assertIn("chunk_index", src)
            self.assertIn("deep_link", src)
            self.assertIn(f"/document/{self.doc_a.uuid}/", src["deep_link"])

    def test_export_sqlite_view(self):
        from django.core.cache import cache

        cache.clear()
        self.client.force_login(self.user_a)
        response = self.client.post(reverse("export_sqlite"), {"selected_documents": [self.doc_a.id]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/x-sqlite3")
        self.assertIn("attachment; filename=", response["Content-Disposition"])
        self.assertTrue(len(response.content) > 0)

    def test_export_csv_view(self):
        from django.core.cache import cache

        cache.clear()
        self.client.force_login(self.user_a)
        response = self.client.post(reverse("export_csv"), {"selected_documents": [self.doc_a.id]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn("attachment; filename=", response["Content-Disposition"])
        self.assertIn(self.doc_a.title, response.content.decode("utf-8"))


class DashboardFilterRobustnessTest(TestCase):
    """Schema-less SurrealDB fields must not crash dashboard search."""

    def test_filter_dashboard_docs_tolerates_non_string_fields(self):
        from types import SimpleNamespace

        from extractor.views.view_dashboard import _filter_dashboard_docs

        doc = SimpleNamespace(
            title="Report",
            author="Ada",
            language="en",
            document_type="PDF",
            publisher="Pub",
            publication_year=2024,
            doi="10.1/x",
        )
        self.assertEqual(_filter_dashboard_docs([doc], "2024"), [doc])
        self.assertEqual(_filter_dashboard_docs([doc], "ada"), [doc])
        self.assertEqual(_filter_dashboard_docs([doc], "nomatch"), [])


class DashboardViewSmokeTests(TestCase):
    """End-to-end dashboard render and status-snapshot API coverage."""

    def setUp(self):
        self.user = User.objects.create_superuser(
            username="dashadmin", email="dashadmin@example.com", password="password123"
        )
        self.client.force_login(self.user)
        self.doc = SourceDocument.objects.create(
            original_filename="sample_test.txt",
            file_hash="mock-hash-abc-dash",
            title="Sample Test Doc",
            status="COMPLETED",
            cost_usd=Decimal("0.05"),
            page_count=2,
            raw_markdown="Raw Content",
            refined_markdown="Refined Content",
        )

    def test_dashboard_view_get(self):
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("documents", response.context)
        self.assertIn("stats", response.context)
        self.assertContains(response, "Quiz Studio", count=1)

    def test_dashboard_view_multiple_status_filtering(self):
        # Create a pending document in addition to completed self.doc
        pending_doc = SourceDocument.objects.create(
            original_filename="pending_doc.pdf",
            status="PENDING",
            uploaded_by=self.user,
        )
        response = self.client.get(reverse("dashboard") + "?status=COMPLETED&status=PENDING")
        self.assertEqual(response.status_code, 200)
        docs = [d["obj"] for d in response.context["documents"]]
        self.assertIn(self.doc, docs)
        self.assertIn(pending_doc, docs)

    def test_status_api_read_is_bounded_to_probe_window(self):
        # Round-17 DASHPOLL-F1: the status poll must not re-serialize the
        # unbounded corpus per tab per five seconds. The read carries the
        # same probe-window limit as the render — verified through the store
        # boundary rather than row counts so the regression is structural.
        from unittest.mock import patch as _patch

        with _patch("extractor.views.view_dashboard.surreal_db.list_document_statuses") as mock_list:
            mock_list.return_value = []
            self.client.get(reverse("document_status_api"))
        self.assertTrue(mock_list.called)
        _, kwargs = mock_list.call_args
        self.assertEqual(kwargs.get("limit"), 502)  # SNAPSHOT_PROBE_WINDOW

    def test_document_status_api_view_get(self):
        response = self.client.get(reverse("document_status_api"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("documents", data)
        self.assertIn("stats", data)
        self.assertEqual(len(data["documents"]), 1)
        self.assertEqual(data["documents"][0]["id"], self.doc.id)
        self.assertEqual(data["documents"][0]["status"], "COMPLETED")
        self.assertEqual(data["stats"]["COMPLETED"], 1)
        self.assertEqual(data["stats"]["total_docs_count"], 1)

    def test_shared_rows_render_not_exportable_own_rows_exportable(self):
        # The library shows the public corpus to non-staff users, but only
        # their own uploads are exportable — the row metadata must carry that
        # distinction so the UI can surface it instead of silently dropping
        # shared rows at export time.
        viewer = User.objects.create_user(username="viewer", email="viewer@example.com", password="password123")
        other = User.objects.create_user(username="otherowner", email="other@example.com", password="password123")
        own_doc = SourceDocument.objects.create(
            original_filename="own.txt",
            file_hash="own-hash-pin",
            title="Own Doc",
            status="COMPLETED",
            uploaded_by=viewer,
        )
        shared_doc = SourceDocument.objects.create(
            original_filename="shared.txt",
            file_hash="shared-hash-pin",
            title="Shared Doc",
            status="COMPLETED",
            uploaded_by=other,
            is_public=True,
        )
        self.client.force_login(viewer)

        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        rows = {d["obj"].original_filename: d["exportable"] for d in response.context["documents"]}
        self.assertIs(rows.get("own.txt"), True)
        self.assertIs(rows.get("shared.txt"), False)


class DocumentStatusApiDisplayTests(TestCase):
    def test_dashboard_renders_rows_beyond_legacy_fifty_cap(self):
        # R9-4: the render hard-capped at 50 rows although the snapshot probe
        # already fetches the full window — rows 51+ were unreachable by any
        # UI path. Every snapshot row must render now.
        user = User.objects.create_user(username="heavy_user", password="Password123!")
        self.client.force_login(user)
        SourceDocument.objects.bulk_create(
            [
                SourceDocument(
                    original_filename=f"bulk-{i}.pdf",
                    file_hash=f"bulk-hash-{i}",
                    title=f"Bulk Doc {i}",
                    status="COMPLETED",
                    uploaded_by=user,
                )
                for i in range(55)
            ]
        )
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        rendered_titles = {d["obj"].title for d in response.context["documents"]}
        expected = {f"Bulk Doc {i}" for i in range(55)}
        self.assertTrue(expected.issubset(rendered_titles), f"missing rows: {sorted(expected - rendered_titles)[:5]}")
        # Below the snapshot window the cap notice must not appear at all.
        self.assertFalse(response.context["snapshot_capped"])

    def test_dashboard_document_ids_cover_every_rendered_row(self):
        # R9-4: the poll's visible-id list was capped at 50, so a newly
        # appeared document beyond row 50 never triggered its render reload.
        user = User.objects.create_user(username="heavy_ids", password="Password123!")
        self.client.force_login(user)
        SourceDocument.objects.bulk_create(
            [
                SourceDocument(
                    original_filename=f"ids-{i}.pdf",
                    file_hash=f"ids-hash-{i}",
                    title=f"Ids Doc {i}",
                    status="COMPLETED",
                    uploaded_by=user,
                )
                for i in range(55)
            ]
        )
        response = self.client.get(reverse("document_status_api"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        owned_ids = {str(d.id) for d in SourceDocument.objects.filter(uploaded_by=user)}
        self.assertTrue(owned_ids.issubset(set(data["dashboard_document_ids"])))

    def test_dashboard_document_ids_exclude_beyond_window_rows(self):
        # Round-10: renderability must be exact — rows beyond the render
        # probe's 501-row window never render, so their ids in the poll list
        # trigger reloads that render nothing new. The pre-fix payload
        # claimed every id renderable regardless of the window.
        user = User.objects.create_user(username="windowed_ids", password="Password123!")
        self.client.force_login(user)
        SourceDocument.objects.bulk_create(
            [
                SourceDocument(
                    original_filename=f"win-{i}.pdf",
                    file_hash=f"win-hash-{i}",
                    title=f"Win Doc {i}",
                    status="COMPLETED",
                    uploaded_by=user,
                )
                for i in range(505)
            ]
        )
        response = self.client.get(reverse("document_status_api"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        # The render window is 501 rows (probe of 502 less the limit+1
        # detection row); the unbounded pre-fix payload carried all 505.
        self.assertLessEqual(len(data["dashboard_document_ids"]), 501)
        self.assertGreater(len(data["dashboard_document_ids"]), 0)
        # Count bounds alone cannot discriminate WHICH end of the snapshot the
        # window covers — docs[-501:] satisfies them while excluding exactly
        # the rows the render shows (CodeRabbit round-1 on #584). With no
        # filter and the default sort, the window ids must equal the first
        # 501 entries of the payload's own ordered document list.
        first_window = {str(d["id"]) for d in data["documents"][:501]}
        self.assertEqual(set(data["dashboard_document_ids"]), first_window)

    def test_success_rate_count_basis_is_library_wide_not_row_window(self):
        # R9-4: the success-rate numerator (unbounded COMPLETED count) over a
        # capped-or-filtered row-count denominator could render above 100%.
        # The denominator must come from the same unbounded aggregate read.
        user = User.objects.create_user(username="rate_user", password="Password123!")
        self.client.force_login(user)
        SourceDocument.objects.bulk_create(
            [
                SourceDocument(
                    original_filename=f"rate-{i}.pdf",
                    file_hash=f"rate-hash-{i}",
                    title=f"Rate Doc {i}",
                    status="COMPLETED" if i % 2 == 0 else "FAILED",
                    uploaded_by=user,
                )
                for i in range(10)
            ]
        )
        # A filter matching nothing must not shrink the denominator: the
        # rate describes the library, not the row window.
        response = self.client.get(reverse("dashboard") + "?q=no-such-document-title")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_docs_count"], 10)
        self.assertEqual(len(response.context["documents"]), 0)

    def test_document_status_api_status_display(self):
        """Verify DocumentStatusAPIView returns mapped status_display for queued and extracting states."""
        user = User.objects.create_user(username="status_api_tester", password="Password123!")
        self.client.force_login(user)
        SourceDocument.objects.create(
            original_filename="status_test.pdf",
            file_hash="status-hash-123",
            title="Status Test Doc",
            status="EXTRACTING",
            uploaded_by=user,
        )
        response = self.client.get(reverse("document_status_api"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        doc_entry = next((d for d in data.get("documents", []) if d.get("title") == "Status Test Doc"), None)
        self.assertIsNotNone(doc_entry)
        self.assertEqual(doc_entry.get("status_display"), "OCR & Layout Analysis")

    def test_status_api_unions_detail_doc_outside_window(self):
        # Round-17 review thread on #629: a document ranked beyond the probe
        # window must still reach a detail page polling this endpoint — the
        # client passes detail_doc and the server unions it through the
        # authorized read. Pre-fix the detail page went silent forever for
        # deep-ranked documents.
        user = User.objects.create_user(username="detail_union_user", password="Password123!")
        self.client.force_login(user)
        target = SourceDocument.objects.create(
            original_filename="deep.pdf",
            file_hash="deep-hash",
            title="Deep Doc",
            status="PENDING_OCR",
            uploaded_by=user,
        )
        response = self.client.get(reverse("document_status_api") + f"?detail_doc={target.uuid}")
        self.assertEqual(response.status_code, 200)
        uuids = [str(d.get("uuid")) for d in response.json().get("documents", [])]
        self.assertIn(str(target.uuid), uuids)

    def test_status_api_detail_doc_respects_tenant_isolation(self):
        # The union must never widen visibility: another tenant's document id
        # resolves unauthorized exactly as the detail page itself would.
        owner = User.objects.create_user(username="union_owner", password="Password123!")
        stranger = User.objects.create_user(username="union_stranger", password="Password123!")
        foreign = SourceDocument.objects.create(
            original_filename="foreign.pdf",
            file_hash="foreign-hash",
            title="Foreign",
            status="COMPLETED",
            uploaded_by=owner,
        )
        self.client.force_login(stranger)
        response = self.client.get(reverse("document_status_api") + f"?detail_doc={foreign.uuid}")
        self.assertEqual(response.status_code, 200)
        uuids = [str(d.get("uuid")) for d in response.json().get("documents", [])]
        self.assertNotIn(str(foreign.uuid), uuids)
