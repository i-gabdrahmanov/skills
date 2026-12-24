#!/usr/bin/env python3
"""Тест резолвинга активной фичи в state-recorder (регрессия P0-3).

Раньше state-recorder писал в namespace 'pipeline' / '' и не находил manifest
feature-pipeline (namespace по slug) — авто-запись состояния молча не работала.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HOOKS = Path(__file__).resolve().parent
sys.path.insert(0, str(HOOKS))
_spec = importlib.util.spec_from_file_location("state_recorder_mod", HOOKS / "state-recorder.py")
SR = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(SR)


class ResolveActiveFeature(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.base = self.root / "ground/statements/feature-pipeline"

    def tearDown(self):
        self._tmp.cleanup()

    def _manifest(self, feature, mtime=None):
        d = self.base / feature
        d.mkdir(parents=True, exist_ok=True)
        mp = d / "manifest.json"
        mp.write_text("{}", encoding="utf-8")
        if mtime is not None:
            os.utime(mp, (mtime, mtime))
        return mp

    def test_no_state_defaults_to_pipeline(self):
        self.assertEqual(SR._resolve_active_feature(self.root), "pipeline")

    def test_picks_newest_manifest(self):
        now = time.time()
        self._manifest("old-feature", mtime=now - 1000)
        self._manifest("new-feature", mtime=now)
        self.assertEqual(SR._resolve_active_feature(self.root), "new-feature")

    def test_ignores_archived(self):
        now = time.time()
        self._manifest("real", mtime=now - 100)
        # archived должен игнорироваться, даже если новее
        d = self.base / "archived"
        d.mkdir(parents=True, exist_ok=True)
        (d / "manifest.json").write_text("{}", encoding="utf-8")
        os.utime(d / "manifest.json", (now, now))
        self.assertEqual(SR._resolve_active_feature(self.root), "real")


class ResolveRunByStep(unittest.TestCase):
    """Origin шага пишется в прогон, которому шаг принадлежит, а не в свежайший по mtime.

    Регрессия (боевой прогон, A8): фикс внутри стори — законные два живых прогона. Пока
    манифест стори свежее, SubagentStop шага `fix-red` писал origin в журнал стори
    («step 'fix-red' not found»), и закрытие фикса вечно упиралось в origin-гейт."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, skill, feature, steps, mtime):
        d = self.root / "ground" / "statements" / skill / feature
        d.mkdir(parents=True, exist_ok=True)
        mp = d / "manifest.json"
        mp.write_text(json.dumps({"skill": skill, "feature": feature,
                                  "steps": [{"id": s, "status": st} for s, st in steps]}),
                      encoding="utf-8")
        os.utime(mp, (mtime, mtime))

    def test_fix_step_goes_to_fix_run_even_if_story_is_fresher(self):
        now = time.time()
        self._run("forgefix", "fix-order-id", [("fix-diag", "completed"),
                                               ("fix-red", "pending")], now - 100)
        self._run("feature-pipeline", "FORGE-2", [("02-sdd", "pending")], now)
        self.assertEqual(SR._owner_run(self.root, "fix-red"), ("forgefix", "fix-order-id"))
        self.assertEqual(SR._owner_run(self.root, "02-sdd"), ("feature-pipeline", "FORGE-2"))

    def test_live_owner_wins_over_completed_one(self):
        """Шаг с тем же id есть у вчерашней (завершённой) фичи и у идущей — пишем в идущую."""
        now = time.time()
        self._run("feature-pipeline", "OLD", [("02-sdd", "completed")], now)
        self._run("feature-pipeline", "NEW", [("02-sdd", "pending")], now - 100)
        self.assertEqual(SR._owner_run(self.root, "02-sdd"), ("feature-pipeline", "NEW"))

    def test_explicit_feature_disambiguates_two_live_runs(self):
        now = time.time()
        for feature in ("A", "B"):
            self._run("feature-pipeline", feature, [("04-build-T6", "pending")], now)
        self.assertIsNone(SR._owner_run(self.root, "04-build-T6"))
        self.assertEqual(SR._owner_run(self.root, "04-build-T6", owner_slug="A"),
                         ("feature-pipeline", "A"))

    def test_unknown_step_has_no_owner(self):
        """Шага нет ни в одном манифесте — evidence писать некуда. Фолбэк на активный прогон
        засорял его журнал чужим origin'ом, а на пустом проекте хук сам создавал фантомный
        namespace feature-pipeline/pipeline (боевой прогон v0.4.6, track F P3-1/P3-2)."""
        now = time.time()
        self._run("feature-pipeline", "ONLY", [("01-grounding", "pending")], now)
        self.assertIsNone(SR._owner_run(self.root, "99-nope"))

    def test_task_judge_does_not_record_build_origin_or_status(self):
        step_id = "04-build-T1"
        self._run("feature-pipeline", "FORGE-1", [(step_id, "pending")], time.time())
        state = self.root / "ground/statements/feature-pipeline/FORGE-1"
        manifest = state / "manifest.json"
        original = manifest.read_bytes()
        for judge, passed in (("build-judge", True), ("reuse-judge", False)):
            verdict = {"step_id": step_id, "judge": judge, "passed": passed}
            payload = json.dumps({"hook_event_name": "SubagentStop", "cwd": str(self.root),
                                  "last_assistant_message": json.dumps(verdict)})
            result = subprocess.run([sys.executable, str(Path(SR.__file__))], input=payload,
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((state / "events.jsonl").exists())
            self.assertEqual(manifest.read_bytes(), original)

    def test_spec_adapter_no_changes_records_origin_and_completes(self):
        from forge_events import origin
        step_id = "06-spec"
        self._run("feature-pipeline", "FORGE-1", [(step_id, "in_progress")], time.time())
        payload = json.dumps({"hook_event_name": "SubagentStop", "cwd": str(self.root),
                              "last_assistant_message": json.dumps({"step_id": step_id,
                                  "status": "completed", "no_changes": True, "files_changed": []})})
        result = subprocess.run([sys.executable, str(Path(SR.__file__))], input=payload,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNotNone(origin(self.root, "feature-pipeline", "FORGE-1", step_id))
        manifest = self.root / "ground/statements/feature-pipeline/FORGE-1/manifest.json"
        self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["steps"][0]["status"], "completed",
                         result.stderr)

    def _post_agent(self, response, **fields):
        if not hasattr(self, "ui_hook"):
            from test_forge_extension import make_ext
            self.ui_hook = make_ext(self.root, "forge-ui") / "hooks/ui-spec-origin.py"
        payload = {"hook_event_name": "PostToolUse", "cwd": str(self.root), "tool_name": "agent",
                   "tool_response": response, "tool_use_id": "call-1", **fields}
        result = subprocess.run([sys.executable, "-X", "utf8", str(self.ui_hook)],
                                input=json.dumps(payload), encoding="utf-8", capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("ошибка обработки", result.stderr)

    def test_ui_spec_approval_without_subagent_stop(self):
        import forge_events as events
        args = (self.root, "forgeui", "UI-1")
        self._run("forgeui", "UI-1", [("ui-spec", "in_progress")], time.time())
        doc = self.root / "docs/feature-pipeline/UI-1/ui-spec.md"
        doc.parent.mkdir(parents=True)
        doc.write_text("# UI-1", encoding="utf-8")
        cmd = [sys.executable, "-X", "utf8", str(SR.UPDATE), "--project", str(self.root),
               "--skill", "forgeui", "--feature", "UI-1", "--step-id", "ui-spec", "--status", "completed"]

        def close():
            return subprocess.run(cmd, capture_output=True, encoding="utf-8", timeout=30)

        events.append_event(*args, "gate", step_id="ui-spec", passed=True)
        self.assertIn("subagent-origin", close().stderr)
        answer = {"llmContent": [{"text": '{"step_id":"ui-spec","status":"completed","feature":"UI-1"}'}]}
        self._post_agent(answer)
        self._post_agent(answer)
        self.assertEqual(len([e for e in events.read_events(*args) if e["kind"] == "origin"]), 1)
        self.assertEqual(events.origin(*args, "ui-spec")["source"], "PostToolUse")
        self.assertIn("ui-spec-approved-UI-1", close().stderr)
        events.append_approval(self.root, "ui-spec-approved-UI-1", approved_by="user", reason="test")
        events.append_event(*args, "gate", step_id="ui-spec", passed=False)
        self.assertIn("passed:false", close().stderr)
        events.append_event(*args, "gate", step_id="ui-spec", passed=True)
        result = close()
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads((self.root / "ground/statements/forgeui/UI-1/manifest.json").read_bytes())
        self.assertEqual(manifest["steps"][0]["status"], "completed")

    def test_post_tool_does_not_trust_prompt_errors_or_other_tools(self):
        self._run("forgeui", "UI-1", [("ui-spec", "pending")], time.time())
        ok = {"step_id": "ui-spec", "status": "completed"}
        self._post_agent(None, tool_input={"prompt": json.dumps(ok)}, last_assistant_message=json.dumps(ok))
        self._post_agent(ok, tool_name="run_shell_command")
        self._post_agent(ok, hook_event_name="PreToolUse")
        self._post_agent({"isError": True, "content": json.dumps(ok)})
        self._post_agent(dict(ok, status="needs_input"))
        self._post_agent(dict(ok, feature="OTHER"))
        self._post_agent(dict(ok, skill="feature-pipeline"))
        self._post_agent(dict(ok, step_id="ui-design"))
        self.assertIsNone(SR.FE.origin(self.root, "forgeui", "UI-1", "ui-spec"))

    def _native_stop(self, result):
        payload = {"hook_event_name": "SubagentStop", "cwd": str(self.root), "agent_id": "native",
                   "last_assistant_message": json.dumps(result)}
        proc = subprocess.run([sys.executable, "-X", "utf8", str(Path(SR.__file__))], input=json.dumps(payload),
                              encoding="utf-8", capture_output=True, check=True, timeout=30)
        self.assertNotIn("ошибка обработки", proc.stderr)

    def test_native_and_post_select_only_the_named_live_ui_step(self):
        for key in ("UI-1", "UI-2"):
            self._run("forgeui", key, [("ui-spec", "in_progress")], time.time())
        other = (self.root, "forgeui", "UI-2")
        doc = self.root / "docs/feature-pipeline/UI-2/ui-spec.md"
        doc.parent.mkdir(parents=True)
        doc.write_text("# UI-2", encoding="utf-8")
        SR.FE.append_event(*other, "gate", step_id="ui-spec", passed=True)
        SR.FE.append_approval(self.root, "ui-spec-approved-UI-2", approved_by="user", reason="test")
        result = {"step_id": "ui-spec", "status": "completed"}
        for answer in (result, dict(result, feature="UNKNOWN")):
            self._native_stop(answer)
            self._post_agent(answer)
        self.assertIsNone(SR.FE.origin(self.root, "forgeui", "UI-1", "ui-spec"))
        self._native_stop(dict(result, feature="UI-1"))
        self.assertIsNotNone(SR.FE.origin(self.root, "forgeui", "UI-1", "ui-spec"))
        self._post_agent(dict(result, feature="UI-1"))
        self.assertIsNone(SR.FE.origin(*other, "ui-spec"))
        manifest = json.loads((self.root / "ground/statements/forgeui/UI-2/manifest.json").read_bytes())
        self.assertEqual(manifest["steps"][0]["status"], "in_progress")

    def test_post_after_native_stop_does_not_duplicate_origin(self):
        args = (self.root, "forgeui", "UI-1")
        self._run("forgeui", "UI-1", [("ui-spec", "in_progress")], time.time())
        result = {"step_id": "ui-spec", "status": "completed"}
        self._native_stop(result)
        self._post_agent(result)
        origins = [e for e in SR.FE.read_events(*args) if e["kind"] == "origin"]
        self.assertEqual([e.get("agent_id") for e in origins], ["native"])
        SR.FE.append_event(*args, "reopen", step_id="ui-spec")
        self._post_agent(result)
        self._native_stop(result)
        self.assertIsNone(SR.FE.origin(*args, "ui-spec"))

    def test_native_after_post_updates_once_and_replay_cannot_restore_origin(self):
        args = (self.root, "forgeui", "UI-1")
        self._run("forgeui", "UI-1", [("ui-spec", "in_progress")], time.time())
        doc = self.root / "docs/feature-pipeline/UI-1/ui-spec.md"
        doc.parent.mkdir(parents=True)
        doc.write_text("# UI-1", encoding="utf-8")
        SR.FE.append_event(*args, "gate", step_id="ui-spec", passed=True)
        SR.FE.append_approval(self.root, "ui-spec-approved-UI-1", approved_by="user", reason="test")
        result = {"step_id": "ui-spec", "status": "completed"}
        self._post_agent(result)
        self._native_stop(result)
        self.assertEqual(sum(e["kind"] == "origin" for e in SR.FE.read_events(*args)), 1)
        manifest = json.loads((self.root / "ground/statements/forgeui/UI-1/manifest.json").read_bytes())
        self.assertEqual(manifest["steps"][0]["status"], "completed")
        SR.FE.append_event(*args, "reopen", step_id="ui-spec")
        self._run("forgeui", "UI-1", [("ui-spec", "in_progress")], time.time())
        self._native_stop(result)
        self.assertIsNone(SR.FE.origin(*args, "ui-spec"))
        self._post_agent(result, tool_use_id="call-2")
        self.assertIsNotNone(SR.FE.origin(*args, "ui-spec"))

    def test_post_tool_selects_story_and_respects_rollback(self):
        for feature in ("UI-1", "UI-2"):
            self._run("forgeui", feature, [("ui-spec", "pending")], time.time())
        result = {"step_id": "ui-spec", "status": "completed"}
        self._post_agent(result)
        args = (self.root, "forgeui", "UI-1")
        self.assertIsNone(SR.FE.origin(*args, "ui-spec"))
        response = {"content": [{"type": "text", "text": json.dumps(dict(result, feature="UI-1"))}]}
        self._post_agent(response, hook_event_name="postToolUse")
        self.assertIsNotNone(SR.FE.origin(*args, "ui-spec"))
        self.assertIsNone(SR.FE.origin(self.root, "forgeui", "UI-2", "ui-spec"))
        SR.FE.append_event(*args, "reopen", step_id="ui-spec")
        self._post_agent(response)
        self.assertIsNone(SR.FE.origin(*args, "ui-spec"))
        self._post_agent(response, tool_use_id="call-2")
        self.assertIsNotNone(SR.FE.origin(*args, "ui-spec"))

    def test_empty_project_gets_no_phantom_namespace(self):
        payload = json.dumps({"hook_event_name": "SubagentStop", "cwd": str(self.root),
                              "last_assistant_message": '{"step_id": "01-grounding", '
                                                        '"status": "completed"}'})
        subprocess.run([sys.executable, str(Path(SR.__file__))], input=payload,
                       capture_output=True, text=True, timeout=60)
        self.assertFalse((self.root / "ground" / "statements").exists(),
                         "хук создал стейт на пустом проекте")


if __name__ == "__main__":
    unittest.main(verbosity=2)
