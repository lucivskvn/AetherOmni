"""Compatibility re-export shell.

The generic document projection helpers moved to the dependency-free leaf
``extractor.document_projection`` so export/task layers can share them
without importing view modules. New code should import from
``extractor.document_projection`` (or ``extractor.document_chunking`` for
chunk payloads) directly; this module only preserves the historical import
paths used by ``view_common`` and ``views``.
"""

from __future__ import annotations

from django.utils.safestring import mark_safe

from extractor.document_projection import (  # noqa: F401
    _build_synthetic_surreal_doc,
    _build_users_map,
    _doc_owner_id,
    _extract_clean_doc_uuid,
    _get_offline_surreal_doc,
    _parse_user_query_ids,
    _wrap_surreal_doc,
)
from extractor.file_markup import render_markdown_to_html


def _render_sanitized_markdown(markdown_text: str) -> str:
    """Render Markdown only after render_markdown_to_html applies HTML sanitization."""
    return mark_safe(render_markdown_to_html(markdown_text))  # nosec B308 B703 # nosem
