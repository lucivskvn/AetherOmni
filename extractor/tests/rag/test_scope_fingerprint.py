"""Regression pins for the unrestricted-scope corpus fingerprint.

Scoped users' cache partition digests hash their resolved uuid set, so corpus
membership changes repartition both cache tiers automatically. The
unrestricted staff scope has no uuid set; without a corpus-state fingerprint
its semantic-tier entries would serve answers blind to newly completed
documents for the remainder of their TTL.
"""

from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from extractor.rag.core import rag_request_context


def _staff_context(user=None):
    return rag_request_context("query text", None, user, actor_id="staff-actor")


class UnrestrictedScopeFingerprintTests(SimpleTestCase):
    def _run_context(self, count=3, newest="2026-12-19T10:00:00Z"):
        rows_count = [{"n": count}]
        rows_newest = [{"updated_at": newest}] if newest is not None else []

        def fake_run(sql, _params=None):
            # Wire-faithful envelope: first_result unwraps {"result": rows} itself,
            # so the test exercises the production unwrapping path rather than
            # mocking it away. The count branch reproduces the engine semantic
            # trap verified on SurrealDB 3.3.5: without GROUP ALL, count()
            # evaluates PER ROW — so a regression that drops the clause yields
            # n=1 regardless of corpus size and the count-change pin fails.
            if "count()" in sql:
                if "GROUP ALL" not in sql:
                    return [{"result": [{"n": 1}] * count, "status": "OK"}]
                return [{"result": rows_count, "status": "OK"}]
            return [{"result": rows_newest, "status": "OK"}]

        with (
            patch("extractor.rag.core._get_allowed_doc_uuids", return_value=None),
            patch("extractor.rag.core.get_selected_rag_model", return_value="m"),
            patch("extractor.surreal_db.run", side_effect=fake_run),
            patch("extractor.rag.core.is_offline", return_value=False),
        ):
            return _staff_context()

    def test_scope_key_stable_when_corpus_unchanged(self):
        a = self._run_context()
        b = self._run_context()
        self.assertEqual(a.scope_part, b.scope_part)

    def test_scope_key_changes_on_count_change(self):
        a = self._run_context(count=3)
        b = self._run_context(count=4)
        self.assertNotEqual(a.scope_part, b.scope_part)

    def test_scope_key_changes_on_newest_change(self):
        a = self._run_context(newest="2026-12-19T10:00:00Z")
        b = self._run_context(newest="2026-12-19T11:00:00Z")
        self.assertNotEqual(a.scope_part, b.scope_part)

    def test_delete_add_collision_detected_by_newest(self):
        # count identical across a delete+re-add pair; newest must still differ
        a = self._run_context(count=5, newest="2026-12-19T10:00:00Z")
        b = self._run_context(count=5, newest="2026-12-19T10:00:01Z")
        self.assertNotEqual(a.scope_part, b.scope_part)

    def test_fingerprint_failure_falls_back_to_unique_nonces(self):
        with (
            patch("extractor.rag.core._get_allowed_doc_uuids", return_value=None),
            patch("extractor.rag.core.get_selected_rag_model", return_value="m"),
            patch("extractor.rag.core._corpus_state_fingerprint", side_effect=RuntimeError("backend down")),
        ):
            a = _staff_context()
            b = _staff_context()
        # Freshness over hit-rate: distinct nonces force misses rather than staleness
        self.assertNotEqual(a.scope_part, b.scope_part)
        self.assertIn("all-nonce-", a.scope_part)


class StaffMembershipResolutionTests(SimpleTestCase):
    """B1/T3 regression pins: post-B1 the staff scope resolves a uuid LIST for
    retrieval filtering (the COMPLETED boundary), but cache partitioning must
    still ride the corpus-revision fingerprint rather than membership — an edit
    that adds relevant content to a document the cached answer never cited
    survives citation-scoped invalidation, and only the corpus revision rotates
    the key (CodeRabbit major on #571)."""

    def test_unscoped_staff_with_uuid_list_still_partitions_by_fingerprint(self):
        class _Staff:
            is_authenticated = True
            is_staff = True
            is_superuser = False
            id = 7

        rows_count = [{"n": 3}]
        rows_newest = [{"updated_at": "2026-12-19T10:00:00Z"}]

        def fake_run(sql, _params=None):
            if "count()" in sql:
                return [{"result": rows_count, "status": "OK"}]
            return [{"result": rows_newest, "status": "OK"}]

        def run_ctx():
            with (
                # The B1 shape: staff resolution yields the completed uuid list,
                # NOT the unscoped None sentinel.
                patch("extractor.rag.core._get_allowed_doc_uuids", return_value=["u-a", "u-b"]),
                patch("extractor.rag.core.get_selected_rag_model", return_value="m"),
                patch("extractor.surreal_db.run", side_effect=fake_run),
                patch("extractor.rag.core.is_offline", return_value=False),
            ):
                return rag_request_context("query text", None, _Staff(), actor_id="staff-actor")

        a = run_ctx()
        self.assertIn("all-", a.scope_part, "unscoped staff lost the corpus-revision partition")
        # And the partition still rotates on revision: newest moves -> key moves.
        rows_newest[0]["updated_at"] = "2026-12-19T11:00:00Z"
        b = run_ctx()
        self.assertNotEqual(a.scope_part, b.scope_part)
        # Retrieval filtering still receives the membership list — the B1
        # boundary is unchanged.
        self.assertEqual(a.allowed_uuids, ["u-a", "u-b"])

    def test_document_scoped_staff_partitions_by_membership(self):
        class _Staff:
            is_authenticated = True
            is_staff = True
            is_superuser = False
            id = 7

        with (
            patch("extractor.rag.core._get_allowed_doc_uuids", return_value=["u-a"]),
            patch("extractor.rag.core.get_selected_rag_model", return_value="m"),
            patch(
                "extractor.rag.core._corpus_state_fingerprint",
                side_effect=AssertionError("membership scope must not consult corpus revision"),
            ),
        ):
            ctx = rag_request_context("q", ["u-a"], _Staff(), actor_id="staff-actor")
        self.assertNotIn("all-", ctx.scope_part)


class ScopedDigestUnaffectedTests(SimpleTestCase):
    def test_scoped_digest_ignores_corpus_fingerprint(self):
        # Membership hashing must not change for scoped users: their uuid set
        # already repartitions on membership change, and folding in wall-clock
        # corpus state would over-invalidate on irrelevant mutations.
        with (
            patch("extractor.rag.core._get_allowed_doc_uuids", return_value=["u1", "u2"]),
            patch("extractor.rag.core.get_selected_rag_model", return_value="m"),
            patch("extractor.rag.core._corpus_state_fingerprint", side_effect=AssertionError("must not be called")),
        ):
            ctx = rag_request_context("q", None, None, actor_id="actor")
        self.assertNotIn("all-", ctx.scope_part)


class OfflineEndToEndTests(TestCase):
    """The offline fingerprint path exercises the real Django ORM — the test
    suite itself runs with SURREALDB_OFFLINE=True, so no wire mocks here."""

    def test_offline_upload_repartitions_unrestricted_scope(self):
        from extractor.models import SourceDocument

        with (
            patch("extractor.rag.core._get_allowed_doc_uuids", return_value=None),
            patch("extractor.rag.core.get_selected_rag_model", return_value="m"),
        ):
            a = rag_request_context("q", None, None, actor_id="staff")
            SourceDocument.objects.create(original_filename="f.txt", file_hash="h-offline-1", status="COMPLETED")
            b = rag_request_context("q", None, None, actor_id="staff")
        self.assertNotEqual(a.scope_part, b.scope_part)


class HeartbeatImmunityTests(TestCase):
    """Regression pin for the validated CodeRabbit finding on #514: worker
    heartbeats touch updated_at every 60s on documents in flight as a
    liveness signal. An unfiltered fingerprint would invalidate the staff
    cache partition once a minute for the duration of every extraction —
    the fingerprint must observe only the retrievable (COMPLETED) corpus."""

    def test_pending_document_heartbeat_does_not_repartition(self):
        from extractor.models import SourceDocument

        with (
            patch("extractor.rag.core._get_allowed_doc_uuids", return_value=None),
            patch("extractor.rag.core.get_selected_rag_model", return_value="m"),
        ):
            a = rag_request_context("q", None, None, actor_id="staff")
            # A document in flight — heartbeats tick its updated_at repeatedly
            pending = SourceDocument.objects.create(original_filename="p.txt", file_hash="h-pend-1", status="PENDING")
            b = rag_request_context("q", None, None, actor_id="staff")
            pending.refresh_from_db()
            SourceDocument.objects.filter(pk=pending.pk).update(updated_at=timezone.now())
            c = rag_request_context("q", None, None, actor_id="staff")
        self.assertEqual(a.scope_part, b.scope_part)
        self.assertEqual(b.scope_part, c.scope_part)

    def test_completion_transition_does_repartition(self):
        from extractor.models import SourceDocument

        with (
            patch("extractor.rag.core._get_allowed_doc_uuids", return_value=None),
            patch("extractor.rag.core.get_selected_rag_model", return_value="m"),
        ):
            pending = SourceDocument.objects.create(original_filename="c.txt", file_hash="h-comp-1", status="PENDING")
            a = rag_request_context("q", None, None, actor_id="staff")
            SourceDocument.objects.filter(pk=pending.pk).update(status="COMPLETED")
            b = rag_request_context("q", None, None, actor_id="staff")
        self.assertNotEqual(a.scope_part, b.scope_part)
