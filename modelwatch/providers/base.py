"""Shared parsing, hashing, and adapter interface helpers for provider collectors."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Protocol

import httpx

from modelwatch.providers.schemas import (
    CanonicalModelRecord,
    ProviderDocsMeta,
    ProviderName,
    SourceKind,
)

USER_AGENT = "ModelWatch/0.1 (+https://github.com/TartarusCode/ModelWatch)"

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_BACKTICK_RE = re.compile(r"`([^`]+)`")
_WS_RE = re.compile(r"\s+")
_PRICE_RE = re.compile(r"\$\s*([0-9]+(?:\.[0-9]+)?)")
_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})(?=$|\D)")
_NATURAL_DATE_RE = re.compile(
    r"\b("
    r"Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|"
    r"Nov(?:ember)?|Dec(?:ember)?"
    r")\.?\s+(\d{1,2}),?\s+(\d{4})\b",
    re.IGNORECASE,
)
_MONTH_MAP = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_THRESHOLD_TOKENS_RE = re.compile(r"(\d[\d,]*)\s*(k|m)?\s*tokens?", re.IGNORECASE)
_TABLE_SEP_RE = re.compile(r"^:?-{2,}:?$")


@dataclass(frozen=True)
class MarkdownTable:
    heading: str
    subheading: str
    headers: list[str]
    rows: list[list[str]]


@dataclass(frozen=True)
class ProviderFetchResult:
    provider: ProviderName
    parser_version: str
    fetched_at: datetime
    records: list[CanonicalModelRecord] = field(default_factory=list)
    docs: list[ProviderDocsMeta] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    skipped_sources: list[str] = field(default_factory=list)
    source_kinds: list[SourceKind] = field(default_factory=list)
    schema_checksum: str = ""
    expected_schema_checksum: str = ""


class ProviderAdapter(Protocol):
    name: ProviderName
    tier: int
    parser_version: str

    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        api_key: str | None = None,
        now: datetime | None = None,
    ) -> ProviderFetchResult: ...


def content_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_table_header(cell: str) -> str:
    cleaned = strip_markdown_links(cell)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = cleaned.replace("*", "").replace("`", "")
    return _WS_RE.sub(" ", cleaned).strip().lower()


def schema_checksum_from_headers(header_rows: list[list[str]]) -> str:
    """Stable hash of normalized table-header signatures for parser drift detection."""
    normalized = [
        "|".join(normalize_table_header(cell) for cell in row)
        for row in sorted(
            header_rows,
            key=lambda r: [normalize_table_header(c) for c in r],
        )
    ]
    return hashlib.sha256("\n".join(normalized).encode("utf-8")).hexdigest()[:16]


def strip_markdown_links(text: str) -> str:
    cleaned = _MD_LINK_RE.sub(r"\1", text)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    return _WS_RE.sub(" ", cleaned).strip()


def extract_backtick_ids(text: str) -> list[str]:
    return [match.strip() for match in _BACKTICK_RE.findall(text) if match.strip()]


def _split_pipe_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_separator_row(cells: list[str]) -> bool:
    return bool(cells) and all(
        _TABLE_SEP_RE.match(cell.strip()) for cell in cells if cell.strip()
    )


def parse_markdown_tables(markdown: str) -> list[MarkdownTable]:
    """Extract GFM pipe tables along with their enclosing ``##``/``###`` headings."""
    tables: list[MarkdownTable] = []
    heading = ""
    subheading = ""
    lines = markdown.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        stripped = line.strip()
        if stripped.startswith("## "):
            heading = strip_markdown_links(stripped[3:])
            subheading = ""
            idx += 1
            continue
        if stripped.startswith("### "):
            subheading = strip_markdown_links(stripped[4:])
            idx += 1
            continue
        if stripped.startswith("#### "):
            subheading = strip_markdown_links(stripped[5:])
            idx += 1
            continue
        if stripped.startswith("|") and idx + 1 < len(lines):
            next_stripped = lines[idx + 1].strip()
            if next_stripped.startswith("|"):
                headers = _split_pipe_row(stripped)
                sep_cells = _split_pipe_row(next_stripped)
                if _is_separator_row(sep_cells) and len(headers) >= 2:
                    idx += 2
                    rows: list[list[str]] = []
                    while idx < len(lines):
                        row_line = lines[idx].strip()
                        if not row_line.startswith("|"):
                            break
                        cells = _split_pipe_row(row_line)
                        if any(cells):
                            rows.append(cells)
                        idx += 1
                    tables.append(
                        MarkdownTable(
                            heading=heading,
                            subheading=subheading,
                            headers=headers,
                            rows=rows,
                        ),
                    )
                    continue
        idx += 1
    return tables


class _HtmlTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._in_table = 0
        self._in_row = False
        self._in_cell = False
        self._current_table: list[list[str]] = []
        self._current_row: list[str] = []
        self._current_cell: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._in_table += 1
            if self._in_table == 1:
                self._current_table = []
        elif self._in_table == 1 and tag == "tr":
            self._in_row = True
            self._current_row = []
        elif self._in_row and tag in ("th", "td"):
            self._in_cell = True
            self._current_cell = []

    def handle_endtag(self, tag: str) -> None:
        if self._in_cell and tag in ("th", "td"):
            self._in_cell = False
            text = _WS_RE.sub(" ", "".join(self._current_cell)).strip()
            self._current_row.append(text)
        elif self._in_row and tag == "tr":
            self._in_row = False
            if any(self._current_row):
                self._current_table.append(self._current_row)
        elif tag == "table" and self._in_table > 0:
            self._in_table -= 1
            if self._in_table == 0 and self._current_table:
                self.tables.append(self._current_table)

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._current_cell.append(data)


def parse_html_tables(html: str) -> list[list[list[str]]]:
    """Extract top-level HTML tables as ``list[rows[cells]]`` using stdlib only."""
    parser = _HtmlTableParser()
    parser.feed(html)
    parser.close()
    return parser.tables


def format_decimal_6(value: Decimal) -> str:
    return f"{value:.6f}"


def parse_usd_per_million(raw: str | None) -> str | None:
    """Parse a USD/1M rate like ``'$3.00'``, ``'$2 / MTok'``, or ``'Free'``."""
    if raw is None:
        return None
    cleaned = strip_markdown_links(raw)
    if not cleaned or cleaned in {"-", "—", "N/A", "n/a"}:
        return None
    lower = cleaned.lower()
    if "not available" in lower:
        return None
    if lower in {"free", "free of charge"}:
        return "0.000000"
    match = _PRICE_RE.search(cleaned)
    if match is None:
        return None
    try:
        dec = Decimal(match.group(1))
    except InvalidOperation:
        return None
    if not dec.is_finite() or dec < 0:
        return None
    return format_decimal_6(dec)


def parse_threshold_tokens(raw: str) -> int | None:
    """Parse a prompt-token threshold such as ``'200k tokens'`` or ``'100,000'``."""
    match = _THRESHOLD_TOKENS_RE.search(raw)
    if match is None:
        return None
    number_str = match.group(1).replace(",", "")
    unit = (match.group(2) or "").lower()
    try:
        base = Decimal(number_str)
    except InvalidOperation:
        return None
    multiplier = 1
    if unit == "k":
        multiplier = 1_000
    elif unit == "m":
        multiplier = 1_000_000
    return int(base * multiplier)


def parse_date_string(raw: str | None) -> str | None:
    """Normalize an ISO or English month-day-year date into ``YYYY-MM-DD``."""
    if raw is None:
        return None
    cleaned = strip_markdown_links(raw).replace("*", "").strip()
    if not cleaned:
        return None
    lower = cleaned.lower()
    if lower in {"n/a", "none", "tbd", "to be announced"}:
        return None
    if "not sooner than" in lower:
        return None
    iso_match = _ISO_DATE_RE.search(cleaned)
    if iso_match is not None:
        return iso_match.group(1)
    nat_match = _NATURAL_DATE_RE.search(cleaned)
    if nat_match is None:
        return None
    month_key = nat_match.group(1).lower()[:3]
    month = _MONTH_MAP.get(month_key)
    if month is None:
        return None
    day = int(nat_match.group(2))
    year = int(nat_match.group(3))
    try:
        dt = datetime(year, month, day)
    except ValueError:
        return None
    return dt.strftime("%Y-%m-%d")
