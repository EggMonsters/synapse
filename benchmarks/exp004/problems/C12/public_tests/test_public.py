import unittest

from c12_chunk_importer import ImportedLine, TextImporter


class TestPublicChunkImporter(unittest.TestCase):
    def test_basic_multiline_with_and_without_trailing_newline(self) -> None:
        importer = TextImporter()
        self.assertEqual(
            importer.import_bytes(b"alpha\nbeta\n"),
            [ImportedLine(1, "alpha"), ImportedLine(2, "beta")],
        )
        self.assertEqual(
            importer.import_bytes(b"alpha\nbeta"),
            [ImportedLine(1, "alpha"), ImportedLine(2, "beta")],
        )

    def test_chinese_utf8_split_across_chunks(self) -> None:
        payload = "第一行中文\n第二行测试".encode("utf-8")
        importer = TextImporter()
        whole = importer.import_bytes(payload, chunk_size=len(payload))
        chunked = importer.import_bytes(payload, chunk_size=2)
        self.assertEqual(chunked, whole)
        self.assertEqual(
            chunked,
            [ImportedLine(1, "第一行中文"), ImportedLine(2, "第二行测试")],
        )

    def test_cross_chunk_crlf_does_not_create_extra_blank_line(self) -> None:
        importer = TextImporter()
        result = importer.import_chunks([b"first\r", b"\nsecond\r", b"\n"])
        self.assertEqual(
            result,
            [ImportedLine(1, "first"), ImportedLine(2, "second")],
        )

    def test_skip_blank_preserves_physical_line_numbers(self) -> None:
        importer = TextImporter(skip_blank=True)
        result = importer.import_bytes(b"head\n\n  \ntail")
        self.assertEqual(
            result,
            [ImportedLine(1, "head"), ImportedLine(4, "tail")],
        )


if __name__ == "__main__":
    unittest.main()
