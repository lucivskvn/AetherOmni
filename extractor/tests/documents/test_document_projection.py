"""Direct tests for extractor.documents.document_projection pure helpers."""

import uuid
from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings

from extractor.documents import document_projection


class ExtractCleanDocUuidTests(SimpleTestCase):
    def test_none_and_empty(self):
        self.assertEqual(document_projection.extract_clean_doc_uuid(None), "")
        self.assertEqual(document_projection.extract_clean_doc_uuid(""), "")

    def test_prefixed_record_id_strips_table(self):
        self.assertEqual(document_projection.extract_clean_doc_uuid("documents:abc-123"), "abc-123")

    def test_dict_doc_uuid_preferred(self):
        doc = {"doc_uuid": "uuid-1", "uuid": "uuid-2", "id": "3"}
        self.assertEqual(document_projection.extract_clean_doc_uuid(doc), "uuid-1")

    def test_dict_falls_back_to_uuid_then_id(self):
        self.assertEqual(document_projection.extract_clean_doc_uuid({"uuid": "u-1"}), "u-1")
        self.assertEqual(document_projection.extract_clean_doc_uuid({"id": "i-1"}), "i-1")

    def test_object_with_uuid_attr(self):
        obj = SimpleNamespace(uuid="obj-uuid")
        self.assertEqual(document_projection.extract_clean_doc_uuid(obj), "obj-uuid")

    def test_object_with_doc_uuid_attr(self):
        obj = SimpleNamespace(doc_uuid="d-uuid")
        self.assertEqual(document_projection.extract_clean_doc_uuid(obj), "d-uuid")

    def test_plain_string_passthrough(self):
        self.assertEqual(document_projection.extract_clean_doc_uuid("  plain-id  "), "plain-id")


class SplitDocumentIdsTests(SimpleTestCase):
    def test_partitions_uuids_ints_and_unparsed(self):
        uuid_strs, int_ids, unparsed = document_projection.split_document_ids(
            ["550e8400-e29b-41d4-a716-446655440000", "  documents:42 ", "not-an-id", None, ""]
        )
        self.assertEqual(uuid_strs, ["550e8400-e29b-41d4-a716-446655440000"])
        self.assertEqual(int_ids, [42])
        self.assertEqual(unparsed, ["not-an-id"])

    def test_normalizes_uuid_forms(self):
        uuid_strs, _, _ = document_projection.split_document_ids(["550E8400E29B41D4A716446655440000"])
        self.assertEqual(uuid_strs, ["550e8400-e29b-41d4-a716-446655440000"])

    def test_32_digit_hex_stays_uuid_not_int(self):
        # A 32-digit all-numeric string is a valid uuid hex form; uuid wins
        # over the int interpretation so doc_uuid lookups still match.
        hex32 = "1" * 32
        uuid_strs, int_ids, _ = document_projection.split_document_ids([hex32])
        self.assertEqual(uuid_strs, [str(uuid.UUID(hex32))])
        self.assertEqual(int_ids, [])

    def test_objects_and_dicts_resolve_like_extract_clean_doc_uuid(self):
        uuid_strs, int_ids, _ = document_projection.split_document_ids(
            [SimpleNamespace(doc_uuid="550e8400-e29b-41d4-a716-446655440000"), {"id": "7"}]
        )
        self.assertEqual(len(uuid_strs), 1)
        self.assertEqual(int_ids, [7])


class ParseUserQueryIdsTests(SimpleTestCase):
    def test_field_without_to_python_passes_strings(self):
        result = document_projection.parse_user_query_ids({"1", "2"}, object())
        self.assertCountEqual(result, ["1", "2"])

    def test_field_with_to_python_coerces(self):
        pk = SimpleNamespace(to_python=lambda s: int(s))
        result = document_projection.parse_user_query_ids({"7", "9"}, pk)
        self.assertCountEqual(result, [7, 9])

    def test_coercion_failure_skips_id(self):
        def bad_to_python(s):
            raise ValueError("nope")

        pk = SimpleNamespace(to_python=bad_to_python)
        self.assertEqual(document_projection.parse_user_query_ids({"x"}, pk), [])


class DocOwnerIdTests(SimpleTestCase):
    def test_dict_owner_id(self):
        self.assertEqual(document_projection.doc_owner_id({"uploaded_by_id": "u1"}), "u1")

    def test_object_owner_id(self):
        self.assertEqual(document_projection.doc_owner_id(SimpleNamespace(uploaded_by_id="u2")), "u2")

    def test_missing_returns_none(self):
        self.assertIsNone(document_projection.doc_owner_id({}))
        self.assertIsNone(document_projection.doc_owner_id(SimpleNamespace()))


class BuildSyntheticSurrealDocTests(SimpleTestCase):
    def _doc(self, **overrides):
        base = {"doc_uuid": "d-1", "status": "COMPLETED", "cost_usd": 1.5}
        base.update(overrides)
        return document_projection.build_synthetic_surreal_doc(base)

    def test_cloud_task_name_projects_for_save_cas(self):
        """DocumentView must carry cloud_task_name — the editor template renders it
        as base_task_name for the save CAS precondition. Without it every save of a
        dispatched document falsely reports a concurrent-edit conflict (DOCLIFE-F1)."""
        doc = self._doc(cloud_task_name="tasks/abc-123")
        self.assertEqual(doc.cloud_task_name, "tasks/abc-123")

    def test_cloud_task_name_missing_defaults_none(self):
        self.assertIsNone(self._doc().cloud_task_name)

    def test_wrap_surreal_doc_online_carries_task_identity(self):
        """The production dispatch path (online wrap) must project the identity —
        this is the exact harness/production divergence that hid DOCLIFE-F1."""
        from unittest import mock

        with mock.patch.object(document_projection, "is_offline", return_value=False):
            wrapped = document_projection.wrap_surreal_doc({"doc_uuid": "d-7", "cloud_task_name": "tasks/xyz"})
        self.assertEqual(wrapped.cloud_task_name, "tasks/xyz")

    def test_uuid_fields_all_set(self):
        doc = self._doc()
        self.assertEqual(doc.doc_uuid, "d-1")
        self.assertEqual(doc.uuid, "d-1")
        self.assertEqual(doc.id, "d-1")

    def test_cost_usd_is_decimal(self):
        self.assertEqual(self._doc().cost_usd, Decimal("1.5"))

    def test_missing_cost_defaults_zero(self):
        doc = self._doc(cost_usd=None)
        self.assertEqual(doc.cost_usd, Decimal("0"))

    def test_none_retry_count_defaults_zero(self):
        """Legacy rows hold retry_count=NONE; arithmetic on it must not 500."""
        self.assertEqual(self._doc(retry_count=None).retry_count, 0)
        self.assertEqual(self._doc().retry_count, 0)

    def test_missing_timestamps_get_epoch_sentinel(self):
        doc = self._doc()
        self.assertEqual(doc.created_at.year, 1970)
        self.assertIsNone(doc.expires_at)

    def test_status_display_uses_choices_map(self):
        doc = self._doc(status="COMPLETED")
        self.assertEqual(doc.get_status_display(), "Completed")

    def test_unknown_status_display_titlecases(self):
        doc = self._doc(status="WEIRD_STATE")
        self.assertEqual(doc.get_status_display(), "Weird_State".title())

    def test_uploaded_by_resolved_via_users_map(self):
        user = SimpleNamespace(id=5)
        doc = document_projection.build_synthetic_surreal_doc(
            {"doc_uuid": "d-9", "uploaded_by_id": "5"}, users_map={"5": user}
        )
        self.assertIs(doc.uploaded_by, user)


class ResolveUserByIdTests(SimpleTestCase):
    def test_empty_returns_none(self):
        self.assertIsNone(document_projection.resolve_user_by_id(None))
        self.assertIsNone(document_projection.resolve_user_by_id(""))

    def test_non_numeric_returns_none_without_db(self):
        # Supabase subject UUIDs intentionally do not resolve to Django users.
        self.assertIsNone(document_projection.resolve_user_by_id("a1b2c3d4-uuid"))


class RenderSanitizedMarkdownTests(SimpleTestCase):
    def test_returns_safe_string(self):
        from django.utils.safestring import SafeString

        result = document_projection.render_sanitized_markdown("**bold** text")
        self.assertIsInstance(result, SafeString)
        self.assertIn("bold", result)

    def test_script_tags_sanitized(self):
        result = document_projection.render_sanitized_markdown("<script>alert(1)</script>hello")
        # The element is stripped; its text may remain as inert text.
        self.assertNotIn("<script", str(result))
        self.assertIn("<p>hello</p>", str(result))

    def test_empty_input(self):
        result = document_projection.render_sanitized_markdown("")
        self.assertEqual(str(result).strip(), "")


class WrapSurrealDocStatusDisplayTests(SimpleTestCase):
    def test_wrap_surreal_doc_provides_get_status_display(self):
        """Verify wrap_surreal_doc attaches get_status_display matching Django choices."""

        from extractor.views import wrap_surreal_doc

        doc_dict = {
            "doc_uuid": "mock-uuid-status-123",
            "status": "PENDING",
            "title": "Test Title",
        }
        with override_settings(SURREALDB_OFFLINE=False):
            wrapped = wrap_surreal_doc(doc_dict)
            self.assertIsNotNone(wrapped)
            self.assertTrue(callable(getattr(wrapped, "get_status_display", None)))
            self.assertEqual(wrapped.get_status_display(), "Queued")

            # Test fallback for arbitrary status
            doc_dict["status"] = "CUSTOM_STAGE"
            wrapped_custom = wrap_surreal_doc(doc_dict)
            self.assertEqual(wrapped_custom.get_status_display(), "Custom_Stage")
