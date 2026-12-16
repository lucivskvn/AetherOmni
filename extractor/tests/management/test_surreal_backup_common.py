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
"""Tests for the shared SurrealDB backup/restore transport helpers."""

from django.test import SimpleTestCase

from extractor.management.commands._surreal_backup_common import (
    is_loopback_host,
    normalize_offhost_http_url,
    sanitize_export_stream,
)


class LoopbackDetectionTestCase(SimpleTestCase):
    def test_loopback_names_and_ips_accepted(self):
        for host in ("localhost", "LOCALHOST", "localhost.", "127.0.0.1", "127.0.0.2", "::1"):
            self.assertTrue(is_loopback_host(host), host)

    def test_remote_hosts_rejected(self):
        for host in ("surreal.example.com", "localhost.evil.com", "127.0.0.1.evil.com", "10.0.0.1", "", "0.0.0." + "0"):
            self.assertFalse(is_loopback_host(host), host)


class NormalizeOffhostUrlTestCase(SimpleTestCase):
    def test_wss_maps_to_https(self):
        self.assertEqual(normalize_offhost_http_url("wss://db.example.com"), "https://db.example.com")

    def test_https_passes_through(self):
        self.assertEqual(normalize_offhost_http_url("https://db.example.com"), "https://db.example.com")

    def test_rpc_suffix_stripped(self):
        self.assertEqual(normalize_offhost_http_url("wss://db.example.com/rpc"), "https://db.example.com")

    def test_loopback_http_accepted(self):
        self.assertEqual(normalize_offhost_http_url("http://127.0.0.1:8100"), "http://127.0.0.1:8100")
        self.assertEqual(normalize_offhost_http_url("http://localhost:8000"), "http://localhost:8000")
        self.assertEqual(normalize_offhost_http_url("ws" + "://127.0.0.1:8100"), "http://127.0.0.1:8100")

    def test_remote_plaintext_rejected(self):
        for url in ("http://surreal.example.com", "ws" + "://insecure.example.com", "http://localhost.evil.com"):
            with self.assertRaises(ValueError, msg=url):
                normalize_offhost_http_url(url)

    def test_unrecognized_scheme_rejected(self):
        with self.assertRaises(ValueError):
            normalize_offhost_http_url("ftp://db.example.com")


class SanitizeExportStreamTestCase(SimpleTestCase):
    def _sanitize(self, payload: bytes, chunk_size: int | None = None) -> bytes:
        if chunk_size is None:
            chunks = iter([payload])
        else:
            chunks = (payload[i : i + chunk_size] for i in range(0, len(payload), chunk_size))
        return b"".join(sanitize_export_stream(chunks))

    def test_scalar_union_array_wildcard_stripped(self):
        payload = (
            b"DEFINE FIELD OVERWRITE correct_answer ON exam_item TYPE string | array<string> PERMISSIONS FULL;\n"
            b"DEFINE FIELD OVERWRITE correct_answer.* ON exam_item TYPE string PERMISSIONS FULL;\n"
            b"DEFINE FIELD OVERWRITE difficulty ON exam_item TYPE string PERMISSIONS FULL;\n"
        )
        result = self._sanitize(payload)
        self.assertNotIn(b"correct_answer.*", result)
        self.assertIn(b"correct_answer ON exam_item", result)
        self.assertIn(b"difficulty ON exam_item", result)

    def test_pure_array_wildcard_stripped(self):
        payload = (
            b"DEFINE FIELD OVERWRITE embedding ON chunks TYPE array<float> PERMISSIONS FULL;\n"
            b"DEFINE FIELD OVERWRITE embedding.* ON chunks TYPE float PERMISSIONS FULL;\n"
        )
        result = self._sanitize(payload)
        self.assertNotIn(b"embedding.*", result)
        self.assertIn(b"embedding ON chunks", result)

    def test_mismatched_wildcard_type_kept(self):
        # A wildcard whose type diverges from the array element type is a
        # deliberate user override, not engine materialization: never strip.
        payload = (
            b"DEFINE FIELD OVERWRITE embedding ON chunks TYPE array<float> PERMISSIONS FULL;\n"
            b"DEFINE FIELD OVERWRITE embedding.* ON chunks TYPE string PERMISSIONS FULL;\n"
        )
        result = self._sanitize(payload)
        self.assertIn(b"embedding.* ON chunks TYPE string", result)

    def test_object_subfields_never_stripped(self):
        payload = (
            b"DEFINE FIELD OVERWRITE metadata ON documents TYPE object PERMISSIONS FULL;\n"
            b"DEFINE FIELD OVERWRITE metadata.size ON documents TYPE int PERMISSIONS FULL;\n"
        )
        self.assertEqual(self._sanitize(payload), payload)

    def test_wildcard_without_known_parent_kept(self):
        payload = b"DEFINE FIELD OVERWRITE orphan.* ON documents TYPE string PERMISSIONS FULL;\n"
        self.assertEqual(self._sanitize(payload), payload)

    def test_data_and_comments_untouched(self):
        payload = (
            b"-- ------------------------------\n"
            b"INSERT INTO documents { id: documents:a, title: 'x;y' };\n"
            b'INSERT INTO chunks { text: "DEFINE FIELD fake.* ON z TYPE string;" };\n'
        )
        self.assertEqual(self._sanitize(payload), payload)

    def test_chunk_split_inside_line_preserves_bytes(self):
        payload = (
            b"DEFINE FIELD OVERWRITE correct_answer ON exam_item TYPE string | array<string> PERMISSIONS FULL;\n"
            b"INSERT INTO documents { id: documents:a, title: 'aaaa' };\n"
        )
        for chunk_size in (1, 3, 7, 64):
            self.assertEqual(self._sanitize(payload, chunk_size), payload)

    def test_trailing_line_without_newline_preserved(self):
        payload = b"INSERT INTO documents { id: documents:a };"
        self.assertEqual(self._sanitize(payload), payload)

    def test_empty_stream_yields_nothing(self):
        self.assertEqual(b"".join(sanitize_export_stream(iter([b""]))), b"")

    def test_wildcard_before_matching_parent_stripped(self):
        # Engine export ordering is not guaranteed: when the wildcard line
        # precedes its parent, order-dependent stripping would pass the
        # redundant definition through and break the restore on re-import.
        payload = (
            b"DEFINE FIELD OVERWRITE correct_answer.* ON exam_item TYPE string PERMISSIONS FULL;\n"
            b"DEFINE FIELD OVERWRITE correct_answer ON exam_item TYPE string | array<string> PERMISSIONS FULL;\n"
        )
        result = self._sanitize(payload)
        self.assertNotIn(b"correct_answer.*", result)
        self.assertIn(b"correct_answer ON exam_item", result)

    def test_wildcard_before_mismatched_parent_kept_after_parent(self):
        payload = (
            b"DEFINE FIELD OVERWRITE embedding.* ON chunks TYPE string PERMISSIONS FULL;\n"
            b"DEFINE FIELD OVERWRITE embedding ON chunks TYPE array<float> PERMISSIONS FULL;\n"
        )
        result = self._sanitize(payload)
        self.assertIn(b"embedding.* ON chunks TYPE string", result)
        self.assertIn(b"embedding ON chunks TYPE array<float>", result)
        # Survivors emit after their parent — the safe definition order.
        self.assertLess(result.index(b"embedding ON chunks"), result.index(b"embedding.* ON chunks"))

    def test_orphan_wildcard_flushed_at_stream_end(self):
        payload = (
            b"DEFINE FIELD OVERWRITE orphan.* ON documents TYPE string PERMISSIONS FULL;\n"
            b"INSERT INTO documents { id: documents:a };\n"
        )
        result = self._sanitize(payload)
        self.assertIn(b"orphan.* ON documents", result)
        self.assertIn(b"INSERT INTO documents", result)

    def test_if_not_exists_variant_parsed_and_stripped(self):
        payload = (
            b"DEFINE FIELD IF NOT EXISTS correct_answer ON exam_item TYPE string | array<string> PERMISSIONS FULL;\n"
            b"DEFINE FIELD IF NOT EXISTS correct_answer.* ON exam_item TYPE string PERMISSIONS FULL;\n"
        )
        result = self._sanitize(payload)
        self.assertNotIn(b"correct_answer.*", result)
        self.assertIn(b"correct_answer ON exam_item", result)

    def test_wildcard_with_custom_assert_clause_survives(self):
        # A wildcard carrying user-defined constraints is not engine
        # materialization: dropping it would silently strip the constraint
        # on restore even though the type matches the element type.
        payload = (
            b"DEFINE FIELD OVERWRITE tags ON documents TYPE array<string> PERMISSIONS FULL;\n"
            b"DEFINE FIELD OVERWRITE tags.* ON documents TYPE string ASSERT $value != '' PERMISSIONS FULL;\n"
        )
        result = self._sanitize(payload)
        self.assertIn(b"tags.* ON documents TYPE string ASSERT", result)

    def test_wildcard_with_custom_permissions_survives(self):
        payload = (
            b"DEFINE FIELD OVERWRITE tags ON documents TYPE array<string> PERMISSIONS FULL;\n"
            b"DEFINE FIELD OVERWRITE tags.* ON documents TYPE string PERMISSIONS FOR select NONE;\n"
        )
        result = self._sanitize(payload)
        self.assertIn(b"tags.* ON documents TYPE string PERMISSIONS FOR select NONE", result)

    def test_bare_wildcard_without_permissions_still_stripped(self):
        payload = (
            b"DEFINE FIELD OVERWRITE embedding ON chunks TYPE array<float>;\n"
            b"DEFINE FIELD OVERWRITE embedding.* ON chunks TYPE float;\n"
        )
        result = self._sanitize(payload)
        self.assertNotIn(b"embedding.*", result)

    def test_unterminated_final_line_separated_from_flushed_wildcard(self):
        # The orphan wildcard is deferred, the final line has no trailing
        # newline: without a separating boundary the flush concatenates the
        # definition into the comment, silently absorbing it.
        payload = b"DEFINE FIELD OVERWRITE orphan.* ON documents TYPE string;\n-- end"
        result = self._sanitize(payload)
        self.assertIn(b"-- end\nDEFINE FIELD", result)

    def test_unterminated_final_parent_separated_from_released_wildcard(self):
        # A mismatched deferred wildcard released by an unterminated final
        # parent must not merge into the parent statement.
        payload = (
            b"DEFINE FIELD OVERWRITE embedding.* ON chunks TYPE string;\n"
            b"DEFINE FIELD OVERWRITE embedding ON chunks TYPE array<float> PERMISSIONS FULL;"
        )
        result = self._sanitize(payload)
        self.assertIn(b"PERMISSIONS FULL;\nDEFINE FIELD OVERWRITE embedding.*", result)

    def test_nested_array_element_type_matched(self):
        payload = (
            b"DEFINE FIELD OVERWRITE matrix ON t TYPE array<array<float>> PERMISSIONS FULL;\n"
            b"DEFINE FIELD OVERWRITE matrix.* ON t TYPE array<float> PERMISSIONS FULL;\n"
        )
        result = self._sanitize(payload)
        self.assertNotIn(b"matrix.*", result)
