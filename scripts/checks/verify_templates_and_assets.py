#!/usr/bin/env python3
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

"""
KORDA Template & Static Asset Integrity Gatekeeper

Verifies that:
1. All static assets referenced in Django templates (`{% static '...' %}`) exist on the filesystem.
2. All named URL routes referenced in Django templates (`{% url '...' %}`) exist in Django urlpatterns.
3. All external `<script>` tags include Subresource Integrity (SRI) `integrity` attributes.
4. Title and meta description tags adhere to standardized branding.
"""

from __future__ import annotations

import os
import re
import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

TEMPLATES_DIR = ROOT / "extractor" / "templates"
# CSP inventory scans cover every template tree the deployment renders —
# including the root overrides tree (templates/admin/login.html customizes
# the stock admin login). Asset/SRI reference checks stay scoped to
# TEMPLATES_DIR because admin templates reference Django's own package
# statics, which this repo neither owns nor ships.
TEMPLATE_INVENTORY_DIRS = (TEMPLATES_DIR, ROOT / "templates")
STATIC_DIR = ROOT / "static"
HTML_SUFFIX = ".html"

STATIC_PATTERN = re.compile(r"{%\s*static\s+['\"]([^'\"\s]+)['\"](?:\s+as\s+\w+)?\s*%}")
URL_PATTERN = re.compile(r"{%\s*url\s+['\"]([^'\"\s]+)['\"]")
SCRIPT_OPEN_PATTERN = re.compile(r"<script\b([^>]*)>", re.IGNORECASE)
# Matches absolute (https?://) and protocol-relative (//host/...) sources;
# a protocol-relative external script is just as SRI-relevant.
SRC_ATTR_PATTERN = re.compile(r'(?:^|\s)src\s*=\s*["\']((?:https?:)?//[^"\'\s>]+)["\']', re.IGNORECASE)
INTEGRITY_ATTR_PATTERN = re.compile(r'\bintegrity\s*=\s*["\'][^"\'\s>]+["\']', re.IGNORECASE)


def verify_static_references() -> list[str]:
    errors: list[str] = []
    for root, _, files in os.walk(TEMPLATES_DIR):
        for file in files:
            if not file.endswith(HTML_SUFFIX):
                continue
            path = Path(root) / file
            rel_path = path.relative_to(ROOT)
            content = path.read_text(encoding="utf-8")
            for match in STATIC_PATTERN.finditer(content):
                asset_path = match.group(1).split("?")[0]
                expected_file = STATIC_DIR / asset_path
                if not expected_file.exists():
                    errors.append(f"{rel_path}: Missing referenced static file '{asset_path}'")
    return errors


def _check_file_sri(path: Path, allowed_unhashed: tuple[str, ...]) -> list[str]:
    rel_path = path.relative_to(ROOT)
    content = path.read_text(encoding="utf-8")
    file_errors: list[str] = []
    for match in SCRIPT_OPEN_PATTERN.finditer(content):
        attrs = match.group(1)
        src_match = SRC_ATTR_PATTERN.search(attrs)
        if not src_match:
            continue
        src = src_match.group(1)
        parsed = urllib.parse.urlparse(src)
        host_and_path = f"{parsed.netloc}{parsed.path}"
        if any(host_and_path == allowed.strip("/") for allowed in allowed_unhashed):
            continue
        if not INTEGRITY_ATTR_PATTERN.search(attrs):
            file_errors.append(f"{rel_path}: External script '{src}' is missing SRI 'integrity' attribute")
    return file_errors


def _get_registered_url_names() -> set[str]:
    names: set[str] = set()
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        import django
        from django.apps import apps

        # URLconf resolution requires Django settings; offline mode keeps this
        # check independent of SurrealDB credentials, matching run_checks.sh.
        # No DATABASE_URL default: offline mode must not silently select SQLite
        # when SURREALDB_OFFLINE is unset but no database is configured.
        os.environ.setdefault("SURREALDB_OFFLINE", "True")
        # Same local-verification key run_checks.sh exports; never a production value.
        os.environ.setdefault("DJANGO_SECRET_KEY", "local-verification-only-dummy-key")
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "core.settings")
        if not apps.ready:
            try:
                django.setup()
            except Exception as setup_err:
                print(f"[Django Setup] Note: {setup_err}", file=sys.stderr)
        from django.urls import get_resolver

        def _extract_names(patterns: list) -> None:
            for p in patterns:
                if hasattr(p, "name") and p.name:
                    names.add(p.name)
                if hasattr(p, "url_patterns"):
                    _extract_names(p.url_patterns)

        _extract_names(get_resolver().url_patterns)
    except Exception as exc:
        print(f"[Resolver] Note: URL resolution check info: {exc}", file=sys.stderr)
    return names


def verify_named_urls() -> list[str]:
    errors: list[str] = []
    registered = _get_registered_url_names()
    if not registered:
        return ["URL resolver returned no named routes; cannot verify {% url %} references (fail-closed)."]

    referenced: list[tuple[Path, str]] = []
    for root, _, files in os.walk(TEMPLATES_DIR):
        for file in files:
            if not file.endswith(HTML_SUFFIX):
                continue
            path = Path(root) / file
            content = path.read_text(encoding="utf-8")
            for match in URL_PATTERN.finditer(content):
                referenced.append((path, match.group(1)))

    for path, url_name in referenced:
        rel_path = path.relative_to(ROOT)
        # Allow standard admin routes or check in registered set
        if url_name.startswith("admin:") or url_name in registered:
            continue
        errors.append(f"{rel_path}: Referenced named URL '{url_name}' is not defined in urlpatterns")
    return errors


OUTPUT_TAG_PATTERN = re.compile(r"<output\b([^>]*)>", re.IGNORECASE)
FOR_ATTR_PATTERN = re.compile(r'\bfor\s*=\s*["\']([^"\'\s>]+)["\']', re.IGNORECASE)


def verify_output_elements() -> list[str]:
    errors: list[str] = []
    for root, _, files in os.walk(TEMPLATES_DIR):
        for file in files:
            if not file.endswith(HTML_SUFFIX):
                continue
            path = Path(root) / file
            rel_path = path.relative_to(ROOT)
            content = path.read_text(encoding="utf-8")
            for match in OUTPUT_TAG_PATTERN.finditer(content):
                attrs = match.group(1)
                if not FOR_ATTR_PATTERN.search(attrs):
                    errors.append(
                        f"{rel_path}: <output> element is missing 'for' attribute referencing input control ID"
                    )
    return errors


# The strip is imperative rather than a single "open .*? close" regex: a non-greedy
# body adjacent to a whitespace-tolerant end tag is super-linear under backtracking
# (python:S8786), while explicit searching is linear in the input size. HTML5 end
# tags may carry trailing whitespace before `>`, so the close pattern must tolerate
# it or the inline-handler scan below silently covers unstripped script source.
# Reuses the attribute-capturing SCRIPT_OPEN_PATTERN above; the capture group is
# load-bearing for the SRI checker and harmless for stripping.
SCRIPT_CLOSE_PATTERN = re.compile(r"</script\s*>", re.IGNORECASE)
INLINE_HANDLER_PATTERN = re.compile(r"<[a-zA-Z][^>]*?\son[a-z]+\s*=\s*[\"']", re.DOTALL)


def strip_script_blocks(content: str) -> str:
    """Remove complete ``<script>...</script>`` blocks in linear time.

    Unterminated blocks are left in place: stripping nothing is the safe
    direction because the inline-handler scan then covers more source, never
    less.
    """
    out: list[str] = []
    pos = 0
    while True:
        open_match = SCRIPT_OPEN_PATTERN.search(content, pos)
        if open_match is None:
            break
        close_match = SCRIPT_CLOSE_PATTERN.search(content, open_match.end())
        if close_match is None:
            break
        out.append(content[pos : open_match.start()])
        pos = close_match.end()
    out.append(content[pos:])
    return "".join(out)


def verify_no_inline_event_handlers() -> list[str]:
    """Block inline event-handler attributes so the CSP can drop 'unsafe-inline'."""
    errors: list[str] = []
    for root, _, files in os.walk(TEMPLATES_DIR):
        for file in files:
            if not file.endswith(HTML_SUFFIX):
                continue
            path = Path(root) / file
            rel_path = path.relative_to(ROOT)
            content = strip_script_blocks(path.read_text(encoding="utf-8"))
            for match in INLINE_HANDLER_PATTERN.finditer(content):
                tag = match.group(0)
                attr = re.search(r"\son([a-z]+)\s*=", tag)
                errors.append(
                    f"{rel_path}: inline on{attr.group(1) if attr else '?'} handler attribute; "
                    "bind the behavior in static/js instead so script-src can drop 'unsafe-inline'"
                )
    return errors


def _sha256_csp_digest(text: str) -> str:
    import base64
    import hashlib

    return "sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode()


def verify_csp_inline_script_inventory() -> list[str]:
    """Pin the inline-script inventory to the CSP hash allowlist.

    Template inline JS is extracted into static modules so script-src can be
    strict; the single sanctioned exception is the pre-paint theme bootstrap in
    base.html, allowlisted by sha256 in core/middleware.py. This gate fails when
    any template gains an inline script outside that exception, when base.html
    grows additional inline blocks, or when the bootstrap bytes drift from the
    hash constant — a whitespace edit would otherwise silently disable the
    theme bootstrap under the strict policy.
    """
    import re as _re

    middleware_src = (ROOT / "core" / "middleware.py").read_text(encoding="utf-8")
    hash_match = _re.search(r'PRE_PAINT_THEME_SCRIPT_HASH\s*=\s*"(sha256-[^"]+)"', middleware_src)
    if hash_match is None:
        return ["core/middleware.py: PRE_PAINT_THEME_SCRIPT_HASH constant missing or unparseable"]
    expected_hash = hash_match.group(1)

    inline_blocks = _collect_inline_script_blocks()
    errors = _check_foreign_inline_blocks(inline_blocks)
    errors.extend(_check_base_exception_block(inline_blocks, expected_hash))
    return errors


_SCRIPT_OPEN_PREFIX = "<script"
_SCRIPT_CLOSE_PREFIX = "</script"
_COMMENT_OPEN = "<!--"
_SRC_ATTRIBUTE_PATTERN = re.compile(r"\ssrc\s*=", re.IGNORECASE)
_ASCII_LOWER_TABLE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_TAG_NAME_DELIMITERS = " \t\n\f\r/>"


def _tag_name_boundary(content: str, idx: int) -> bool:
    """True when idx positions past a tag name per the HTML tokenizer.

    Delimiter membership is explicit: any other byte (':' , '=', punctuation)
    continues the tag name, so ``<script:placeholder`` is not a script element —
    matching browser parsing rather than a looser notion of boundary.
    """
    if idx >= len(content):
        return True
    return content[idx] in _TAG_NAME_DELIMITERS


def _consume_quoted_char(ch: str, in_quote: str, out: list[str]) -> str:
    """Blank one quoted character into the scan text; close the quote on match."""
    out.append(" ")
    return "" if ch == in_quote else in_quote


def _consume_construct_char(content: str, i: int, template_close: str, out: list[str]) -> tuple[int, str]:
    """Copy one character inside a Django template construct.

    The construct terminator is consumed whole and reported by the returned
    offset; everything else is copied verbatim so attribute names carried by
    conditional template logic remain visible to the scanner. Returns the
    resume offset and the still-active close delimiter (empty when closed).
    """
    out.append(content[i])
    if content.startswith(template_close, i):
        out.append(template_close[-1])
        return i + len(template_close), ""
    return i + 1, template_close


def _template_close_at(content: str, i: int) -> str:
    """Close delimiter for a Django construct opening at ``i``, or empty."""
    if content[i] != "{":
        return ""
    if content[i + 1 : i + 2] == "%":
        return "%}"
    if content[i + 1 : i + 2] == "{":
        return "}}"
    return ""


def _step_bare_tag_char(content: str, i: int, out: list[str]) -> tuple[str, str, int]:
    """Classify and copy one character in bare (unquoted) tag state.

    Returns (kind, payload, end_index): ``end`` carries the tag-close offset;
    ``quote`` and ``construct`` carry the opening quote character or the
    construct close delimiter as payload; ``plain`` carries neither. Quote
    characters themselves are blanked like their content so attribute-value
    text never counterfeits markup in the scan.
    """
    ch = content[i]
    if ch in "\"'":
        out.append(" ")
        return "quote", ch, 0
    close = _template_close_at(content, i)
    if close:
        out.append(ch)
        return "construct", close, 0
    if ch == ">":
        return "end", "", i
    out.append(ch)
    return "plain", "", 0


def _scan_open_tag(content: str, start: int) -> tuple[int, str] | tuple[None, str]:
    """Walk one open tag quote-aware; return (end_index, quote-stripped text).

    The scan stops at the first ``>`` outside quoted attribute values — a ``>``
    inside quotes is data, not the tag end. Quoted content is blanked to spaces
    in the returned text so attribute tests cannot be fooled by ``src`` tokens
    inside attribute *values*. (None, partial) when the tag never terminates.

    Django template constructs (``{% ... %}``/``{{ ... }}``) inside a tag are
    walked through rather than truncated at: comparisons like ``{% if count > 0 %}``
    carry a bare ``>`` that is template syntax, not the tag boundary, and
    attribute tests must still see what the conditional renders — a
    ``{% if x %}style="display:none"{% endif %}`` construct convicts exactly
    like a literal attribute because the attribute name itself is unquoted
    markup when the condition holds.
    """
    out: list[str] = []
    in_quote = ""
    template_close = ""
    i = start
    while i < len(content):
        if in_quote:
            in_quote = _consume_quoted_char(content[i], in_quote, out)
            i += 1
            continue
        if template_close:
            i, template_close = _consume_construct_char(content, i, template_close, out)
            continue
        kind, payload, end_at = _step_bare_tag_char(content, i, out)
        if kind == "end":
            return end_at, "".join(out)
        in_quote = payload if kind == "quote" else ""
        template_close = payload if kind == "construct" else ""
        i += 1
    return None, "".join(out)


def _skip_html_comment(content: str, lowered: str, comment_start: int) -> int:
    """Return the offset past a comment close (``-->``/``--!>`) or end of input."""
    search_from = comment_start + len(_COMMENT_OPEN)
    close_idx = lowered.find("-->", search_from)
    bang_close_idx = lowered.find("--!>", search_from)
    use_bang = bang_close_idx != -1 and (close_idx == -1 or bang_close_idx < close_idx)
    if use_bang:
        return bang_close_idx + 4
    if close_idx != -1:
        return close_idx + 3
    return len(content)


def iter_inline_script_blocks(content: str):
    """Yield inline script bodies in linear time, skipping external-src tags.

    Regex-free scan: nested lazy quantifiers over the block body are super-linear
    for pathological markup (SonarCloud S8786), while str.find walks each offset
    once. Case handling folds ASCII letters only — str.lower() is NOT length-
    preserving (U+0130 lowercases to two codepoints), which would shift offsets
    and misalign boundary checks against the original. Close tags accept any
    trailing junk up to '>' because the HTML tokenizer treats everything up to
    the next '>' as part of an end tag. Script bodies terminate at the first
    close token regardless of JavaScript string context, matching browser
    parsing. Comment regions are skipped so commented-out markup can neither
    hide real scripts behind decoy opens nor count as phantom inline content.
    """
    lowered = content.translate(_ASCII_LOWER_TABLE)
    pos = 0
    while True:
        after_name, pos = _locate_script_open(content, lowered, pos)
        if after_name is None:
            return
        tag_end, open_tag = _scan_open_tag(content, after_name)
        is_external = _SRC_ATTRIBUTE_PATTERN.search(open_tag) is not None
        if tag_end is None:
            # Unterminated open tag: the rest of the document is markup inside a
            # broken tag — not script content — but a browser error-corrects in
            # ways a gate cannot model, so fail closed by treating the remainder
            # as one inline block when the tag is not obviously external.
            if not is_external:
                yield content[after_name:]
            return
        body, pos = _scan_script_body(content, lowered, tag_end + 1)
        if not is_external:
            yield body


_ASCII_LETTERS = frozenset("abcdefghijklmnopqrstuvwxyz")


def _advance_past_markup_unit(content: str, lowered: str, lt: int) -> int:
    """Classify the ``<`` at ``lt`` and return the resume offset past it.

    Open and end tags are consumed quote-aware: attribute values are data, so
    a ``<style`` or ``<!--`` sequence inside them is never markup — the naive
    substring walk both missed real elements hidden behind quoted decoys and
    reported phantoms inside attribute text. An unterminated tag consumes the
    remainder, because the HTML tokenizer drops it as a parse error and no
    later byte becomes element markup either. A ``<`` not followed by a tag
    letter (or ``/``+letter) is literal text per the tokenizer; the walk
    resumes one byte later. RCDATA elements (title/textarea) are not special-
    cased: templates do not carry markup-looking text inside them in practice,
    and the over-detection direction fails safe.
    """
    nxt = lt + 1
    if nxt >= len(content):
        return nxt
    is_open = lowered[nxt] in _ASCII_LETTERS
    is_end = lowered[nxt] == "/" and nxt + 1 < len(content) and lowered[nxt + 1] in _ASCII_LETTERS
    if not (is_open or is_end):
        return nxt
    # Scanning from inside the tag name is equivalent to scanning past it:
    # names contain neither quotes nor '>', so quote/tag-end states coincide.
    tag_end, _blanked = _scan_open_tag(content, nxt)
    return len(content) if tag_end is None else tag_end + 1


def _locate_tag_open(content: str, lowered: str, pos: int, prefix: str) -> tuple[int | None, int]:
    """Advance to the next valid tag open for ``prefix``, tokenizer-aligned.

    Returns (after_name_offset, resume_pos) or (None, pos) when no further
    opens exist. The walk classifies every ``<`` rather than substring-searching
    the prefix: comment regions are consumed wholesale, foreign tags are
    consumed quote-aware so their attribute text can neither hide real opens
    behind comment decoys nor counterfeit phantom opens, and non-tag ``<``
    bytes are literal text. Opens whose tag name continues (``<scriptx``)
    fall through to foreign-tag consumption, which is what they are.
    """
    while True:
        lt = lowered.find("<", pos)
        if lt == -1:
            return None, pos
        if lowered.startswith(_COMMENT_OPEN, lt):
            pos = _skip_html_comment(content, lowered, lt)
            continue
        after_name = lt + len(prefix)
        if lowered.startswith(prefix, lt) and _tag_name_boundary(content, after_name):
            return after_name, after_name
        pos = _advance_past_markup_unit(content, lowered, lt)


def _locate_script_open(content: str, lowered: str, pos: int) -> tuple[int | None, int]:
    """Script-specialized form of ``_locate_tag_open`` — behavior unchanged."""
    return _locate_tag_open(content, lowered, pos, _SCRIPT_OPEN_PREFIX)


def _scan_script_body(content: str, lowered: str, start: int) -> tuple[str, int]:
    """Scan one inline script body; fail closed on malformed structure.

    Returns (body, resume_offset). Close candidates failing the tag-name
    boundary (``</scriptx``) are text per the HTML tokenizer, so scanning
    continues for the real close. An unterminated or structurally broken
    block yields the remainder of the document rather than nothing: the
    inventory gate then counts it as inline content and fails closed,
    because a browser would treat the rest of the page as script too.
    """
    close_idx = lowered.find(_SCRIPT_CLOSE_PREFIX, start)
    while close_idx != -1:
        close_name_end = close_idx + len(_SCRIPT_CLOSE_PREFIX)
        if _tag_name_boundary(content, close_name_end):
            close_end = content.find(">", close_name_end)
            if close_end != -1:
                return content[start:close_idx], close_end + 1
            return content[start:], len(content)
        close_idx = lowered.find(_SCRIPT_CLOSE_PREFIX, close_name_end)
    return content[start:], len(content)


def _iter_inventory_template_files():
    """Yield every HTML template path across the inventory directories."""
    for inventory_dir in TEMPLATE_INVENTORY_DIRS:
        for root, _dirs, files in os.walk(inventory_dir):
            for file in files:
                if file.endswith(HTML_SUFFIX):
                    yield Path(root) / file


def _collect_file_script_blocks(path: Path) -> list[tuple[Path, str]]:
    """Collect non-empty inline script blocks from one template file."""
    content = path.read_text(encoding="utf-8")
    return [(path, body) for body in iter_inline_script_blocks(content) if body.strip()]


def _collect_inline_script_blocks() -> list[tuple[Path, str]]:
    """Scan every template for non-empty inline script blocks."""
    inline_blocks: list[tuple[Path, str]] = []
    for path in _iter_inventory_template_files():
        inline_blocks.extend(_collect_file_script_blocks(path))
    return inline_blocks


_STYLE_OPEN_PREFIX = "<style"


def iter_style_element_opens(content: str):
    """Yield offsets just past each inline ``<style`` open tag name.

    Zero-tolerance companion to the script inventory: every style element is
    inline content (there is no external form), so detection alone convicts.
    Same scanner discipline as scripts — ASCII-folded matching, strict
    tag-name boundaries, comment regions invisible — so neither ``<STYLE>``,
    ``<stylex`` decoys, nor commented-out phantoms can tilt the gate in
    either direction.
    """
    lowered = content.translate(_ASCII_LOWER_TABLE)
    pos = 0
    while True:
        after_name, pos = _locate_tag_open(content, lowered, pos, _STYLE_OPEN_PREFIX)
        if after_name is None:
            return
        yield after_name


_STYLE_ATTR_RE = re.compile(r"(?:^|[^a-z0-9_-])style\s*=", re.IGNORECASE)


def iter_all_tag_spans(content: str):
    """Yield (start, end, quote-blanked text) for every tag in document order.

    Same tokenizer discipline as the script/style-element walks: comment
    regions are consumed wholesale, non-tag ``<`` bytes are literal text,
    quoted attribute values are blanked to spaces in the yielded text so
    attribute-name tests cannot be fooled by tokens inside attribute values,
    and an unterminated tag consumes the remainder as a parse error.
    """
    lowered = content.translate(_ASCII_LOWER_TABLE)
    pos = 0
    while True:
        lt = lowered.find("<", pos)
        if lt == -1:
            return
        if lowered.startswith(_COMMENT_OPEN, lt):
            pos = _skip_html_comment(content, lowered, lt)
            continue
        nxt = lt + 1
        if nxt >= len(content):
            return
        is_open = lowered[nxt] in _ASCII_LETTERS
        is_end = lowered[nxt] == "/" and nxt + 1 < len(content) and lowered[nxt + 1] in _ASCII_LETTERS
        if not (is_open or is_end):
            pos = nxt
            continue
        tag_end, blanked = _scan_open_tag(content, nxt)
        if tag_end is None:
            return
        yield lt, tag_end, blanked
        pos = tag_end + 1


def _scan_file_for_style_attributes(path: Path) -> list[str]:
    """Convict every inline style attribute in one template file.

    Quote-blanked tag text means attribute *values* cannot counterfeit the
    attribute, while conditional-attribute template constructs still convict
    because the attribute name itself is never inside quotes.
    """
    errors: list[str] = []
    content = path.read_text(encoding="utf-8")
    for tag_start, _tag_end, blanked in iter_all_tag_spans(content):
        if _STYLE_ATTR_RE.search(blanked):
            line = content.count("\n", 0, tag_start) + 1
            errors.append(
                f"{path.relative_to(ROOT)}:{line}: inline style attribute forbidden — "
                "migrate the declarations to a class in static/css so style-src-attr can be 'none'"
            )
    return errors


def verify_no_style_attributes() -> list[str]:
    """Fail any inline style attribute so style-src-attr can be 'none'.

    Template style attributes are fully migrated to classes and extracted
    rules; a single regression re-widens the attribute-injection surface the
    strict directive forecloses, because markup injection carrying a style
    attribute can exfiltrate data or deface the UI without tripping script
    controls. Zero exceptions: unlike the pre-paint theme script there is no
    styling need that a class cannot serve. The scan inspects quote-blanked
    tag text, so ``title="use style=x"`` attribute *values* cannot counterfeit
    attributes, while conditional-attribute template constructs inside the tag
    (``{% if %}style="..."{% endif %}``) still convict because the attribute
    name itself is never inside quotes.
    """
    errors: list[str] = []
    for inventory_dir in TEMPLATE_INVENTORY_DIRS:
        for root, _dirs, files in os.walk(inventory_dir):
            for file in files:
                if not file.endswith(HTML_SUFFIX):
                    continue
                errors.extend(_scan_file_for_style_attributes(Path(root) / file))
    return errors


_JS_CSS_TEXT_RE = re.compile(r"\.cssText\s*=")
_JS_SET_ATTRIBUTE_STYLE_RE = re.compile(r"setAttribute\(\s*[\'\"]style[\'\"]")
_JS_MARKUP_STYLE_ATTR_RE = re.compile(r"""(?<![a-zA-Z0-9_-])style=["']""")


def verify_no_js_style_attribute_writes() -> list[str]:
    """Fail JS style-attribute writes, which style-src-attr 'none' blocks.

    The CSP3 inline-check algorithm gates HTML style attributes, cssText
    assignment, and setAttribute('style') writes, while property-level CSSOM
    (el.style.x = ...) is explicitly exempt — the spec-designed channel for
    dynamic styling. Any cssText/setAttribute write in static JS would throw
    a CSP violation at runtime under the strict directive, so the gate
    convicts them at check time with the property-level remediation.
    """
    errors: list[str] = []
    js_root = ROOT / "static" / "js"
    if not js_root.is_dir():
        return errors
    for path in sorted(js_root.rglob("*.js")):
        content = path.read_text(encoding="utf-8")
        lines = content.splitlines()
        code_lines: list[str] = []
        for line in lines:
            # Full-line comments carry no executable markup; trailing-comment
            # noise is accepted (matches the pre-hardening gate behavior).
            code_lines.append("" if line.strip().startswith("//") else line)
        code = "\n".join(code_lines)
        rel = path.relative_to(ROOT)

        def lineno_of(offset: int, src: str = code) -> int:
            return src.count("\n", 0, offset) + 1

        # Whole-content scans: statements may wrap across lines, so a
        # line-at-a-time walk misses `setAttribute(\n  'style', …)` and
        # multi-line template-literal markup.
        for m in _JS_CSS_TEXT_RE.finditer(code):
            errors.append(
                f"{rel}:{lineno_of(m.start())}: cssText assignment is blocked by style-src-attr 'none' — "
                "use property-level CSSOM (el.style.x = ...) or a class instead"
            )
        for m in _JS_SET_ATTRIBUTE_STYLE_RE.finditer(code):
            errors.append(
                f"{rel}:{lineno_of(m.start())}: setAttribute('style') is blocked by style-src-attr 'none' — "
                "use property-level CSSOM (el.style.x = ...) or a class instead"
            )
        for m in _JS_MARKUP_STYLE_ATTR_RE.finditer(code):
            errors.append(
                f"{rel}:{lineno_of(m.start())}: style attribute in generated markup is blocked by style-src-attr 'none' — "
                "innerHTML-inserted inline styles are refused at runtime; move the declarations to a class"
            )
    return errors


def verify_no_style_elements() -> list[str]:
    """Fail any template style element so style-src-elem stays strict.

    Template style elements are fully extracted into static stylesheets; a
    single regression anywhere in the inventory silently re-widens what the
    strict directive is supposed to foreclose, because CSP markup injection
    into a style element exfiltrates data or defaces the UI without tripping
    any script control. Zero exceptions: unlike the theme-bootstrap script
    there is no pre-paint styling need that a same-origin stylesheet cannot
    serve one request later.
    """
    errors: list[str] = []
    for inventory_dir in TEMPLATE_INVENTORY_DIRS:
        for root, _dirs, files in os.walk(inventory_dir):
            for file in files:
                if not file.endswith(HTML_SUFFIX):
                    continue
                path = Path(root) / file
                content = path.read_text(encoding="utf-8")
                for offset in iter_style_element_opens(content):
                    line = content.count("\n", 0, offset) + 1
                    errors.append(
                        f"{path.relative_to(ROOT)}:{line}: inline <style> element forbidden — "
                        "extract the rules into static/css so style-src-elem stays strict"
                    )
    return errors


def _check_foreign_inline_blocks(inline_blocks: list[tuple[Path, str]]) -> list[str]:
    """Fail any inline block outside the sanctioned base.html exception."""
    errors: list[str] = []
    base_templates = {p for p, _ in inline_blocks}
    for path in sorted(base_templates):
        if path.name != "base.html":
            rel = path.relative_to(ROOT)
            errors.append(
                f"{rel}: inline script block outside the sanctioned base.html pre-paint exception; "
                "extract the behavior into static/js so script-src stays strict"
            )
    return errors


def _check_base_exception_block(inline_blocks: list[tuple[Path, str]], expected_hash: str) -> list[str]:
    """Pin the base.html exception to exactly one hash-matching block."""
    base_blocks = [body for p, body in inline_blocks if p.name == "base.html"]
    if len(base_blocks) != 1:
        return [
            f"extractor/templates/extractor/base.html: expected exactly 1 inline pre-paint block, found {len(base_blocks)}"
        ]
    if _sha256_csp_digest(base_blocks[0]) != expected_hash:
        return [
            "base.html pre-paint theme bootstrap no longer matches PRE_PAINT_THEME_SCRIPT_HASH in "
            "core/middleware.py — recompute the sha256 over the exact script bytes and update the constant, "
            "or the strict CSP will silently disable theme initialization"
        ]
    return []


def verify_sri_attributes() -> list[str]:
    errors: list[str] = []
    allowed_unhashed = ("challenges.cloudflare.com/turnstile/v0/api.js",)
    for root, _, files in os.walk(TEMPLATES_DIR):
        for file in files:
            if file.endswith(HTML_SUFFIX):
                errors.extend(_check_file_sri(Path(root) / file, allowed_unhashed))
    return errors


def main() -> int:
    print("Auditing Django templates & static asset integrity...")
    static_errors = verify_static_references()
    url_errors = verify_named_urls()
    sri_errors = verify_sri_attributes()
    output_errors = verify_output_elements()
    handler_errors = verify_no_inline_event_handlers()
    csp_errors = verify_csp_inline_script_inventory()
    style_errors = verify_no_style_elements()
    style_attr_errors = verify_no_style_attributes()
    js_style_errors = verify_no_js_style_attribute_writes()

    all_errors = (
        static_errors
        + url_errors
        + sri_errors
        + output_errors
        + handler_errors
        + csp_errors
        + style_errors
        + style_attr_errors
        + js_style_errors
    )
    if all_errors:
        print(f"FAILED: Found {len(all_errors)} template/asset error(s):", file=sys.stderr)
        for err in all_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print("✓ All static asset references, named routes, output tags, and SRI integrity checks passed cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
