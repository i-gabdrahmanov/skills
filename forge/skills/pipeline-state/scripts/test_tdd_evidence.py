"""Проверки TDD через штатные CLI и отдельный проект без Gradle."""
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "hooks"))
import forge_events as FE

RED, BUILD = "04-test-T1", "04-build-T1"


class TddEvidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.scope = self.root, "feature-pipeline", "demo"
        self.path = FE.state_dir(*self.scope) / "manifest.json"
        self.path.parent.mkdir(parents=True)
        (self.root / "ground/pipeline.json").write_text(json.dumps({
            "docs": {"mode": "in-repo", "docs_path": "docs", "feature_subdir": "feature-pipeline"}
        }), encoding="utf-8")
        self.production = self.root / "src/main/java/Price.java"
        self.test = self.root / "src/test/java/PriceTest.java"
        for p in (self.production, self.test):
            p.parent.mkdir(parents=True)
        self.production.write_text("return 0;", encoding="utf-8")
        self.test.write_text("// @acceptance demo:T1.1\nvoid price() { assertEquals(42, price()); }",
                             encoding="utf-8")
        self.plan = self.root / "docs/feature-pipeline/demo/task-plan.json"
        self.plan.parent.mkdir(parents=True)
        self.plan.write_text(json.dumps({"feature_slug": "demo", "tasks": [
            {"id": "T1", "layers": ["service"], "artifacts": ["Price.java"],
             "acceptance": ["price is 42"]}]}), encoding="utf-8")
        self.path.write_text(json.dumps({"feature": "demo", "steps": [
            {"id": RED, "status": "pending"},
            {"id": BUILD, "status": "pending", "depends_on": [RED]},
            {"id": "05-tests", "status": "pending", "depends_on": [BUILD]},
            {"id": "04-build-T2", "status": "completed"}]}), encoding="utf-8")
        for step in (RED, BUILD):
            FE.append_event(*self.scope, "origin", step_id=step,
                            test_files=["src/test/java/PriceTest.java"])
        for name in ("check_acceptance", "check_tests_red"):
            (self.root / (name + ".py")).write_text("raise SystemExit(0)", encoding="utf-8")

    def cli(self, name, step, *args, code=0):
        proc = subprocess.run([sys.executable, "-B", str(HERE / (name + ".py")),
                               "--project", str(self.root), "--skill", "feature-pipeline",
                               "--feature", "demo", "--step-id", step, *args],
                              capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        return proc.stderr

    def record(self, step, plan=None, root=None, code=0):
        script = "check_tests_red.py" if step == RED else "check_acceptance.py"
        cmd = [sys.executable, script, str(plan or self.plan), "--task", "T1",
               "--root", str(root or self.root)]
        if step == BUILD:
            cmd += ["--expect", "green"]
        return self.cli("record_gate", step, "--cmd", shlex.join(cmd), code=code)

    def close(self, step, code=0):
        return self.cli("update", step, "--status", "completed", code=code)

    def red(self):
        self.record(RED)
        self.close(RED)

    def test_foreign_plan_or_root(self):
        wrong = self.plan.parent.parent / "other/task-plan.json"
        wrong.parent.mkdir()
        wrong.write_bytes(self.plan.read_bytes())
        for step in (RED, BUILD):
            self.record(step, plan=wrong, code=2)
            self.record(step, root=self.root.parent, code=2)
            self.assertIsNone(FE.gate(*self.scope, step))

    def test_build_waits_for_red(self):
        self.assertIn(RED, self.close(BUILD, code=2))
        self.assertIn(RED, self.cli("update", BUILD, "--status", "in_progress", code=2))

    def test_change_during_gate_does_not_get_a_pass(self):
        (self.root / "check_tests_red.py").write_text(
            "from pathlib import Path\n"
            "Path('src/test/java/PriceTest.java').write_text('class Changed {}', encoding='utf-8')\n",
            encoding="utf-8")
        self.record(RED, code=1)
        self.assertFalse(FE.gate(*self.scope, RED)["passed"])
        self.close(RED, code=2)

    def test_reopening_invalidates_only_descendants(self):
        self.red()
        self.production.write_text("return 42;", encoding="utf-8")
        self.record(BUILD)
        self.close(BUILD)
        self.cli("update", RED, "--status", "pending")
        states = {s["id"]: s["status"] for s in json.loads(self.path.read_bytes())["steps"]}
        self.assertEqual(states[BUILD], "pending")
        self.assertEqual(states["04-build-T2"], "completed")
        self.assertIsNone(FE.gate(*self.scope, BUILD))
        self.assertIsNone(FE.origin(*self.scope, BUILD))

    def test_new_test_cannot_change_after_red(self):
        self.red()
        self.test.write_text(self.test.read_text(encoding="utf-8").replace("42", "0"), encoding="utf-8")
        self.record(BUILD)
        self.assertIn("RED", self.close(BUILD, code=2))

    def test_code_and_plan_must_match_the_successful_run(self):
        self.red()
        self.production.write_text("return 42;", encoding="utf-8")
        self.record(BUILD)
        self.production.write_text("return 99;", encoding="utf-8")
        self.close(BUILD, code=2)
        self.production.write_text("return 42;", encoding="utf-8")
        self.plan.write_text(self.plan.read_text(encoding="utf-8").replace("42", "99"), encoding="utf-8")
        self.close(BUILD, code=2)


if __name__ == "__main__":
    unittest.main()
