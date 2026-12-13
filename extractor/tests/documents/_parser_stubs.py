"""``sys.modules`` stubs for the optional ``parsers`` extra.

``openpyxl``/``fitz``/``pypdf`` ship only in the ``parsers`` extra, which is
installed in no test environment. These stubs let ``file_ingest``'s optional
local-parser paths be exercised for iteration, budget, and fallback logic
without the real libraries — mirroring ``tests/scripts/_pulumi_stubs.py``.
"""

from __future__ import annotations

import sys
import types
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast


class StubWorksheet:
    """Minimal openpyxl worksheet: ``iter_rows(values_only=True)`` yields row tuples."""

    def __init__(self, rows: list[tuple]):
        self._rows = rows

    def iter_rows(self, values_only: bool = True) -> Iterator[tuple]:
        return iter(self._rows)


class StubWorkbook:
    """Minimal openpyxl workbook returned by ``load_workbook``."""

    def __init__(self, sheets: dict[str, list[tuple]]):
        self.sheetnames = list(sheets)
        self._sheets = {name: StubWorksheet(rows) for name, rows in sheets.items()}
        self.closed = False

    def __getitem__(self, name: str) -> StubWorksheet:
        return self._sheets[name]

    def close(self) -> None:
        self.closed = True


def make_openpyxl_module(sheets: dict[str, list[tuple]]) -> types.ModuleType:
    """Build a fake ``openpyxl`` module whose ``load_workbook`` returns ``sheets``."""
    module = types.ModuleType("openpyxl")
    workbook = StubWorkbook(sheets)
    cast(Any, module).load_workbook = lambda *args, **kwargs: workbook
    return module


class StubPdfPage:
    """Minimal fitz page: ``get_text("text")`` returns the page's text."""

    def __init__(self, text: str):
        self._text = text

    def get_text(self, _kind: str = "text") -> str:
        return self._text


class StubFitxDocument:
    """Minimal fitz document: sized sequence of pages plus ``close``."""

    def __init__(self, pages: list[str]):
        self._pages = [StubPdfPage(text) for text in pages]
        self.closed = False

    def __len__(self) -> int:
        return len(self._pages)

    def __getitem__(self, index: int) -> StubPdfPage:
        return self._pages[index]

    def close(self) -> None:
        self.closed = True


def make_fitz_module(pages: list[str] | Exception) -> types.ModuleType:
    """Build a fake ``fitz`` module; ``pages`` may be an exception to raise on open."""
    module = types.ModuleType("fitz")

    def _open(_path: str):
        if isinstance(pages, Exception):
            raise pages
        return StubFitxDocument(pages)

    cast(Any, module).open = _open
    return module


class StubPypdfPage:
    """Minimal pypdf page: ``extract_text`` returns the page's text (or None)."""

    def __init__(self, text: str | None):
        self._text = text

    def extract_text(self) -> str | None:
        return self._text


class StubPypdfReader:
    """Minimal pypdf reader: ``pages`` sequence with ``extract_text`` per page."""

    def __init__(self, pages: list[str | None]):
        self.pages = [StubPypdfPage(text) for text in pages]


def make_pypdf_module(pages: list[str | None] | Exception) -> types.ModuleType:
    """Build a fake ``pypdf`` module; ``pages`` may be an exception to raise on read."""
    module = types.ModuleType("pypdf")

    def _reader(_path: str):
        if isinstance(pages, Exception):
            raise pages
        return StubPypdfReader(pages)

    cast(Any, module).PdfReader = _reader
    return module


@contextmanager
def parser_stubs(
    *,
    openpyxl: types.ModuleType | None = None,
    fitz: types.ModuleType | None = None,
    pypdf: types.ModuleType | None = None,
) -> Iterator[None]:
    """Install parser stubs into ``sys.modules`` for the duration of the block.

    Only the provided modules are stubbed; absent arguments leave the real
    import behavior (ImportError in this environment) untouched.
    """
    installed: dict[str, types.ModuleType | None] = {}
    for name, module in (("openpyxl", openpyxl), ("fitz", fitz), ("pypdf", pypdf)):
        if module is not None:
            installed[name] = sys.modules.get(name)
            sys.modules[name] = module
    try:
        yield
    finally:
        for name, previous in installed.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
