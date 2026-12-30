"""Hidden verification tests for c16_summary_cli."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path

from c16_summary_cli.cli import main
from c16_summary_cli.formatter import render_summary, summarize_text
from c16_summary_cli.parser import InputValidationError, parse_records


class TestHiddenSummaryCLI(unittest.TestCase):
    def test_identical_output_and_single_trailing_newline_across_sources(self) -> None:
        sample = "饮品,18\n书籍,42\n饮品,12\n"
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "items.txt"
            path.write_text(sample, encoding="utf-8")

            out_pipe, err_pipe = io.StringIO(), io.StringIO()
            rc_pipe = main([], stdin=io.StringIO(sample), stdout=out_pipe, stderr=err_pipe)

            out_dash, err_dash = io.StringIO(), io.StringIO()
            rc_dash = main(["--file", "-"], stdin=io.StringIO(sample), stdout=out_dash, stderr=err_dash)

            out_file, err_file = io.StringIO(), io.StringIO()
            rc_file = main(["--file", str(path)], stdin=io.StringIO(""), stdout=out_file, stderr=err_file)

        self.assertEqual((rc_pipe, rc_dash, rc_file), (0, 0, 0))
        self.assertEqual((err_pipe.getvalue(), err_dash.getvalue(), err_file.getvalue()), ("", "", ""))
        self.assertEqual(out_pipe.getvalue(), out_file.getvalue())
        self.assertEqual(out_dash.getvalue(), out_file.getvalue())
        self.assertTrue(out_file.getvalue().endswith("\n"))
        self.assertFalse(out_file.getvalue().endswith("\n\n"))

    def test_chinese_characters_not_escaped(self) -> None:
        sample = "餐饮,30\n交通,15\n"
        out, err = io.StringIO(), io.StringIO()
        rc = main([], stdin=io.StringIO(sample), stdout=out, stderr=err)
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("餐饮", text)
        self.assertIn("交通", text)
        self.assertNotIn("\\u", text)
        self.assertEqual(
            json.loads(text),
            {"by_category": {"交通": 15, "餐饮": 30}, "total_amount": 45, "total_count": 2},
        )

    def test_empty_and_whitespace_only_input_valid(self) -> None:
        expected_obj = {"by_category": {}, "total_amount": 0, "total_count": 0}
        with tempfile.TemporaryDirectory() as tmpdir:
            empty_file = Path(tmpdir) / "empty.txt"
            empty_file.write_text("", encoding="utf-8")

            ws_file = Path(tmpdir) / "ws.txt"
            ws_file.write_text("   \r\n\t\n  ", encoding="utf-8")

            for argv, stdin_text in [
                ([], ""),
                ([], "  \r\n\n"),
                (["--file", str(empty_file)], ""),
                (["--file", str(ws_file)], ""),
            ]:
                out, err = io.StringIO(), io.StringIO()
                rc = main(argv, stdin=io.StringIO(stdin_text), stdout=out, stderr=err)
                self.assertEqual(rc, 0)
                self.assertEqual(err.getvalue(), "")
                text = out.getvalue()
                self.assertTrue(text.endswith("\n"))
                self.assertFalse(text.endswith("\n\n"))
                self.assertEqual(len(text.splitlines()), 1)
                self.assertEqual(json.loads(text), expected_obj)
                self.assertEqual(list(json.loads(text).keys()), sorted(expected_obj.keys()))

    def test_validation_error_writes_only_stderr_and_exits_2(self) -> None:
        bad_payloads = [
            "broken_line_without_comma\n",
            ",10\n",
            "food,-5\n",
            "food,abc\n",
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            for idx, payload in enumerate(bad_payloads):
                path = Path(tmpdir) / f"bad_{idx}.txt"
                path.write_text(payload, encoding="utf-8")

                out_p, err_p = io.StringIO(), io.StringIO()
                rc_p = main([], stdin=io.StringIO(payload), stdout=out_p, stderr=err_p)
                self.assertEqual(rc_p, 2)
                self.assertEqual(out_p.getvalue(), "")
                self.assertNotEqual(err_p.getvalue().strip(), "")

                out_f, err_f = io.StringIO(), io.StringIO()
                rc_f = main(["--file", str(path)], stdin=io.StringIO(""), stdout=out_f, stderr=err_f)
                self.assertEqual(rc_f, 2)
                self.assertEqual(out_f.getvalue(), "")
                self.assertNotEqual(err_f.getvalue().strip(), "")

    def test_missing_file_and_invalid_utf8_exit_2_to_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = Path(tmpdir) / "does_not_exist.txt"
            out_m, err_m = io.StringIO(), io.StringIO()
            rc_m = main(["--file", str(missing)], stdin=io.StringIO(""), stdout=out_m, stderr=err_m)
            self.assertEqual(rc_m, 2)
            self.assertEqual(out_m.getvalue(), "")
            self.assertNotEqual(err_m.getvalue().strip(), "")

            bad_utf8 = Path(tmpdir) / "bad_bytes.txt"
            bad_utf8.write_bytes(b"\xff\xfeinvalid")
            out_b, err_b = io.StringIO(), io.StringIO()
            rc_b = main(["--file", str(bad_utf8)], stdin=io.StringIO(""), stdout=out_b, stderr=err_b)
            self.assertEqual(rc_b, 2)
            self.assertEqual(out_b.getvalue(), "")
            self.assertNotEqual(err_b.getvalue().strip(), "")

    def test_crlf_and_blank_lines_and_zero_amount(self) -> None:
        crlf_text = "  食品 , 0 \r\n\r\n 食品 , 10 \r\n  日用 , 5"
        lf_text = "食品,0\n食品,10\n日用,5\n"
        self.assertEqual(summarize_text(crlf_text), summarize_text(lf_text))
        parsed = parse_records(crlf_text)
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0].amount, 0)

    def test_unknown_cli_flag_writes_stderr_and_exits_2(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        rc = main(["--unknown-flag"], stdin=io.StringIO(""), stdout=out, stderr=err)
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertNotEqual(err.getvalue().strip(), "")

    def test_render_summary_direct_api_and_parser_error_type(self) -> None:
        rendered = render_summary({"by_category": {"测试": 1}, "total_amount": 1, "total_count": 1})
        self.assertIn("测试", rendered)
        self.assertTrue(rendered.endswith("\n"))
        self.assertFalse(rendered.endswith("\n\n"))
        with self.assertRaises(InputValidationError):
            parse_records("bad,line,extra\n")


if __name__ == "__main__":
    unittest.main()
