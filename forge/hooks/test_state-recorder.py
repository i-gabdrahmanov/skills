#!/usr/bin/env python3
"""Smoke test for hooks/state-recorder.py.

Раньше здесь был авто-стаб с `import state-recorder as mod` — это SyntaxError (дефис в имени), поэтому
тест НИКОГДА не запускался (как и весь набор test_*.py хуков). Теперь: модуль грузится через
importlib (ловит регрессии синтаксиса/импорта) и проверяется fail-open на пустом stdin (общий
контракт хуков — не ронять инструмент на не-JSON входе). Поведенческое покрытие — hooks/evals/run-evals.py.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "state-recorder.py"


class T(unittest.TestCase):
    def test_module_loads(self):
        sys.path.insert(0, str(HOOK.parent))
        spec = importlib.util.spec_from_file_location("hook_under_test", HOOK)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)          # регрессия синтаксиса/импорта
        self.assertTrue(hasattr(m, "main"))

    def test_failopen_empty_stdin(self):
        r = subprocess.run([sys.executable, str(HOOK)], input="",
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)


def _mod():
    sys.path.insert(0, str(HOOK.parent))
    spec = importlib.util.spec_from_file_location("sr_under_test", HOOK)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class ExtractFinalJson(unittest.TestCase):
    """Выбор ФИНАЛЬНОГО ответа субагента.

    Регресс: кандидаты сортировались по ДЛИНЕ, и любой более длинный JSON в сообщении (вывод
    record_gate, отчёт покрытия, эхо task-plan) вытеснял контрактный. `step_id` в нём нет →
    хук молча не писал ни origin-evidence, ни закрытие шага: фаза оставалась открытой при
    отработавшем субагенте."""

    def setUp(self):
        self.m = _mod()

    def test_braces_quotes_and_arrays_inside_result_do_not_hide_contract(self):
        import json
        result = {'step_id': 'ui-design', 'status': 'completed',
                  'warnings': ['закрывающая } скобка', 'кавычка " и { пример'], 'details': {'a': 1}}
        self.assertEqual(self.m._extract_json('Итог:\n' + json.dumps(result)), result)
        self.assertIsNone(self.m._extract_json('[{"step_id":"nested"}]'))

    def test_jsonl_transcript_reads_assistant_text_not_tool_payload(self):
        import json
        import tempfile
        result = {'step_id': 'ui-build', 'status': 'completed'}
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'transcript.jsonl'
            lines = [
                {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': json.dumps(result)}]}},
                {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'text', 'text': '{"step_id":"wrong"}'}]}}
            ]
            path.write_text('\n'.join(json.dumps(v) for v in lines), encoding='utf-8')
            self.assertEqual(self.m._extract_json(self.m._read_transcript_tail(str(path))), result)
            lines.append({'type': 'assistant', 'message': {'role': 'assistant', 'content': [
                {'type': 'text', 'text': 'Нужны дополнительные данные; шаг не завершён.'}]}})
            path.write_text('\n'.join(json.dumps(v) for v in lines), encoding='utf-8')
            self.assertIsNone(self.m._extract_json(self.m._read_transcript_tail(str(path))))

    def test_non_contract_last_message_uses_transcript_without_inventing_origin(self):
        import io
        import json
        from unittest import mock
        data = {'last_assistant_message': '{"usage": 100}', 'agent_transcript_path': 'unused'}
        result = {'step_id': 'ui-design', 'status': 'completed'}
        with mock.patch('sys.stdin', io.StringIO(json.dumps(data))), mock.patch('sys.stderr'), \
                mock.patch.object(self.m, '_project_root', return_value=Path('.')), \
                mock.patch.object(self.m, '_read_transcript_tail', return_value=json.dumps(result)), \
                mock.patch.object(self.m, '_ui_owner', return_value='TEST-1'), \
                mock.patch.object(self.m, '_record_delivery', return_value=-1) as origin, \
                mock.patch.object(self.m, '_direct_update') as update:
            self.assertEqual(self.m.main(), 0)
            origin.assert_called_once()
            update.assert_called_once_with(Path('.'), 'forgeui', 'TEST-1', 'ui-design', 'completed', result, -1)
        with mock.patch('sys.stdin', io.StringIO(json.dumps(data))), mock.patch('sys.stderr'), \
                mock.patch.object(self.m, '_project_root', return_value=Path('.')), \
                mock.patch.object(self.m, '_read_transcript_tail', return_value=''), \
                mock.patch.object(self.m, '_record_delivery') as origin:
            self.assertEqual(self.m.main(), 0)
            origin.assert_not_called()

    def test_final_questions_do_not_fall_back_to_an_older_success(self):
        import io
        import json
        from unittest import mock
        for obj in ({"status": "needs_input"}, {"pending_questions": ["Which?"]}, {"status": "failed"}, {"error": "save failed"}):
            data = {"last_assistant_message": json.dumps(obj), "agent_transcript_path": "old"}
            with mock.patch("sys.stdin", io.StringIO(json.dumps(data))), mock.patch("sys.stderr"), \
                    mock.patch.object(self.m, "_project_root", return_value=Path(".")), \
                    mock.patch.object(self.m, "_read_transcript_tail", return_value='{"step_id":"ui-spec","status":"completed"}') as tail, \
                    mock.patch.object(self.m, "_record_ui_spec_origin") as origin:
                self.assertEqual(self.m.main(), 0)
                tail.assert_not_called()
                origin.assert_not_called()

    def test_contract_wins_over_longer_gate_output(self):
        gate = ('{"status":"ok","passed":true,"cmd":"./gradlew build",'
                '"modules":["a","b"],"duration_ms":123456,"note":"' + "x" * 200 + '"}')
        final = '{"step_id":"fix-green","status":"completed","build_ok":true}'
        got = self.m._extract_json(f"Гейт:\n```json\n{gate}\n```\nИтог:\n```json\n{final}\n```")
        self.assertEqual(got.get("step_id"), "fix-green", got)
        self.assertEqual(got.get("status"), "completed", got)

    def test_last_contract_json_wins_on_repeat(self):
        a = '{"step_id":"fix-red","status":"failed"}'
        b = '{"step_id":"fix-red","status":"completed","tests_failed":true}'
        got = self.m._extract_json(f"{a}\nпереписал тест\n{b}")
        self.assertEqual(got.get("status"), "completed", got)

    def test_nested_object_does_not_shadow_outer(self):
        # вложенный объект НЕ должен побеждать: иначе теряются step_id и status
        final = ('{"step_id":"fix-verify","status":"completed",'
                 '"coverage_gate":{"status":"ok","percent":0.91,"files":["A.java","B.java"]}}')
        got = self.m._extract_json(f"Итог:\n{final}")
        self.assertEqual(got.get("step_id"), "fix-verify", got)
        self.assertEqual(self.m._status_from(got), "completed", got)

    def test_no_contract_json_returns_last_object(self):
        got = self.m._extract_json('{"a":1}\nтекст\n{"b":2}')
        self.assertEqual(got, {"b": 2}, got)

    def test_prose_braces_do_not_break(self):
        self.assertIsNone(self.m._extract_json("используй {скобки} в тексте"))

    def test_brace_in_json_string_does_not_cut_off_the_contract(self):
        body = '{"step_id":"04-build-T6","note":"closed brace }","status":"completed"}'
        self.assertEqual(self.m._extract_json(body)["status"], "completed")


if __name__ == "__main__":
    unittest.main()
