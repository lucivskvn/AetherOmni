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

"""Local file-to-Markdown ingestion: extension allowlist, hashing, and storage writes."""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import os
import zipfile
from collections.abc import Iterable
from typing import IO, Any, NamedTuple, cast

from extractor.json_security import loads_json_within_budget

logger = logging.getLogger(__name__)

# ── ZIP Security Constants (SEC-03 Zip Slip + EDGE-05 Zip Bomb guards) ────────
# Maximum total uncompressed bytes allowed from any single uploaded ZIP archive.
_ZIP_MAX_UNCOMPRESSED_BYTES: int = 500 * 1024 * 1024  # 500 MB
# Maximum number of members (files) permitted inside a single ZIP archive.
_ZIP_MAX_MEMBER_COUNT: int = 500

# XLSX parsing expands ZIP members into XML trees, Python rows, and Markdown.
# These limits are deliberately smaller than the generic archive-export limits
# and keep a single document well below the worker's 2 GiB memory allocation.
_XLSX_MAX_UNCOMPRESSED_BYTES: int = 64 * 1024 * 1024
_XLSX_MAX_MEMBER_COUNT: int = 100
_XLSX_MAX_SHEETS: int = 20
_XLSX_MAX_ROWS: int = 5_000
_XLSX_MAX_COLUMNS: int = 50
_XLSX_MAX_CELL_CHARS: int = 1_024
_XLSX_MAX_MARKDOWN_BYTES: int = 16 * 1024 * 1024
_LOCAL_MAX_MARKDOWN_BYTES: int = 16 * 1024 * 1024
_EMPTY_JSON_DOCUMENT = object()
_LOCAL_MAX_PDF_PAGES: int = 600
# Minimum rendered PDF text length for local extraction to count as usable;
# shorter output is treated as a failed extraction rather than empty content.
_MIN_MEANINGFUL_PAGE_TEXT_CHARS: int = 30

# Canonical video upload extensions (dotted, lowercase). Single source of truth:
# upload allowlist, task routing, and MIME mapping all derive from this so the
# sets cannot drift apart.
VIDEO_FILE_EXTENSIONS: tuple[str, ...] = (".mp4", ".mov", ".m4v", ".webm")

# NOTE: ".zip" is intentionally absent — validate_zip()/safe_extract() below are
# currently unwired helpers. If ZIP upload is ever added, both guards MUST be
# applied at extraction time (AUD-380).
ALLOWED_UPLOAD_EXTENSIONS = {
    "pdf",
    "png",
    "jpg",
    "jpeg",
    "webp",
    "gif",
    "tiff",
    "heic",
    "heif",
    "csv",
    "txt",
    "md",
    "markdown",
    "json",
    # doc/docx/xls are deliberately absent: no converter exists for them
    # anywhere in the pipeline (Gemini rejects office MIME types outright and
    # OLE2 .xls is not a ZIP container for either excel parser leg), so
    # accepting them guaranteed a FAILED document after a full spend cycle.
    # Rejecting at upload is strictly more honest. xlsx stays — it has a real
    # parser.
    "xlsx",
    *(ext.lstrip(".") for ext in VIDEO_FILE_EXTENSIONS),
}


def _verify_actual_uncompressed_size(zf: zipfile.ZipFile, limit: int, label: str) -> None:
    """Stream-decompress every member and enforce the limit on REAL bytes.

    Central-directory ``file_size`` fields are attacker-controlled: a forged
    archive can declare small sizes while its deflate streams expand far
    beyond the parser budget, and ``zf.read()`` would then load unbounded
    data into memory (AUD-419). Reading incrementally caps decompression at
    ``limit`` regardless of the declared sizes.
    """
    total = 0
    for member in zf.infolist():
        if member.is_dir():
            continue
        with zf.open(member) as src:
            while chunk := src.read(1024 * 1024):
                total += len(chunk)
                if total > limit:
                    raise ValueError(f"{label} expands beyond the {limit}-byte limit.")


def validate_zip(zf: zipfile.ZipFile) -> None:
    """Guard against Zip Bomb (EDGE-05) and path traversal Zip Slip (SEC-03) attacks.

    Call this immediately after opening any user-supplied ZipFile before extracting.

    Raises:
        ValueError: if member count, total uncompressed size, or a path traversal
                    attempt is detected.
    """
    members = zf.infolist()

    # EDGE-05: Bomb guard — reject archives exceeding member count or size limits
    if len(members) > _ZIP_MAX_MEMBER_COUNT:
        raise ValueError(
            f"ZIP archive contains {len(members)} files, exceeding the maximum of {_ZIP_MAX_MEMBER_COUNT}."
        )
    total_uncompressed = sum(m.file_size for m in members)
    if total_uncompressed > _ZIP_MAX_UNCOMPRESSED_BYTES:
        raise ValueError(
            f"ZIP uncompressed size {total_uncompressed} bytes exceeds the {_ZIP_MAX_UNCOMPRESSED_BYTES}-byte limit."
        )
    _verify_actual_uncompressed_size(zf, _ZIP_MAX_UNCOMPRESSED_BYTES, "ZIP archive")


def _validate_xlsx_archive(zf: zipfile.ZipFile) -> None:
    """Apply tighter limits before any XLSX XML is loaded into memory."""
    members = zf.infolist()
    if len(members) > _XLSX_MAX_MEMBER_COUNT:
        raise ValueError("XLSX archive contains too many members.")
    if sum(member.file_size for member in members) > _XLSX_MAX_UNCOMPRESSED_BYTES:
        raise ValueError("XLSX archive expands beyond the parser budget.")
    # Declared sizes are forgeable; verify the real decompressed total before
    # openpyxl or the XML fallback reads any member into memory (AUD-419).
    _verify_actual_uncompressed_size(zf, _XLSX_MAX_UNCOMPRESSED_BYTES, "XLSX archive")
    sheet_count = sum(_xlsx_worksheet_part_name(member.filename) for member in members)
    if sheet_count > _XLSX_MAX_SHEETS:
        raise ValueError("XLSX workbook contains too many worksheets.")


def _xlsx_worksheet_part_name(filename: str) -> bool:
    """True for worksheet part candidates inside an XLSX archive.

    OOXML does not mandate the ``sheetN.xml`` naming convention — non-Excel
    writers may emit arbitrary part names — so any XML part directly under
    ``xl/worksheets/`` counts. Relationship parts end in ``.rels`` and are
    excluded by the suffix test.
    """
    return (
        filename.startswith("xl/worksheets/")
        and "/" not in filename[len("xl/worksheets/") :]
        and filename.endswith(".xml")
    )


def _bounded_excel_row(
    row: tuple[Any, ...] | list[Any], parsed_rows: list[int], content_bytes: list[int] | None = None
) -> list[str]:
    """Validate a non-empty spreadsheet row against the workbook work budget."""
    if len(row) > _XLSX_MAX_COLUMNS:
        raise ValueError("XLSX worksheet exceeds the column limit.")
    normalized = [str(cell).strip() if cell is not None else "" for cell in row]
    if any(len(cell) > _XLSX_MAX_CELL_CHARS for cell in normalized):
        raise ValueError("XLSX worksheet contains an oversized cell.")
    if content_bytes is not None:
        # Shared strings let a tiny archive expand into hundreds of MB of cell
        # text; bound cumulative extracted content at collection time instead of
        # only at render time (AUD-431).
        content_bytes[0] += sum(len(cell.encode("utf-8")) for cell in normalized)
        if content_bytes[0] > _XLSX_MAX_MARKDOWN_BYTES:
            raise ValueError("XLSX workbook exceeds the rendered output limit.")
    if any(normalized):
        parsed_rows[0] += 1
        if parsed_rows[0] > _XLSX_MAX_ROWS:
            raise ValueError("XLSX workbook exceeds the row limit.")
    return normalized


def safe_extract(zf: zipfile.ZipFile, target_dir: str) -> None:
    """Extract ZIP contents with Zip Slip path traversal protection (SEC-03).

    Validates each member's resolved path stays within `target_dir` before
    extracting. Always call `validate_zip()` first to apply size/count limits.

    Raises:
        ValueError: if any ZIP member path escapes the target directory.
    """

    real_target = os.path.realpath(target_dir)
    for member in zf.infolist():
        member_path = os.path.realpath(os.path.join(real_target, member.filename))
        # SEC-03: Zip Slip guard — reject members that resolve outside the target dir
        if not member_path.startswith(real_target + os.sep) and member_path != real_target:
            raise ValueError(f"Zip Slip path traversal detected in member: '{member.filename}'. Extraction aborted.")
        zf.extract(member, target_dir)


def calculate_file_sha256(file_handle: IO[bytes]) -> str:
    """
    Computes SHA-256 checksum in chunks of 64KB for deduplication and content-addressing
    from an open file-like byte stream.
    """
    sha256 = hashlib.sha256()
    file_handle.seek(0)
    for chunk in iter(lambda: file_handle.read(65536), b""):
        sha256.update(chunk)
    file_handle.seek(0)
    return sha256.hexdigest()


def calculate_filepath_sha256(file_path: str) -> str:
    """
    Computes SHA-256 checksum in chunks of 64KB for deduplication and content-addressing
    from a filesystem path.
    """
    resolved = os.path.realpath(file_path)
    if not os.path.isfile(resolved):
        raise ValueError(f"Path is not a valid file: {file_path}")

    with open(resolved, "rb") as f:
        return calculate_file_sha256(f)


def _emit_csv_table(reader: Any, headers: list[str], markdown_lines: list[str], byte_count: list[int]) -> None:
    """Stream CSV rows into markdown_lines, enforcing the rendered-output budget."""

    def _emit_row(cells: list[str]) -> None:
        line = "| " + " | ".join(cells) + " |"
        byte_count[0] += len(line.encode("utf-8")) + 1
        if byte_count[0] > _LOCAL_MAX_MARKDOWN_BYTES:
            raise ValueError("CSV document exceeds the rendered output limit.")
        markdown_lines.append(line)

    def _escape_cell(cell: Any) -> str:
        return str(cell).replace("|", "\\|").replace("\n", "<br>")

    _emit_row([_escape_cell(h) for h in headers])
    _emit_row(["---" for _ in headers])
    for row in reader:
        if len(row) < len(headers):
            row += [""] * (len(headers) - len(row))
        elif len(row) > len(headers):
            row = row[: len(headers)]
        _emit_row([_escape_cell(c) for c in row])


def convert_csv_local_to_markdown(file_path: str) -> str:
    """
    Convert a tabular CSV file to an aligned Markdown table using local parsing.
    Streams rows and enforces a rendered-output budget so pathological
    files cannot exhaust worker memory.
    """

    markdown_lines: list[str] = []
    last_error: Exception | None = None
    for encoding in ("utf-8-sig", "latin-1"):
        try:
            with open(file_path, newline="", encoding=encoding) as f:
                reader = csv.reader(f)
                try:
                    headers = next(reader)
                except StopIteration:
                    return "*Empty CSV Document*"
                _emit_csv_table(reader, headers, markdown_lines, [0])
            return "\n".join(markdown_lines)
        except csv.Error as exc:
            # Parser-level rejection (oversized field, malformed quoting) is
            # encoding-independent: the latin-1 fallback cannot help, and an
            # unwrapped csv.Error escapes the pipeline's bad-document
            # vocabulary as an unclassified failure (round-12 B5).
            raise ValueError(f"CSV document could not be parsed: {exc}") from exc
        except UnicodeDecodeError as exc:
            last_error = exc
            markdown_lines.clear()
            continue
    raise ValueError(f"CSV document could not be decoded: {last_error}") from last_error


def convert_txt_local_to_markdown(file_path: str) -> str:
    """
    Read a local TXT or Markdown file, preferring UTF-8 and falling back to
    latin-1 when UTF-8 decoding fails. Enforces the same rendered-output
    budget as the CSV/JSON/Excel/PDF converters: without it a max-size
    upload stores ~30 MiB of raw_markdown and multiplies Stage-2 chunk
    count past every sibling format's ceiling.
    """
    try:
        with open(file_path, encoding="utf-8") as f:
            content = f.read()
    except UnicodeDecodeError:
        with open(file_path, encoding="latin-1") as f:
            content = f.read()
    if len(content.encode("utf-8")) > _LOCAL_MAX_MARKDOWN_BYTES:
        raise ValueError("Text document exceeds the rendered output limit.")
    return content


def _format_json_rows_as_table(title: str, items: list[dict]) -> str:
    """Formats a list of dictionaries into a clean Markdown table."""
    keys = list({k: True for item in items for k in item}.keys())
    rows = []
    rendered = 0
    for item in items:
        row = [str(item.get(k, "")).strip().replace("\n", "<br>") for k in keys]
        # Enforce the rendered-output budget while building rows so a huge
        # JSON array cannot amplify into tens of MB of intermediate strings
        # before the final size check (AUD-270).
        rendered += sum(len(c.encode("utf-8")) for c in row)
        # Account for the "| c | c |" delimiters and newline the row will add.
        rendered += 3 * len(row) + 2
        if rendered > _LOCAL_MAX_MARKDOWN_BYTES:
            raise ValueError("JSON document exceeds the rendered output limit.")
        rows.append(row)
    return _format_markdown_table_sheet(title, [keys, *rows])


def _format_json_dict_section(key: Any, value: Any) -> str:
    # JSON keys are attacker-controlled document content; collapse whitespace
    # so a key cannot inject additional Markdown headings (AUD-420), matching
    # the sheet-title guard in _format_markdown_table_sheet.
    title = " ".join(str(key).replace("_", " ").title().split())
    if isinstance(value, list) and all(isinstance(x, dict) for x in value):
        return f"## {title}\n\n" + _format_json_rows_as_table(title, value)
    if isinstance(value, (dict, list)):
        return f"## {title}\n\n```json\n{json.dumps(value, indent=2, ensure_ascii=False)}\n```"
    # Scalar strings are attacker-controlled document content; collapse
    # whitespace so embedded newlines cannot inject Markdown structure
    # (same guard as the section title above, AUD-420).
    return f"## {title}\n\n{' '.join(str(value).split())}"


def _format_json_data(data: Any) -> str:
    """Render a parsed JSON value into structured Markdown."""
    if isinstance(data, list):
        if not data:
            return "*Empty JSON List*"
        if all(isinstance(item, dict) for item in data):
            return _format_json_rows_as_table("Dataset", data)
        return "\n\n".join(f"- {json.dumps(item, ensure_ascii=False)}" for item in data)
    if isinstance(data, dict):
        sections = [_format_json_dict_section(k, v) for k, v in data.items()]
        return "\n\n".join(sections) if sections else "*Empty JSON Object*"
    # Top-level scalars are attacker-controlled document content too; apply
    # the same whitespace collapse as _format_json_dict_section so embedded
    # newlines cannot inject Markdown structure (AUD-420).
    return " ".join(str(data).split())


def _decode_json_document(file_path: str) -> Any:
    """Decode JSON as UTF-8, retrying as latin-1.

    Returns ``_EMPTY_JSON_DOCUMENT`` for empty files and raises ValueError
    when the payload is genuinely undecodable.
    """
    # Empty input must raise here so the rb fallback can apply its
    # _EMPTY_JSON_DOCUMENT sentinel: loads_json_within_budget yields {} for
    # empty input by design, which would silently change the empty-file
    # contract the sentinel exists to distinguish.
    last_error: Exception | None = None
    # utf-8-sig is a strict superset of utf-8 for decoding and strips the BOM
    # many Windows tools emit; utf-16 covers the other common export shape
    # (NUL-interleaved bytes that neither utf-8 nor latin-1 can parse). Both
    # must precede latin-1, which never fails at decode time and would shadow
    # them with mojibake that then fails JSON parsing anyway.
    for encoding in ("utf-8-sig", "utf-16", "latin-1"):
        try:
            with open(file_path, encoding=encoding) as f:
                text = f.read()
                if not text:
                    raise ValueError("JSON document is empty")
                return loads_json_within_budget(text)
        except (ValueError, RecursionError) as e:  # UnicodeDecodeError derives from ValueError
            last_error = e
    try:
        with open(file_path, "rb") as raw:
            if not raw.read().strip():
                return _EMPTY_JSON_DOCUMENT
    except OSError:
        pass
    # A genuinely empty document keeps the placeholder contract; corrupt
    # JSON fails the task like the CSV decoder does.
    raise ValueError("JSON document could not be decoded.") from last_error


def convert_json_local_to_markdown(file_path: str) -> str:
    """
    Parse a local JSON document into structured Markdown sections and tables.
    Rejects inputs over 25 MiB before parsing so a max-size upload cannot
    exhaust worker memory.
    """
    # json.load amplifies input size several-fold in memory; cap the input so a
    # max-size upload cannot exhaust worker memory before formatting budgets apply.

    if os.path.getsize(file_path) > 25 * 1024 * 1024:
        raise ValueError("JSON document exceeds the maximum supported input size.")
    data = _decode_json_document(file_path)
    if data is _EMPTY_JSON_DOCUMENT:
        return "*Empty JSON Document*"
    result = _format_json_data(data)
    if len(result.encode("utf-8")) > _LOCAL_MAX_MARKDOWN_BYTES:
        raise ValueError("JSON document exceeds the rendered output limit.")
    return result


def _format_markdown_table_sheet(
    sheet_title: str, rows: list[list[str]], rendered_bytes: list[int] | None = None
) -> str:
    """Formats a matrix of cells into a GitHub Flavored Markdown table."""
    if not rows:
        return ""
    headers = rows[0]
    # Sheet names come from attacker-controlled workbook metadata; collapse
    # whitespace so they cannot inject Markdown structure into headings.
    safe_title = " ".join(str(sheet_title).split())
    sheet_md = [f"### Sheet: {safe_title}\n"]
    # Headers get the same newline/pipe escaping as data rows — a multi-line
    # header would otherwise split the GFM table (AUD-269).
    sheet_md.append("| " + " | ".join([str(h).replace("|", "\\|").replace("\n", "<br>") for h in headers]) + " |")
    sheet_md.append("| " + " | ".join(["---" for _ in headers]) + " |")
    for r in rows[1:]:
        if len(r) < len(headers):
            r += [""] * (len(headers) - len(r))
        elif len(r) > len(headers):
            r = r[: len(headers)]
        sheet_md.append("| " + " | ".join([c.replace("|", "\\|").replace("\n", "<br>") for c in r]) + " |")
    formatted = "\n".join(sheet_md)
    if rendered_bytes is not None:
        rendered_bytes[0] += len(formatted.encode("utf-8"))
        if rendered_bytes[0] > _XLSX_MAX_MARKDOWN_BYTES:
            raise ValueError("XLSX workbook exceeds the rendered output limit.")
    return formatted


# Optional local parsers (openpyxl, PyMuPDF, pypdf) ship as the `parsers`
# extra in pyproject.toml; when absent these helpers return None/("", 0) and
# the pipeline falls back to hosted extraction. Excel parsers return None on
# failure and "" for a valid workbook with no cell content.
def _parse_excel_openpyxl(file_path: str) -> str | None:
    """Extracts tables from workbook using openpyxl."""
    try:
        import openpyxl

        with zipfile.ZipFile(file_path, "r") as zf:
            _validate_xlsx_archive(zf)
        wb = openpyxl.load_workbook(file_path, data_only=True, read_only=True)
        try:
            sheets_md: list[str] = []
            parsed_rows = [0]
            rendered_bytes = [0]
            content_bytes = [0]
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                rows: list[list[str]] = []
                for row in ws.iter_rows(values_only=True):
                    str_row = _bounded_excel_row(row, parsed_rows, content_bytes)
                    if any(str_row):
                        rows.append(str_row)
                formatted = _format_markdown_table_sheet(sheet_name, rows, rendered_bytes)
                if formatted:
                    sheets_md.append(formatted)
            return "\n\n".join(sheets_md)
        finally:
            wb.close()
    except ValueError:
        raise
    except Exception as exc:
        logger.debug("[Excel Parser] openpyxl extraction failed: %s", exc)
        return None


def _extract_zipxml_cell_value(c_el: Any, shared_strings: list[str]) -> str:
    cell_type = c_el.get("t")
    # inlineStr cells store text in <is><t>… with no <v> element (AUD-268).
    if cell_type == "inlineStr":
        # ElementTree has no {*}-wildcard in iter()/find(); match on local
        # names so namespaced <x:is><x:t> inline strings still resolve.
        def _local(tag: str) -> str:
            return tag.rsplit("}", 1)[-1]

        is_el = next((el for el in c_el.iter() if _local(el.tag) == "is"), None)
        if is_el is None:
            return ""
        # Reuse the shared-string walker: it collects <t> runs and <r><t>
        # while skipping <rPh> phonetic guides. is_el.iter() would concatenate
        # furigana text into the cell value.
        return _shared_string_item_text(is_el)
    v_el = c_el.find(".//{*}v")
    if v_el is None or not v_el.text:
        return ""
    # Bound the index digits: int() rejects strings beyond ~4300 digits, and a
    # malformed oversized index must not fail the whole worksheet parse.
    if cell_type == "s" and v_el.text.isdigit() and len(v_el.text) <= 9:
        idx = int(v_el.text)
        return cast(str, shared_strings[idx] if idx < len(shared_strings) else v_el.text)
    return cast(str, v_el.text)


def _extract_sheet_rows_from_xml(
    sheet_tree, shared_strings: list[str], parsed_rows: list[int], content_bytes: list[int]
) -> list[list[str]]:
    """Extract non-empty rows from an Excel worksheet XML tree."""
    rows: list[list[str]] = []
    for row_el in sheet_tree.findall(".//{*}row"):
        row_cells = _bounded_excel_row(
            [_extract_zipxml_cell_value(c_el, shared_strings) for c_el in row_el.findall(".//{*}c")],
            parsed_rows,
            content_bytes,
        )
        if any(row_cells):
            rows.append(row_cells)
    return rows


def _shared_string_item_text(si: Any) -> str:
    # Concatenate every run's <t>: rich-text strings split content across
    # <r><t> runs, and si.find() would keep only the first (AUD-268).
    # Phonetic guides live under <rPh> and are excluded.
    parts: list[str] = []
    for child in si:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "t":
            parts.append(child.text or "")
        elif tag == "r":
            t_el = child.find("{*}t")
            if t_el is not None:
                parts.append(t_el.text or "")
    return "".join(parts)


def _load_zipxml_shared_strings(zf: Any) -> list[str]:
    import defusedxml.ElementTree as ET

    shared_strings: list[str] = []
    if "xl/sharedStrings.xml" in zf.namelist():
        ss_tree = ET.fromstring(zf.read("xl/sharedStrings.xml"))
        shared_strings = [_shared_string_item_text(si) for si in ss_tree.findall(".//{*}si")]
    return shared_strings


def _parse_zipxml_sheets(zf: Any, shared_strings: list[str]) -> list[str]:
    import defusedxml.ElementTree as ET

    sheet_files = [n for n in zf.namelist() if _xlsx_worksheet_part_name(n)]
    if not sheet_files:
        raise ValueError("XLSX workbook contains no parseable worksheets.")
    sheets_md: list[str] = []
    parsed_rows = [0]
    rendered_bytes = [0]
    content_bytes = [0]
    for s_idx, s_file in enumerate(sheet_files, 1):
        sheet_tree = ET.fromstring(zf.read(s_file))
        rows = _extract_sheet_rows_from_xml(sheet_tree, shared_strings, parsed_rows, content_bytes)
        formatted = _format_markdown_table_sheet(f"Sheet {s_idx}", rows, rendered_bytes)
        if formatted:
            sheets_md.append(formatted)
    return sheets_md


def _parse_excel_zipxml(file_path: str) -> str | None:
    """Pure standard-library ZIP+XML fallback for .xlsx parsing."""
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            _validate_xlsx_archive(zf)
            shared_strings = _load_zipxml_shared_strings(zf)
            sheets_md = _parse_zipxml_sheets(zf, shared_strings)
            return "\n\n".join(sheets_md)
    except ValueError:
        # Parser budget violations must fail loudly, not degrade to a
        # placeholder document — mirrors the openpyxl path above.
        raise
    except Exception as exc:
        logger.warning("[Excel Parser] Native XML extraction failed: %s", exc)
        return None


def convert_excel_local_to_markdown(file_path: str) -> str:
    """
    Convert an Excel workbook (.xlsx, .xls) to Markdown tables via openpyxl,
    falling back to a pure-XML parser.

    Returns an empty-workbook marker when a parser succeeds but finds no
    cell content; raises ValueError when every parser fails so a corrupt
    upload surfaces as FAILED instead of completing with placeholder text.
    """
    parsed_empty = False
    for parser in (_parse_excel_openpyxl, _parse_excel_zipxml):
        result = parser(file_path)
        if result is None:
            continue
        if result:
            return result
        parsed_empty = True
    if parsed_empty:
        return "*Empty Excel Document*"
    raise ValueError("Excel workbook could not be parsed by any local extractor.")


class PdfLocalExtraction(NamedTuple):
    """Zero-cost local PDF extraction result: markdown text plus detected page count."""

    markdown: str
    page_count: int


def _pdf_markdown_from_pages(page_texts: Iterable[tuple[int, str]], page_count: int) -> PdfLocalExtraction:
    """Shared page-budget and render tail for the local PDF extractors."""
    if page_count > _LOCAL_MAX_PDF_PAGES:
        raise ValueError("PDF document exceeds the maximum supported page count.")
    pages_md: list[str] = []
    extracted_bytes = 0
    for page_num, raw_text in page_texts:
        text = raw_text.strip()
        if text:
            extracted_bytes += len(text.encode("utf-8"))
            if extracted_bytes > _LOCAL_MAX_MARKDOWN_BYTES:
                raise ValueError("PDF document exceeds the rendered output limit.")
            pages_md.append(f"## Page {page_num}\n\n{text}")
    if pages_md and len("".join(pages_md).strip()) > _MIN_MEANINGFUL_PAGE_TEXT_CHARS:
        return PdfLocalExtraction("\n\n---\n\n".join(pages_md), page_count)
    return PdfLocalExtraction("", page_count)


def _extract_pdf_pymupdf(file_path: str) -> PdfLocalExtraction:
    """Extract page text via PyMuPDF; returns PdfLocalExtraction(markdown, page_count)."""
    import fitz  # PyMuPDF

    doc = fitz.open(file_path)
    try:
        page_count = len(doc)
        return _pdf_markdown_from_pages(
            ((i + 1, doc[i].get_text("text")) for i in range(page_count)),
            page_count,
        )
    finally:
        doc.close()


def _extract_pdf_pypdf(file_path: str) -> PdfLocalExtraction:
    """Extract page text via pypdf; returns PdfLocalExtraction(markdown, page_count)."""
    import pypdf

    reader = pypdf.PdfReader(file_path)
    page_count = len(reader.pages)
    return _pdf_markdown_from_pages(
        ((idx, page.extract_text() or "") for idx, page in enumerate(reader.pages, 1)),
        page_count,
    )


def extract_pdf_local(file_path: str) -> PdfLocalExtraction:
    """
    Extract native digital text and page structure from PDF pages locally.
    Returns PdfLocalExtraction(extracted_markdown, page_count); returns an
    empty-markdown result when neither the PyMuPDF nor pypdf extractor
    succeeds.

    Two parsers are kept deliberately: PyMuPDF is a compiled wheel that can
    be unavailable on platforms without a compatible build, while pypdf is
    pure Python with an independent parser implementation — so a
    PyMuPDF import or parse failure on a user-uploaded file still has a
    fallback that may succeed.
    """
    for extractor in (_extract_pdf_pymupdf, _extract_pdf_pypdf):
        try:
            return extractor(file_path)
        except ValueError:
            raise
        except Exception as exc:
            logger.debug("[PDF Local] %s extraction skipped (%s)", extractor.__name__, exc)
    return PdfLocalExtraction("", 0)
