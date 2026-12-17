"""The grammar doc must mention every key the parser knows (docs cannot drift)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from intake_grammar import known_keys_help  # noqa: E402
from intake_overrides import FIELD_SPECS  # noqa: E402

DOC = Path(__file__).resolve().parents[2] / "docs" / "intake" / "discord-intake-grammar.md"


class DocsTests(unittest.TestCase):
    def test_every_key_alias_and_field_is_documented(self):
        text = DOC.read_text()
        for spec in FIELD_SPECS:
            self.assertIn(f"`{spec.field}`", text, spec.field)
            for alias in spec.aliases:
                self.assertIn(f"`{alias}`", text, alias)
        for row in known_keys_help():
            if row["field"] == "(directive)":
                self.assertIn(f"`{row['key']}", text)


if __name__ == "__main__":
    unittest.main()
