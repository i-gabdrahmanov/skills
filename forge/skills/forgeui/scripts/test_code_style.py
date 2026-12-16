"""Initialization style evidence, migration and rejection without writes."""
import tempfile
import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from forge_ui import code_style as S
from forge_ui import init as I
from test_forge_ui_config import ANSWERS


class CodeStyle(unittest.TestCase):
    def test_discovery_and_profile_persist_across_init(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src/Screen.tsx").write_text("export const Screen = () => null;", encoding="utf-8")
            (root / ".editorconfig").write_text("[*]\nindent_size = 2", encoding="utf-8")
            (root / "node_modules").mkdir()
            (root / "node_modules/package.json").write_text("{}", encoding="utf-8")
            detected = I.detect(root)["codeStyleAnalysis"]
            self.assertEqual(detected["exampleFiles"], ["src/Screen.tsx"])
            self.assertEqual(detected["configFiles"], [".editorconfig"])
            out = I.init(root, dict(ANSWERS, codeStyle={"rules": ["Отступ 2 пробела"],
                                                       "references": [".editorconfig", "src/Screen.tsx"]}))
            self.assertTrue(out["ok"], out)
            self.assertIn(S.PROFILE, out["config"]["project"]["conventions"])
            self.assertIn("SHA256:", (root / S.PROFILE).read_text(encoding="utf-8"))
            before = (root / ".forge-ui/config.yaml").read_bytes()
            updated = I.init(root, {"codeStyle": {"rules": ["Сохранять структуру компонентов"],
                                                "references": ["src/Screen.tsx"]}})
            self.assertTrue(updated["ok"], updated)
            self.assertEqual(before, (root / ".forge-ui/config.yaml").read_bytes())
            self.assertIn("Сохранять структуру", (root / S.PROFILE).read_text(encoding="utf-8"))

    def test_invalid_evidence_does_not_initialize(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for refs in ([], ["missing.tsx"], ["../outside.tsx"], [str(root)]):
                out = I.init(root, dict(ANSWERS, codeStyle={"rules": ["2 пробела"], "references": refs}))
                self.assertFalse(out["ok"], out)
                self.assertFalse((root / ".forge-ui").exists())

    def test_invalid_update_keeps_previous_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertTrue(I.init(root, ANSWERS)["ok"])
            (root / S.PROFILE).write_text("previous", encoding="utf-8")
            out = I.init(root, {"codeStyle": {"rules": [], "references": []}})
            self.assertFalse(out["ok"])
            self.assertEqual((root / S.PROFILE).read_text(encoding="utf-8"), "previous")


if __name__ == "__main__":
    unittest.main()
