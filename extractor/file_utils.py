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

"""File-pipeline facade: re-exports the file_* / export_* satellites.

Domain helpers live in their own modules — ``currency`` (locale pricing),
``request_utils`` (trusted-proxy client IP), ``gcs`` (bucket access) — and
are re-exported here so ``extractor.file_utils.X`` and
``mock.patch("extractor.file_utils.X")`` keep working. New code should
import from the satellite module directly.
"""

from __future__ import annotations

from extractor.currency import (  # noqa: F401
    _CURRENCY_SYMBOLS,
    _FALLBACK_RATES,
    _REGION_CURRENCY,
    _ZERO_DECIMAL_CURRENCIES,
    _fetch_live_rates_with_fallback,
    _get_exchange_rates,
    _resolve_currency_and_symbol,
    format_localized_cost,
    get_locale_currency_details,
)
from extractor.export_generators import (
    APPLICATION_JSON,
    EXPORT_MAX_DOCUMENTS_LIMIT,
    EXPORT_MAX_LIMIT_MSG,
    EXPORT_MAX_TOTAL_CONTENT_BYTES,
    EXPORT_TOO_LARGE_MSG,
    NO_COMPLETED_DOCS_MSG,
    ZipExportContext,
    _append_master_source_block,
    _build_csv_row_for_doc,
    _build_sft_pair,
    _charge_export_byte_budget,
    _collect_pairs_for_document,
    _doc_export_content_bytes,
    _enforce_export_doc_budget,
    _extract_doc_excerpt,
    _get_doc_chunks,
    _get_offline_docs,
    _get_surreal_docs,
    _init_sqlite_export_schema,
    _insert_sqlite_chunks,
    _insert_sqlite_document,
    _process_zip_doc,
    _sanitize_csv_cell,
    _serialize_sqlite_conn,
    _sqlite_chunk_rows,
    _surreal_doc_to_export,
    _write_taxonomic_views,
    generate_curated_csv_bundle,
    generate_curated_sqlite_bundle,
    generate_curated_zip_bundle,
    generate_sft_dataset_pairs,
    generate_sft_jsonl_bundle,
)
from extractor.file_ingest import (
    _LOCAL_MAX_MARKDOWN_BYTES,
    _LOCAL_MAX_PDF_PAGES,
    _XLSX_MAX_CELL_CHARS,
    _XLSX_MAX_COLUMNS,
    _XLSX_MAX_MARKDOWN_BYTES,
    _XLSX_MAX_MEMBER_COUNT,
    _XLSX_MAX_ROWS,
    _XLSX_MAX_SHEETS,
    _XLSX_MAX_UNCOMPRESSED_BYTES,
    _ZIP_MAX_MEMBER_COUNT,
    _ZIP_MAX_UNCOMPRESSED_BYTES,
    _bounded_excel_row,
    _emit_csv_table,
    _extract_pdf_pymupdf,
    _extract_pdf_pypdf,
    _extract_sheet_rows_from_xml,
    _extract_zipxml_cell_value,
    _format_json_data,
    _format_json_dict_section,
    _format_json_rows_as_table,
    _format_markdown_table_sheet,
    _load_zipxml_shared_strings,
    _parse_excel_openpyxl,
    _parse_excel_zipxml,
    _parse_zipxml_sheets,
    _validate_xlsx_archive,
    calculate_file_sha256,
    calculate_filepath_sha256,
    process_csv_local,
    process_excel_local,
    process_json_local,
    process_pdf_local,
    process_txt_local,
    safe_extract,
    validate_zip,
)
from extractor.file_markup import (
    _BLEACH_ALLOWED_ATTRS,
    _BLEACH_ALLOWED_TAGS,
    _BLEACH_CLEANER,
    _add_noopener_rel,
    _apply_arabic_attributes,
    _build_yaml_frontmatter,
    _detect_first_strong,
    _escape_yaml_val,
    _get_doc_field_str,
    clean_html_content,
    parse_arabic_layout,
    render_markdown_to_html,
)
from extractor.gcs import get_gcs_bucket
from extractor.request_utils import (  # noqa: F401
    _is_internal_proxy_addr,
    _is_trusted_proxy_ip,
    _parse_valid_ip,
    get_client_ip,
)

# Backward-compatible alias: the helper was private while it lived in this
# module; tasks.py and tests now use extractor.gcs.get_gcs_bucket.
_get_gcs_bucket = get_gcs_bucket

__all__ = [
    "APPLICATION_JSON",
    "EXPORT_MAX_DOCUMENTS_LIMIT",
    "EXPORT_MAX_LIMIT_MSG",
    "EXPORT_MAX_TOTAL_CONTENT_BYTES",
    "EXPORT_TOO_LARGE_MSG",
    "NO_COMPLETED_DOCS_MSG",
    "_BLEACH_ALLOWED_ATTRS",
    "_BLEACH_ALLOWED_TAGS",
    "_BLEACH_CLEANER",
    "_LOCAL_MAX_MARKDOWN_BYTES",
    "_LOCAL_MAX_PDF_PAGES",
    "_XLSX_MAX_CELL_CHARS",
    "_XLSX_MAX_COLUMNS",
    "_XLSX_MAX_MARKDOWN_BYTES",
    "_XLSX_MAX_MEMBER_COUNT",
    "_XLSX_MAX_ROWS",
    "_XLSX_MAX_SHEETS",
    "_XLSX_MAX_UNCOMPRESSED_BYTES",
    "_ZIP_MAX_MEMBER_COUNT",
    "_ZIP_MAX_UNCOMPRESSED_BYTES",
    "ZipExportContext",
    "_add_noopener_rel",
    "_append_master_source_block",
    "_apply_arabic_attributes",
    "_bounded_excel_row",
    "_build_csv_row_for_doc",
    "_build_sft_pair",
    "_build_yaml_frontmatter",
    "_charge_export_byte_budget",
    "_collect_pairs_for_document",
    "_detect_first_strong",
    "_doc_export_content_bytes",
    "_emit_csv_table",
    "_enforce_export_doc_budget",
    "_escape_yaml_val",
    "_extract_doc_excerpt",
    "_extract_pdf_pymupdf",
    "_extract_pdf_pypdf",
    "_extract_sheet_rows_from_xml",
    "_extract_zipxml_cell_value",
    "_format_json_data",
    "_format_json_dict_section",
    "_format_json_rows_as_table",
    "_format_markdown_table_sheet",
    "_get_doc_chunks",
    "_get_doc_field_str",
    "_get_offline_docs",
    "_get_surreal_docs",
    "_init_sqlite_export_schema",
    "_insert_sqlite_chunks",
    "_insert_sqlite_document",
    "_load_zipxml_shared_strings",
    "_parse_excel_openpyxl",
    "_parse_excel_zipxml",
    "_parse_zipxml_sheets",
    "_process_zip_doc",
    "_sanitize_csv_cell",
    "_serialize_sqlite_conn",
    "_sqlite_chunk_rows",
    "_surreal_doc_to_export",
    "_validate_xlsx_archive",
    "_write_taxonomic_views",
    "calculate_file_sha256",
    "calculate_filepath_sha256",
    "clean_html_content",
    "format_localized_cost",
    "generate_curated_csv_bundle",
    "generate_curated_sqlite_bundle",
    "generate_curated_zip_bundle",
    "generate_sft_dataset_pairs",
    "generate_sft_jsonl_bundle",
    "get_client_ip",
    "get_gcs_bucket",
    "get_locale_currency_details",
    "parse_arabic_layout",
    "process_csv_local",
    "process_excel_local",
    "process_json_local",
    "process_pdf_local",
    "process_txt_local",
    "render_markdown_to_html",
    "safe_extract",
    "validate_zip",
]
