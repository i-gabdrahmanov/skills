from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest
import zlib
import struct

import design_package as package


class DesignPackage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.story = self.root / "feature-pipeline" / "STOR-1"
        self.input = self.root / "input.json"
        (self.root / "screen.json").write_text('{"document": {"id": "1:2"}}', encoding="utf-8")
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        png += chunk(b"IDAT", zlib.compress(b"\0\xff\xff\xff")) + chunk(b"IEND", b"")
        (self.root / "screen.png").write_bytes(png)
        self.spec = {"task": "STOR-1", "frames": [{"id": "UI-01", "name": "Экран",
            "kind": "screen", "parent": None, "url": "https://example.org/1", "nodeId": "1:2",
            "format": "pixso-dsl", "source": "screen.json", "image": "screen.png", "assets": []}]}

    def build(self):
        package.write_json(self.input, self.spec)
        return package.build(self.story, self.input)

    def test_portable_multiple_frames_and_assets(self):
        second = copy.deepcopy(self.spec["frames"][0])
        second.update(id="UI-02", kind="state", parent="UI-01")
        self.spec["frames"].append(second)
        (self.root / "icon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")
        self.spec["frames"][0]["assets"] = ["icon.svg"]
        self.assertTrue(self.build()["filesComplete"])
        moved = self.root / "moved"
        self.story.rename(moved)
        self.assertEqual(package.check(moved)["frames"], 2)

    def test_duplicate_pixso_urls_block_staging_before_the_first_pull(self):
        self.spec["frames"].append(dict(self.spec["frames"][0], id="UI-02"))
        checked = self.build()
        self.assertTrue(checked["filesComplete"])
        self.assertIn("UI-02", checked["pixsoImportProblems"][0])
        with self.assertRaisesRegex(ValueError, "URL"):
            package.stage(self.story, self.root, checked["manifestSha256"])
        self.assertFalse((self.root / ".forge-ui/inbox").exists())
        self.spec["frames"][1]["format"] = "figma-export"
        self.assertFalse(self.build()["pixsoImportProblems"])

    def test_frame_ids_and_asset_paths_are_portable(self):
        frame = self.spec["frames"][0]
        for key, value in (("id", "UI-１２"), ("id", "UI-" + "1" * 62), ("assets", [None]), ("assets", ["../icon.svg"])):
            with self.subTest(value=value):
                original = frame[key]
                frame[key] = value
                with self.assertRaises(ValueError):
                    self.build()
                frame[key] = original
        self.assertFalse((self.story / "design/manifest.json").exists())

    def test_stage_verified_revision_in_sibling_front(self):
        front = self.root / "front"
        front.mkdir()
        first = self.build()
        second = self.build()
        with self.assertRaises(ValueError):
            package.stage(self.story, front, first["manifestSha256"])
        staged = package.stage(self.story, front, second["manifestSha256"])
        design = front / staged["designPath"]
        self.assertFalse((design / "revisions/0001").exists())
        self.assertEqual(package.check(design.parent), second)
        source = package.read_json(design / "manifest.json")["frames"][0]["source"]
        (design / source["path"]).write_text('{"changed":true}', encoding="utf-8")
        with self.assertRaises(ValueError):
            package.stage(self.story, front, second["manifestSha256"])

    def test_revisions_keep_original(self):
        self.build()
        previous = (self.story / "design/revisions/0001/manifest.json").read_bytes()
        (self.root / "screen.json").write_text('{"changed": true}', encoding="utf-8")
        self.assertEqual(self.build()["revision"], 2)
        self.assertEqual((self.story / "design/revisions/0001/manifest.json").read_bytes(), previous)

    def test_tamper_detected(self):
        self.build()
        manifest = package.read_json(self.story / "design/manifest.json")
        source = self.story / "design" / manifest["frames"][0]["source"]["path"]
        source.write_text('{"tampered": true}', encoding="utf-8")
        self.assertFalse(package.check(self.story)["filesComplete"])

    def test_failed_build_preserves_active(self):
        self.build()
        active = (self.story / "design/manifest.json").read_bytes()
        (self.root / "screen.png").write_bytes(b"not an image")
        with self.assertRaises(ValueError):
            self.build()
        self.assertEqual((self.story / "design/manifest.json").read_bytes(), active)
        self.assertFalse((self.story / "design/revisions/0002").exists())

    def test_image_only_is_explicitly_incomplete(self):
        self.spec["frames"][0].update(source=None, format="image-only", limitations=["Нет доступа к MCP"])
        result = self.build()
        self.assertFalse(result["filesComplete"])
        self.assertTrue(any("source" in x for x in result["problems"]))

    def test_different_task_cannot_replace_package(self):
        self.build()
        self.spec["task"] = "STOR-2"
        with self.assertRaises(ValueError):
            self.build()
        self.assertEqual(package.check(self.story)["task"], "STOR-1")

    def test_traversal_and_cycles_rejected(self):
        with self.assertRaises(ValueError):
            package.inside(self.root, "../outside.json")
        self.spec["frames"][0]["parent"] = "UI-01"
        with self.assertRaises(ValueError):
            self.build()

    def test_ui_only_distribution(self):
        forge = Path(__file__).resolve().parents[3]
        self.assertIn("skill design-analyst", (forge / "profiles/ui.profile").read_text(encoding="utf-8"))
        self.assertIn("exclude-skill design-analyst", (forge / "profiles/back.profile").read_text(encoding="utf-8"))
        self.assertNotIn("skill design-analyst", (forge / "profiles/graph.profile").read_text(encoding="utf-8"))
        command = (forge / "forge-ui/commands/forge-analysis.md").read_text(encoding="utf-8")
        self.assertIn("{{args}}", command)
        self.assertIn("`design-analyst`", command)
        self.assertIn("Остановись", command)


if __name__ == "__main__":
    unittest.main()
