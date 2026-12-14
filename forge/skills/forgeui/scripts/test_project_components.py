from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from forge_ui import project_components as PC


class ProjectComponents(unittest.TestCase):
    def test_exported_components_props_collisions_and_stale_sources(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for folder, prop in (('one', 'title: string'), ('two', 'count?: number')):
                path = root / 'src/shared' / folder / 'Card.tsx'
                path.parent.mkdir(parents=True)
                path.write_text('export function Card(props: {' + prop + '}) { return <div/> }\n'
                                'function PrivateBlock() { return <div/> }', encoding='utf-8')
            out = PC.build(root, ['src/shared'])
            self.assertEqual(out['components'], 2)
            hits = PC.query(root, 'Card')['candidates']
            self.assertEqual(len(hits), 2)
            self.assertNotEqual(hits[0]['id'], hits[1]['id'])
            self.assertIn('title', hits[0]['props'])
            self.assertNotIn('count', hits[0]['props'])
            self.assertIsNone(hits[0]['import'], 'не выдумываем путь public export')
            self.assertFalse((root / '.forge-ui/config.yaml').exists(), 'ДС/MCP не перенастраивается')
            path.write_text('export function Changed() { return <div/> }', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'устарел'):
                PC.query(root, 'Card')

    def test_empty_or_outside_scan_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for paths in ([], ['../outside']):
                with self.assertRaises(ValueError):
                    PC.build(root, paths)
            (root / 'src').mkdir()
            with self.assertRaises(ValueError):
                PC.build(root, ['src'])


if __name__ == '__main__':
    unittest.main()
