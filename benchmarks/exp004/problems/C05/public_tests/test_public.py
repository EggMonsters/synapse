"""Public tests for c05_config_merge."""

from __future__ import annotations

import unittest

from c05_config_merge import merge_config_json, merge_config_layers, merge_two


class TestConfigMergePublic(unittest.TestCase):
    def test_three_layer_precedence_defaults_project_cli(self) -> None:
        defaults = {"host": "localhost", "port": 8000, "debug": False}
        project = {"port": 9000, "debug": True}
        cli = {"debug": False, "workers": 4}
        merged = merge_config_layers(defaults, project, cli)
        self.assertEqual(
            merged,
            {"host": "localhost", "port": 9000, "debug": False, "workers": 4},
        )

    def test_lists_are_replaced_whole(self) -> None:
        defaults = {"tags": ["a", "b"]}
        project = {"tags": ["c"]}
        self.assertEqual(merge_two(defaults, project), {"tags": ["c"]})

    def test_explicit_null_deletes_key(self) -> None:
        defaults = {"a": 1, "b": 2}
        project = {"b": None}
        self.assertEqual(merge_config_layers(defaults, project), {"a": 1})

    def test_merge_config_json_parses_and_merges(self) -> None:
        result = merge_config_json(
            '{"db": {"host": "127.0.0.1", "port": 5432}}',
            '{"db": {"port": 6432}}',
            '{"db": {"ssl": true}}',
        )
        self.assertEqual(
            result,
            {"db": {"host": "127.0.0.1", "port": 6432, "ssl": True}},
        )


if __name__ == "__main__":
    unittest.main()
