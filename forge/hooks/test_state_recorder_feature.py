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

    def _pre_agent(self, call):
        start = dict(cwd=str(self.root), hook_event_name="PreToolUse", tool_name="agent",
                     agent_id="orchestrator", tool_call_id=call)
        proc = subprocess.run([sys.executable, "-X", "utf8", str(HOOKS / "context-injector.py")],
                              input=json.dumps(start), capture_output=True, encoding="utf-8", check=True, timeout=30)
        self.assertFalse(proc.stdout)

    def _spec_gate(self, feature="UI-1"):
        path = self.root / "docs/feature-pipeline" / feature / "ui-spec.md"
        SR.FE.append_event(self.root, "forgeui", feature, "gate", step_id="ui-spec", passed=True,
                           ui_spec_sha256=SR.FE.file_sha256(path))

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

        self._spec_gate()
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
        self._spec_gate()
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
        self._post_agent({"status": "needs_input", "content": json.dumps(ok)})
        self._post_agent(dict(ok, status="needs_input"))
        self._post_agent(dict(ok, feature="OTHER"))
        self._post_agent(dict(ok, skill="feature-pipeline"))
        self._post_agent(dict(ok, step_id="ui-design"))
        self.assertIsNone(SR.FE.origin(self.root, "forgeui", "UI-1", "ui-spec"))

    def _native_stop(self, result, **fields):
        payload = {"hook_event_name": "SubagentStop", "cwd": str(self.root), "agent_id": "native",
                   "last_assistant_message": json.dumps(result), **fields}
        proc = subprocess.run([sys.executable, "-X", "utf8", str(Path(SR.__file__))], input=json.dumps(payload),
                              encoding="utf-8", capture_output=True, check=True, timeout=30)
        self.assertNotIn("ошибка обработки", proc.stderr)

    def _approved_ui_spec(self, key):
        self._run("forgeui", key, [("ui-spec", "in_progress")], time.time())
        doc = self.root / "docs/feature-pipeline" / key / "ui-spec.md"
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text("# " + key, encoding="utf-8")
        self._spec_gate(key)
        SR.FE.append_approval(self.root, "ui-spec-approved-" + key, approved_by="user", reason="test")
        return self.root / "ground/statements/forgeui" / key

    def test_incomplete_spec_never_confirms_or_closes_an_approved_step(self):
        folder = self._approved_ui_spec("UI-1")
        before = (folder / "manifest.json").read_bytes()
        for fields in ({"status": "needs_input"}, {"status": "completed", "pending_questions": ["Which?"]},
                       {"status": "unknown"}, {"status": "completed", "passed": False}, {}):
            with self.subTest(fields=fields):
                result = dict(step_id="ui-spec", feature="UI-1", **fields)
                self._native_stop(result)
                self._post_agent(result)
                self.assertIsNone(SR.FE.origin(self.root, "forgeui", "UI-1", "ui-spec"))
                self.assertEqual(before, (folder / "manifest.json").read_bytes())

    def test_questions_in_envelope_or_trailing_error_cancel_draft_in_both_hooks(self):
        folder = self._approved_ui_spec("UI-1")
        draft = json.dumps(dict(step_id="ui-spec", feature="UI-1", status="completed"))
        for response in ({"status": "needs_input", "pending_questions": ["Which?"], "content": draft},
                         draft + '\n{"status":"failed","error":"save failed"}'):
            self._post_agent(response)
            self._native_stop(None, last_assistant_message=response)
            self.assertIsNone(SR.FE.origin(self.root, "forgeui", "UI-1", "ui-spec"))
            self.assertFalse((folder / "ui-spec.json").exists())

    def test_agent_start_in_another_story_overrides_claim_in_spec_answer(self):
        first = (self.root, "forgeui", "UI-1")
        self._approved_ui_spec("UI-1")
        start = dict(cwd=str(self.root), hook_event_name="SubagentStart", agent_id="worker-1", tool_use_id="call-1")
        subprocess.run([sys.executable, "-X", "utf8", str(HOOKS / "context-injector.py")],
                       input=json.dumps(start), capture_output=True, encoding="utf-8", check=True, timeout=30)
        self.assertIn("agent-start", [e["kind"] for e in SR.FE.read_events(*first)])
        self._run("forgeui", "UI-1", [("ui-spec", "completed")], time.time())
        folder = self._approved_ui_spec("UI-2")
        result = dict(step_id="ui-spec", feature="UI-2", status="completed")
        self._post_agent(result)
        self._native_stop(result, agent_id="worker-1")
        self.assertIsNone(SR.FE.origin(self.root, "forgeui", "UI-2", "ui-spec"))
        self.assertFalse((folder / "ui-spec.json").exists())
        self._native_stop(result, agent_id="worker-2")
        self.assertTrue((folder / "ui-spec.json").exists())

    def test_ui_design_obeys_both_feature_keys(self):
        self._run("forgeui", "UI-1", [("ui-design", "completed")], time.time())
        self._run("forgeui", "UI-2", [("ui-design", "in_progress")], time.time())
        args = (self.root, "forgeui", "UI-2")
        SR.FE.append_event(*args, "gate", step_id="ui-design", passed=True)
        result = dict(step_id="ui-design", status="completed")
        for keys in ({"feature": "UI-1"}, {"feature_slug": "UI-1"}, {"feature": "UI-1", "feature_slug": "UI-2"},
                     {"feature": "UI-2", "feature_slug": "UI-1"}, {}):
            self._native_stop(dict(result, **keys))
            self.assertIsNone(SR.FE.origin(*args, "ui-design"), keys)
        self._native_stop(dict(result, feature_slug="UI-2"))
        self.assertIsNotNone(SR.FE.origin(*args, "ui-design"))

    def test_rollback_revokes_spec_and_closing_checks_current_file(self):
        folder = self._approved_ui_spec("UI-1")
        args = (self.root, "forgeui", "UI-1")
        result = dict(step_id="ui-spec", feature="UI-1", status="completed")
        self._native_stop(result, agent_id="before")
        self.assertTrue((folder / "ui-spec.json").exists())
        key = "ui-spec-approved-UI-1"
        SR.FE.append_approval(self.root, "rollback-UI-1-ui-spec", approved_by="user", reason="test")

        def run(script, *params):
            return subprocess.run([sys.executable, "-X", "utf8", str(SR.UPDATE.with_name(script)),
                                   "--project", str(self.root), *params], capture_output=True, encoding="utf-8", timeout=30)

        scope = ("--skill", "forgeui", "--feature", "UI-1")
        rollback = run("rollback.py", *scope, "--to-step", "ui-spec", "--no-code")
        self.assertEqual(rollback.returncode, 0, rollback.stderr)
        self.assertIsNone(SR.FE.approval(self.root, key))
        spec = self.root / "docs/feature-pipeline/UI-1/ui-spec.md"
        spec.write_text("# UI-1 v2", encoding="utf-8")
        self._spec_gate()
        SR.FE.append_event(*args, "agent-start", agent_id="after")
        self._native_stop(result, agent_id="after")
        self.assertFalse((folder / "ui-spec.json").exists())
        self.assertIsNotNone(SR.FE.origin(*args, "ui-spec"))
        grant = ("record_approval.py", "--key", key, "--approved-by", "user", "--reason", "test", "--evidence", "да")
        close = ("update.py", *scope, "--step-id", "ui-spec", "--status", "completed")
        self.assertIn(key, run(*close).stderr)
        self.assertEqual(run(*grant).returncode, 0)
        self.assertEqual(SR.FE.approval(self.root, key)["bound_sha256"], SR.FE.file_sha256(spec))
        spec.write_text("# UI-1 v3", encoding="utf-8")
        self.assertIn("текущую версию", run(*close).stderr)
        self.assertEqual(run(*grant).returncode, 0)
        self.assertIn("record_gate.py", run(*close).stderr)
        self._spec_gate()
        closed = run(*close)
        self.assertEqual(closed.returncode, 0, closed.stderr)

    def test_real_spec_gate_must_check_the_approved_file_without_concurrent_edits(self):
        import runpy
        scripts = HOOKS.parent / "skills/forgeui/scripts"
        good = runpy.run_path(str(scripts / "test_check_ui_spec.py"))["GOOD"]
        self._run("forgeui", "UI-1", [("ui-spec", "in_progress")], time.time())
        spec = self.root / "docs/feature-pipeline/UI-1/ui-spec.md"
        spec.parent.mkdir(parents=True)
        spec.write_text(good, encoding="utf-8")
        scope = ("--skill", "forgeui", "--feature", "UI-1", "--step-id", "ui-spec")
        checker = scripts / "check_ui_spec.py"
        cmd = f'"{Path(sys.executable).as_posix()}" "{checker.as_posix()}" "{spec.parent.as_posix()}" --project "{self.root.as_posix()}"'

        def run(script, *params, ok=True):
            proc = subprocess.run([sys.executable, "-X", "utf8", str(SR.UPDATE.with_name(script)), "--project",
                                   str(self.root), *params], capture_output=True, encoding="utf-8", timeout=30)
            self.assertEqual(proc.returncode == 0, ok, proc.stdout + proc.stderr)
            return proc

        gate = ("record_gate.py", *scope, "--cmd")
        approve = ("record_approval.py", "--key", "ui-spec-approved-UI-1", "--approved-by", "user", "--reason", "test")
        close = ("update.py", *scope, "--status", "completed")
        run(*gate, cmd)
        self._post_agent(dict(step_id="ui-spec", feature="UI-1", status="completed", scenarios=2))
        spec.write_text(good.split("## Сценарии")[0], encoding="utf-8")
        run(*approve)
        self.assertIn("текущую версию", run(*close, ok=False).stderr)
        run(*gate, cmd, ok=False)
        spec.write_text(good, encoding="utf-8")
        run(*approve)
        (self.root / "edit.py").write_text("from pathlib import Path\nPath('docs/feature-pipeline/UI-1/ui-spec.md').write_text('changed')\n",
                                           encoding="utf-8")
        run(*gate, cmd + f' && "{Path(sys.executable).as_posix()}" edit.py', ok=False)
        self.assertFalse(SR.FE.gate(self.root, "forgeui", "UI-1", "ui-spec")["passed"])
        spec.write_text(good, encoding="utf-8")
        run(*gate, cmd)
        run(*close)

    def test_unstarted_late_stop_cannot_be_first_origin_after_retry(self):
        folder = self._approved_ui_spec("UI-1")
        old = dict(step_id="ui-spec", feature="UI-1", status="completed", scenarios=2)
        self._post_agent(old)
        cmd = [sys.executable, "-X", "utf8", str(SR.UPDATE), "--project", str(self.root), "--skill", "forgeui",
               "--feature", "UI-1", "--step-id", "ui-spec", "--status"]
        for status in ("completed", "in_progress"):
            proc = subprocess.run(cmd + [status], capture_output=True, encoding="utf-8", timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        (self.root / "docs/feature-pipeline/UI-1/ui-spec.md").write_text("# Three", encoding="utf-8")
        self._spec_gate()
        SR.FE.append_approval(self.root, "ui-spec-approved-UI-1", approved_by="user", reason="test")
        self._native_stop(old, agent_id="old-worker")
        self.assertIsNone(SR.FE.origin(self.root, "forgeui", "UI-1", "ui-spec"))
        self.assertFalse((folder / "ui-spec.json").exists())
        self.assertEqual(json.loads((folder / "manifest.json").read_bytes())["steps"][0]["status"], "in_progress")
        SR.FE.append_event(self.root, "forgeui", "UI-1", "agent-start", agent_id="current")
        self._native_stop(dict(old, scenarios=3), agent_id="current")
        self.assertEqual(json.loads((folder / "ui-spec.json").read_bytes())["scenarios"], 3)

    def test_late_post_with_disjoint_id_cannot_certify_a_new_spec(self):
        args = (self.root, "forgeui", "UI-1")
        self._approved_ui_spec("UI-1")
        old = dict(step_id="ui-spec", feature="UI-1", status="completed", scenarios=2)
        self._native_stop(old, agent_id="before")
        cmd = [sys.executable, "-X", "utf8", str(SR.UPDATE), "--project", str(self.root), "--skill", "forgeui",
               "--feature", "UI-1", "--step-id", "ui-spec", "--status"]

        def update(status):
            return subprocess.run(cmd + [status], capture_output=True, encoding="utf-8", timeout=30)

        self.assertEqual(update("in_progress").returncode, 0)
        (self.root / "docs/feature-pipeline/UI-1/ui-spec.md").write_text("# Three", encoding="utf-8")
        self._spec_gate()
        SR.FE.append_approval(self.root, "ui-spec-approved-UI-1", approved_by="user", reason="test")
        self._pre_agent("current")
        self._post_agent(old, tool_use_id="late", agent_id="orchestrator")
        self.assertIsNone(SR.FE.origin(*args, "ui-spec"))
        self.assertIn("subagent-origin", update("completed").stderr)
        self._post_agent(dict(old, scenarios=3), tool_use_id="current")
        self.assertEqual(SR.FE.origin(*args, "ui-spec")["tool_use_id"], "current")
        self.assertEqual(update("completed").returncode, 0)

    def test_conflicting_post_results_require_orchestrator_even_if_first_stop_matches(self):
        folder = self._approved_ui_spec("UI-1")
        old = dict(step_id="ui-spec", feature="UI-1", status="completed", scenarios=2)
        new = dict(old, scenarios=3)
        self._post_agent(old)
        self._post_agent(new, tool_use_id="call-2")
        self._native_stop(old, agent_id="first")
        self._native_stop(new, agent_id="second")
        self.assertTrue(SR.FE.ui_spec_conflict(SR.FE.read_events(self.root, "forgeui", "UI-1")))
        self.assertFalse((folder / "ui-spec.json").exists())
        self.assertEqual(json.loads((folder / "manifest.json").read_bytes())["steps"][0]["status"], "in_progress")
        cmd = [sys.executable, "-X", "utf8", str(SR.UPDATE), "--project", str(self.root), "--skill", "forgeui",
               "--feature", "UI-1", "--step-id", "ui-spec", "--status", "completed"]
        # Процесс первого Stop мог запуститься до того, как хук обнаружил конфликт.
        blocked = subprocess.run(cmd + ["--expected-attempt", "-1"], capture_output=True, encoding="utf-8", timeout=30)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("расходятся", blocked.stderr)
        resolved = subprocess.run(cmd + ["--output-json", json.dumps(new)], capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(resolved.returncode, 0, resolved.stderr)
        self.assertEqual(json.loads((folder / "ui-spec.json").read_bytes()), new)

    def test_matching_late_stop_cannot_close_a_newly_approved_different_spec(self):
        folder = self._approved_ui_spec("UI-1")
        old = dict(step_id="ui-spec", feature="UI-1", status="completed", scenarios=2)
        self._post_agent(old)
        (self.root / "docs/feature-pipeline/UI-1/ui-spec.md").write_text("# Three", encoding="utf-8")
        self._spec_gate()
        SR.FE.append_approval(self.root, "ui-spec-approved-UI-1", approved_by="user", reason="test")
        self._native_stop(old)
        self.assertFalse((folder / "ui-spec.json").exists())
        self.assertEqual(json.loads((folder / "manifest.json").read_bytes())["steps"][0]["status"], "in_progress")

    def test_conflict_between_native_stop_and_post_also_survives_replay(self):
        folder = self._approved_ui_spec("UI-1")
        old = dict(step_id="ui-spec", feature="UI-1", status="completed", scenarios=2)
        self._post_agent(old)
        self._native_stop(dict(old, scenarios=3))
        self._native_stop(old, agent_id="other")
        self.assertTrue(SR.FE.ui_spec_conflict(SR.FE.read_events(self.root, "forgeui", "UI-1")))
        self.assertFalse((folder / "ui-spec.json").exists())

    def test_ui_errors_and_cancelled_events_cannot_certify_success(self):
        for step, event, answer in (("ui-design", dict(success=False, error="write failed"), {}),
                                   ("ui-build", dict(status="cancelled"), {}),
                                   ("ui-verify", {}, dict(success=False, error="report failed"))):
            with self.subTest(step=step):
                self._run("forgeui", "UI-1", [(step, "in_progress")], time.time())
                SR.FE.append_event(self.root, "forgeui", "UI-1", "gate", step_id=step, passed=True)
                self._native_stop(dict(step_id=step, status="completed", feature="UI-1", **answer), agent_id=step, **event)
                self.assertIsNone(SR.FE.origin(self.root, "forgeui", "UI-1", step))
        self._native_stop(dict(step_id="ui-verify", status="failed", feature="UI-1", error="report failed"), agent_id="failed")
        self.assertEqual(SR.FE.read_events(self.root, "forgeui", "UI-1")[-1]["kind"], "agent-failed")

    def test_legacy_delivery_cannot_move_to_the_next_story(self):
        first = self._approved_ui_spec("UI-1")
        result = {"step_id": "ui-spec", "status": "completed"}
        self._native_stop(result)
        self.assertTrue((first / "ui-spec.json").is_file())
        second = self._approved_ui_spec("UI-2")
        before = (second / "manifest.json").read_bytes()
        self._native_stop(result)
        self._post_agent(result)
        self._native_stop(dict(result, feature="UI-1"))
        self.assertIsNone(SR.FE.origin(self.root, "forgeui", "UI-2", "ui-spec"))
        self.assertEqual(before, (second / "manifest.json").read_bytes())
        self._native_stop(dict(result, feature="UI-2"), agent_id="next")
        self.assertTrue((second / "ui-spec.json").is_file())

    def test_late_stop_cannot_replace_new_spec_after_reopen(self):
        args = (self.root, "forgeui", "UI-1")
        folder = self._approved_ui_spec("UI-1")
        old = dict(step_id="ui-spec", feature="UI-1", status="completed", scenarios=1)
        new = dict(old, scenarios=5)
        self._post_agent(old)
        SR.FE.append_event(*args, "reopen", step_id="ui-spec")
        self._spec_gate()
        self._pre_agent("call-2")
        self._post_agent(new, tool_use_id="call-2")
        self._native_stop(old, agent_id="late-disjoint")
        self.assertFalse((folder / "ui-spec.json").exists())
        self._native_stop(old, tool_use_id="call-1")
        self.assertFalse((folder / "ui-spec.json").exists())
        self.assertEqual(SR.FE.origin(*args, "ui-spec")["tool_use_id"], "call-2")
        self._native_stop(new, tool_call_id="call-2", agent_id="current")
        self.assertEqual(json.loads((folder / "ui-spec.json").read_bytes()), new)

    def test_disjoint_ids_can_confirm_the_same_result_after_reopen(self):
        args = (self.root, "forgeui", "UI-1")
        folder = self._approved_ui_spec("UI-1")
        result = dict(step_id="ui-spec", feature="UI-1", status="completed", scenarios=5)
        self._post_agent(dict(result, scenarios=1))
        SR.FE.append_event(*args, "reopen", step_id="ui-spec")
        self._spec_gate()
        self._pre_agent("call-2")
        self._post_agent(result, tool_use_id="call-2")
        self._native_stop(dict(reversed(list(result.items()))), agent_id="worker-2")
        self.assertEqual(json.loads((folder / "ui-spec.json").read_bytes()), result)

    def test_native_and_post_select_only_the_named_live_ui_step(self):
        for key in ("UI-1", "UI-2"):
            self._run("forgeui", key, [("ui-spec", "in_progress")], time.time())
        other = (self.root, "forgeui", "UI-2")
        doc = self.root / "docs/feature-pipeline/UI-2/ui-spec.md"
        doc.parent.mkdir(parents=True)
        doc.write_text("# UI-2", encoding="utf-8")
        self._spec_gate("UI-2")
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
        self._spec_gate()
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
        self._pre_agent("call-2")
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
        SR.FE.append_event(*args, "agent-start", tool_use_id="call-2")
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
