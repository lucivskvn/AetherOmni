import csv
import io
import os
import tempfile
import zipfile
from unittest.mock import patch

from django.test import TestCase

from extractor.documents import file_ingest
from extractor.documents.document_chunking import chunk_document_semantically
from extractor.documents.file_ingest import (
    calculate_file_sha256,
    convert_csv_local_to_markdown,
    convert_excel_local_to_markdown,
    convert_json_local_to_markdown,
    convert_txt_local_to_markdown,
    extract_pdf_local,
)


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


class LocalParsersTestCase(TestCase):
    """Verifies that offline CSV, Excel, JSON, TXT, and digital PDF local parsers function with $0 API cost."""

    def test_csv_parser_success(self):
        with tempfile.NamedTemporaryFile(mode="w+", delete=False, suffix=".csv", encoding="utf-8") as f:
            f.write("Name,Language,Cost\nBook 1,Arabic,0.02\nBook 2,English,0.05")
            temp_path = f.name

        try:
            markdown_table = convert_csv_local_to_markdown(temp_path)
            self.assertIn("| Name | Language | Cost |", markdown_table)
            self.assertIn("| Book 1 | Arabic | 0.02 |", markdown_table)
            self.assertIn("| Book 2 | English | 0.05 |", markdown_table)
        finally:
            os.unlink(temp_path)

    def test_txt_parser_success(self):
        with tempfile.NamedTemporaryFile(mode="w+", delete=False, suffix=".txt", encoding="utf-8") as f:
            f.write("Islamic Knowledge Extract\nPage 1 Content")
            temp_path = f.name

        try:
            content = convert_txt_local_to_markdown(temp_path)
            self.assertEqual(content, "Islamic Knowledge Extract\nPage 1 Content")
        finally:
            os.unlink(temp_path)

    def test_txt_parser_quran_arabic_and_translations(self):
        # Test UTF-8 Quranic verses with Harakat and multi-language translations
        quran_text = (
            "بِسْمِ ٱللَّهِ ٱلرَّحْمَـٰنِ ٱلرَّحِيمِ (1)\n"
            "ٱلْحَمْدُ لِلَّهِ رَبِّ ٱلْعَـٰلَمِينَ (2)\n"
            "Translation (EN): In the Name of Allah—the Most Compassionate, Most Merciful. (1)\n"
            "Terjemahan (ID): Dengan nama Allah Yang Maha Pengasih, Maha Penyayang. (1)"
        )
        with tempfile.NamedTemporaryFile(mode="w+", delete=False, suffix=".txt", encoding="utf-8") as f:
            f.write(quran_text)
            temp_path = f.name

        try:
            content = convert_txt_local_to_markdown(temp_path)
            self.assertIn("بِسْمِ ٱللَّهِ ٱلرَّحْمَـٰنِ ٱلرَّحِيمِ", content)
            self.assertIn("In the Name of Allah", content)
            self.assertIn("Dengan nama Allah", content)
        finally:
            os.unlink(temp_path)

    def test_excel_parser_corrupt_raises(self):
        with tempfile.NamedTemporaryFile(mode="w+", delete=False, suffix=".xlsx") as f:
            f.write("invalid binary data")
            temp_path = f.name

        try:
            with self.assertRaises(ValueError):
                convert_excel_local_to_markdown(temp_path)
        finally:
            os.unlink(temp_path)

    def test_pdf_parser_uninstalled_or_empty(self):
        with tempfile.NamedTemporaryFile(mode="w+", delete=False, suffix=".pdf") as f:
            f.write("plain binary")
            temp_path = f.name

        try:
            text, _pages = extract_pdf_local(temp_path)
            self.assertEqual(text, "")
        finally:
            os.unlink(temp_path)

    def test_json_parser_dataset_and_dict(self):
        # 1. Test tabular JSON list (e.g., Quran verse dataset)
        verse_data = [
            {"surah": "1", "ayah": "1", "text_ar": "بِسْمِ ٱللَّهِ ٱلرَّحْمَـٰنِ ٱلرَّحِيمِ", "text_en": "In the Name of Allah"},
            {"surah": "1", "ayah": "2", "text_ar": "ٱلْحَمْدُ لِلَّهِ رَبِّ ٱلْعَـٰلَمِينَ", "text_en": "Praise be to Allah"},
        ]
        with tempfile.NamedTemporaryFile(mode="w+", delete=False, suffix=".json", encoding="utf-8") as f:
            import json

            json.dump(verse_data, f)
            temp_path = f.name

        try:
            result = convert_json_local_to_markdown(temp_path)
            self.assertIn("| surah | ayah | text_ar | text_en |", result)
            self.assertIn("بِسْمِ ٱللَّهِ ٱلرَّحْمَـٰنِ ٱلرَّحِيمِ", result)
        finally:
            os.unlink(temp_path)

        # 2. Test structured JSON dict
        hadith_dict = {
            "book_title": "Sahih Hadith Collection",
            "narrator": "Abu Hurairah",
            "hadith_text": "Actions are judged by intentions.",
        }
        with tempfile.NamedTemporaryFile(mode="w+", delete=False, suffix=".json", encoding="utf-8") as f:
            json.dump(hadith_dict, f)
            temp_path = f.name

        try:
            result_dict = convert_json_local_to_markdown(temp_path)
            self.assertIn("## Book Title", result_dict)
            self.assertIn("Sahih Hadith Collection", result_dict)
            self.assertIn("Actions are judged by intentions.", result_dict)
        finally:
            os.unlink(temp_path)

    def test_json_with_utf8_bom_and_utf16_decode(self):
        # Windows tools emit UTF-8 BOMs and UTF-16 exports by default; both
        # previously failed ingestion permanently because plain utf-8 keeps
        # the BOM and latin-1 shadows utf-16 with mojibake.
        import tempfile

        from extractor.documents.file_ingest import convert_json_local_to_markdown

        for encoding in ("utf-8-sig", "utf-16"):
            with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp:
                tmp.write('{"key": "value"}'.encode(encoding))
                tmp_path = tmp.name
            try:
                rendered = convert_json_local_to_markdown(tmp_path)
                self.assertIn("value", rendered)
            finally:
                import os

                os.unlink(tmp_path)

    def test_semantic_chunking_islamic_structural_boundaries(self):
        text = (
            "## Page 1\n\n"
            "### Surah Al-Fatiha\n\n"
            "بِسْمِ ٱللَّهِ ٱلرَّحْمَـٰنِ ٱلرَّحِيمِ (1)\n"
            "ٱلْحَمْدُ لِلَّهِ رَبِّ ٱلْعَـٰلَمِينَ (2)\n\n"
            "### Surah Al-Baqarah\n\n"
            "الم (1)\n"
            "ذَٰلِكَ ٱلْكِتَـٰبُ لَا رَيْبَ ۛ فِيهِ ۛ هُدًۭى لِّلْمُتَّقِينَ (2)"
        )
        chunks = chunk_document_semantically(text, max_chunk_size=150)
        self.assertGreaterEqual(len(chunks), 2)
        # Verify Surah headers remain grouped with their verses
        self.assertTrue(any("Surah Al-Fatiha" in c for c in chunks))
        self.assertTrue(any("Surah Al-Baqarah" in c for c in chunks))


class LocalParsersEncodingFallbackTestCase(TestCase):
    """Verifies that local parser handles non-UTF-8 files by falling back to latin-1."""

    def test_csv_parser_encoding_fallback(self):
        # Write CSV content in latin-1 (non-UTF-8) encoding
        content = "Name,Language,Cost\nRésumé,Français,0.05".encode("latin-1")
        with tempfile.NamedTemporaryFile(delete=False, suffix=".csv") as f:
            f.write(content)
            temp_path = f.name

        try:
            markdown_table = convert_csv_local_to_markdown(temp_path)
            self.assertIn("Résumé", markdown_table)
            self.assertIn("Français", markdown_table)
        finally:
            os.unlink(temp_path)

    def test_txt_parser_encoding_fallback(self):
        # Write TXT content in latin-1 encoding
        content = "Islamic Knowledge Résumé".encode("latin-1")
        with tempfile.NamedTemporaryFile(delete=False, suffix=".txt") as f:
            f.write(content)
            temp_path = f.name

        try:
            text = convert_txt_local_to_markdown(temp_path)
            self.assertEqual(text, "Islamic Knowledge Résumé")
        finally:
            os.unlink(temp_path)

    def test_txt_rendered_output_budget_enforced(self):
        """TXT/Markdown must enforce the same rendered-output budget as sibling converters."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as tmp:
            tmp.write("x" * 20_000)
            temp_path = tmp.name
        try:
            with (
                patch("extractor.documents.file_ingest._LOCAL_MAX_MARKDOWN_BYTES", 10_000),
                self.assertRaises(ValueError),
            ):
                convert_txt_local_to_markdown(temp_path)
        finally:
            os.unlink(temp_path)

    def test_txt_rendered_output_budget_counts_decoded_bytes(self):
        """Latin-1 input below the byte cap must still be rejected when its rendered UTF-8 exceeds it."""
        with tempfile.NamedTemporaryFile(mode="wb", suffix=".txt", delete=False) as tmp:
            tmp.write(b"\xe9" * 6_000)
            temp_path = tmp.name
        try:
            with (
                patch("extractor.documents.file_ingest._LOCAL_MAX_MARKDOWN_BYTES", 10_000),
                self.assertRaises(ValueError),
            ):
                convert_txt_local_to_markdown(temp_path)
        finally:
            os.unlink(temp_path)


class ContentAddressingTestCase(TestCase):
    """Verifies SHA-256 hash calculation and de-duplication rules."""

    def test_sha256_calculator(self):
        content_bytes = b"Sample booklet bytes for hashing"
        with tempfile.NamedTemporaryFile(mode="wb+", delete=False) as f:
            f.write(content_bytes)
            temp_path = f.name

        try:
            with open(temp_path, "rb") as f:
                file_hash = calculate_file_sha256(f)
            # Match against expected sha256 of 'Sample booklet bytes for hashing'
            expected_hash = "9f613fcfa103ec3806438aceacaef2099ddc71ec5cf9c4b2c5e8e7f4b2622f5b"
            self.assertEqual(file_hash, expected_hash)
        finally:
            os.unlink(temp_path)


class OptionalParserPathsTestCase(TestCase):
    """Exercise the optional ``parsers`` extra paths via ``sys.modules`` stubs.

    ``openpyxl``/``fitz``/``pypdf`` are absent from every environment; the
    stubs in ``_parser_stubs.py`` let the iteration, budget, and fallback
    logic run without the real libraries.
    """

    def _write_temp(self, suffix: str, payload: bytes = b"stub") -> str:
        with tempfile.NamedTemporaryFile(mode="wb", delete=False, suffix=suffix) as f:
            f.write(payload)
            return f.name

    def _write_zip(self) -> str:
        """Minimal valid XLSX-shaped zip that passes ``_validate_xlsx_archive``."""
        path = self._write_temp(".xlsx")
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("xl/workbook.xml", b"<workbook/>")
        return path

    # -- PDF: PyMuPDF path -------------------------------------------------

    def test_pdf_pymupdf_extracts_pages(self):
        from extractor.tests.documents._parser_stubs import make_fitz_module, parser_stubs

        path = self._write_temp(".pdf")
        try:
            fitz_stub = make_fitz_module(["Alpha page text content.", "Beta page text content."])
            with parser_stubs(fitz=fitz_stub):
                text, pages = extract_pdf_local(path)
            self.assertEqual(pages, 2)
            self.assertIn("## Page 1", text)
            self.assertIn("Alpha page text content.", text)
            self.assertIn("## Page 2", text)
            self.assertIn("Beta page text content.", text)
        finally:
            os.unlink(path)

    def test_pdf_pymupdf_page_budget_raises(self):
        from extractor.tests.documents._parser_stubs import make_fitz_module, parser_stubs

        path = self._write_temp(".pdf")
        try:
            fitz_stub = make_fitz_module(["text"] * 3)
            with (
                parser_stubs(fitz=fitz_stub),
                patch.object(file_ingest, "_LOCAL_MAX_PDF_PAGES", 2),
                self.assertRaises(ValueError),
            ):
                extract_pdf_local(path)
        finally:
            os.unlink(path)

    def test_pdf_pypdf_byte_budget_raises(self):
        from extractor.tests.documents._parser_stubs import make_pypdf_module, parser_stubs

        path = self._write_temp(".pdf")
        try:
            pypdf_stub = make_pypdf_module(["x" * 200])
            with (
                parser_stubs(pypdf=pypdf_stub),
                patch.object(file_ingest, "_LOCAL_MAX_MARKDOWN_BYTES", 100),
                self.assertRaises(ValueError),
            ):
                file_ingest._extract_pdf_pypdf(path)
        finally:
            os.unlink(path)

    def test_pdf_pymupdf_failure_falls_back_to_pypdf(self):
        from extractor.tests.documents._parser_stubs import make_fitz_module, make_pypdf_module, parser_stubs

        path = self._write_temp(".pdf")
        try:
            fitz_stub = make_fitz_module(RuntimeError("no fitz build"))
            pypdf_stub = make_pypdf_module(["Fallback parser text content."])
            with parser_stubs(fitz=fitz_stub, pypdf=pypdf_stub):
                text, pages = extract_pdf_local(path)
            self.assertEqual(pages, 1)
            self.assertIn("Fallback parser text content.", text)
        finally:
            os.unlink(path)

    def test_pdf_both_extractors_fail_returns_empty(self):
        from extractor.tests.documents._parser_stubs import make_fitz_module, make_pypdf_module, parser_stubs

        path = self._write_temp(".pdf")
        try:
            fitz_stub = make_fitz_module(ImportError("no fitz"))
            pypdf_stub = make_pypdf_module(RuntimeError("no pypdf"))
            with parser_stubs(fitz=fitz_stub, pypdf=pypdf_stub):
                text, pages = extract_pdf_local(path)
            self.assertEqual((text, pages), ("", 0))
        finally:
            os.unlink(path)

    def test_pdf_valueerror_propagates_without_fallback(self):
        from extractor.tests.documents._parser_stubs import make_fitz_module, make_pypdf_module, parser_stubs

        path = self._write_temp(".pdf")
        try:
            fitz_stub = make_fitz_module(ValueError("corrupt pdf"))
            pypdf_stub = make_pypdf_module(["would succeed if reached"])  # must not be consulted
            with parser_stubs(fitz=fitz_stub, pypdf=pypdf_stub), self.assertRaises(ValueError):
                extract_pdf_local(path)
        finally:
            os.unlink(path)

    # -- Excel: openpyxl path ------------------------------------------------

    def test_excel_openpyxl_extracts_sheets(self):
        from extractor.tests.documents._parser_stubs import make_openpyxl_module, parser_stubs

        path = self._write_zip()
        try:
            sheets = {"Data": [("Name", "Value"), ("alpha", "1"), ("beta", "2")]}
            with parser_stubs(openpyxl=make_openpyxl_module(sheets)):
                text = convert_excel_local_to_markdown(path)
            self.assertIn("### Sheet: Data", text)
            self.assertIn("| Name | Value |", text)
            self.assertIn("| alpha | 1 |", text)
        finally:
            os.unlink(path)

    def test_excel_openpyxl_failure_falls_back_to_zipxml(self):
        from extractor.tests.documents._parser_stubs import make_openpyxl_module, parser_stubs

        path = self._write_zip()
        try:
            broken = make_openpyxl_module({})
            broken.load_workbook = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("corrupt xlsx"))
            with parser_stubs(openpyxl=broken):
                convert_excel_local_to_markdown(path)
            # Plain zip carries no worksheet parts at all — OOXML requires at
            # least one sheet, so this shape is unparseable rather than empty,
            # and completing with a placeholder would silently destroy data
            # for nonstandard writers whose part names differ. The conversion
            # must fail loudly (ValueError propagates as a parser failure).
            self.fail("conversion must raise before returning")
        except ValueError as exc:
            self.assertIn("no parseable worksheets", str(exc))
        finally:
            os.unlink(path)

    def test_excel_openpyxl_empty_workbook_returns_empty_string(self):
        from extractor.tests.documents._parser_stubs import make_openpyxl_module, parser_stubs

        path = self._write_zip()
        try:
            with parser_stubs(openpyxl=make_openpyxl_module({})):
                self.assertEqual(file_ingest._parse_excel_openpyxl(path), "")
        finally:
            os.unlink(path)


class CsvErrorClassificationTests(TestCase):
    def test_oversized_field_is_terminal_value_error_not_raw_csv_error(self):
        """R12-B5: csv.Error escaping raw produced an unclassified task
        failure instead of the pipeline's bad-document vocabulary."""
        from extractor.documents.file_ingest import convert_csv_local_to_markdown

        oversized_cell = "x" * (csv.field_size_limit() + 1024)
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8") as handle:
            handle.write(f"col1,col2\n{oversized_cell},val\n")
            temp_path = handle.name
        try:
            with self.assertRaises(ValueError):
                convert_csv_local_to_markdown(temp_path)
        finally:
            os.unlink(temp_path)
