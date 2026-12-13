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

"""File-to-Markdown conversion helpers: markup extraction and cleanup passes."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import markdown as md_lib
import nh3

if TYPE_CHECKING:
    from extractor.documents.document_projection import DocumentLike

logger = logging.getLogger(__name__)

_ALLOWED_TAGS = {
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "p",
    "b",
    "i",
    "strong",
    "em",
    "u",
    "ul",
    "ol",
    "li",
    "br",
    "hr",
    "table",
    "thead",
    "tbody",
    "tr",
    "th",
    "td",
    "code",
    "pre",
    "blockquote",
    "a",
    "span",
    "div",  # required for <div dir="rtl"> Arabic script wrappers
}
_ALLOWED_ATTRS = {
    "a": {"href", "title", "target"},
    "*": {"id", "class", "dir"},
}


# nh3 (Rust ammonia bindings) is the maintained successor to the archived
# bleach package. link_rel adds rel="noopener noreferrer" to links so
# target="_blank" cannot keep window.opener access (reverse tabnabbing).
_HTML_CLEANER = nh3.Cleaner(
    tags=_ALLOWED_TAGS,
    attributes=_ALLOWED_ATTRS,
    url_schemes={"http", "https", "mailto"},
    link_rel="noopener noreferrer",
)


def clean_html_content(raw_html: str) -> str:
    """
    Sanitizes HTML content using nh3 to shield against XSS.
    This is ONLY called on already-compiled HTML, NOT on raw Markdown text.
    Preserves RTL wrappers (div, dir attribute) required for Arabic script rendering.
    """
    return _HTML_CLEANER.clean(raw_html)


def _detect_first_strong(text_content, latin_chars, arabic_chars):
    for char in text_content:
        if latin_chars.match(char):
            return "latin"
        if arabic_chars.match(char):
            return "arabic"
    return None


def _apply_arabic_attributes(attrs):

    if "dir=" in attrs:
        attrs = re.sub(r'dir="[^"]*"', 'dir="rtl"', attrs)
        attrs = re.sub(r"dir='[^']*'", 'dir="rtl"', attrs)
    else:
        attrs += ' dir="rtl"'

    if "class=" in attrs:
        attrs = re.sub(r'class="([^"]*)"', r'class="\1 arabic-text"', attrs)
        attrs = re.sub(r"class='([^']*)'", r"class='\1 arabic-text'", attrs)
    else:
        attrs += ' class="arabic-text"'
    return attrs


def apply_arabic_layout(html_content: str) -> str:
    """
    Parses HTML content, detects block tags whose first strong alphabetical
    character is Arabic, and adds dir="rtl" class="arabic-text" to them.
    Leaves English translations starting with English letters as LTR.
    """

    pattern = re.compile(
        r"<(p|li|blockquote|h1|h2|h3|h4|h5|h6|span|div|td)([^>]*)>(.*?)</\1>", re.DOTALL | re.IGNORECASE
    )

    arabic_chars = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
    latin_chars = re.compile(r"[A-Za-z]")

    def replacer(match: re.Match[str]) -> str:
        tag_name = match.group(1)
        attrs = match.group(2)
        content = match.group(3)

        text_content = re.sub(r"<[^>]*>", "", content)
        first_strong = _detect_first_strong(text_content, latin_chars, arabic_chars)

        if first_strong == "arabic":
            attrs = _apply_arabic_attributes(attrs)

        return f"<{tag_name}{attrs}>{content}</{tag_name}>"

    return pattern.sub(replacer, html_content)


def render_markdown_to_html(markdown_text: str) -> str:
    """
    Converts Markdown to HTML safely and applies first-strong-character Arabic layout logic.
    """
    html = md_lib.markdown(markdown_text, extensions=["tables", "fenced_code", "nl2br"])
    sanitized = clean_html_content(html)
    return apply_arabic_layout(sanitized)


def _escape_yaml_val(val: Any) -> str:
    s = str(val or "")
    # Strip remaining C0 control chars and escape YAML-significant whitespace
    # so exotic metadata cannot corrupt the frontmatter block (AUD-346).
    s = "".join(c for c in s if ord(c) >= 0x20 or c in "\t\r\n")
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("\t", "\\t").replace("\r", "\\r").replace("\n", "\\n")


def build_yaml_frontmatter(doc: DocumentLike) -> str:
    """Build a YAML frontmatter header for export markdown files."""
    publisher = _escape_yaml_val(doc_field_str(doc, "publisher"))
    publication_year = _escape_yaml_val(doc_field_str(doc, "publication_year"))
    doi = _escape_yaml_val(doc_field_str(doc, "doi"))
    license_type = _escape_yaml_val(doc_field_str(doc, "license_type"))
    title = _escape_yaml_val(doc_field_str(doc, "title"))
    author = _escape_yaml_val(doc_field_str(doc, "author"))
    language = _escape_yaml_val(doc_field_str(doc, "language"))
    doc_type = _escape_yaml_val(doc_field_str(doc, "document_type"))
    source_hash = _escape_yaml_val(doc_field_str(doc, "file_hash"))
    return (
        "---\n"
        f'title: "{title}"\n'
        f'author: "{author}"\n'
        f'language: "{language}"\n'
        f'document_type: "{doc_type}"\n'
        f'publisher: "{publisher}"\n'
        f'publication_year: "{publication_year}"\n'
        f'doi: "{doi}"\n'
        f'license_type: "{license_type}"\n'
        f'source_hash: "{source_hash}"\n'
        f'exported_at: "{datetime.now(UTC).isoformat()}"\n'
        "---\n\n"
    )


def doc_field_str(doc: DocumentLike, attr: str, default: str = "") -> str:
    val = doc.get(attr) if isinstance(doc, dict) else getattr(doc, attr, None)
    return str(val) if val is not None and val != "" else default


def sanitize_yaml_block(raw: str) -> str:
    """
    Pre-process LLM-generated YAML before parsing.

    Common failure modes from Arabic / Islamic text authors:
      author: 'Abdul-'Azīz ibn 'Abdullah ibn Bāz
      title:  The Manner of Performing: A Guide

    Strategy — for each scalar line (key: value) that is NOT already quoted
    with double-quotes, wrap the value in double-quotes and escape any
    embedded double-quotes.  This is safe because we only touch lines that
    look like plain YAML scalars and always preserve the key.
    """
    fixed_lines = []
    # Matches: optional leading whitespace, key, colon+space, then the value
    line_re = re.compile(r"^(\s*\w+\s*:\s)(.+)$")
    for line in raw.splitlines():
        m = line_re.match(line)
        fixed_lines.append(_sanitize_yaml_line(m, line) if m else line)
    return "\n".join(fixed_lines)


def _sanitize_yaml_line(m, line: str) -> str:
    """Quote one ``key: value`` line's scalar, or return it untouched."""
    prefix, value = m.group(1), m.group(2).strip()
    # Leave values already properly double-quoted as-is
    if value.startswith('"') and value.endswith('"'):
        return line
    # Strip single-quote wrapping that the LLM sometimes adds. Inside
    # quotes '#' is literal, so comment-stripping must be skipped for
    # these values (e.g. title 'Book #1' must keep the '#1').
    if value.startswith("'") and value.endswith("'") and len(value) > 1:
        value = value[1:-1]
    else:
        # Drop trailing " # comment" before quoting: in YAML plain
        # scalars a space+hash starts a comment, so keeping it would
        # bake the comment text into the stored value. Linear scan —
        # the previous \s+#.*$ regex backtracked super-linearly.
        match = re.search(r"\s#", value)
        if match:
            value = value[: match.start()]
        value = value.rstrip()
    # In double-quoted YAML scalars, backslashes are escape characters.
    # Escape existing backslashes first, then escape double-quotes.
    value = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'{prefix}"{value}"'


def parse_yaml_mapping(raw: str) -> dict[str, Any] | None:
    """Parse a YAML block into a lowercase-keyed mapping.

    Tries ``yaml.safe_load`` on the raw block first, then once through
    ``sanitize_yaml_block``. Returns the normalized dict, or None when
    neither attempt produces a mapping.
    """
    import yaml

    for attempt, block in enumerate((raw, sanitize_yaml_block(raw))):
        try:
            meta_raw = yaml.safe_load(block)
        except Exception as exc:
            if attempt == 0:
                logger.debug("[YAML] raw block failed to parse, retrying sanitized: %s", exc)
            continue
        if isinstance(meta_raw, dict):
            return {str(k).strip().lower(): v for k, v in meta_raw.items()}
        return None
    return None
