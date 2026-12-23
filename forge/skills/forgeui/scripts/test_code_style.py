"""Initialization style evidence, migration and rejection without writes."""
import tempfile
import unittest
from unittest import mock
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from forge_ui import code_style as S
from forge_ui import init as I
from forge_ui import tools as T
from test_forge_ui_config import ANSWERS


class CodeStyle(unittest.TestCase):
    def test_invalid_nested_types_do_not_write_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(T.ToolError, "context.*task"):
                T.call("forge_ui_init", root, {"context": {"task": 42}})
            out = T.call("forge_ui_init", root, {"answers": dict(ANSWERS, conventions="README", codeStyle={})})
            self.assertFalse(out["ok"])
            self.assertIn("conventions", out["problems"][0])
            self.assertFalse((root / ".forge-ui/config.yaml").exists())

    def test_failed_init_is_retryable_and_preserves_existing_files(self):
        for fail in ("code-style.md", "component-map.yaml", "config.yaml"):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "example").write_text("ok", encoding="utf-8")
                answers = dict(ANSWERS, codeStyle={"rules": ["indent"], "references": ["example"]})
                folder = root / ".forge-ui"
                folder.mkdir()
                if fail == "config.yaml":
                    (root / S.PROFILE).write_bytes(b"old")
                    (folder / "component-map.yaml").write_bytes(b"existing")
                old = {p.name: p.read_bytes() for p in folder.iterdir()}
                replace = Path.replace

                def deny(src, target):
                    if target.name == fail:
                        raise PermissionError(fail)
                    return replace(src, target)

                with mock.patch.object(Path, "replace", deny):
                    self.assertFalse(I.init(root, answers)["ok"])
                self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, old)
                self.assertTrue(I.init(root, answers)["ok"])
                if fail == "config.yaml":
                    self.assertEqual((folder / "component-map.yaml").read_bytes(), b"existing")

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
