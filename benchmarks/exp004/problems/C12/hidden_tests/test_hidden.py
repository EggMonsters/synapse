import unittest

from c12_chunk_importer import ChunkLineDecoder, ImportedLine, TextImporter


class TestHiddenChunkImporter(unittest.TestCase):
    def test_byte_by_byte_matches_whole_packet_with_mixed_utf8_and_endings(self) -> None:
        text = "标题：数据导入\r\n第二行 😀\n\r\n末行无换行中文"
        raw = text.encode("utf-8")
        importer = TextImporter()
        expected = importer.import_bytes(raw, chunk_size=len(raw))
        byte_by_byte = importer.import_bytes(raw, chunk_size=1)
        self.assertEqual(byte_by_byte, expected)
        self.assertEqual(
            byte_by_byte,
            [
                ImportedLine(1, "标题：数据导入"),
                ImportedLine(2, "第二行 😀"),
                ImportedLine(3, ""),
                ImportedLine(4, "末行无换行中文"),
            ],
        )

    def test_cross_chunk_crlf_with_interleaved_empty_chunks(self) -> None:
        importer = TextImporter()
        chunks = [b"row1\r", b"", b"", b"\nrow2\r", b"", b"\n", b""]
        self.assertEqual(
            importer.import_chunks(chunks),
            [ImportedLine(1, "row1"), ImportedLine(2, "row2")],
        )

    def test_genuine_blank_lines_and_skip_blank_physical_numbers(self) -> None:
        raw = "甲\r\n\r\n乙\n\n丙".encode("utf-8")
        keep_all = TextImporter(skip_blank=False).import_bytes(raw, chunk_size=1)
        self.assertEqual(
            keep_all,
            [
                ImportedLine(1, "甲"),
                ImportedLine(2, ""),
                ImportedLine(3, "乙"),
                ImportedLine(4, ""),
                ImportedLine(5, "丙"),
            ],
        )
        skip = TextImporter(skip_blank=True).import_bytes(raw, chunk_size=1)
        self.assertEqual(
            skip,
            [
                ImportedLine(1, "甲"),
                ImportedLine(3, "乙"),
                ImportedLine(5, "丙"),
            ],
        )

    def test_invalid_utf8_raises_unicode_decode_error(self) -> None:
        importer = TextImporter()
        with self.assertRaises(UnicodeDecodeError):
            importer.import_chunks([b"valid\n", b"\xff\xfe\n"])
        with self.assertRaises(UnicodeDecodeError):
            importer.import_bytes(b"ok\xe4\x28\n", chunk_size=2)

    def test_truncated_multibyte_utf8_at_eof_raises(self) -> None:
        truncated = "中文尾行".encode("utf-8")[:-1]
        importer = TextImporter()
        with self.assertRaises(UnicodeDecodeError):
            importer.import_bytes(truncated, chunk_size=2)

    def test_empty_input_produces_no_records(self) -> None:
        importer = TextImporter()
        self.assertEqual(importer.import_bytes(b""), [])
        self.assertEqual(importer.import_chunks([]), [])
        self.assertEqual(importer.import_chunks([b"", b""]), [])

    def test_bare_cr_and_consecutive_cr_crlf_boundaries(self) -> None:
        importer = TextImporter()
        self.assertEqual(
            importer.import_chunks([b"a\r", b"b\r", b"\r", b"\nc"]),
            [
                ImportedLine(1, "a"),
                ImportedLine(2, "b"),
                ImportedLine(3, ""),
                ImportedLine(4, "c"),
            ],
        )

    def test_decoder_lifecycle_and_validation(self) -> None:
        decoder = ChunkLineDecoder()
        self.assertEqual(decoder.feed("你好".encode("utf-8")[:2]), [])
        self.assertEqual(decoder.feed("你好".encode("utf-8")[2:]), [])
        self.assertEqual(decoder.finish(), [(1, "你好")])
        self.assertEqual(decoder.finish(), [])
        with self.assertRaises(RuntimeError):
            decoder.feed(b"more")
        with self.assertRaises(ValueError):
            TextImporter().import_bytes(b"abc", chunk_size=0)


if __name__ == "__main__":
    unittest.main()
