import io
import os
import tempfile
import zipfile
from unittest.mock import patch

from django.test import TestCase

from extractor.documents import file_ingest


class FileIngestTestCase(TestCase):
    """Direct unit tests for file_ingest.py functions."""

    def test_calculate_file_sha256(self):
        content = b"Hello World"
        expected_hash = "a591a6d40bf420404a011733cfb7b190d62c65bf0bcda32b57b277d9ad9f146e"

        # Test with file-like object
        file_obj = io.BytesIO(content)
        self.assertEqual(file_ingest.calculate_file_sha256(file_obj), expected_hash)

        # Test with string path via calculate_filepath_sha256
        with tempfile.NamedTemporaryFile(delete=False) as temp_file:
            temp_file.write(content)
            temp_file_path = temp_file.name

        try:
            self.assertEqual(file_ingest.calculate_filepath_sha256(temp_file_path), expected_hash)
            with open(temp_file_path, "rb") as f:
                self.assertEqual(file_ingest.calculate_file_sha256(f), expected_hash)
        finally:
            os.remove(temp_file_path)

    def test_validate_zip_bomb_protection(self):
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w") as zf:
            zf.writestr("test.txt", "hello")
        zip_buffer.seek(0)
        with zipfile.ZipFile(zip_buffer, "r") as zf:
            # Normal zip should pass
            file_ingest.validate_zip(zf)

    def test_xlsx_parser_budget_rejects_large_archive_and_rows(self):
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w") as zf:
            zf.writestr("xl/worksheets/sheet1.xml", b"x" * (file_ingest._XLSX_MAX_UNCOMPRESSED_BYTES + 1))
        zip_buffer.seek(0)
        with zipfile.ZipFile(zip_buffer, "r") as zf, self.assertRaises(ValueError):
            file_ingest._validate_xlsx_archive(zf)

        parsed_rows = [file_ingest._XLSX_MAX_ROWS]
        with self.assertRaises(ValueError):
            file_ingest._bounded_excel_row(["value"], parsed_rows)

    def test_xlsx_parser_budget_rejects_oversized_cells_and_output(self):
        with self.assertRaises(ValueError):
            file_ingest._bounded_excel_row(["x" * (file_ingest._XLSX_MAX_CELL_CHARS + 1)], [0])
        with self.assertRaises(ValueError):
            file_ingest._format_markdown_table_sheet(
                "sheet", [["header"], ["value"]], [file_ingest._XLSX_MAX_MARKDOWN_BYTES]
            )

    def test_xlsx_parser_budget_bounds_cumulative_cell_content(self):
        """Shared-string amplification must not materialize unbounded rows (AUD-431)."""
        content_bytes = [0]
        cell = "x" * file_ingest._XLSX_MAX_CELL_CHARS
        parsed_rows = [0]
        # 4 max-size cells per row trips the 16 MiB content budget before the
        # 5,000-row cap, isolating the cumulative-content guard.
        with self.assertRaisesRegex(ValueError, "rendered output limit"):
            for _ in range(file_ingest._XLSX_MAX_ROWS):
                file_ingest._bounded_excel_row([cell] * 4, parsed_rows, content_bytes)

    def test_safe_extract_zip_slip_prevention(self):
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w") as zf:
            zf.writestr("../evil.txt", "malicious payload")
        zip_buffer.seek(0)

        with tempfile.TemporaryDirectory() as tmp_dir, zipfile.ZipFile(zip_buffer, "r") as zf:
            with self.assertRaises(ValueError) as ctx:
                file_ingest.safe_extract(zf, tmp_dir)
            self.assertIn("Zip Slip path traversal detected", str(ctx.exception))

    def test_csv_rendered_output_budget_enforced(self):
        """Pathological CSVs must not exhaust worker memory building markdown."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False, newline="") as tmp:
            tmp.write("a,b\n")
            for _ in range(2000):
                tmp.write("x" * 500 + "," + "y" * 500 + "\n")
            tmp_path = tmp.name
        try:
            with (
                patch("extractor.documents.file_ingest._LOCAL_MAX_MARKDOWN_BYTES", 10_000),
                self.assertRaises(ValueError),
            ):
                file_ingest.convert_csv_local_to_markdown(tmp_path)
        finally:
            os.unlink(tmp_path)

    def test_csv_streaming_matches_legacy_output(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False, newline="") as tmp:
            tmp.write('name,desc\nrow1,"has | pipe"\nrow2,"line1\nline2",ok\n')
            tmp_path = tmp.name
        try:
            result = file_ingest.convert_csv_local_to_markdown(tmp_path)
            self.assertIn("| name | desc |", result)
            self.assertIn("has \\| pipe", result)
            self.assertIn("line1<br>line2", result)
        finally:
            os.unlink(tmp_path)

    def test_json_oversized_input_rejected(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as tmp:
            tmp.write('{"k": "' + "x" * (26 * 1024 * 1024) + '"}')
            tmp_path = tmp.name
        try:
            with self.assertRaises(ValueError):
                file_ingest.convert_json_local_to_markdown(tmp_path)
        finally:
            os.unlink(tmp_path)

    def test_json_table_cells_escape_pipes(self):
        """JSON-sourced table cells inherit '|' escaping from the sheet formatter."""
        import json as _json

        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as tmp:
            tmp.write(_json.dumps({"rows": [{"name": "a|b", "note": "x\ny"}]}))
            tmp_path = tmp.name
        try:
            result = file_ingest.convert_json_local_to_markdown(tmp_path)
            self.assertIn("a\\|b", result)
            self.assertIn("x<br>y", result)
        finally:
            os.unlink(tmp_path)

    def test_json_scalar_values_cannot_inject_markdown_structure(self):
        """Scalar JSON values with newlines must not inject headings/links."""
        import json as _json

        payload = {"author": "Real Author\n\n# Injected Heading\n\nmore"}
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as tmp:
            tmp.write(_json.dumps(payload))
            tmp_path = tmp.name
        try:
            result = file_ingest.convert_json_local_to_markdown(tmp_path)
            # Newlines collapse to spaces: the value can no longer open a new
            # block, so '# Injected Heading' stays literal mid-line text.
            self.assertNotIn("\n# Injected Heading", result)
            self.assertIn("Real Author # Injected Heading more", result)
        finally:
            os.unlink(tmp_path)

    def test_json_top_level_scalar_cannot_inject_markdown_structure(self):
        """A bare JSON string is document content too — collapse its newlines."""
        import json as _json

        payload = _json.dumps("Real\n\n# Injected Heading\n\n[click](https://evil.example)")
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as tmp:
            tmp.write(payload)
            tmp_path = tmp.name
        try:
            result = file_ingest.convert_json_local_to_markdown(tmp_path)
            self.assertNotIn("\n# Injected Heading", result)
            self.assertNotIn("\n\n[click]", result)
            self.assertIn("Real # Injected Heading [click](https://evil.example)", result)
        finally:
            os.unlink(tmp_path)

    def test_xlsx_inline_string_excludes_phonetic_guides(self):
        """inlineStr cells must skip <rPh> furigana exactly like shared strings."""
        import defusedxml.ElementTree as ET

        ruby_cell = ET.fromstring(
            '<c r="A1" t="inlineStr"><is><r><t>東京</t></r><rPh sb="0" eb="2"><t>とうきょう</t></rPh></is></c>'
        )
        self.assertEqual(file_ingest._extract_zipxml_cell_value(ruby_cell, []), "東京")

        plain_cell = ET.fromstring('<c t="inlineStr"><is><t>plain</t></is></c>')
        self.assertEqual(file_ingest._extract_zipxml_cell_value(plain_cell, []), "plain")

    def test_xlsx_zipxml_budget_violation_propagates_instead_of_degrading(self):
        """Budget ValueErrors must reach the pipeline, not become 'unreadable' docs."""
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w") as zf:
            zf.writestr("xl/worksheets/sheet1.xml", b"x" * (file_ingest._XLSX_MAX_UNCOMPRESSED_BYTES + 1))
        zip_buffer.seek(0)
        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
            tmp.write(zip_buffer.getvalue())
            tmp_path = tmp.name
        try:
            with self.assertRaises(ValueError):
                file_ingest.convert_excel_local_to_markdown(tmp_path)
        finally:
            os.unlink(tmp_path)
