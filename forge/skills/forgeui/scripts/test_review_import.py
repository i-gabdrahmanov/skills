from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from forge_ui.verify import review_import as RI
from forge_ui.verify.report_html import script_json


class ReviewImport(unittest.TestCase):
    def payload(self):
        return {"schema": 1, "decisions": [
            {"id": "a", "frame": "main", "verdict": "fix", "note": '</script> "Исправить"\nещё',
             "snapshot": {"rows": [{"expected": 16, "actual": 8}]}},
            {"id": "b", "frame": "other", "verdict": "skip"}],
            "marks": [{"id": "user-1-1", "note": "Сдвинуть блок", "side": "impl",
                       "frame": "main", "iteration": "iter-1", "box": {"x": 1, "y": 2, "w": 30, "h": 40}}]}

    def html(self, payload=None, **change):
        report = {"track": "TEST-1", "frame": "main", "iteration": "iter-1"}
        state = dict(report, schema=1, payload=payload if payload is not None else self.payload())
        state.update(change)
        return ('<!doctype html><script type="application/json" id="report-data">' + script_json(report)
                + '</script><script type="application/json" id="review-state">' + script_json(state) + '</script>')

    def test_literals_snapshots_coordinates_and_foreign_frames_roundtrip(self):
        self.assertEqual(RI.read_review(self.html()), self.payload())

    def test_extract_updates_only_valid_json_and_keeps_saved_html(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / 'report.reviewed.html'
            source.write_text(self.html(), encoding='utf-8')
            before = source.read_bytes()
            out = RI.extract(source)
            target = source.with_name('verify-decisions.json')
            self.assertEqual(json.loads(target.read_text(encoding='utf-8')), self.payload())
            self.assertEqual(out['marks'], 1)
            self.assertEqual(source.read_bytes(), before)
            source.write_text('<html>без сохранённых решений</html>', encoding='utf-8')
            with self.assertRaises(RI.ReviewImportError):
                RI.extract(source)
            self.assertEqual(json.loads(target.read_text(encoding='utf-8')), self.payload())

    def test_bad_schema_mismatched_report_and_duplicate_blocks_refused(self):
        for change in ({'frame': 'other'}, {'schema': 2}, {'track': None}):
            with self.assertRaises(RI.ReviewImportError):
                RI.read_review(self.html(**change))
        with self.assertRaises(RI.ReviewImportError):
            RI.read_review(self.html() + self.html())
        for payload in ({'schema': 1, 'decisions': [], 'marks': [{}]},
                        {'schema': 1, 'decisions': [{'id': 'a', 'verdict': 'approve'}], 'marks': []}):
            with self.assertRaises(RI.ReviewImportError):
                RI.read_review(self.html(payload))

    def test_explicit_frame_output_is_read_by_existing_decision_loader(self):
        from forge_ui import track as TR
        from forge_ui.verify import decisions as DEC
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest = TR.new_manifest('TEST-1')
            TR.upsert_frame(manifest, 'main', frameUrl='https://test.invalid/frame')
            TR.save(root, manifest)
            frame_dir = TR.frame_dir(root, manifest, 'main')
            source = root / 'report.reviewed.html'
            source.write_text(self.html(), encoding='utf-8')
            RI.extract(source, frame_dir / DEC.FILE)
            loaded = DEC.load(root, manifest, 'main')
            self.assertEqual(loaded['problems'], [])
            self.assertEqual(loaded['decisions']['a']['note'], self.payload()['decisions'][0]['note'])
            self.assertIn('user-1-1', loaded['marks'])
            self.assertEqual(loaded['foreign']['decisions'][0]['frame'], 'other')


if __name__ == '__main__':
    unittest.main()
