#!/usr/bin/env python3
"""C1: две фичи в работе одновременно не затирают фазовое состояние друг друга.

История: сперва gate.json был глобальным (ground/phases/gate.json) — вторая фича
пересобирала его из своего манифеста, стирая прогресс первой; потом кэш развели по
фичам. Сейчас кэша нет вовсе — состояние ВЫЧИСЛЯЕТСЯ из манифеста фичи, и изоляция
следует из того, что манифест у каждой фичи свой. Тест проверяет именно инвариант
изоляции, а не наличие файлов.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
INIT = REPO / "skills/pipeline-state/scripts/init.py"
UPDATE = REPO / "skills/pipeline-state/scripts/update.py"
ADD = REPO / "skills/feature-pipeline/scripts/add_steps.py"
PAUSE = REPO / "skills/pipeline-state/scripts/pause.py"

sys.path.insert(0, str(REPO / "skills/feature-pipeline/scripts"))
import pipeline_phases as _pp  # noqa: E402
import forge_events as FE  # noqa: E402
sys.path.insert(0, str(UPDATE.parent))
import tdd_inputs  # noqa: E402

STATIC = [
    {"id": "00-brd", "depends_on": []},
    {"id": "01-grounding", "depends_on": []},
    {"id": "02-design", "depends_on": []},
    {"id": "02-eval-plan", "depends_on": []},
    {"id": "03-jira", "depends_on": []},
    {"id": "05-tests", "depends_on": []},
    {"id": "06-spec", "depends_on": []},
]
DYN = [
    {"id": "04-test-TASK1", "depends_on": []},
    {"id": "04-build-TASK1", "depends_on": []},
]
JUDGES = ["brd-judge", "eval-judge", "coverage-judge", "spec-judge", "red-judge"]
ALL_STEPS = [s["id"] for s in STATIC] + [s["id"] for s in DYN]


def _run(args, cwd):
    return subprocess.run([sys.executable, *map(str, args)], cwd=str(cwd),
                          capture_output=True, text=True, timeout=60)


class MultiFeatureGate(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.proj = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _setup_feature(self, feat):
        docs = self.proj / "docs/feature-pipeline" / feat
        docs.mkdir(parents=True, exist_ok=True)
        (docs / "task-plan.json").write_text('{"tasks":[{"id":"TASK1"}]}', encoding="utf-8")
        for name in ("sdd.md", "tech-design.md"):
            (docs / name).write_text("fixture", encoding="utf-8")
        inputs = FE.design_judge_inputs(docs)
        r = _run([INIT, "--project", self.proj, "--skill", "feature-pipeline",
                  "--feature", feat, "--steps", json.dumps(STATIC)], self.proj)
        self.assertEqual(r.returncode, 0, f"init {feat}: {r.stderr}")
        _run([ADD, "--skill", "feature-pipeline", "--feature", feat,
              "--steps", json.dumps(DYN)], self.proj)
        jdir = self.proj / "ground/statements/feature-pipeline" / feat / "judges"
        jdir.mkdir(parents=True, exist_ok=True)
        for n in JUDGES:
            # реалистичный вердикт run_judge (verdict/passed/checks/summary) — schema-sanity update.py
            (jdir / f"{n}.json").write_text(json.dumps(
                {"produced_by": "run_judge", "judge": n, "verdict": "PASS", "passed": True,
                 "checks": [], "summary": "ok"}), encoding="utf-8")
        FE.append_event(self.proj, "feature-pipeline", feat, "judge", judge="design-judge",
                        step_id="02-design", layer="final", passed=True, verdict="PASS", **inputs)
        for name in FE.TASK_JUDGES:
            FE.append_event(self.proj, "feature-pipeline", feat, "judge", judge=name,
                            step_id="04-build-TASK1", layer="final", passed=True, verdict="PASS")
        FE.append_event(self.proj, "feature-pipeline", feat, "judge", judge="red-judge",
                        step_id="04-test-TASK1", layer="final", passed=True, verdict="PASS")
        FE.append_approval(self.proj, f"design-approved-{feat}", design_sha256=inputs["design_sha256"])
        # маркеры утверждения доков (их пишет record_approval после «да» пользователя) —
        # update._check_doc_approval не закроет 00-brd/02-sdd без них
        appr = self.proj / "ground/approvals"
        appr.mkdir(parents=True, exist_ok=True)
        for doc in ("brd", "sdd"):
            key = f"{doc}-approved-{feat}"
            (appr / f"{key}.json").write_text(json.dumps(
                {"produced_by": "record_approval", "key": key, "approved_by": "user",
                 "reason": "test"}), encoding="utf-8")
        # Содержательная выжимка (проектная, не пофичевая) — update._check_grounding_substance
        # не закроет 01-grounding без неё.
        sa = self.proj / "ground/inventory"
        sa.mkdir(parents=True, exist_ok=True)
        (sa / "grounding-excerpt.json").write_text(json.dumps(
            {"modules": [{"name": "svc"}], "entities": [{"name": "Foo"}]}), encoding="utf-8")

    def _gate(self, feat):
        """Фазовое состояние фичи — деривация из её манифеста (pipeline_phases.live_state)."""
        manifest = json.loads(
            (self.proj / "ground/statements/feature-pipeline" / feat / "manifest.json")
            .read_text(encoding="utf-8"))
        return _pp.live_phase_decision(manifest)

    def _close_all(self, feat):
        odir = self.proj / "ground/statements/feature-pipeline" / feat / "_origins"
        odir.mkdir(parents=True, exist_ok=True)
        gdir = self.proj / "ground/statements/feature-pipeline" / feat / "gates"
        gdir.mkdir(parents=True, exist_ok=True)
        for sid in ALL_STEPS:
            # evidence-маркер, который пишет state-recorder на реальном SubagentStop —
            # update._check_subagent_origin требует его для subagent-фаз (а не флаг --closed-by)
            (odir / f"{sid}.json").write_text(json.dumps({"step_id": sid}), encoding="utf-8")
            # gate-result evidence (пишет record_gate.py) — нужен build/verify-шагам
            record = {"produced_by": "record_gate", "step_id": sid, "passed": True}
            if sid.startswith(("04-test-", "04-build-")):
                record["inputs"] = tdd_inputs.snapshot(self.proj, "feature-pipeline", feat, sid)
            (gdir / f"{sid}.json").write_text(json.dumps(record), encoding="utf-8")
            r = _run([UPDATE, "--project", self.proj, "--skill", "feature-pipeline",
                      "--feature", feat, "--step-id", sid, "--status", "completed",
                      "--closed-by", "subagent",  # как state-recorder на SubagentStop (C3)
                      "--output-json", json.dumps({"step_id": sid})], self.proj)
            self.assertEqual(r.returncode, 0, f"{feat}/{sid}: {r.stderr or r.stdout}")

    def _pause(self, feat):
        """Пауза по согласию пользователя: маркер pause-<feat> (как его пишет record_approval)."""
        key = f"pause-{feat}"
        appr = self.proj / "ground/approvals"
        appr.mkdir(parents=True, exist_ok=True)
        (appr / f"{key}.json").write_text(json.dumps(
            {"produced_by": "record_approval", "key": key, "approved_by": "user",
             "reason": "test"}), encoding="utf-8")
        r = _run([PAUSE, "--project", self.proj, "pause", feat, "--reason", "другая фича"],
                 self.proj)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_two_features_isolated(self):
        # Живым прогон в репозитории может быть один: вторую фичу начинают, поставив первую
        # на паузу (init.py иначе отказывает). Изоляция фазового состояния — в обе стороны.
        self._setup_feature("KID-1")
        self._pause("KID-1")
        self._setup_feature("KID-2")

        # Кэша фазовой машины на диске нет вообще — ни общего, ни пофичного.
        self.assertEqual(list(self.proj.glob("ground/phases/**/gate.json")), [])

        # завершаем KID-2 полностью
        self._close_all("KID-2")
        self.assertEqual(self._gate("KID-2")["current_phase"], "")

        # KID-1 не затронута работой KID-2
        self.assertNotEqual(self._gate("KID-1")["current_phase"], "",
                            "фазовое состояние KID-1 затронуто работой KID-2 (C1 регресс)")

        # возвращаем KID-1 и завершаем — KID-2 остаётся завершённой
        r = _run([PAUSE, "--project", self.proj, "resume", "KID-1"], self.proj)
        self.assertEqual(r.returncode, 0, r.stderr)
        self._close_all("KID-1")
        self.assertEqual(self._gate("KID-1")["current_phase"], "")
        self.assertEqual(self._gate("KID-2")["current_phase"], "",
                         "после работы KID-1 состояние KID-2 изменилось (C1 регресс)")


if __name__ == "__main__":
    unittest.main(verbosity=2)
