import unittest

from synapse_core.verification.lab import grade


class GradeTests(unittest.TestCase):
    def test_valid_docs_answer(self):
        answer = '{"method":"POST","path":"/jobs","required":["name","repo"],"success":202}'
        self.assertEqual(grade("docs", answer), "")

    def test_invalid_json(self):
        self.assertTrue(grade("docs", "{not-json}"))
        self.assertTrue(grade("review", '{"line":4,"line":2,"index":3}'))

    def test_invalid_python_expression(self):
        self.assertTrue(grade("code", "page +"))

    def test_bool_as_line_number(self):
        self.assertTrue(grade("review", '{"line":true,"index":3}'))
