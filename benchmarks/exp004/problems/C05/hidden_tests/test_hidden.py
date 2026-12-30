"""Hidden tests for c05_config_merge."""

from __future__ import annotations

import unittest

from c05_config_merge import (
    merge_config_json,
    merge_config_layers,
    merge_two,
    validate_json_value,
    validate_layer,
)


class TestConfigMergeHidden(unittest.TestCase):
    def test_falsy_values_override_and_are_not_treated_as_missing(self) -> None:
        defaults = {
            "retries": 3,
            "rate": 1.5,
            "enabled": True,
            "prefix": "api",
            "items": [1, 2],
            "extra": "keep",
        }
        project = {
            "retries": 0,
            "rate": 0.0,
            "enabled": False,
            "prefix": "",
            "items": [],
            "empty_obj": {},
        }
        merged = merge_config_layers(defaults, project)
        self.assertEqual(
            merged,
            {
                "retries": 0,
                "rate": 0.0,
                "enabled": False,
                "prefix": "",
                "items": [],
                "empty_obj": {},
                "extra": "keep",
            },
        )
        self.assertIs(merged["enabled"], False)
        self.assertEqual(merged["retries"], 0)
        self.assertIsNot(merged["retries"], False)

    def test_nested_override_preserves_sibling_keys_and_deletes_nested_null(self) -> None:
        defaults = {
            "server": {
                "host": "0.0.0.0",
                "port": 8080,
                "tls": {"enabled": True, "cert": "/a.pem", "key": "/a.key"},
            },
            "keep_top": True,
        }
        project = {
            "server": {
                "port": 8443,
                "tls": {"cert": "/b.pem", "key": None},
            }
        }
        cli = {
            "server": {
                "tls": {"enabled": False},
            }
        }
        merged = merge_config_layers(defaults, project, cli)
        self.assertEqual(
            merged,
            {
                "server": {
                    "host": "0.0.0.0",
                    "port": 8443,
                    "tls": {"enabled": False, "cert": "/b.pem"},
                },
                "keep_top": True,
            },
        )

    def test_deep_isolation_between_inputs_and_output(self) -> None:
        defaults = {"nested": {"nums": [1, 2], "meta": {"a": 1}}}
        project = {"nested": {"tags": ["x"]}, "list_top": [{"k": "v"}]}
        cli = {"cli_only": {"arr": [10]}}

        merged = merge_config_layers(defaults, project, cli)

        # Mutate inputs after merge
        defaults["nested"]["nums"].append(99)
        defaults["nested"]["meta"]["a"] = 999
        project["nested"]["tags"].append("y")
        project["list_top"][0]["k"] = "changed"
        cli["cli_only"]["arr"].append(20)

        self.assertEqual(
            merged,
            {
                "nested": {"nums": [1, 2], "meta": {"a": 1}, "tags": ["x"]},
                "list_top": [{"k": "v"}],
                "cli_only": {"arr": [10]},
            },
        )

        # Mutate merged output and verify inputs remain unaffected
        merged["nested"]["nums"].append(777)
        merged["nested"]["tags"].clear()
        self.assertEqual(defaults["nested"]["nums"], [1, 2, 99])
        self.assertEqual(project["nested"]["tags"], ["x", "y"])

    def test_deleting_nonexistent_keys_has_no_side_effect(self) -> None:
        defaults = {"a": 1, "nested": {"x": 10}}
        project = {"ghost": None, "nested": {"missing": None}}
        cli = {"another_ghost": None, "new_obj": {"drop_me": None, "keep": 0}}
        merged = merge_config_layers(defaults, project, cli)
        self.assertEqual(
            merged,
            {"a": 1, "nested": {"x": 10}, "new_obj": {"keep": 0}},
        )

    def test_re_adding_key_after_middle_layer_deletion_and_type_replacement(self) -> None:
        defaults = {"feature": {"mode": "v1"}, "targets": ["a", "b"]}
        project = {"feature": None, "targets": {"primary": "c"}}
        cli = {"feature": {"mode": "v2"}, "targets": ["d"]}
        merged = merge_config_layers(defaults, project, cli)
        self.assertEqual(
            merged,
            {"feature": {"mode": "v2"}, "targets": ["d"]},
        )

    def test_empty_dict_override_preserves_existing_nested_siblings(self) -> None:
        merged = merge_two({"db": {"host": "db.local"}}, {"db": {}})
        self.assertEqual(merged, {"db": {"host": "db.local"}})

        replaced = merge_two({"db": "sqlite"}, {"db": {}})
        self.assertEqual(replaced, {"db": {}})

    def test_validation_rejects_invalid_types_and_non_finite_floats(self) -> None:
        with self.assertRaises(TypeError):
            merge_config_layers(None)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            validate_layer(["not", "a", "dict"])
        with self.assertRaises(TypeError):
            validate_json_value({1: "int-key"})
        with self.assertRaises(TypeError):
            validate_json_value({"tuple": (1, 2)})
        with self.assertRaises(ValueError):
            validate_json_value({"nan": float("nan")})
        with self.assertRaises(ValueError):
            validate_json_value({"inf": float("inf")})

        with self.assertRaises(ValueError):
            merge_config_json('{"a": NaN}')
        with self.assertRaises(ValueError):
            merge_config_json("{bad json")
        with self.assertRaises(TypeError):
            merge_config_json("[1, 2, 3]")
        with self.assertRaises(TypeError):
            merge_config_json("{}", 123)  # type: ignore[arg-type]

    def test_optional_project_and_cli_none_defaults(self) -> None:
        self.assertEqual(merge_config_layers({"a": 1}, None, None), {"a": 1})
        self.assertEqual(merge_config_json('{"a": 1}', None, None), {"a": 1})


if __name__ == "__main__":
    unittest.main()
