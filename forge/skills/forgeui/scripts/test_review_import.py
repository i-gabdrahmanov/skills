from __future__ import annotations

import json
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from forge_ui.verify import review_import as RI
from forge_ui.verify.report_html import script_json


class ReviewImport(unittest.TestCase):
    def test_portable_extraction_ignores_foreign_paths_only_for_local_copy(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / 'report.reviewed.html'
            target = source.with_name('verify-decisions.json')
            for path in (r'C:\old\project\verify-decisions.json', '/Users/old/project/verify-decisions.json'):
                with self.subTest(path=path):
                    source.write_text(self.html(bases={path: 'old-hash'}), encoding='utf-8')
                    with self.assertRaisesRegex(RI.ReviewImportError, 'Назначение'):
                        RI.extract(source, target)
                    RI.extract(source)
                    self.assertEqual(json.loads(target.read_text(encoding='utf-8'))['decisions'], self.payload()['decisions'])
                    self.assertTrue(RI.extract(source)['unchanged'])
                    target.unlink()

    def test_old_html_scopes_local_entries_and_keeps_existing_track_defaults(self):
        from forge_ui import track as TR
        from forge_ui.verify import decisions as DEC
        from forge_ui.verify.state import is_blocking
        from test_verify_state import defect
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest = TR.new_manifest('TEST-1')
            for name in ('main', 'other'):
                TR.upsert_frame(manifest, name, dir='frames/' + name)
            TR.save(root, manifest)
            track = TR.track_dir(root, 'TEST-1') / DEC.FILE
            frame = TR.frame_dir(root, manifest, 'main') / DEC.FILE
            frame.parent.mkdir(parents=True, exist_ok=True)
            shared = {'id': 'shared', 'verdict': 'skip'}
            local = {'id': 'same', 'verdict': 'false_positive'}
            mark = self.payload()['marks'][0]
            del mark['frame']
            track.write_text(json.dumps(dict(schema=1, decisions=[shared], marks=[])), encoding='utf-8')
            frame.write_text(json.dumps(dict(schema=1, decisions=[local], marks=[mark])), encoding='utf-8')
            payload = dict(schema=1, decisions=[shared, local], marks=[mark],
                           reviewedFrames=['main'], reviewRevisions={'main': 1})
            bases = {str(p.resolve()): DEC.file_version(p) for p in (track, frame)}
            source = root / 'report.reviewed.html'
            source.write_text(self.html(payload, bases=bases), encoding='utf-8')
            RI.extract(source, track)
            self.assertTrue(RI.extract(source, track)['unchanged'])
            main = DEC.load(root, manifest, 'main')
            self.assertEqual(main['decisions']['same']['frame'], 'main')
            self.assertIn(mark['id'], main['marks'])
            other = DEC.load(root, manifest, 'other')
            self.assertEqual(other['decisions'], {'shared': shared})
            self.assertEqual(other['marks'], {})
            item = defect('same', 'critical')
            DEC.apply([item], other)
            self.assertTrue(is_blocking(item))

    def test_legacy_duplicates_are_checked_after_frame_assignment(self):
        payload = self.payload()
        payload['decisions'].append({'id': 'a', 'verdict': 'false_positive'})
        with self.assertRaisesRegex(RI.ReviewImportError, 'повторное решение'):
            RI.read_review(self.html(payload))

    def test_copied_report_extracts_without_original_project(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / 'report.reviewed.html'
            missing = Path(td) / 'missing-project' / 'verify-decisions.json'
            source.write_text(self.html(bases={str(missing): 'old-hash'}), encoding='utf-8')
            result = RI.extract(source)
            self.assertTrue(Path(result['file']).is_file())
            self.assertFalse(missing.parent.exists())
            self.assertTrue(RI.extract(source)['unchanged'])

    def payload(self):
        return {"schema": 1, "decisions": [
            {"id": "a", "frame": "main", "verdict": "fix", "note": '</script> "Исправить"\nещё',
             "snapshot": {"rows": [{"expected": 16, "actual": 8}]}},
            {"id": "b", "frame": "other", "verdict": "skip"}],
            "marks": [{"id": "user-1-1", "note": "Сдвинуть блок", "side": "impl",
                       "frame": "main", "iteration": "iter-1", "box": {"x": 1, "y": 2, "w": 30, "h": 40}}]}

    def html(self, payload=None, bases=None, report_fields=None, **change):
        report = {"track": "TEST-1", "frame": "main", "iteration": "iter-1"}
        report.update(report_fields or {})
        if bases is not None:
            report['decisionBases'] = bases
        state = dict(report, schema=1, payload=payload if payload is not None else self.payload())
        state.update(change)
        return ('<!doctype html><script type="application/json" id="report-data">' + script_json(report)
                + '</script><script type="application/json" id="review-state">' + script_json(state) + '</script>')

    def test_incomplete_modern_payload_cannot_erase_another_frame(self):
        from forge_ui.verify import decisions as DEC
        with tempfile.TemporaryDirectory() as td:
            track = (Path(td) / DEC.FILE).resolve()
            source = track.with_name("review.html")
            payload = dict(schema=1, decisions=[], marks=[])
            other = dict(id="a", frame="other", verdict="fix")
            track.write_text(json.dumps(dict(payload, decisions=[other])), encoding="utf-8")
            before = track.read_bytes()
            fields = dict(otherFrames=["other"], inherited={}, trackEntries=dict(decisions={}, marks={}))
            source.write_text(self.html(payload, {str(track): DEC.file_version(track)}, fields), encoding="utf-8")
            with self.assertRaisesRegex(RI.ReviewImportError, "other"):
                RI.extract(source, track)
            self.assertEqual(track.read_bytes(), before)

    def test_legacy_track_import_cannot_revive_an_older_foreign_false_positive(self):
        from forge_ui.verify import decisions as DEC
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / 'report.reviewed.html'
            track = (root / DEC.FILE).resolve()
            child = root / 'frames' / 'main' / DEC.FILE
            child.parent.mkdir(parents=True)
            shared = dict(id='same', verdict='fix', decidedAt='2026-12-03')
            stale = dict(id='same', frame='other', verdict='false_positive', decidedAt='2026-12-01')
            local = dict(id='same', frame='main', verdict='skip')
            track.write_text(json.dumps(dict(schema=1, decisions=[shared, stale], marks=[])), encoding='utf-8')
            before = track.read_bytes()
            bases = {str(track): DEC.file_version(track), str(child.resolve()): None}
            # 5143ef5 copied the explicit foreign entry even when the track default won.
            fields = dict(otherFrames=['other'], trackEntries=dict(decisions={'same': shared}, marks={}))
            payload = dict(schema=1, decisions=[local, stale], marks=[], reviewedFrames=['main'], reviewRevisions={'main': 1})
            source.write_text(self.html(payload, bases, fields), encoding='utf-8')
            for output in (track, None):
                with self.subTest(output=output), self.assertRaisesRegex(RI.ReviewImportError, 'other'):
                    RI.extract(source, output)
                self.assertEqual(track.read_bytes(), before)
            # A safe legacy export can still split the shared fix into explicit copies.
            payload['decisions'] = [local, dict(shared, frame='other')]
            source.write_text(self.html(payload, bases, fields), encoding='utf-8')
            RI.extract(source, track)
            self.assertEqual(json.loads(track.read_text(encoding='utf-8'))['decisions'], payload['decisions'])
            self.assertTrue(RI.extract(source, track)['unchanged'])

    def test_legacy_report_without_frame_list_cannot_drop_a_shared_fix(self):
        from forge_ui.verify import decisions as DEC
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            track = (root / DEC.FILE).resolve()
            child = root / 'frames' / 'main' / DEC.FILE
            child.parent.mkdir(parents=True)
            track.write_text(json.dumps(dict(schema=1, decisions=[dict(id='same', verdict='fix')])), encoding='utf-8')
            before = track.read_bytes()
            bases = {str(track): DEC.file_version(track), str(child.resolve()): None}
            source = root / 'report.reviewed.html'
            payload = dict(schema=1, decisions=[dict(id='same', frame='main', verdict='skip')], marks=[])
            source.write_text(self.html(payload, bases), encoding='utf-8')
            with self.assertRaisesRegex(RI.ReviewImportError, 'общие решения'):
                RI.extract(source, track)
            self.assertEqual(track.read_bytes(), before)

    def test_literals_snapshots_coordinates_and_foreign_frames_roundtrip(self):
        self.assertEqual(RI.read_review(self.html()), self.payload())

    def test_extract_updates_only_valid_json_and_keeps_saved_html(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / 'report.reviewed.html'
            source.write_text(self.html(), encoding='utf-8')
            before = source.read_bytes()
            out = RI.extract(source)
            target = source.with_name('verify-decisions.json')
            self.assertEqual(json.loads(target.read_text(encoding='utf-8')), dict(self.payload(), reviewedFrames=['main'], reviewRevisions={'main': 1}))
            self.assertEqual(out['marks'], 1)
            self.assertEqual(source.read_bytes(), before)
            source.write_text('<html>без сохранённых решений</html>', encoding='utf-8')
            with self.assertRaises(RI.ReviewImportError):
                RI.extract(source)
            self.assertEqual(json.loads(target.read_text(encoding='utf-8')), dict(self.payload(), reviewedFrames=['main'], reviewRevisions={'main': 1}))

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
            source.write_text(self.html(bases={str((frame_dir / DEC.FILE).resolve()): None}), encoding='utf-8')
            RI.extract(source, frame_dir / DEC.FILE)
            loaded = DEC.load(root, manifest, 'main')
            self.assertEqual(loaded['problems'], [])
            self.assertEqual(loaded['decisions']['a']['note'], self.payload()['decisions'][0]['note'])
            self.assertIn('user-1-1', loaded['marks'])
            self.assertEqual(loaded['foreign']['decisions'][0]['frame'], 'other')

    def test_stale_report_conflicts_repeat_is_safe_and_fresh_report_can_remove(self):
        from forge_ui.verify import decisions as DEC
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / 'report.reviewed.html'
            target = source.with_name(DEC.FILE).resolve()
            def saved(payload, version):
                report = {'track': 'TEST-1', 'frame': 'main', 'iteration': 'iter-1',
                          'decisionBases': {str(target): version}}
                state = dict(report, schema=1, payload=payload)
                return ('<script type="application/json" id="report-data">' + script_json(report) +
                        '</script><script type="application/json" id="review-state">' + script_json(state) + '</script>')
            label = {'schema': 1, 'decisions': [{'id': 'label', 'verdict': 'fix'}], 'marks': []}
            date = {'schema': 1, 'decisions': [{'id': 'date', 'verdict': 'fix'}], 'marks': []}
            source.write_text(saved(label, None), encoding='utf-8')
            RI.extract(source)
            before = target.read_bytes()
            self.assertTrue(RI.extract(source)['unchanged'])
            source.write_text(saved(date, None), encoding='utf-8')
            with self.assertRaisesRegex(RI.ReviewImportError, 'Конфликт'):
                RI.extract(source)
            self.assertEqual(target.read_bytes(), before)
            source.write_text(saved(date, DEC.file_version(target)), encoding='utf-8')
            RI.extract(source)
            expected = dict(date, decisions=[dict(date['decisions'][0], frame='main')])
            self.assertEqual(json.loads(target.read_text(encoding='utf-8')), dict(expected, reviewedFrames=['main'], reviewRevisions={'main': 2}))
            # The persistent lock inode is reusable; ownership belongs to the process.
            self.assertTrue(RI.extract(source)['unchanged'])

    def test_legacy_report_cannot_replace_other_decisions(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / 'report.reviewed.html'
            source.write_text(self.html(), encoding='utf-8')
            RI.extract(source)
            target = source.with_name('verify-decisions.json')
            before = target.read_bytes()
            source.write_text(self.html({'schema': 1, 'decisions': [], 'marks': []}), encoding='utf-8')
            with self.assertRaisesRegex(RI.ReviewImportError, 'старого HTML'):
                RI.extract(source)
            self.assertEqual(target.read_bytes(), before)

    def test_older_html_gets_frame_scope_so_cleared_track_decision_stays_cleared(self):
        from forge_ui import track as TR
        from forge_ui.verify import decisions as DEC
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest = TR.new_manifest('TEST-1')
            TR.upsert_frame(manifest, 'main', dir='frames/main')
            TR.upsert_frame(manifest, 'other', dir='frames/other')
            TR.save(root, manifest)
            parent = TR.track_dir(root, 'TEST-1') / DEC.FILE
            parent.write_text(json.dumps({'schema': 1, 'decisions': [
                {'id': 'a', 'frame': 'main', 'verdict': 'false_positive'}], 'marks': []}), encoding='utf-8')
            before = parent.read_bytes()
            target = TR.frame_dir(root, manifest, 'main') / DEC.FILE
            target.parent.mkdir(parents=True, exist_ok=True)
            source = root / 'report.reviewed.html'
            source.write_text(self.html({'schema': 1, 'decisions': [], 'marks': []},
                                        bases={str(target.resolve()): None, str(parent.resolve()): DEC.file_version(parent)}),
                              encoding='utf-8')
            RI.extract(source, target)
            self.assertEqual(DEC.load(root, manifest, 'main')['decisions'], {})
            self.assertEqual(parent.read_bytes(), before)

    def test_snapshot_scope_cannot_name_another_frame(self):
        for scope in ([], ['other'], ['main', 'other'], 'main', None):
            with self.subTest(scope=scope), self.assertRaisesRegex(RI.ReviewImportError, 'reviewedFrames'):
                RI.read_review(self.html(dict(self.payload(), reviewedFrames=scope)))

    def test_revision_metadata_is_bound_to_the_report_frame_and_integer_range(self):
        for revisions in ({'other': 1}, {'main': 0}, {'main': True}, {'main': None},
                          {'main': 1.5}, {'main': 2**53}, {}, None):
            with self.subTest(revisions=revisions), self.assertRaisesRegex(RI.ReviewImportError, 'reviewRevisions'):
                RI.read_review(self.html(dict(self.payload(), reviewedFrames=['main'], reviewRevisions=revisions)))

    def test_repeat_of_legacy_unscoped_frame_import_keeps_original_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            frame = root / 'frames' / 'main'
            frame.mkdir(parents=True)
            target = (frame / 'verify-decisions.json').resolve()
            track = (root / 'verify-decisions.json').resolve()
            source = root / 'report.reviewed.html'
            payload = self.payload()
            del payload['decisions'][0]['frame']
            del payload['marks'][0]['frame']
            bases = {str(track): None, str(target): None}
            source.write_text(self.html(payload, bases=bases), encoding='utf-8')
            stored = dict(payload, reviewedFrames=['main'], reviewRevisions={'main': 1})
            target.write_text(json.dumps(stored), encoding='utf-8')
            before = target.read_bytes()
            self.assertTrue(RI.extract(source, target)['unchanged'])
            self.assertEqual(target.read_bytes(), before)
            payload['decisions'][0]['note'] = 'different'
            source.write_text(self.html(payload, bases=bases), encoding='utf-8')
            with self.assertRaisesRegex(RI.ReviewImportError, 'Конфликт'):
                RI.extract(source, target)
            self.assertEqual(target.read_bytes(), before)

    def test_repeat_of_previous_version_import_without_snapshot_metadata_is_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / 'report.reviewed.html'
            target = source.with_name('verify-decisions.json').resolve()
            source.write_text(self.html(bases={str(target): None}), encoding='utf-8')
            target.write_text(json.dumps(self.payload()), encoding='utf-8')
            before = target.read_bytes()
            self.assertTrue(RI.extract(source, target)['unchanged'])
            self.assertEqual(target.read_bytes(), before)

    def test_fresh_import_alternates_between_track_and_frame_and_newest_wins(self):
        from forge_ui import track as TR
        from forge_ui.verify import decisions as DEC
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest = TR.new_manifest('TEST-1')
            TR.upsert_frame(manifest, 'main', dir='frames/main')
            TR.upsert_frame(manifest, 'other', dir='frames/other')
            TR.save(root, manifest)
            parent = TR.track_dir(root, 'TEST-1') / DEC.FILE
            child = TR.frame_dir(root, manifest, 'main') / DEC.FILE
            child.parent.mkdir(parents=True, exist_ok=True)
            other = {'id': 'b', 'frame': 'other', 'verdict': 'skip'}
            parent.write_text(json.dumps({'schema': 1, 'decisions': [other], 'marks': [],
                                          'reviewedFrames': ['other'], 'reviewRevisions': {'other': 7}}), encoding='utf-8')
            child.write_text(json.dumps({'schema': 1, 'decisions': [{'id': 'a', 'frame': 'main', 'verdict': 'false_positive'}],
                                         'marks': [], 'reviewedFrames': ['main']}), encoding='utf-8')
            source = root / 'report.reviewed.html'
            first_parent_html = None
            for target, verdict in ((parent, 'fix'), (child, 'false_positive'), (parent, 'fix')):
                payload = {'schema': 1, 'decisions': [{'id': 'a', 'frame': 'main', 'verdict': verdict}, other], 'marks': []}
                bases = {str(p.resolve()): DEC.file_version(p) for p in (parent, child)}
                source.write_text(self.html(payload, bases=bases), encoding='utf-8')
                RI.extract(source, target)
                self.assertEqual(DEC.load(root, manifest, 'main')['decisions']['a']['verdict'], verdict)
                self.assertEqual(DEC.load(root, manifest, 'other')['decisions']['b']['verdict'], 'skip')
                if target == parent:
                    first_parent_html = first_parent_html or source.read_text(encoding='utf-8')
                    self.assertEqual(json.loads(parent.read_text(encoding='utf-8'))['reviewRevisions']['other'], 7)
                else:
                    stale = root / 'old-parent.reviewed.html'
                    stale.write_text(first_parent_html, encoding='utf-8')
                    with self.assertRaisesRegex(RI.ReviewImportError, 'Конфликт'):
                        RI.extract(stale, parent)

    def test_first_explicit_import_rejects_other_frame_even_if_payload_is_identical(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for frame in ('A', 'B'):
                (root / frame).mkdir()
            source = root / 'report.reviewed.html'
            target_a = (root / 'A/verify-decisions.json').resolve()
            target_b = root / 'B/verify-decisions.json'
            source.write_text(self.html(bases={str(target_a): None}), encoding='utf-8')
            for existing in (False, True):
                if existing:
                    target_b.write_text(json.dumps(self.payload()), encoding='utf-8')
                with self.assertRaisesRegex(RI.ReviewImportError, 'Назначение'):
                    RI.extract(source, target_b)
                self.assertEqual(target_b.exists(), existing)
            RI.extract(source, target_a)
            self.assertTrue(target_a.is_file())

    def test_terminated_process_releases_lock_and_old_sentinel_does_not_block(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lock = root / 'verify-decisions.json.import-lock'
            lock.write_bytes(b'old sentinel')
            with RI._import_lock(lock):
                pass
            script = ('import sys; sys.path.insert(0, sys.argv[1]); '
                      'from pathlib import Path; from forge_ui.verify.review_import import _import_lock; '
                      'ctx=_import_lock(Path(sys.argv[2])); ctx.__enter__(); '
                      'print("locked", flush=True); sys.stdin.read()')
            child = subprocess.Popen([sys.executable, '-X', 'utf8', '-c', script,
                                      str(Path(__file__).resolve().parent), str(lock)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, encoding='utf-8')
            try:
                self.assertEqual(child.stdout.readline().strip(), 'locked')
                with self.assertRaisesRegex(RI.ReviewImportError, 'уже выполняется'):
                    with RI._import_lock(lock):
                        pass
                child.kill()
                child.wait(timeout=10)
                source = root / 'report.reviewed.html'
                source.write_text(self.html(), encoding='utf-8')
                RI.extract(source)
                self.assertTrue(source.with_name('verify-decisions.json').is_file())
            finally:
                if child.poll() is None:
                    child.kill()
                child.communicate(timeout=10)


if __name__ == '__main__':
    unittest.main()
