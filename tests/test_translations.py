"""Keep translations/en.json, the file Home Assistant loads, in step with strings.json.

Custom integrations are served translations/<language>.json only; strings.json is
the editable source and its [%key:...%] references are resolved by
tools/build_translations.py. These checks fail when one file is edited without
regenerating the other.
"""
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1] / "custom_components/lg_thinq_extended"
STRINGS = json.loads((ROOT / "strings.json").read_text(encoding="utf-8"))
EN = json.loads((ROOT / "translations/en.json").read_text(encoding="utf-8"))


def _leaves(node, path=()):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _leaves(value, path + (key,))
    else:
        yield path, node


class TranslationTests(unittest.TestCase):
    def test_same_keys(self):
        self.assertEqual({p for p, _ in _leaves(STRINGS)}, {p for p, _ in _leaves(EN)})

    def test_literal_text_matches_and_references_are_resolved(self):
        en = dict(_leaves(EN))
        for path, value in _leaves(STRINGS):
            with self.subTest(path="::".join(path)):
                self.assertNotIn("[%key:", en[path])
                if "[%key:" not in value:
                    self.assertEqual(en[path], value)

    def test_flow_and_runtime_keys_exist(self):
        config = EN["config"]
        for step in ("user", "reauth_confirm", "reconfigure"):
            self.assertIn(step, config["step"])
        self.assertIn("wrong_account", config["abort"])
        self.assertIn("cannot_connect", config["error"])
        for key in ("auth_failed", "terms_not_accepted", "connection_error"):
            self.assertIn(key, EN["exceptions"])
        self.assertIn("appliance_offline", EN["issues"])

    def test_no_em_dash(self):
        for name in ("strings.json", "translations/en.json"):
            self.assertNotIn("\u2014", (ROOT / name).read_text(encoding="utf-8"), name)


if __name__ == "__main__":
    unittest.main()
