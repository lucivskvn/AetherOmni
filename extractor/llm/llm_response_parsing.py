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

"""LLM refinement-response parsing: YAML metadata blocks and balanced
Q&A JSON object extraction/repair.

Pure string-parsing helpers extracted from ``llm_gateway``; that module
re-exports them so ``extractor.llm.llm_gateway.X`` imports and patch targets
keep working.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from extractor.json_security import loads_json_within_budget

logger = logging.getLogger(__name__)


def _parse_yaml_block(refined_text: str) -> tuple[str, str]:
    yaml_block = ""
    # Case 1: YAML block wrapped inside standard markdown code block fences (e.g. ```yaml ... ```)
    code_block_match = re.match(r"^```(?:yaml)?[ \t]*\n(.*?)\n```", refined_text, re.DOTALL | re.IGNORECASE)
    if code_block_match:
        yaml_content = code_block_match.group(1).strip()
        # Clean any inner ---\n...\n--- if present in code block
        if yaml_content.startswith("---"):
            yaml_content = re.sub(r"^---+[ \t]*\n(.*)\n---+", r"\1", yaml_content, flags=re.DOTALL)
        yaml_block = yaml_content
        refined_text = refined_text[code_block_match.end() :].lstrip("\n")
    else:
        # Case 2: Standard YAML frontmatter block starting and ending with ---
        yaml_match = re.search(
            r"^---+[ \t]*\n(?P<yaml>.*?)---+[ \t]*(?:\n|$)",
            refined_text,
            re.MULTILINE | re.DOTALL,
        )
        if yaml_match:
            yaml_block = yaml_match.group("yaml").strip()
            refined_text = refined_text[yaml_match.end() :]
        else:
            # Case 3: YAML block starting directly with key-value pairs at beginning and ending with ---
            direct_match = re.search(
                r"^(?P<yaml>(?:\w+[ \t]*:[^\n]*\n)+)---+[ \t]*(?:\n|$)",
                refined_text,
                re.MULTILINE,
            )
            if direct_match:
                yaml_block = direct_match.group("yaml").strip()
                refined_text = refined_text[direct_match.end() :]
            else:
                # Case 4: Standard search fallback
                yaml_match = re.search(
                    r"^---+[ \t]*\n(?P<yaml>.*?)---+",
                    refined_text,
                    re.MULTILINE | re.DOTALL,
                )
                if yaml_match:
                    yaml_block = yaml_match.group("yaml").strip()
                    refined_text = refined_text[yaml_match.end() :].lstrip("\n")
    return yaml_block, refined_text


def _is_valid_qa_item(item: Any) -> bool:
    """Value types are part of the shape: key presence alone admits nested
    objects or arrays whose downstream rendering would contaminate SFT
    training rows or break serialization in export paths."""
    return isinstance(item, dict) and isinstance(item.get("question"), str) and isinstance(item.get("answer"), str)


def _extract_balanced_qa_objects(raw: str) -> list[Any]:
    """Extract complete JSON objects without regex backtracking on malformed LLM output."""
    items: list[Any] = []
    start = 0
    while start < len(raw):
        candidate, start = _next_balanced_json_object(raw, start)
        if candidate is None:
            continue
        try:
            item = loads_json_within_budget(candidate)
            if _is_valid_qa_item(item):
                items.append(item)
        except json.JSONDecodeError:
            continue
    return items


def _next_balanced_json_object(raw: str, start: int) -> tuple[str | None, int]:
    """Return the next quote-aware, brace-balanced JSON object and scan position."""
    start = raw.find("{", start)
    if start < 0:
        return None, len(raw)
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(raw)):
        char = raw[index]
        if in_string:
            in_string, escaped = _advance_json_string_state(char, escaped)
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth:
                continue
            return raw[start : index + 1], index + 1
    return None, len(raw)


def _advance_json_string_state(char: str, escaped: bool) -> tuple[bool, bool]:
    """Return quote scanner state after a character within a JSON string."""
    if escaped:
        return True, False
    if char == "\\":
        return True, True
    return char != '"', False


def _filter_valid_qa_items(items: list[Any]) -> list[Any]:
    """Keep only well-formed Q&A objects.

    The balanced-extraction fallback has always enforced this shape; the
    direct-parse and repair paths must apply the same filter — a syntactically
    valid JSON list of wrong-shaped elements (model schema drift, or an array
    injected by document content) must never reach qa_dataset and contaminate
    SFT training exports.
    """
    return [item for item in items if _is_valid_qa_item(item)]


def _repair_and_parse_qa_json(raw_json_str: str) -> list[Any]:
    raw = raw_json_str.strip()
    if not raw:
        return []
    try:
        parsed = loads_json_within_budget(raw)
        return _filter_valid_qa_items(parsed) if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        logger.debug("[Refinement Pass 2] Direct Q&A JSON parse failed; attempting repair.")

    if raw.startswith("[") and not raw.endswith("]"):
        try:
            parsed = loads_json_within_budget(raw + "]")
            if isinstance(parsed, list):
                return _filter_valid_qa_items(parsed)
        except json.JSONDecodeError:
            logger.debug("[Refinement Pass 2] Repaired Q&A JSON parse failed; extracting complete objects.")

    return _extract_balanced_qa_objects(raw)


def parse_refinement_output(full_output: str | None) -> tuple[str, str, list[Any]]:
    """Parse Stage 2 LLM output into (refined_text, yaml_block, qa_list).

    Guards against None output which can occur when all model fallbacks are
    exhausted or when the LLM returns a safety-blocked empty response.
    Also handles common LLM formatting variations for the YAML front-matter block.
    """
    if not full_output:
        logger.warning("[Refinement Pass 2] LLM returned empty/None response. Returning empty parsed result.")
        return "", "", []

    refined_text = full_output.strip()
    yaml_block, refined_text = _parse_yaml_block(refined_text)

    qa_list = []
    # Find JSON Q&A block — case-insensitive fence tag, non-greedy body so a
    # greedy match cannot span multiple fenced blocks, and a backreference so
    # the closing fence must match the opening fence length.
    json_match = re.search(r"(`{3,4})json[ \t]*\r?\n(.*?)\r?\n\1", refined_text, re.DOTALL | re.IGNORECASE)
    if json_match:
        qa_list = _repair_and_parse_qa_json(json_match.group(2))
        # Markdown has no comment syntax: every `#`-led line is a heading the
        # refinement prompt explicitly requests, so none may be stripped here.
        refined_text = refined_text[: json_match.start()].rstrip()

    # Clean any trailing or leading stray backticks, spaces, or lines from markdown split/model boundaries
    refined_text = refined_text.strip().lstrip("` \n\r").rstrip("` \n\r").strip()

    return refined_text, yaml_block.strip(), qa_list
