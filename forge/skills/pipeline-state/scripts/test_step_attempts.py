"""Границы попыток на настоящих CLI и хуках. Гейты и вердикты — тестовые события."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOOKS = HERE.parents[2] / "hooks"
sys.path.insert(0, str(HOOKS))
import forge_events as FE  # noqa: E402

SKILL = "feature-pipeline"
FIRST, SECOND = "TASK-1", "TASK-2"
SPEC, VERIFY = "06-spec", "05-tests"


class Attempts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "ground").mkdir()
        (self.root / "ground/policy.json").write_text('{"version":2}', encoding="utf-8")

    def cli(self, name, *args, key=FIRST, code=0):
        proc = subprocess.run([sys.executable, "-B", str(HERE / (name + ".py")), "--project", str(self.root),
                               "--skill", SKILL, "--feature", key, *args], capture_output=True, encoding="utf-8",
                              timeout=30)
        self.assertEqual(proc.returncode, code, proc.stderr)
        return proc

    def path(self, key):
        return FE.events_path(self.root, SKILL, key).with_name("manifest.json")

    def setup_step(self, key=FIRST, step=SPEC):
        self.cli("init", "--from-phases", key=key)
        path = self.path(key)
        manifest = json.loads(path.read_bytes())
        status = "completed"
        for item in manifest["steps"]:
            if item["id"] == step:
                item["status"] = "in_progress"
                status = "pending"
            else:
                item["status"] = status
        path.write_text(json.dumps(manifest), encoding="utf-8")

    def step(self, key=FIRST, step=SPEC):
        return next(s for s in json.loads(self.path(key).read_bytes())["steps"] if s["id"] == step)

    def update(self, status, step=SPEC, key=FIRST, code=0):
        return self.cli("update", "--step-id", step, "--status", status, key=key, code=code)

    def judge(self, key=FIRST, name="spec-judge"):
        FE.append_event(self.root, SKILL, key, "judge", judge=name, passed=True, verdict="PASS")

    def hook(self, agent, *, start=False, step=SPEC, status="completed", fields=None, call=None, transcript=None):
        data = dict(cwd=str(self.root), agent_id=agent, tool_use_id=call, agent_transcript_path=transcript,
                    hook_event_name="SubagentStart" if start else "SubagentStop")
        if not start:
            obj = dict(step_id=step, **(fields or {}))
            if status is not None:
                obj["status"] = status
            data["last_assistant_message"] = json.dumps(obj)
        script = "context-injector.py" if start else "state-recorder.py"
        p = subprocess.run([sys.executable, "-B", str(HOOKS / script)], input=json.dumps(data),
                           capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("ошибка обработки", p.stderr)
        self.assertNotIn("не удалось записать", p.stderr)

    def test_verify_requires_fresh_origin_gate_and_judge(self):
        self.setup_step(step=VERIFY)
        run = self.root, SKILL, FIRST
        self.judge(name="coverage-judge")
        FE.append_event(*run, "gate", step_id=VERIFY, passed=True)
        self.hook("old", step=VERIFY)
        self.assertEqual(self.step(step=VERIFY)["status"], "completed")
        self.update("in_progress", VERIFY)
        self.assertIsNone(FE.origin(*run, VERIFY))
        self.assertIsNone(FE.gate(*run, VERIFY))
        self.assertIsNone(FE.judge(*run, "coverage-judge"))
        self.assertNotIn("output_file", self.step(step=VERIFY))
        self.update("completed", VERIFY, code=2)
        self.hook("new", start=True)
        self.hook("new", step=VERIFY, status="unit-done")
        self.assertEqual(FE.origin(*run, VERIFY)["agent_id"], "new")
        self.update("completed", VERIFY, code=2)
        FE.append_event(*run, "gate", step_id=VERIFY, passed=True)
        self.update("completed", VERIFY, code=2)
        self.judge(name="coverage-judge")
        self.update("completed", VERIFY)

    def test_questions_and_unknown_status_cannot_certify_step(self):
        self.setup_step()
        self.judge()
        for i, status in enumerate(("needs_input", "needs_scope", None, "draft", "completed")):
            with self.subTest(status=status):
                fields = {} if status != "completed" else {"pending_questions": [{"question": "Which API?"}]}
                self.hook(str(i), status=status, fields=fields)
                self.assertIsNone(FE.origin(self.root, SKILL, FIRST, SPEC))
                self.assertEqual(self.step()["status"], "in_progress")
        self.hook("answered")
        self.assertEqual(self.step()["status"], "completed")

    def test_replay_after_switch_does_not_certify_another_story(self):
        self.setup_step()
        self.judge()
        self.hook("old")
        self.setup_step(SECOND)
        self.hook("old")
        self.assertIsNone(FE.origin(self.root, SKILL, SECOND, SPEC))
        self.judge(SECOND)
        self.update("completed", key=SECOND, code=2)
        self.hook("new", fields=dict(skill=SKILL, feature_slug=SECOND))
        self.assertEqual(self.step(SECOND)["status"], "completed")

    def test_delayed_first_stop_belongs_to_story_at_start(self):
        self.setup_step()
        self.hook("late", start=True)
        self.judge()
        self.hook("other")
        self.setup_step(SECOND)
        self.judge(SECOND)
        self.hook("late")
        self.assertEqual(self.step(SECOND)["status"], "in_progress")
        self.assertIsNone(FE.origin(self.root, SKILL, SECOND, SPEC))

    def test_rollback_rejects_replay_and_late_first_delivery(self):
        self.setup_step()
        self.hook("late", start=True)
        self.judge()
        self.hook("old")
        FE.append_approval(self.root, f"rollback-{FIRST}-{SPEC}", approved_by="user", reason="fixture")
        self.cli("rollback", "--to-step", SPEC, "--no-code")
        self.judge()
        self.hook("old")
        self.hook("late")
        self.assertIsNone(FE.origin(self.root, SKILL, FIRST, SPEC))
        self.update("completed", code=2)
        self.hook("fresh", start=True)
        self.hook("fresh")
        self.assertEqual(self.step()["status"], "completed")

    def test_duplicate_stop_is_atomic(self):
        self.setup_step()
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.hook, ["same"] * 4))
        events = FE.read_events(self.root, SKILL, FIRST)
        self.assertEqual(sum(event["kind"] == "origin" for event in events), 1)
        self.assertEqual(self.step()["status"], "in_progress")

    def test_tool_call_fallback_and_delayed_update(self):
        self.setup_step()
        self.judge()
        self.hook(None, call="first")
        self.update("pending")
        self.hook(None, call="first")
        self.assertIsNone(FE.origin(self.root, SKILL, FIRST, SPEC))
        self.hook(None, call="fresh", status="unit")
        self.judge()
        self.cli("update", "--step-id", SPEC, "--status", "completed", "--expected-attempt", "-1", code=2)
        self.update("completed")

    def test_reopened_step_needs_an_identifiable_delivery(self):
        self.setup_step()
        self.judge()
        self.hook(None)
        self.assertEqual(self.step()["status"], "completed")
        self.update("in_progress")
        self.judge()
        self.hook(None)
        self.assertEqual(self.step()["status"], "in_progress")
        self.hook(None, transcript="worker-2.jsonl")
        self.assertEqual(self.step()["status"], "completed")
        self.update("in_progress")
        self.hook(None, transcript="worker-2.jsonl")
        self.assertIsNone(FE.origin(self.root, SKILL, FIRST, SPEC))

    def test_retry_rejects_late_first_stop_but_accepts_next_worker(self):
        self.setup_step()
        self.hook("old", start=True)
        self.judge()
        self.hook("fast")
        self.update("pending")
        self.hook("old")
        self.assertIsNone(FE.origin(self.root, SKILL, FIRST, SPEC))
        self.judge()
        self.hook("fresh", start=True)
        self.hook("fresh")
        self.assertEqual(self.step()["status"], "completed")

    def test_closed_step_cannot_be_overwritten_by_another_agent(self):
        self.setup_step()
        self.judge()
        self.hook("first")
        self.hook("late", status="failed")
        self.assertEqual(self.step()["status"], "completed")
        self.assertEqual(FE.origin(self.root, SKILL, FIRST, SPEC)["agent_id"], "first")

    def test_reopen_does_not_invalidate_other_step(self):
        self.setup_step()
        run = self.root, SKILL, FIRST
        self.judge()
        self.judge(name="coverage-judge")
        FE.append_event(*run, "origin", step_id=VERIFY, agent_id="other")
        FE.append_event(*run, "gate", step_id=VERIFY, passed=True)
        self.hook("done")
        self.update("pending")
        self.assertIsNone(FE.judge(*run, "spec-judge"))
        self.assertTrue(FE.judge(*run, "coverage-judge")["passed"])
        self.assertTrue(FE.gate(*run, VERIFY)["passed"])
        self.assertEqual(FE.origin(*run, VERIFY)["agent_id"], "other")

    def test_failed_result_does_not_count_as_completion(self):
        self.setup_step()
        self.hook("failed", status="failed")
        self.assertEqual(self.step()["status"], "failed")
        self.assertIsNone(FE.origin(self.root, SKILL, FIRST, SPEC))
        self.update("in_progress")
        self.hook("failed", status="failed")
        self.assertEqual(self.step()["status"], "in_progress")


if __name__ == "__main__":
    unittest.main()
