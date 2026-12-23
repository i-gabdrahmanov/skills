from __future__ import annotations

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HOOKS = Path(__file__).resolve().parent
sys.path.insert(0, str(HOOKS))
import forge_ui_log as LOG


class RuntimeLog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def rows(self, task=None, role="developer", failures=False):
        return [json.loads(line) for line in LOG.log_path(
            self.root, task, role, failures).read_text(encoding="utf-8").splitlines()]

    def test_call_lifecycle_metadata_only(self):
        secret = "PRIVATE_TOKEN_AND_SCREEN_TEXT"
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = LOG.invoke(self.root, "engine", "forge_ui_outline",
                                {"track": "TESTUI-1", "token": secret, "dslJson": secret},
                                lambda: {"warnings": [{"message": secret}], "status": "needs_input"})
        start, end = self.rows("TESTUI-1")
        self.assertEqual(start["callId"], end["callId"])
        self.assertEqual([start["event"], end["event"]], ["started", "finished"])
        self.assertEqual(end["task"], "TESTUI-1")
        self.assertEqual(end["outcome"], "needs_input")
        self.assertEqual(end["counts"]["warnings"], 1)
        self.assertGreaterEqual(end["durationMs"], 0)
        self.assertNotIn(secret, LOG.log_path(self.root, "TESTUI-1").read_text(encoding="utf-8"))
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(result["status"], "needs_input")

    def test_batch_warnings_name_each_frame_in_failure_history(self):
        result = {"frames": [{"frame": "main", "warnings": ["removed", "updated"]},
                             {"frame": "other", "warnings": ["detached"]}]}
        LOG.invoke(self.root, "engine", "forge_ui_pixso_pull", {"track": "TESTUI-1"}, lambda: result)
        event = self.rows("TESTUI-1", failures=True)[-1]
        self.assertEqual(event["outcome"], "warning")
        self.assertTrue(event["unsuccessful"])
        self.assertEqual(event["counts"], {"frames": 2, "warnings": 3})
        self.assertEqual(event["diagnostics"], ["main: removed", "other: detached"])

    def test_exception_is_recorded_and_propagates(self):
        def fail():
            raise ValueError("token=PRIVATE_ERROR_CONTENT")
        with self.assertRaisesRegex(ValueError, "PRIVATE_ERROR_CONTENT"):
            LOG.invoke(self.root, "engine", "forge_ui_normalize", {}, fail)
        row = self.rows()[-1]
        self.assertEqual(row["outcome"], "error")
        self.assertEqual(row["errorType"], "ValueError")
        self.assertTrue(row["stack"])
        self.assertNotIn("PRIVATE_ERROR_CONTENT", LOG.log_path(self.root).read_text(encoding="utf-8"))

    def test_tasks_and_roles_are_separate(self):
        for task, component in (("TESTUI-1", "analysis"), ("TESTUI-1", "engine"), ("TESTUI-2", "engine")):
            LOG.invoke(self.root, component, "test", {"task": task}, lambda: {"status": "completed"})
        for task, role in (("TESTUI-1", "analyst"), ("TESTUI-1", "developer"), ("TESTUI-2", "developer")):
            rows = self.rows(task, role)
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(row["task"] == task and row["role"] == role for row in rows))
        self.assertFalse(LOG.log_path(self.root).exists())

    def test_nonexception_failures_are_kept(self):
        results = [{"status": "failed"}, {"outcome": "blocked:no-browser"}, {"ok": False},
                   {"filesComplete": False}, {"status": "needs_input"}, {"faults": ["bad directive"]},
                   {"status": "hard-gate-fail"}, {"status": "defects"}, {"hardGate": {"pass": False}},
                   {"status": "ok", "run": {"outcome": "blocked:no-requirement"}},
                   {"returncode": 1}, {"hit": False}, {"warnings": ["incomplete index"]},
                   {"missing": ["900:123"]}]
        for result in results:
            LOG.invoke(self.root, "engine", "test", {"track": "TESTUI-3"}, lambda: result)
        failures = self.rows("TESTUI-3", failures=True)
        self.assertEqual(len(failures), len(results))
        self.assertTrue(all(row["unsuccessful"] for row in failures))
        LOG.invoke(self.root, "engine", "test", {"track": "TESTUI-3"}, lambda: {"status": "completed"})
        self.assertEqual(len(self.rows("TESTUI-3", failures=True)), len(results))

    def test_retries_can_be_correlated(self):
        for _ in range(2):
            LOG.invoke(self.root, "engine", "test", {"track": "TESTUI-4"}, lambda: {"status": "failed"})
        first, second = self.rows("TESTUI-4", failures=True)
        self.assertEqual(first["attemptKey"], second["attemptKey"])
        self.assertNotEqual(first["callId"], second["callId"])
        events = self.rows("TESTUI-4")
        self.assertEqual(first["eventId"], events[1]["eventId"])

    def test_project_events_are_not_assigned_to_previous_task(self):
        LOG.invoke(self.root, "engine", "test", {"track": "TESTUI-5"}, lambda: {})
        LOG.invoke(self.root, "engine", "forge_ui_status", {}, lambda: {})
        self.assertEqual(len(self.rows("TESTUI-5")), 2)
        self.assertEqual(len(self.rows()), 2)
        self.assertNotIn("task", self.rows()[0])

    def test_task_cannot_escape_logs_directory(self):
        for task in ("..", "../outside", "C:/outside"):
            path = LOG.log_path(self.root, task)
            path.resolve().relative_to((self.root / ".forge-ui/logs").resolve())
            self.assertIn("_unresolved-", path.as_posix())

    def test_interrupt_is_logged_and_reraised(self):
        def stop():
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            LOG.invoke(self.root, "analysis", "test", {"task": "TESTUI-6"}, stop)
        row = self.rows("TESTUI-6", "analyst", failures=True)[0]
        self.assertEqual(row["event"], "interrupted")

    def test_error_excerpts_mask_tokens_urls_and_dsl(self):
        self.assertEqual(LOG._message("token=super-secret https://example.org/?key=private timed out"), "[REDACTED]")
        text = LOG._message("https://example.org/?key=private timed out")
        self.assertNotIn("example.org", text)
        self.assertIn("timed out", text)
        self.assertEqual(LOG._message('{"pixTreeDslNodes":["private"]}'), "[structured source content omitted]")

    def test_directive_has_explicit_task_context(self):
        LOG.invoke(self.root, "engine", "forge_ui_run", {"directive": "forge-ui: track=TESTUI-7 until=build"},
                   lambda: {"blocked": "no-browser"})
        self.assertEqual(self.rows("TESTUI-7", failures=True)[0]["outcome"], "blocked")

    def test_successes_do_not_rotate_failure_history(self):
        with mock.patch.object(LOG, "MAX_BYTES", 1200):
            LOG.record(self.root, "engine", "finished", task="TESTUI-8", outcome="failed", reason="build failed")
            failure_before = LOG.log_path(self.root, "TESTUI-8", failures=True).read_bytes()
            for _ in range(30):
                LOG.record(self.root, "engine", "finished", task="TESTUI-8", outcome="ok")
            self.assertEqual(LOG.log_path(self.root, "TESTUI-8", failures=True).read_bytes(), failure_before)

    def test_agent_tool_failure_hook_scopes_and_records_exit_code(self):
        spec = importlib.util.spec_from_file_location("ui_attempt_logging_test", HOOKS / "forge-ui-attempt-log.py")
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        (self.root / ".gigacode/extensions/forge-ui").mkdir(parents=True)
        hook.handle(self.root, {"tool_name": "run_shell_command", "tool_input": {"command": "build --feature TESTUI-9"},
                                "tool_response": {"exit_code": 2, "stderr": "Compiler failed: token=secret-value"}})
        failure = self.rows("TESTUI-9", failures=True)[0]
        self.assertEqual(failure["component"], "agent-tool")
        self.assertEqual(failure["counts"]["exitCode"], 2)
        self.assertNotIn("secret-value", json.dumps(failure))
        hook.handle(self.root, {"tool_name": "run_shell_command", "tool_input": {"command": "build"},
                                "tool_response": {"exit_code": 1}})
        self.assertEqual(self.rows(role="system", failures=True)[0]["outcome"], "failed")
        hook.handle(self.root, {"tool_name": "run_shell_command", "tool_input": {"command": "build --feature TESTUI-9"},
                                "tool_response": {"exit_code": 0}})
        self.assertEqual(len(self.rows("TESTUI-9", failures=True)), 1)
        self.assertEqual(hook._scope(self.root, {"command": "build --feature TASK-1 && build --feature TASK-2"}),
                         (None, "system"))

    def test_secrets_are_absent_from_both_logs(self):
        spec = importlib.util.spec_from_file_location("attempt", HOOKS / "forge-ui-attempt-log.py")
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        (self.root / ".gigacode/extensions/forge-ui").mkdir(parents=True)
        for text in ('{"nested":[{"password":"a7pq","token":"b8rs"}]}',
                     'Authorization: Bearer c9tu', 'failed: {"api_key": "d0vw"}',
                     'token=Bearer e1xy', 'Authorization: Basic f2ab',
                     'token=Basic DemoFake123', 'password=firstWord secondWord lastWord',
                     'error: API_KEY = keyPart1 keyPart2', 'auth Basic shortKey'):
            hook.handle(self.root, {"tool_name": "Bash", "tool_input": {"track": "TESTUI-9"},
                                    "tool_response": {"exit_code": 1, "stderr": text}})
        for failures in (False, True):
            rows = self.rows("TESTUI-9", failures=failures)
            self.assertEqual(len(rows), 9)
            self.assertNotRegex(json.dumps(rows), 'a7pq|b8rs|c9tu|d0vw|e1xy|f2ab|DemoFake123|firstWord|secondWord|lastWord|keyPart|shortKey')
        self.assertNotIn("g3cd", LOG._message('failure: {"password":\n "g3cd"}'))
        self.assertIn("timeout", LOG._message({"info": "timeout", "request": {"token": "a7pq"}}))

    def test_analyst_document_failure_is_not_developer(self):
        spec = importlib.util.spec_from_file_location("ui_attempt_analyst_test", HOOKS / "forge-ui-attempt-log.py")
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        from _project import feature_docs_dir
        (self.root / ".gigacode/extensions/forge-ui").mkdir(parents=True)
        document = feature_docs_dir(self.root) / "TESTUI-10/specification.md"
        hook.handle(self.root, {"tool_name": "write_file", "tool_input": {"file_path": str(document)},
                                "tool_response": {"isError": True, "error": "permission denied"}})
        failure = self.rows("TESTUI-10", "analyst", failures=True)[0]
        self.assertEqual(failure["outcome"], "failed")
        self.assertIn("permission denied", str(failure["diagnostics"]))

    def test_log_failure_preserves_result(self):
        with mock.patch.object(LOG, "exclusive_lock", side_effect=OSError("disk full")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(LOG.invoke(self.root, "engine", "forge_ui_status", {}, lambda: 7), 7)

    def test_bounded_rotation(self):
        with mock.patch.object(LOG, "MAX_BYTES", 500):
            for _ in range(30):
                LOG.record(self.root, "engine", "started", operation="forge_ui_status")
        path = LOG.log_path(self.root)
        files = [path, *sorted(path.parent.glob("events.jsonl.*"))]
        self.assertEqual(len(files), 4)
        for file in files:
            self.assertLessEqual(file.stat().st_size, 500)
            for line in file.read_text(encoding="utf-8").splitlines():
                json.loads(line)

    def test_concurrent_processes_write_complete_lines(self):
        code = ("import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
                "import forge_ui_log as L; "
                "[L.record(Path(sys.argv[2]),'engine','started') for _ in range(10)]")
        workers = [subprocess.Popen([sys.executable, "-c", code, str(HOOKS), str(self.root)],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(3)]
        for worker in workers:
            stdout, stderr = worker.communicate(timeout=60)
            self.assertEqual(worker.returncode, 0, stderr)
            self.assertEqual(stdout, b"")
        self.assertEqual(len(self.rows()), 30)

    def test_logs_do_not_invalidate_signature_cache(self):
        spec = importlib.util.spec_from_file_location("ui_guard_logging_test", HOOKS / "ui-guard.py")
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        before = guard._fingerprint(self.root, [])
        LOG.record(self.root, "engine", "started")
        self.assertEqual(guard._fingerprint(self.root, []), before)

    def test_real_dispatch_logs_validation_failure(self):
        sys.path.insert(0, str(HOOKS.parent / "skills/forgeui/scripts"))
        from forge_ui import tools
        with self.assertRaises(Exception):
            tools.call("forge_ui_status", self.root, {"unexpected": True})
        self.assertEqual(self.rows()[-1]["outcome"], "error")


if __name__ == "__main__":
    unittest.main()
