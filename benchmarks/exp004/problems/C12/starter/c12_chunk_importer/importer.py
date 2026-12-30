"""High-level chunked text importer."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from .decoder import ChunkLineDecoder


@dataclass(frozen=True)
class ImportedLine:
    """Single imported line with its 1-based physical line number."""

    line_no: int
    text: str


class TextImporter:
    """Imports UTF-8 text from byte chunks into structured line records."""

    def __init__(self, skip_blank: bool = False) -> None:
        self._skip_blank = bool(skip_blank)

    def import_chunks(self, chunks: Iterable[bytes]) -> list[ImportedLine]:
        decoder = ChunkLineDecoder()
        raw_lines: list[tuple[int, str]] = []
        for chunk in chunks:
            raw_lines.extend(decoder.feed(chunk))
        raw_lines.extend(decoder.finish())

        if self._skip_blank:
            kept = [text for _, text in raw_lines if text.strip()]
            return [ImportedLine(line_no=idx, text=text) for idx, text in enumerate(kept, start=1)]
        return [ImportedLine(line_no=line_no, text=text) for line_no, text in raw_lines]

    def import_bytes(self, data: bytes, chunk_size: int = 4096) -> list[ImportedLine]:
        if not isinstance(chunk_size, int) or isinstance(chunk_size, bool):
            raise TypeError("chunk_size must be an integer")
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("data must be bytes-like")
        raw = bytes(data)
        chunks = [raw[i : i + chunk_size] for i in range(0, len(raw), chunk_size)]
        return self.import_chunks(chunks)
