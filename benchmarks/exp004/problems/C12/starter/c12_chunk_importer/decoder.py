"""Streaming UTF-8 chunk decoder and line splitter."""

from __future__ import annotations


class ChunkLineDecoder:
    """Decodes incoming byte chunks into numbered lines."""

    def __init__(self) -> None:
        self._buffer = ""
        self._line_no = 0
        self._finished = False

    def feed(self, chunk: bytes) -> list[tuple[int, str]]:
        if self._finished:
            raise RuntimeError("decoder has already finished")
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise TypeError("chunk must be bytes-like")
        raw = bytes(chunk)
        if not raw:
            return []

        self._buffer += raw.decode("utf-8", errors="replace")
        emitted: list[tuple[int, str]] = []
        while True:
            split_idx = -1
            sep_len = 0
            for idx, ch in enumerate(self._buffer):
                if ch == "\r":
                    if idx + 1 < len(self._buffer) and self._buffer[idx + 1] == "\n":
                        split_idx, sep_len = idx, 2
                    else:
                        split_idx, sep_len = idx, 1
                    break
                if ch == "\n":
                    split_idx, sep_len = idx, 1
                    break
            if split_idx == -1:
                break
            self._line_no += 1
            emitted.append((self._line_no, self._buffer[:split_idx]))
            self._buffer = self._buffer[split_idx + sep_len :]
        return emitted

    def finish(self) -> list[tuple[int, str]]:
        if self._finished:
            return []
        self._finished = True
        if self._buffer:
            self._line_no += 1
            line = self._buffer
            self._buffer = ""
            return [(self._line_no, line)]
        return []
