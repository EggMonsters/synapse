"""Streaming UTF-8 chunk decoder and line splitter."""

from __future__ import annotations

import codecs


class ChunkLineDecoder:
    """Incrementally decodes UTF-8 byte chunks into 1-based numbered lines."""

    def __init__(self) -> None:
        self._utf8 = codecs.getincrementaldecoder("utf-8")("strict")
        self._chars: list[str] = []
        self._pending_cr = False
        self._line_no = 0
        self._finished = False

    def _consume_text(self, text: str) -> list[tuple[int, str]]:
        emitted: list[tuple[int, str]] = []
        for ch in text:
            if self._pending_cr:
                self._pending_cr = False
                if ch == "\n":
                    continue
            if ch == "\r":
                self._line_no += 1
                emitted.append((self._line_no, "".join(self._chars)))
                self._chars.clear()
                self._pending_cr = True
            elif ch == "\n":
                self._line_no += 1
                emitted.append((self._line_no, "".join(self._chars)))
                self._chars.clear()
            else:
                self._chars.append(ch)
        return emitted

    def feed(self, chunk: bytes) -> list[tuple[int, str]]:
        if self._finished:
            raise RuntimeError("decoder has already finished")
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise TypeError("chunk must be bytes-like")
        raw = bytes(chunk)
        if not raw:
            return []
        text = self._utf8.decode(raw, final=False)
        if not text:
            return []
        return self._consume_text(text)

    def finish(self) -> list[tuple[int, str]]:
        if self._finished:
            return []
        self._finished = True
        tail_text = self._utf8.decode(b"", final=True)
        emitted = self._consume_text(tail_text) if tail_text else []
        self._pending_cr = False
        if self._chars:
            self._line_no += 1
            emitted.append((self._line_no, "".join(self._chars)))
            self._chars.clear()
        return emitted
