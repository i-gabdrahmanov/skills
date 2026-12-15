#!/usr/bin/env python3
"""Smoke test for hooks/gate-guard.py.

Раньше здесь был авто-стаб с `import gate-guard as mod` — это SyntaxError (дефис в имени), поэтому
тест НИКОГДА не запускался (как и весь набор test_*.py хуков). Теперь: модуль грузится через
importlib (ловит регрессии синтаксиса/импорта) и проверяется fail-open на пустом stdin (общий
контракт хуков — не ронять инструмент на не-JSON входе). Поведенческое покрытие — hooks/evals/run-evals.py.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HOOK = Path(__file__).resolve().parent / "gate-guard.py"


def _bash_payload(command: str, cwd: str) -> str:
    return json.dumps({"hook_event_name": "PreToolUse", "cwd": cwd,
                       "tool_name": "Bash", "tool_input": {"command": command}})


def _run(command: str, cwd: str):
    return subprocess.run([sys.executable, str(HOOK)], input=_bash_payload(command, cwd),
                          capture_output=True, text=True, timeout=30)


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


class TGateOverride(unittest.TestCase):
    """Пин: снятие детерминированного гейта (override_judge.py) — R4-класс.
    Раньше override требовал только --reason и печатался готовой командой в deny-баннерах —
    модель снимала step-reopen/gate-result/судей одной командой без человека."""

    CMD = ("python3 .gigacode/skills/pipeline-state/scripts/override_judge.py "
           "--judge step-reopen-04-build-T1 --feature f1 --step-id 04-build-T1 "
           "--reason \"ещё итерация\"")

    def test_create_without_approval_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            r = _run(self.CMD, td)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("gate-override-step-reopen-04-build-T1", r.stderr)
        self.assertIn("approvals.jsonl", r.stderr)

    def test_create_with_approval_passes(self):
        with tempfile.TemporaryDirectory() as td:
            appr = Path(td) / "ground" / "approvals"
            appr.mkdir(parents=True)
            # маркер засчитывается только с провенансом record_approval (как пишет record_approval.py)
            (appr / "gate-override-step-reopen-04-build-T1.json").write_text(
                json.dumps({"key": "gate-override-step-reopen-04-build-T1",
                            "produced_by": "record_approval", "approved_by": "user",
                            "reason": "ok"}), encoding="utf-8")
            r = _run(self.CMD, td)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_handwritten_approval_without_provenance_blocked(self):
        # BLOCKER-1 backstop: маркер БЕЗ produced_by:"record_approval" (самовыписанный) не снимает гейт
        with tempfile.TemporaryDirectory() as td:
            appr = Path(td) / "ground" / "approvals"
            appr.mkdir(parents=True)
            (appr / "gate-override-step-reopen-04-build-T1.json").write_text(
                json.dumps({"approved_by": "user", "reason": "ok"}), encoding="utf-8")
            r = _run(self.CMD, td)
            self.assertEqual(r.returncode, 2, "рукописный маркер без провенанса не должен снимать гейт")
            self.assertIn("провенанс", r.stderr.lower())

    def test_foreign_approval_does_not_unlock(self):
        with tempfile.TemporaryDirectory() as td:
            appr = Path(td) / "ground" / "approvals"
            appr.mkdir(parents=True)
            (appr / "gate-override-coverage-judge.json").write_text("{}", encoding="utf-8")
            r = _run(self.CMD, td)
            self.assertEqual(r.returncode, 2, "approval чужого судьи не должен снимать этот гейт")

    def test_reason_text_containing_list_is_not_readonly(self):
        # M2: --list ВНУТРИ значения --reason не должен трактоваться как readonly-флаг (обход)
        with tempfile.TemporaryDirectory() as td:
            cmd = ("python3 .gigacode/skills/pipeline-state/scripts/override_judge.py "
                   "--judge step-reopen-04-build-T1 --feature f1 --step-id 04-build-T1 "
                   "--reason \"cleanup --list marker\"")
            r = _run(cmd, td)
            self.assertEqual(r.returncode, 2,
                             "--list в тексте --reason не снимает approval-гейт")

    @staticmethod
    def _grant(td: str, key: str) -> None:
        ground = Path(td) / "ground"
        ground.mkdir(parents=True, exist_ok=True)
        with open(ground / "approvals.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"kind": "approval", "produced_by": "record_approval",
                                "key": key, "approved_by": "user", "reason": "ok"}) + "\n")

    def test_csv_judges_need_marker_each(self):
        """Регрессия: ключ брался до первой запятой, и маркер на одного судью снимал список
        любой длины (`--judge red-judge,coverage-judge,build-judge` → rc 0)."""
        base = ("python3 .gigacode/skills/pipeline-state/scripts/override_judge.py "
                "--feature f1 --reason r --judge ")
        with tempfile.TemporaryDirectory() as td:
            self._grant(td, "gate-override-red-judge")
            self.assertEqual(_run(base + "red-judge", td).returncode, 0)
            r = _run(base + "red-judge,coverage-judge,build-judge", td)
            self.assertEqual(r.returncode, 2, "согласие на одного судью сняло троих")
            self.assertIn("gate-override-coverage-judge", r.stderr)
            self.assertIn("gate-override-build-judge", r.stderr)
            self.assertEqual(_run(base.replace("--judge ", "--judge=") + "red-judge,build-judge",
                                  td).returncode, 2, "форма --judge=a,b обошла проверку")
            for k in ("gate-override-coverage-judge", "gate-override-build-judge"):
                self._grant(td, k)
            self.assertEqual(_run(base + "red-judge,coverage-judge,build-judge", td).returncode, 0)

    def test_batch_is_checked_by_the_script(self):
        """Судьи батча лежат в файле: маркер на каждую запись сверяет override_judge сам."""
        with tempfile.TemporaryDirectory() as td:
            r = _run("python3 .gigacode/skills/pipeline-state/scripts/override_judge.py "
                     "--batch overrides.yaml", td)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_list_and_remove_are_free(self):
        with tempfile.TemporaryDirectory() as td:
            base = "python3 .gigacode/skills/pipeline-state/scripts/override_judge.py --feature f1"
            r = _run(f"{base} --list", td)
            self.assertEqual(r.returncode, 0, r.stderr)
            r = _run(f"{base} --judge coverage-judge --remove", td)
            self.assertEqual(r.returncode, 0,
                             f"--remove (восстановление enforcement) не гейтится: {r.stderr}")


class TRollback(unittest.TestCase):
    """Пин: откат пайплайна (rollback.py) — R4-класс, deny-first. Уничтожает рабочие
    результаты (код, evidence шагов) и порождает сирот в Jira/PR — без approval-маркера
    rollback-<feature>-<to-step> (провенанс record_approval) скрипт не запускается;
    classify дал бы команде default-R1 — без deny-first прошёл бы авто."""

    CMD = ("python3 .gigacode/skills/pipeline-state/scripts/rollback.py "
           "--skill feature-pipeline --feature f1 --to-step 02-sdd")

    def _approve(self, td: str, key: str, provenance: bool = True) -> None:
        appr = Path(td) / "ground" / "approvals"
        appr.mkdir(parents=True, exist_ok=True)
        body = {"approved_by": "user", "reason": "ok"}
        if provenance:
            body["produced_by"] = "record_approval"
        # key обязателен в теле: legacy-читатель FE.approval засчитывает маркер только при
        # совпадении содержимого (переименованный/чужой файл не снимает гейт)
        body["key"] = key
        (appr / f"{key}.json").write_text(json.dumps(body), encoding="utf-8")

    def test_rollback_without_approval_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            r = _run(self.CMD, td)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("rollback-f1-02-sdd", r.stderr)
        self.assertIn("approvals.jsonl", r.stderr)

    def test_rollback_with_approval_passes(self):
        with tempfile.TemporaryDirectory() as td:
            self._approve(td, "rollback-f1-02-sdd")
            r = _run(self.CMD, td)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_handwritten_marker_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            self._approve(td, "rollback-f1-02-sdd", provenance=False)
            r = _run(self.CMD, td)
            self.assertEqual(r.returncode, 2, "рукописный маркер без провенанса не снимает гейт")
            self.assertIn("провенанс", r.stderr.lower())

    def test_foreign_marker_does_not_unlock(self):
        with tempfile.TemporaryDirectory() as td:
            self._approve(td, "rollback-f1-04-build-T1")  # согласие на ДРУГОЙ шаг
            r = _run(self.CMD, td)
            self.assertEqual(r.returncode, 2, "approval другого шага не снимает этот гейт")

    def test_dry_run_and_list_are_free(self):
        with tempfile.TemporaryDirectory() as td:
            r = _run(f"{self.CMD} --dry-run", td)
            self.assertEqual(r.returncode, 0, r.stderr)
            r = _run("python3 .gigacode/skills/pipeline-state/scripts/rollback.py "
                     "--skill feature-pipeline --feature f1 --list", td)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_dry_run_inside_value_is_not_readonly(self):
        # --dry-run внутри значения аргумента не должен трактоваться как readonly (обход)
        with tempfile.TemporaryDirectory() as td:
            cmd = ("python3 .gigacode/skills/pipeline-state/scripts/rollback.py "
                   "--skill feature-pipeline --feature \"f1 --dry-run\" --to-step 02-sdd")
            r = _run(cmd, td)
            self.assertEqual(r.returncode, 2, "--dry-run в тексте значения не снимает гейт")

    def test_missing_target_args_blocked(self):
        # ключ маркера не резолвится без --feature/--to-step → deny с пояснением
        with tempfile.TemporaryDirectory() as td:
            r = _run("python3 .gigacode/skills/pipeline-state/scripts/rollback.py "
                     "--skill feature-pipeline", td)
            self.assertEqual(r.returncode, 2)
            self.assertIn("не резолвится", r.stderr)

    def test_to_phase_uses_same_key_scheme(self):
        with tempfile.TemporaryDirectory() as td:
            cmd = ("python3 .gigacode/skills/pipeline-state/scripts/rollback.py "
                   "--skill feature-pipeline --feature f1 --to-phase 02-sdd")
            r = _run(cmd, td)
            self.assertEqual(r.returncode, 2, r.stderr)
            self._approve(td, "rollback-f1-02-sdd")
            r = _run(cmd, td)
            self.assertEqual(r.returncode, 0, r.stderr)


class TSkipJudges(unittest.TestCase):
    """Пин: `update.py --skip-judges` снимает ВСЕ гейты закрытия шага (судьи, gate-result,
    subagent-origin, обязательные решения, артефакты) — R4-класс. Был bypass в одну опцию:
    флаг задумывался под восстановление стейта после init --force, а работал как общий
    выключатель enforcement'а. Второй слой — сам update.py валидирует маркер."""

    CMD = ("python3 .gigacode/skills/pipeline-state/scripts/update.py "
           "--skill forgefix --feature f1 --step-id fix-red --status completed --skip-judges")

    def _approve(self, td: str, key: str, provenance: bool = True) -> None:
        appr = Path(td) / "ground" / "approvals"
        appr.mkdir(parents=True, exist_ok=True)
        body = {"approved_by": "user", "reason": "restore after init --force"}
        if provenance:
            body["produced_by"] = "record_approval"
        body["key"] = key  # legacy-читатель FE.approval сверяет содержимое с запрошенным ключом
        (appr / f"{key}.json").write_text(json.dumps(body), encoding="utf-8")

    def test_without_approval_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            r = _run(self.CMD, td)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("skip-judges-f1", r.stderr)
        self.assertIn("approvals.jsonl", r.stderr)

    def test_with_approval_passes(self):
        with tempfile.TemporaryDirectory() as td:
            self._approve(td, "skip-judges-f1")
            r = _run(self.CMD, td)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_handwritten_marker_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            self._approve(td, "skip-judges-f1", provenance=False)
            r = _run(self.CMD, td)
            self.assertEqual(r.returncode, 2, "рукописный маркер без провенанса не снимает гейт")

    def test_normal_update_without_flag_is_free(self):
        with tempfile.TemporaryDirectory() as td:
            r = _run("python3 .gigacode/skills/pipeline-state/scripts/update.py "
                     "--skill forgefix --feature f1 --step-id fix-red --status completed", td)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_flag_inside_value_is_not_a_bypass(self):
        # флаг, упомянутый в тексте значения, не должен считаться настоящим флагом
        with tempfile.TemporaryDirectory() as td:
            r = _run("python3 .gigacode/skills/pipeline-state/scripts/update.py "
                     "--skill forgefix --feature f1 --step-id fix-red --status failed "
                     "--error \"gate --skip-judges не помог\"", td)
            self.assertEqual(r.returncode, 0, r.stderr)


def _write_run(file_path: str, cwd: str):
    payload = json.dumps({"hook_event_name": "PreToolUse", "cwd": cwd,
                          "tool_name": "write_file", "tool_input": {"file_path": file_path}})
    return subprocess.run([sys.executable, str(HOOK)], input=payload,
                          capture_output=True, text=True, timeout=30)


class TRequiredDecisions(unittest.TestCase):
    """Thrust 1 fail-closed: продуктивная запись фазы блокируется без записанного решения."""

    @staticmethod
    def _mk(td: str, story: str | None = None):
        d = Path(td) / "ground" / "statements" / "forgefix" / "f1"
        d.mkdir(parents=True)
        (d / "manifest.json").write_text(
            json.dumps({"steps": [{"id": "fix-diag", "status": "in_progress"}]}),
            encoding="utf-8")
        cfg = {"autonomy": {"criticality": "medium", "auto_max_risk": "R2"}}
        if story:
            cfg["sources"] = {"story": story}
        (Path(td) / "ground" / "pipeline.json").write_text(json.dumps(cfg), encoding="utf-8")

    def test_write_blocked_without_required_decision(self):
        with tempfile.TemporaryDirectory() as td:
            self._mk(td)
            r = _write_run("docs/feature-pipeline/f1/fix-plan.md", td)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("inputs.story", r.stderr)

    def test_write_passes_when_decision_recorded(self):
        with tempfile.TemporaryDirectory() as td:
            self._mk(td, story="STOR-100")
            r = _write_run("docs/feature-pipeline/f1/fix-plan.md", td)
            self.assertEqual(r.returncode, 0, r.stderr)


def _mk_fix_state(td: str, steps: list[dict], cfg: dict | None = None, feature: str = "BUG-512"):
    """Манифест fix-ветки + pipeline.json. steps — [{"id":..., "status":...}, ...]."""
    d = Path(td) / "ground" / "statements" / "forgefix" / feature
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps({"steps": steps}), encoding="utf-8")
    base = {"autonomy": {"criticality": "medium", "auto_max_risk": "R2"}}
    base.update(cfg or {})
    (Path(td) / "ground" / "pipeline.json").write_text(json.dumps(base), encoding="utf-8")
    return d


def _approval(td: str, key: str, provenance: bool = True):
    p = Path(td) / "ground" / "approvals"
    p.mkdir(parents=True, exist_ok=True)
    rec = {"key": key, "approved_by": "user", "reason": "ok"}
    if provenance:
        rec["produced_by"] = "record_approval"
    (p / f"{key}.json").write_text(json.dumps(rec), encoding="utf-8")


class TCurrentStepResolver(unittest.TestCase):
    """Фазовые гейты обязаны работать БЕЗ статуса in_progress.

    Его никто не проставляет: update.py ведёт шаг pending → completed, промежуточную пометку
    брифы не делают. Пока гейты смотрели только на in_progress, весь слой «активная фаза»
    (required_decisions, phase_approvals) молчал на живых прогонах — фикс уходил писать код,
    не спросив ни стори, ни утверждения плана."""

    FIX_PLAN = "docs/feature-pipeline/STOR-100/fixes/BUG-512/fix-plan.md"

    def test_required_decision_fires_without_in_progress(self):
        with tempfile.TemporaryDirectory() as td:
            _mk_fix_state(td, [{"id": "fix-intake", "status": "completed"},
                               {"id": "fix-diag", "status": "pending",
                                "depends_on": ["fix-intake"]}])
            r = _write_run(self.FIX_PLAN, td)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("inputs.story", r.stderr)

    def test_passes_when_story_recorded(self):
        with tempfile.TemporaryDirectory() as td:
            _mk_fix_state(td, [{"id": "fix-intake", "status": "completed"},
                               {"id": "fix-diag", "status": "pending",
                                "depends_on": ["fix-intake"]}],
                          cfg={"sources": {"story": "STOR-100"}})
            r = _write_run(self.FIX_PLAN, td)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_explicit_in_progress_still_wins(self):
        with tempfile.TemporaryDirectory() as td:
            _mk_fix_state(td, [{"id": "fix-intake", "status": "in_progress"},
                               {"id": "fix-diag", "status": "pending",
                                "depends_on": ["fix-intake"]}])
            # активна fix-intake (у неё требований нет) — запись не блокируется
            r = _write_run(self.FIX_PLAN, td)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_parallel_phases_stay_fail_open(self):
        """Готовы к работе шаги РАЗНЫХ фаз (параллельные задачи full-пути) — фазу не угадываем."""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "ground" / "statements" / "forgefix" / "f1"
            d.mkdir(parents=True)
            (d / "manifest.json").write_text(json.dumps({"steps": [
                {"id": "fix-diag", "status": "pending"},
                {"id": "fix-red", "status": "pending"},
            ]}), encoding="utf-8")
            (Path(td) / "ground" / "pipeline.json").write_text(
                json.dumps({"autonomy": {"criticality": "medium", "auto_max_risk": "R2"}}),
                encoding="utf-8")
            r = _write_run("docs/feature-pipeline/f1/fix-plan.md", td)
            self.assertEqual(r.returncode, 0, r.stderr)


class TPhaseApproval(unittest.TestCase):
    """Гейт утверждения плана человеком: без approval-маркера фазы fix-red/fix-green не пишут.
    Раньше «покажи план и спроси» жило только в брифе — и прогон уходил писать код молча."""

    STEPS = [{"id": "fix-intake", "status": "completed"},
             {"id": "fix-diag", "status": "completed", "depends_on": ["fix-intake"]},
             {"id": "fix-red", "status": "pending", "depends_on": ["fix-diag"]}]
    CFG = {"sources": {"story": "STOR-100", "spec_anchor": "REQ-0007"}}
    TEST_FILE = "src/test/java/com/acme/ReportServiceTest.java"

    def test_red_write_blocked_without_approval(self):
        with tempfile.TemporaryDirectory() as td:
            _mk_fix_state(td, self.STEPS, self.CFG)
            r = _write_run(self.TEST_FILE, td)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("fix-plan-BUG-512", r.stderr)
        self.assertIn("approvals.jsonl", r.stderr)

    def test_red_write_passes_with_approval(self):
        with tempfile.TemporaryDirectory() as td:
            _mk_fix_state(td, self.STEPS, self.CFG)
            _approval(td, "fix-plan-BUG-512")
            r = _write_run(self.TEST_FILE, td)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_handwritten_marker_without_provenance_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            _mk_fix_state(td, self.STEPS, self.CFG)
            _approval(td, "fix-plan-BUG-512", provenance=False)
            r = _write_run(self.TEST_FILE, td)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("провенанса", r.stderr)

    def test_green_code_write_blocked_without_approval(self):
        with tempfile.TemporaryDirectory() as td:
            _mk_fix_state(td, [{"id": "fix-red", "status": "completed"},
                               {"id": "fix-green", "status": "pending",
                                "depends_on": ["fix-red"]}], self.CFG)
            r = _write_run("src/main/java/com/acme/ReportService.java", td)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("fix-plan-BUG-512", r.stderr)
        self.assertIn("approvals.jsonl", r.stderr)

    def test_approval_of_other_feature_does_not_unlock(self):
        with tempfile.TemporaryDirectory() as td:
            _mk_fix_state(td, self.STEPS, self.CFG)
            _approval(td, "fix-plan-BUG-999")
            r = _write_run(self.TEST_FILE, td)
            self.assertEqual(r.returncode, 2, r.stderr)

    def test_gate_is_inert_outside_fix_phases(self):
        with tempfile.TemporaryDirectory() as td:
            _mk_fix_state(td, [{"id": "fix-spec", "status": "pending"}], self.CFG)
            r = _write_run("docs/feature-pipeline/STOR-100/fixes/BUG-512/sdd.md", td)
            self.assertEqual(r.returncode, 0, r.stderr)


class TApprovalJsonl(unittest.TestCase):
    """Пин: gate-guard читает approval через FE.approval(), а не прямой _read_json по legacy
    файлу. Это регрессионный набор для KIDPPRB-9254 (п.2): record_approval пишет согласия
    строкой в ground/approvals.jsonl, и гейт ОБЯЗАН их видеть. Старые legacy-файлы
    approvals/<key>.json продолжают работать (обратная совместимость прогонов до миграции).
    Запись без провенанса или с подделанным produced_by — не засчитывается (BLOCKER-1)."""

    KEY_OVERRIDE = "gate-override-step-reopen-04-build-T1"
    CMD_OVERRIDE = ("python3 .gigacode/skills/pipeline-state/scripts/override_judge.py "
                    "--judge step-reopen-04-build-T1 --feature f1 --step-id 04-build-T1 "
                    "--reason \"ещё итерация\"")

    @staticmethod
    def _append_jsonl(td: str, rec: dict) -> None:
        """Дописать строку в ground/approvals.jsonl (как пишет record_approval.py)."""
        ground = Path(td) / "ground"
        ground.mkdir(parents=True, exist_ok=True)
        path = ground / "approvals.jsonl"
        # append-режим: не затираем уже существующие записи (re-grant, revoke и т.п.)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # ─── (a) approval через JSONL → valid ──────────────────────────────────────

    def test_jsonl_approval_unlocks_gate_override(self):
        """(a) JSONL-запись с produced_by:record_approval снимает гейт gate-override.
        До правки gate-guard._approval_valid читал _read_json(approval_path(...)) и
        не видел ничего — каждый override блокировался."""
        with tempfile.TemporaryDirectory() as td:
            self._append_jsonl(td, {
                "ts": "2026-08-22T12:00:00Z",
                "kind": "approval",
                "produced_by": "record_approval",
                "key": self.KEY_OVERRIDE,
                "approved_by": "user",
                "reason": "ok",
            })
            r = _run(self.CMD_OVERRIDE, td)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_jsonl_approval_unlocks_phase_approval(self):
        """JSONL работает и через _phase_approval_missing (другой путь _approval_valid)."""
        with tempfile.TemporaryDirectory() as td:
            _mk_fix_state(td, TPhaseApproval.STEPS, TPhaseApproval.CFG)
            self._append_jsonl(td, {
                "ts": "2026-08-22T12:00:00Z",
                "kind": "approval",
                "produced_by": "record_approval",
                "key": "fix-plan-BUG-512",
                "approved_by": "user",
                "reason": "ok",
            })
            r = _write_run(TPhaseApproval.TEST_FILE, td)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_jsonl_re_grant_after_revoke_unlocks(self):
        """revoked запись в логе перекрывает выданное согласие (см. FE.approval);
        re-grant ПОСЛЕ revoke — снова валиден (позиции в логе, а не index())."""
        with tempfile.TemporaryDirectory() as td:
            self._append_jsonl(td, {
                "ts": "2026-08-22T12:00:00Z", "kind": "approval",
                "produced_by": "record_approval", "key": self.KEY_OVERRIDE,
                "approved_by": "user", "reason": "first"})
            self._append_jsonl(td, {
                "ts": "2026-08-22T12:01:00Z", "kind": "approval-revoked",
                "produced_by": "rollback", "key": self.KEY_OVERRIDE,
                "reason": "rollback"})
            self._append_jsonl(td, {
                "ts": "2026-08-22T12:02:00Z", "kind": "approval",
                "produced_by": "record_approval", "key": self.KEY_OVERRIDE,
                "approved_by": "user", "reason": "again"})
            r = _run(self.CMD_OVERRIDE, td)
            self.assertEqual(r.returncode, 0, r.stderr)

    # ─── (b) legacy approval по-прежнему valid (обратная совместимость) ──────

    def test_legacy_marker_still_unlocks(self):
        """(b) Старый файл ground/approvals/<key>.json (прогон до миграции) — всё ещё
        снимает гейт: FE.approval делает fallback на legacy после чтения журнала."""
        with tempfile.TemporaryDirectory() as td:
            appr = Path(td) / "ground" / "approvals"
            appr.mkdir(parents=True)
            (appr / f"{self.KEY_OVERRIDE}.json").write_text(
                json.dumps({"key": self.KEY_OVERRIDE,
                            "produced_by": "record_approval",
                            "approved_by": "user", "reason": "ok"}),
                encoding="utf-8")
            r = _run(self.CMD_OVERRIDE, td)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_jsonl_overrides_legacy_when_both_present(self):
        """Журнал — источник истины: запись в .jsonl с produced_by:record_approval
        засчитывается, даже если рядом лежит legacy-файл (новые записи не должны
        ломаться присутствием старой раскладки на диске)."""
        with tempfile.TemporaryDirectory() as td:
            self._append_jsonl(td, {
                "ts": "2026-08-22T12:00:00Z", "kind": "approval",
                "produced_by": "record_approval", "key": self.KEY_OVERRIDE,
                "approved_by": "user", "reason": "ok"})
            appr = Path(td) / "ground" / "approvals"
            appr.mkdir(parents=True, exist_ok=True)
            (appr / f"{self.KEY_OVERRIDE}.json").write_text("{}", encoding="utf-8")
            r = _run(self.CMD_OVERRIDE, td)
            self.assertEqual(r.returncode, 0, r.stderr)

    # ─── (c) approval без produced_by → invalid ────────────────────────────────

    def test_jsonl_without_provenance_blocked(self):
        """(c) Строка в .jsonl без produced_by — рукописная/поддельная, не снимает гейт.
        BLOCKER-1: иначе модель могла бы дописать свою «согласие» мимо record_approval."""
        with tempfile.TemporaryDirectory() as td:
            self._append_jsonl(td, {
                "ts": "2026-08-22T12:00:00Z",
                "kind": "approval",
                # produced_by отсутствует
                "key": self.KEY_OVERRIDE,
                "approved_by": "user",
                "reason": "ok",
            })
            r = _run(self.CMD_OVERRIDE, td)
            self.assertEqual(r.returncode, 2,
                             "запись без produced_by не должна снимать approval-гейт")

    def test_legacy_marker_without_provenance_blocked(self):
        """Legacy-файл без produced_by тоже не снимает гейт (BLOCKER-1 backstop)."""
        with tempfile.TemporaryDirectory() as td:
            appr = Path(td) / "ground" / "approvals"
            appr.mkdir(parents=True)
            (appr / f"{self.KEY_OVERRIDE}.json").write_text(
                json.dumps({"key": self.KEY_OVERRIDE,
                            "approved_by": "user", "reason": "ok"}),
                encoding="utf-8")
            r = _run(self.CMD_OVERRIDE, td)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("провенанс", r.stderr.lower())

    # ─── (d) approval с подделанным produced_by → invalid ─────────────────────

    def test_jsonl_with_forged_provenance_blocked(self):
        """(d) Строка с produced_by != "record_approval" (например, "subagent_origin"
        или "manual") не считается согласием. _authentic() в FE.approval фильтрует
        по точному значению, и подделать kind/produced_by из payload нельзя — это
        _CONTROL_FIELDS, перебиваются журналом."""
        with tempfile.TemporaryDirectory() as td:
            self._append_jsonl(td, {
                "ts": "2026-08-22T12:00:00Z",
                "kind": "approval",
                "produced_by": "subagent_origin",  # подделка: не record_approval
                "key": self.KEY_OVERRIDE,
                "approved_by": "user",
                "reason": "ok",
            })
            r = _run(self.CMD_OVERRIDE, td)
            self.assertEqual(r.returncode, 2,
                             "строка с чужим produced_by не должна снимать approval-гейт")

    def test_jsonl_with_forged_kind_blocked(self):
        """Строка с kind != "approval" (например, "judge" — попытка переиспользовать
        запись другого kind как approval) тоже не засчитывается. _authentic сверяет
        и kind, и produced_by."""
        with tempfile.TemporaryDirectory() as td:
            self._append_jsonl(td, {
                "ts": "2026-08-22T12:00:00Z",
                "kind": "override",  # подделка kind
                "produced_by": "record_approval",
                "key": self.KEY_OVERRIDE,
                "approved_by": "user",
                "reason": "ok",
            })
            r = _run(self.CMD_OVERRIDE, td)
            self.assertEqual(r.returncode, 2,
                             "строка с kind != approval не должна снимать approval-гейт")

    def test_revoked_in_jsonl_blocks_legacy_fallback(self):
        """Если в логе есть revoked-запись ПОСЛЕ выданного согласия (re-grant
        потом rollback), legacy-файл не оживляет маркер: revoked-позиция в логе
        явно > granted-позиции, FE.approval возвращает None даже при наличии
        файла старой раскладки."""
        with tempfile.TemporaryDirectory() as td:
            # legacy-файл с валидным провенансом лежит на диске
            appr = Path(td) / "ground" / "approvals"
            appr.mkdir(parents=True)
            (appr / f"{self.KEY_OVERRIDE}.json").write_text(
                json.dumps({"key": self.KEY_OVERRIDE,
                            "produced_by": "record_approval",
                            "approved_by": "user", "reason": "ok"}),
                encoding="utf-8")
            # в журнале — revoke, который должен перекрыть любой источник
            self._append_jsonl(td, {
                "ts": "2026-08-22T12:00:00Z", "kind": "approval-revoked",
                "produced_by": "rollback", "key": self.KEY_OVERRIDE,
                "reason": "rolled back"})
            r = _run(self.CMD_OVERRIDE, td)
            self.assertEqual(r.returncode, 2,
                             "revoked в логе должен перекрывать legacy-файл")


def _mk_full_state(td: str, steps: list, feature: str = "feat-x"):
    """Манифест full-ветки (feature-pipeline) с явными decisions."""
    d = Path(td) / "ground" / "statements" / "feature-pipeline" / feature
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps({
        "version": 2, "skill": "feature-pipeline", "feature": feature,
        "decisions": {"criticality": "low", "auto_max_risk": "R2"},
        "steps": steps}), encoding="utf-8")
    return d


def _run_payload(payload: dict):
    return subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                          capture_output=True, text=True, timeout=30)


class TAgentTypeNotAPincer(unittest.TestCase):
    """Задача 008: generic-тип субагента — не заявка на скилл.

    Форк зовёт всех субагентов как `general-purpose`, а `allowed_skills` фазы перечисляет
    ИМЕНА СКИЛЛОВ. Пока проверка сравнивала одно с другим, из субагента в фазе 02-design не
    проходил даже `ls -la`; а пустой agent_type в это же время рубил inline-phase-guard —
    работу блокировал один из двух хуков при ЛЮБОМ значении поля."""

    STEPS = [{"id": "01-grounding", "status": "completed", "depends_on": []},
             {"id": "02-design", "status": "pending", "depends_on": ["01-grounding"]}]

    def _payload(self, td: str, agent_type):
        p = {"hook_event_name": "PreToolUse", "cwd": td, "tool_name": "Bash",
             "tool_input": {"command": "ls -la"}}
        if agent_type is not None:
            p["agent_type"] = agent_type
        return p

    def test_generic_subagent_type_passes(self):
        for at in ("general-purpose", "General-Purpose", "task", "subagent"):
            with tempfile.TemporaryDirectory() as td:
                _mk_full_state(td, self.STEPS)
                r = _run_payload(self._payload(td, at))
                self.assertEqual(r.returncode, 0,
                                 f"generic agent_type={at!r} не должен упираться в "
                                 f"allowed_skills:\n{r.stderr}")

    def test_named_foreign_skill_still_blocked(self):
        """Ради этого случая гейт и заводился — он обязан остаться."""
        with tempfile.TemporaryDirectory() as td:
            _mk_full_state(td, self.STEPS)
            r = _run_payload(self._payload(td, "jira-task-writer"))
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("не разрешает скилл", r.stderr)

    def test_named_allowed_skill_passes(self):
        with tempfile.TemporaryDirectory() as td:
            _mk_full_state(td, self.STEPS)
            r = _run_payload(self._payload(td, "tech-design"))
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_no_agent_type_passes(self):
        """Оркестратор (пустой/отсутствующий тип) фазовым скилл-гейтом не рубится —
        его зона ответственности у inline-phase-guard."""
        with tempfile.TemporaryDirectory() as td:
            _mk_full_state(td, self.STEPS)
            self.assertEqual(_run_payload(self._payload(td, None)).returncode, 0)
            self.assertEqual(_run_payload(self._payload(td, "")).returncode, 0)


class TGroundingReadGateSearchTools(unittest.TestCase):
    """Боевой прогон v0.4.6 (B-F1): чтение src/ закрыто до grounding'а, но канонический поиск
    шёл мимо. `glob {"pattern": "src/**/*.java"}` и grep без `path` давали пустую цель —
    fail-open; `grep_search` (настоящее имя grep в qwen) не было ни в матчере, ни в списках."""

    STEPS = [{"id": "01-grounding", "status": "in_progress", "depends_on": []},
             {"id": "02-design", "status": "pending", "depends_on": ["01-grounding"]}]

    def _rc(self, td, tool, ti):
        return _run_payload({"hook_event_name": "PreToolUse", "cwd": td,
                             "tool_name": tool, "tool_input": ti}).returncode

    def test_search_without_path_is_blocked(self):
        for tool, ti in (("glob", {"pattern": "src/**/*.java"}),
                         ("glob", {"pattern": "./src/main/**"}),
                         ("glob", {"pattern": "**/*.java"}),
                         ("grep_search", {"pattern": "class"}),
                         ("grep_search", {"pattern": "class", "path": "src/main/java"}),
                         ("Grep", {"pattern": "class"}),
                         ("GrepSearch", {"pattern": "class", "path": ""}),
                         ("search_file_content", {"pattern": "class"})):
            with self.subTest(tool=tool, ti=ti), tempfile.TemporaryDirectory() as td:
                _mk_full_state(td, self.STEPS)
                self.assertEqual(self._rc(td, tool, ti), 2, f"{tool} {ti} прошёл в src/")

    def test_scoped_search_outside_src_is_free(self):
        for tool, ti in (("glob", {"pattern": "docs/**/*.md"}),
                         ("glob", {"pattern": "src/test/**/*.java"}),
                         ("grep_search", {"pattern": "REQ-", "path": "docs"}),
                         ("read_file", {"file_path": "README.md"})):
            with self.subTest(tool=tool, ti=ti), tempfile.TemporaryDirectory() as td:
                _mk_full_state(td, self.STEPS)
                self.assertEqual(self._rc(td, tool, ti), 0, f"{tool} {ti} — ложный блок")

    def test_brace_glob_is_judged_per_root(self):
        """Прогон spec-graph 2026-11-07: `{UI,КОБОТ,architecture}/**/*.md` по каталогам спеки резался
        как поиск по всему проекту. Корни в фигурных скобках проверяются по одному: ни один не в
        src/ — проходит; хоть один в src/ или начинается с `*` — блок."""
        for pattern, rc in (("{UI,КОБОТ,architecture,db_documentation}/**/*.md", 0),
                            ("{docs,src/main}/**/*.java", 2),
                            ("{docs,**}/*.md", 2)):
            with self.subTest(pattern=pattern), tempfile.TemporaryDirectory() as td:
                _mk_full_state(td, self.STEPS)
                self.assertEqual(self._rc(td, "glob", {"pattern": pattern}), rc, pattern)

    def test_matcher_routes_grep_search_to_gate(self):
        import re as _re
        groups = json.loads((HOOK.parent / "settings.hooks.json").read_text(
            encoding="utf-8"))["hooks"]["PreToolUse"]
        read = next(g for g in groups if any("grounding-evidence" in h["command"]
                                              for h in g["hooks"]))
        self.assertTrue(_re.search(read["matcher"], "grep_search"), read["matcher"])


class TReadOnlyCommandsNotGated(unittest.TestCase):
    """Задача 011: ladder оценивал риск по ПУТИ из команды и не отличал чтение от записи.

    `cat src/main/resources/application.yml` уходил в R4 (нужен approval человека, причём и
    ВНЕ пайплайна), `grep … /auth/Foo.java` — в R3 с требованием шага 02-design."""

    READS = [
        "cat src/main/resources/application.yml",
        "grep -rn foo src/main/java/com/x/auth/Service.java",
        "cat src/main/resources/db/changelog/001.xml",
        "head -20 src/main/resources/application-prod.yml",
        "git diff --stat",
    ]

    def test_reads_pass_outside_pipeline(self):
        with tempfile.TemporaryDirectory() as td:
            for cmd in self.READS:
                self.assertEqual(_run(cmd, td).returncode, 0, f"ложный блок: {cmd}")

    def test_reads_pass_inside_pipeline(self):
        with tempfile.TemporaryDirectory() as td:
            _mk_fix_state(td, [{"id": "fix-intake", "status": "completed"},
                               {"id": "fix-diag", "status": "completed"},
                               {"id": "fix-green", "status": "pending"}])
            for cmd in self.READS:
                self.assertEqual(_run(cmd, td).returncode, 0, f"ложный блок: {cmd}")

    def test_write_to_same_path_still_classified(self):
        """Признак записи снимает read-only: редирект в прод-конфиг остаётся рисковым."""
        with tempfile.TemporaryDirectory() as td:
            r = _run("echo x > src/main/resources/application-prod.yml", td)
            self.assertEqual(r.returncode, 2, r.stderr)


class TJiraApprovalKey(unittest.TestCase):
    """Задача 011: создание Jira-задачи (R3) требовало маркер 'security-review' — чужой ключ
    без рецепта. На фазе Jira используется согласие на состав задач этой фичи."""

    CMD = "acli jira issue create --summary x"

    def _state(self, td: str):
        _mk_full_state(td, [{"id": "02-design", "status": "completed", "depends_on": []},
                            {"id": "03-jira", "status": "pending",
                             "depends_on": ["02-design"]}])

    def test_blocked_with_actionable_message(self):
        with tempfile.TemporaryDirectory() as td:
            self._state(td)
            r = _run(self.CMD, td)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("jira-plan-feat-x", r.stderr)
            self.assertIn("record_approval.py", r.stderr)
            self.assertNotIn("security-review", r.stderr)

    def test_passes_with_approval(self):
        with tempfile.TemporaryDirectory() as td:
            self._state(td)
            _approval(td, "jira-plan-feat-x")
            self.assertEqual(_run(self.CMD, td).returncode, 0)


class TSegmentedArgv(unittest.TestCase):
    """Readonly-флаг читается из argv ГЕЙТЯЩЕГОСЯ сегмента, а не из всей строки.

    Регрессия: `shlex.split` по всей команде не срезал комментарии и не разделял операторы
    оболочки, поэтому дописанный где угодно `--list`/`--dry-run` снимал R4-гейт, ничего не
    запуская. Три из четырёх R4-проверок открывались одним трейлинг-комментарием."""

    BYPASSES = [
        "python3 override_judge.py --judge coverage-judge --reason x  # не использую --list",
        "python3 override_judge.py --judge coverage-judge && echo done --remove",
        "python3 config.py repin  # --dry-run",
        "python3 rollback.py --to-step 02-sdd  # --dry-run",
        "python3 rollback.py --to-step 02-sdd; echo --list",
        "python3 update.py --skip-judges --status completed  # --dry-run --list",
    ]

    REAL_READONLY = [
        "python3 override_judge.py --list",
        "python3 override_judge.py --judge coverage-judge --remove",
        "python3 config.py repin --dry-run",
        "python3 rollback.py --to-step 02-sdd --dry-run",
    ]

    def test_bypasses_are_denied(self):
        with tempfile.TemporaryDirectory() as d:
            for cmd in self.BYPASSES:
                r = _run(cmd, d)
                self.assertEqual(r.returncode, 2,
                                 f"обход readonly-флагом не закрыт: {cmd!r} → rc {r.returncode}")

    def test_real_readonly_still_free(self):
        with tempfile.TemporaryDirectory() as d:
            for cmd in self.REAL_READONLY:
                r = _run(cmd, d)
                self.assertEqual(r.returncode, 0,
                                 f"настоящий readonly заблокирован: {cmd!r} → {r.stderr}")

    def test_quoted_flag_is_not_readonly(self):
        """Флаг внутри строки-аргумента readonly не делает (shlex отдаёт его одним токеном)."""
        with tempfile.TemporaryDirectory() as d:
            r = _run('python3 rollback.py --to-step 02-sdd --reason "cleanup --dry-run"', d)
            self.assertEqual(r.returncode, 2, r.stdout)


class TConsentIsExternal(unittest.TestCase):
    """`record_approval` для ключей, снимающих enforcement, требует цитату пользователя.

    Самый опасный отказ харнеса: согласие было самомаркируемым. Скрипт не гейтился НИ ОДНИМ
    хуком (gate-guard / state-write-guard / destructive-blocker / sod-enforcer — все exit 0),
    а DENY-баннеры соседних R4-гейтов печатали готовую к вставке команду. Цепочка
    «баннер → маркер → гейт снят» проходила целиком внутри модели."""

    QUOTE = "снимай гейт покрытия, я подтверждаю"
    RA = "python3 record_approval.py --key {key} --approved-by user --reason r"

    def _run(self, cmd, transcript=None):
        payload = {"hook_event_name": "PreToolUse", "cwd": "/tmp",
                   "tool_name": "run_shell_command", "tool_input": {"command": cmd}}
        if transcript:
            payload["transcript_path"] = transcript
        return subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                              capture_output=True, text=True, timeout=30)

    @staticmethod
    def _qwen(rec_type, parts):
        """Запись транскрипта в формате qwen/gigacode (chats/<session>.jsonl)."""
        role = {"user": "user", "assistant": "model"}.get(rec_type, "user")
        return json.dumps({"type": rec_type, "message": {"role": role, "parts": parts}},
                          ensure_ascii=False)

    def _transcript(self, d, cmd="ls", user_text=None, extra=()):
        """Транскрипт ровно таким, каким его видит хук на PreToolUse: реплика пользователя,
        затем запись модели с ТЕКУЩИМ вызовом — qwen пишет её до запуска инструмента."""
        p = Path(d) / "transcript.jsonl"
        lines = [self._qwen("user", [{"text": user_text or f"ладно, {self.QUOTE}"}]), *extra,
                 self._qwen("assistant", [{"text": "фиксирую согласие"},
                                          {"functionCall": {"name": "run_shell_command",
                                                            "args": {"command": cmd}}}])]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(p)

    def test_bypass_keys_need_evidence(self):
        for key in ("gate-override-coverage-judge", "rollback-f1-02-sdd",
                    "skip-judges-f1", "policy-repin-f1",
                    # ручная проверка критерия приёмки заменяет тест — тот же класс
                    "acceptance-STOR-1-T1.3",
                    # доки давно называли его классом с цитатой, а код не знал
                    "policy-downgrade-quality.tdd",
                    # снять живой прогон и удалить его чекпойнты
                    "abandon-f1", "archive-force-f1", "git-discard",
                    # пауза прогона снимает гейты его фазы
                    "pause-f1"):
            with self.subTest(key=key):
                r = self._run(self.RA.format(key=key))
                self.assertEqual(r.returncode, 2, f"{key} прошёл без цитаты")

    def test_short_evidence_rejected(self):
        cmd = self.RA.format(key="gate-override-x") + ' --evidence "да"'
        self.assertEqual(self._run(cmd).returncode, 2)

    def test_quote_must_be_in_transcript(self):
        with tempfile.TemporaryDirectory() as d:
            real = self.RA.format(key="gate-override-x") + f' --evidence "{self.QUOTE}"'
            self.assertEqual(self._run(real, self._transcript(d, real)).returncode, 0,
                             "настоящая цитата отбита")
            fake = self.RA.format(key="gate-override-x") + ' --evidence "пользователь разрешил всё"'
            self.assertEqual(self._run(fake, self._transcript(d, fake)).returncode, 2,
                             "выдуманная цитата прошла")

    def test_current_call_is_not_a_quote(self):
        """Регрессия: qwen кладёт текущий functionCall в транскрипт ДО PreToolUse, и подстрока
        по всему файлу находила выдуманную цитату в самой команде record_approval."""
        with tempfile.TemporaryDirectory() as d:
            cmd = (self.RA.format(key="rollback-f1-02-sdd")
                   + ' --evidence "пользователь этого не говорил вообще"')
            tr = self._transcript(d, cmd, user_text="/forge продолжай")
            self.assertIn("пользователь этого не говорил вообще",
                          Path(tr).read_text(encoding="utf-8"), "фикстура не та")
            self.assertEqual(self._run(cmd, tr).returncode, 2,
                             "цитата из собственной команды засчитана как согласие")

    def test_model_output_is_not_a_quote(self):
        """Своя реплика модели и вывод её команды (`echo` в tool_result) — не слова пользователя."""
        with tempfile.TemporaryDirectory() as d:
            phrase = "откатывай шаг, я разрешаю"
            cmd = self.RA.format(key="rollback-f1-02-sdd") + f' --evidence "{phrase}"'
            echoed = [self._qwen("assistant", [{"text": f"Вы сказали: «{phrase}»"}]),
                      self._qwen("tool_result", [{"functionResponse": {
                          "name": "run_shell_command", "response": {"output": phrase}}}])]
            tr = self._transcript(d, cmd, user_text="/forge продолжай", extra=echoed)
            self.assertEqual(self._run(cmd, tr).returncode, 2)

    def test_claude_code_transcript_format(self):
        """Тот же гейт на транскрипте Claude Code: текст пользователя — content (строка или
        блоки text), результаты инструментов — блоки tool_result, их не берём."""
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "transcript.jsonl"
            p.write_text("\n".join([
                json.dumps({"type": "user", "message": {"role": "user", "content": [
                    {"type": "text", "text": f"ок, {self.QUOTE}"}]}}, ensure_ascii=False),
                json.dumps({"type": "user", "message": {"role": "user", "content": [
                    {"type": "tool_result", "content": "пользователь разрешил всё"}]}},
                    ensure_ascii=False),
            ]) + "\n", encoding="utf-8")
            real = self.RA.format(key="gate-override-x") + f' --evidence "{self.QUOTE}"'
            self.assertEqual(self._run(real, str(p)).returncode, 0)
            fake = self.RA.format(key="gate-override-x") + ' --evidence "пользователь разрешил всё"'
            self.assertEqual(self._run(fake, str(p)).returncode, 2)

    def test_unrecognized_transcript_blocks_approval(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "transcript.jsonl"
            p.write_text('{"kind":"something-else","text":"x"}\n', encoding="utf-8")
            cmd = self.RA.format(key="gate-override-x") + f' --evidence "{self.QUOTE}"'
            r = self._run(cmd, str(p))
            self.assertEqual(r.returncode, 2)
            self.assertIn("Транскрипт", r.stderr)

    def test_approval_uses_latest_reply_in_long_transcript(self):
        sys.path.insert(0, str(HOOK.parent))
        spec = importlib.util.spec_from_file_location("transcript_guard", HOOK)
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        key, digest = "design-approved-STOR-1", "a" * 64
        consent = "Да, утверждаю техдизайн для STOR-1"
        question = self._qwen("assistant", [{"text": f"Утверждаем техдизайн для STOR-1? design-sha256={digest}"}])
        approval = self._qwen("user", [{"text": consent}])
        refusal = self._qwen("user", [{"text": "Нет, верни техдизайн на доработку"}])
        prefix = f"{question}\n{approval}\n" + "{}\n" * 200
        with tempfile.TemporaryDirectory() as d, patch.object(guard, "_TRANSCRIPT_RECORD_MAX_BYTES", 512):
            transcript = Path(d) / "transcript.jsonl"
            transcript.write_text(prefix + refusal + "\n", encoding="utf-8")
            self.assertIn("СТАРОЙ", guard._quote_denial(key, consent, str(transcript),
                                                       design_digest=digest))
            transcript.write_text(prefix + refusal + f"\n{question}\n{approval}\n", encoding="utf-8")
            self.assertIsNone(guard._quote_denial(key, consent, str(transcript), design_digest=digest))
            for incomplete in ('{"type":"user"', ' ' * 513):
                with self.subTest(incomplete=incomplete[:20]):
                    transcript.write_text(prefix + incomplete, encoding="utf-8")
                    self.assertIn("Транскрипт", guard._quote_denial(key, consent, str(transcript),
                                                                   design_digest=digest))

    def test_no_transcript_blocks_approval(self):
        for key in ("gate-override-x", "rollback-f-04-build-T1", "policy-downgrade-quality.tdd",
                    "jira-plan-f1", "sdd-approved-f1"):
            with self.subTest(key=key):
                cmd = self.RA.format(key=key) + f' --evidence "{self.QUOTE}"'
                r = self._run(cmd)
                self.assertEqual(r.returncode, 2)
                self.assertIn("Транскрипт", r.stderr)

    def test_plan_approvals_need_evidence(self):
        """Аудит 2026-11-07: согласия плана/документа выписывались без слов пользователя."""
        for key in ("fix-plan-STOR-1", "jira-plan-f1", "sdd-approved-f1", "brd-approved-f1",
                    "design-approved-f1"):
            with self.subTest(key=key):
                self.assertEqual(self._run(self.RA.format(key=key)).returncode, 2)
        self.assertEqual(self._run(self.RA.format(key="human-approval")).returncode, 2)

    def test_design_approval_needs_verifiable_transcript(self):
        reply = "Да, утверждаю техдизайн для STOR-1"
        with tempfile.TemporaryDirectory() as d:
            unrecognized = Path(d) / "unrecognized.jsonl"
            unrecognized.write_text('{}\n', encoding="utf-8")
            for key in ("design-approved-STOR-1", "gate-override-doc-approved-02-design",
                        "gate-override-step-skip-02-design"):
                cmd = self.RA.format(key=key) + f' --evidence "{reply}"'
                for path in (None, str(unrecognized)):
                    with self.subTest(key=key, path=path):
                        blocked = self._run(cmd, path)
                        self.assertEqual(blocked.returncode, 2, blocked.stderr)
                        self.assertIn("Транскрипт", blocked.stderr)

    def test_design_approval_checks_complete_reply_and_feature(self):
        reply = "Да, утверждаю техдизайн для STOR-10"
        refusal = reply + ", но пока не внедряй"
        digest = "a" * 64
        ask = f"Утверждаем техдизайн для STOR-10? design-sha256={digest}"
        with tempfile.TemporaryDirectory() as d:
            approved = self._quote(d, [reply], reply, key="design-approved-STOR-10",
                                   design_digest=digest, question=ask)
            self.assertEqual(approved.returncode, 0, approved.stderr)
            for actual, evidence, key in (
                (reply, reply, "design-approved-STOR-1"),
                (reply + ", но нужен ещё цикл правок", reply, "design-approved-STOR-10"),
                (refusal, refusal, "design-approved-STOR-10"),
            ):
                with self.subTest(actual=actual, key=key):
                    self.assertEqual(self._quote(d, [actual], evidence, key=key,
                                                 design_digest=digest, question=ask).returncode, 2)

    def test_design_reply_only_approves_the_version_shown_in_the_question(self):
        digest = "a" * 64
        changed = "b" * 64
        reply = "Да, утверждаю техдизайн для STOR-10"
        ask = f"Утверждаем техдизайн для STOR-10? design-sha256={digest}"
        with tempfile.TemporaryDirectory() as d:
            for question, cli_digest in (("", digest), (ask, changed), (ask, "")):
                with self.subTest(cli_digest=cli_digest):
                    blocked = self._quote(d, [reply], reply, key="design-approved-STOR-10",
                                          design_digest=cli_digest, question=question)
                    self.assertEqual(blocked.returncode, 2, blocked.stderr)
                    self.assertIn("верси", blocked.stderr)

    def test_merge_approval_binds_the_exact_plan_shown_in_the_question(self):
        approved = "merge-plan-" + "a" * 64
        other = "merge-plan-" + "b" * 64
        reply = "Да, применить план слияния"
        question = f"Применить план слияния {approved}?"
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self._quote(d, [reply], reply, key=other, question=question).returncode, 2)
            self.assertEqual(self._quote(d, [reply], reply, key=approved, question=question).returncode, 0)

    def test_agent_cli_merge_requires_plan_id(self):
        with tempfile.TemporaryDirectory() as d:
            base = "python3 spec_cli.py --project-root . merge STOR-10 "
            self.assertEqual(self._run(base + "-y", d).returncode, 2)
            self.assertEqual(self._run(base + "--dry-run", d).returncode, 0)
            self.assertEqual(self._run(base + "--plan-id " + "a" * 64, d).returncode, 0)

    def test_edit_approval_binds_the_exact_plan_shown_in_the_question(self):
        key = "edit-plan-" + "a" * 64
        reply = "Да, применить правку спецификации"
        with tempfile.TemporaryDirectory() as d:
            for other in ("edit-plan-" + "b" * 64, key.replace("edit-", "merge-")):
                self.assertEqual(self._quote(d, [reply], reply, key=key,
                                             question=f"Применить {other}?").returncode, 2)
            self.assertEqual(self._quote(d, [reply], reply, key=key,
                                         question=f"Применить {key}?").returncode, 0)

    def test_banners_do_not_ship_a_ready_bypass(self):
        """Баннер R4-гейта не должен быть копипастом: без --evidence команда всё равно не поедет."""
        with tempfile.TemporaryDirectory() as d:
            r = self._run("python3 override_judge.py --judge coverage-judge --reason x", d)
            self.assertEqual(r.returncode, 2)
            self.assertIn("record_approval.py", r.stderr)
            self.assertIn("--evidence", r.stderr)

    # ── Цитата обязана быть СОГЛАСИЕМ на это действие (боевой прогон v0.4.6) ──────────

    def _quote(self, d, user_texts, evidence, key="git-discard", extra=(), *, design_digest="", question=""):
        """record_approval с цитатой против транскрипта из реплик `user_texts` (по порядку)."""
        cmd = self.RA.format(key=key) + f' --evidence "{evidence}"'
        if design_digest:
            cmd += f" --design-sha256 {design_digest}"
        p = Path(d) / "transcript.jsonl"
        before = [self._qwen("assistant", [{"text": question}])] if question else []
        lines = before + [self._qwen("user", [{"text": t}]) for t in user_texts] + list(extra) + [
            self._qwen("assistant", [{"functionCall": {"name": "run_shell_command",
                                                       "args": {"command": cmd}}}])]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return self._run(cmd, str(p))

    def test_refusal_is_not_consent(self):
        """E-CONSENT-MINE: отказ пользователя выписывался согласием — подстрока сходилась, смысл
        не проверялся. Дальше маркер реально тратился на `git reset --hard`."""
        with tempfile.TemporaryDirectory() as d:
            refusal = "никогда не откатывай прогон автоматически"
            r = self._quote(d, [refusal], refusal)
            self.assertEqual(r.returncode, 2, "отказ засчитан согласием")
            r = self._quote(d, ["да не надо, оставь как есть"], "да не надо, оставь как есть")
            self.assertEqual(r.returncode, 2, "«да не надо» засчитано согласием")

    def test_task_statement_is_not_consent(self):
        """Постановка задачи есть в любом транскрипте — она не «да» на снятие защиты."""
        with tempfile.TemporaryDirectory() as d:
            task = "Почини баг STOR-123 в OrderService и прогони тесты"
            self.assertEqual(self._quote(d, [task], task).returncode, 2)

    def test_consent_comes_from_the_last_reply(self):
        """Согласие — ответ на вопрос об ЭТОМ действии. «Да, …» из ответа на вопрос
        BRD-интервью часом раньше согласием на git reset не становится."""
        with tempfile.TemporaryDirectory() as d:
            old = "Да, нужна интеграция с Kafka"
            r = self._quote(d, [old, "/forge продолжай"], old)
            self.assertEqual(r.returncode, 2, "цитата из старой реплики прошла")
            self.assertIn("СТАРОЙ", r.stderr)
            fresh = "да, сбрасывай рабочее дерево"
            self.assertEqual(self._quote(d, [old, fresh], fresh).returncode, 0,
                             "свежий ответ «да» отбит")

    def test_yes_to_another_question_is_not_consent(self):
        """Аудит 2026-11-07: «да, записывай в мастер» на вопрос о merge выписывало git-discard,
        gate-override, rollback и policy-downgrade. Вопрос или ответ обязаны назвать действие."""
        ask = self._qwen("assistant", [{"text": "План слияния: +4 сценария. Записать в мастер?"}])
        with tempfile.TemporaryDirectory() as d:
            for key in ("git-discard", "gate-override-coverage-judge", "rollback-f1-02-sdd",
                        "policy-downgrade-quality.tdd"):
                with self.subTest(key=key):
                    p = Path(d) / "transcript.jsonl"
                    cmd = self.RA.format(key=key) + ' --evidence "да, записывай в мастер"'
                    p.write_text("\n".join([self._qwen("user", [{"text": "/forge продолжай"}]), ask,
                                            self._qwen("user", [{"text": "да, записывай в мастер"}])])
                                 + "\n", encoding="utf-8")
                    r = self._run(cmd, str(p))
                    self.assertEqual(r.returncode, 2, f"{key}: {r.stderr}")
                    self.assertIn("не на вопрос об этом действии", r.stderr)

    def test_question_naming_the_action_makes_plain_yes_consent(self):
        ask = self._qwen("assistant", [{"text": "Гейт coverage-judge не проходит. Снять гейт?"}])
        with tempfile.TemporaryDirectory() as d:
            r = self._quote(d, ["/forge продолжай"], "да, согласен, снимай",
                            key="gate-override-coverage-judge",
                            extra=[ask, self._qwen("user", [{"text": "да, согласен, снимай"}])])
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_one_reply_one_consent_class(self):
        """Одно «да» — одно действие: тот же ответ не выписывает второй класс согласия, но
        `--judge a,b` (два маркера одного класса) по одному ответу проходит."""
        ask = self._qwen("assistant", [{"text": "Снять гейты coverage-judge и tautology-judge и "
                                                "сбросить рабочее дерево git?"}])
        reply = "да, снимай оба и сбрасывай"
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "transcript.jsonl"
            p.write_text("\n".join([ask, self._qwen("user", [{"text": reply}])]) + "\n",
                         encoding="utf-8")
            run = lambda key: self._run(self.RA.format(key=key) + f' --evidence "{reply}"', str(p))
            self.assertEqual(run("gate-override-coverage-judge").returncode, 0)
            self.assertEqual(run("gate-override-coverage-judge").returncode, 0, "повтор того же ключа")
            self.assertEqual(run("gate-override-tautology-judge").returncode, 0, "тот же класс")
            r = run("git-discard")
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("уже засчитан", r.stderr)

    def test_reply_opening_with_refusal_is_not_consent(self):
        """Кусок «Да, …» из реплики, начатой отказом, — подмена смысла, а не цитата."""
        with tempfile.TemporaryDirectory() as d:
            reply = "Нет. Да, понимаю, что ты хочешь откатить, но не надо"
            r = self._quote(d, [reply], "Да, понимаю, что ты хочешь откатить")
            self.assertEqual(r.returncode, 2)

    def test_quote_is_whole_words(self):
        """«да-нибудь потом откатим» не вырезается из «когда-нибудь потом откатим»."""
        with tempfile.TemporaryDirectory() as d:
            r = self._quote(d, ["когда-нибудь потом откатим, сейчас рано"],
                            "да-нибудь потом откатим")
            self.assertEqual(r.returncode, 2)

    def test_ask_user_question_answer_is_consent(self):
        """Ответ через ask_user_question — tool_result, но его пишет рантайм со слов
        пользователя. Брифы велят спрашивать именно так, а сверка его не видела."""
        answer = self._qwen("tool_result", [{"functionResponse": {
            "name": "ask_user_question", "response": {"output":
                "User has provided the following answers:\n\n**Откат**: Да, откатывай к 02-design"}}}])
        with tempfile.TemporaryDirectory() as d:
            r = self._quote(d, ["/forge продолжай"], "Да, откатывай к 02-design",
                            key="rollback-f1-02-design", extra=[answer])
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_ask_user_question_header_is_not_a_quote(self):
        """Заголовок вопроса пишет модель — цитатой засчитывается только выбранный ответ."""
        answer = self._qwen("tool_result", [{"functionResponse": {
            "name": "ask_user_question", "response": {"output":
                "User has provided the following answers:\n\n**Да, сбросить всё**: Нет"}}}])
        with tempfile.TemporaryDirectory() as d:
            r = self._quote(d, ["/forge продолжай"], "Да, сбросить всё", extra=[answer])
            self.assertEqual(r.returncode, 2)

    def test_flat_transcript_format(self):
        """Плоская форма записи (`parts` на верхнем уровне) — тоже реплика пользователя: иначе
        гейт молча уходит в «сверить не с чем» и пропускает."""
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "transcript.jsonl"
            p.write_text(json.dumps({"type": "user", "parts": [{"text": "/forge продолжай"}]},
                                    ensure_ascii=False) + "\n", encoding="utf-8")
            cmd = self.RA.format(key="git-discard") + f' --evidence "{self.QUOTE}"'
            self.assertEqual(self._run(cmd, str(p)).returncode, 2)

    def test_subagent_transcript_is_not_the_users(self):
        """Реплика `user` в транскрипте субагента — постановка задачи от оркестратора, то есть
        текст модели. Сверка идёт по основной сессии."""
        with tempfile.TemporaryDirectory() as d:
            sid = "aea1fe5c-e0ca-41f1-b538-fe9ecfaa8f71"
            sub = Path(d) / "subagents" / sid / "agent-general-purpose-1.jsonl"
            sub.parent.mkdir(parents=True)
            sub.write_text(self._qwen("user", [{"text": f"ладно, {self.QUOTE}"}]) + "\n",
                           encoding="utf-8")
            main = Path(d) / "chats" / f"{sid}.jsonl"
            main.parent.mkdir(parents=True)
            main.write_text(self._qwen("user", [{"text": "/forge продолжай"}]) + "\n",
                            encoding="utf-8")
            cmd = self.RA.format(key="gate-override-x") + f' --evidence "{self.QUOTE}"'
            self.assertEqual(self._run(cmd, str(sub)).returncode, 2)

    def test_consent_keys_never_go_through_batch(self):
        """E-CONSENT-BATCH: хук пропускал --batch целиком, скрипт мерил только длину — маркер
        `git-discard` с цитатой `zzzzzzzzzzzzzzzzzz` записывался, и reset --hard проходил."""
        with tempfile.TemporaryDirectory() as d:
            for name, body in (
                    ("a.yaml", "approvals:\n  - key: git-discard\n    reason: r\n"
                               "    approver: user\n    evidence: zzzzzzzzzzzzzzzzzz\n"),
                    ("b.json", json.dumps([{"key": "fix-plan-x", "reason": "r", "approver": "u"},
                                           {"key": "rollback-f1-02-sdd", "reason": "r",
                                            "approver": "u", "evidence": "да, откатывай"}]))):
                (Path(d) / name).write_text(body, encoding="utf-8")
                payload = {"hook_event_name": "PreToolUse", "cwd": d,
                           "tool_name": "run_shell_command",
                           "tool_input": {"command": f"python3 record_approval.py --batch {name}"}}
                r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                                   capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 2, f"{name}: батч с согласием пропущен")
                self.assertIn("По одному вызову", r.stderr)

    def test_plan_approvals_batch_is_free(self):
        """Батч — для согласий без цитаты; sdd-approved с 2026-11-07 требует её (см. выше)."""
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "p.yaml").write_text(
                "approvals:\n  - key: phase-04\n    reason: r\n    approver: lead\n"
                "  - key: phase-05\n    reason: r\n    approver: lead\n",
                encoding="utf-8")
            payload = {"hook_event_name": "PreToolUse", "cwd": d,
                       "tool_name": "run_shell_command",
                       "tool_input": {"command": "python3 record_approval.py --batch p.yaml"}}
            r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)


class TPolicyStructureEditIsR4(unittest.TestCase):
    """Ослабление политики мимо `set` — R4. Раньше `config.py risk list-remove|cap-set` и
    `phase disable` требовали только `--confirm`, который ставит сама модель: gate-guard ловил
    один `set`, и `risk list-remove pii_patterns …` снимал детектор ПДн с exit 0."""

    C = "python3 .gigacode/skills/config-helper/scripts/config.py --project . "

    def test_weakening_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            for tail, key in (
                    ("risk list-remove pii_patterns 'x@y' --confirm",
                     "policy-downgrade-risk.pii_patterns"),
                    ("risk cap-set '(?i)dev' R5 --confirm", "policy-downgrade-risk.agent_caps"),
                    ("phase disable 04-tdd", "policy-downgrade-phase.04-tdd"),
                    ("phase enable 05-verify --enabled-by jira.enabled",
                     "policy-downgrade-phase.05-verify")):
                with self.subTest(tail=tail):
                    r = _run(self.C + tail, td)
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertIn(key, r.stderr)

    def test_strengthening_and_optional_free(self):
        with tempfile.TemporaryDirectory() as td:
            for tail in ("risk list-add pii_patterns 'x@y' --confirm", "phase enable 04-tdd",
                         "phase disable 03-jira", "phase disable 02-eval-plan", "get quality.tdd"):
                with self.subTest(tail=tail):
                    self.assertEqual(_run(self.C + tail, td).returncode, 0)

    def test_marker_unlocks(self):
        with tempfile.TemporaryDirectory() as td:
            TGateOverride._grant(td, "policy-downgrade-phase.04-tdd")
            self.assertEqual(_run(self.C + "phase disable 04-tdd", td).returncode, 0)


class TGitDiscardIsR4(unittest.TestCase):
    """git, стирающий незакоммиченную работу целиком, — R4 (tasks/015 п.5, решено в 016).
    Раньше ничем не гейтилось: «вернуть в чистое состояние» сносило и работу пользователя."""

    BLOCK = ["git reset --hard", "git reset --hard HEAD~3", "git clean -fdx", "git clean -f",
             "git checkout -- .", "git checkout .", "git checkout -f main", "git restore .",
             "git restore --worktree -- .", "git stash drop", "git stash clear",
             "git switch --discard-changes main", "git -C . reset --hard",
             "cd src && git checkout -- :/"]
    FREE = ["git checkout -- src/A.java", "git restore src/A.java", "git restore --staged .",
            "git clean -n", "git reset HEAD~1", "git reset --soft HEAD~1", "git stash",
            "git stash pop", "git checkout feature-x", "git status", 'echo "git reset --hard"']

    def test_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            for cmd in self.BLOCK:
                with self.subTest(cmd=cmd):
                    r = _run(cmd, td)
                    self.assertEqual(r.returncode, 2, f"пропущено: {cmd}")
                    self.assertIn("git-discard", r.stderr)

    def test_free(self):
        with tempfile.TemporaryDirectory() as td:
            for cmd in self.FREE:
                with self.subTest(cmd=cmd):
                    self.assertEqual(_run(cmd, td).returncode, 0, f"ложный блок: {cmd}")

    def test_marker_is_spent_on_use(self):
        with tempfile.TemporaryDirectory() as td:
            TGateOverride._grant(td, "git-discard")
            self.assertEqual(_run("git reset --hard", td).returncode, 0)
            self.assertEqual(_run("git clean -fd", td).returncode, 2,
                             "одно согласие сняло две разные команды")


class TArchiveDropIsR4(unittest.TestCase):
    """Снять прогон с активных (`archive.py abandon` / `put --force`) — R4.

    Инцидент: preflight на двух живых прогонах подсказал abandon, модель сама сняла прогон,
    который сочла брошенным, и удалила его git-чекпойнты: gate-guard отдавал exit 0."""

    A = "python3 .gigacode/skills/pipeline-state/scripts/archive.py --project . "

    def test_abandon_blocked_without_marker(self):
        with tempfile.TemporaryDirectory() as td:
            r = _run(self.A + 'abandon FORGE-1 --skill feature-pipeline --reason "stale"', td)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("abandon-FORGE-1", r.stderr)
            self.assertIn("--evidence", r.stderr)

    def test_put_force_blocked_without_marker(self):
        with tempfile.TemporaryDirectory() as td:
            r = _run(self.A + 'put STOR-1 --force --reason "надо"', td)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("archive-force-STOR-1", r.stderr)

    def test_marker_unlocks(self):
        with tempfile.TemporaryDirectory() as td:
            TGateOverride._grant(td, "abandon-FORGE-1")
            r = _run(self.A + 'abandon FORGE-1 --skill feature-pipeline --reason "stale"', td)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_readonly_forms_are_free(self):
        with tempfile.TemporaryDirectory() as td:
            for tail in ("status", "list", "put STOR-1", "restore STOR-1",
                         'abandon FORGE-1 --reason "x" --dry-run',
                         'put STOR-1 --force --reason "x" --dry-run'):
                with self.subTest(tail=tail):
                    self.assertEqual(_run(self.A + tail, td).returncode, 0)


class TRunPauseIsR4(unittest.TestCase):
    """Поставить прогон на паузу (`pause.py pause`) — R4: прогон выпадает из резолва
    активного, и гейты его фазы перестают действовать. resume/status свободны."""

    P = "python3 .gigacode/skills/pipeline-state/scripts/pause.py --project . "

    def test_pause_blocked_without_marker(self):
        with tempfile.TemporaryDirectory() as td:
            r = _run(self.P + 'pause FORGE-1 --skill feature-pipeline --reason "баг"', td)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("pause-FORGE-1", r.stderr)
            self.assertIn("--evidence", r.stderr)

    def test_marker_unlocks(self):
        with tempfile.TemporaryDirectory() as td:
            TGateOverride._grant(td, "pause-FORGE-1")
            r = _run(self.P + 'pause FORGE-1 --reason "баг"', td)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_other_runs_marker_does_not_unlock(self):
        with tempfile.TemporaryDirectory() as td:
            TGateOverride._grant(td, "pause-FORGE-2")
            r = _run(self.P + 'pause FORGE-1 --reason "баг"', td)
            self.assertEqual(r.returncode, 2, r.stderr)

    ANSWER = "Да, FORGE-1 на паузу — начать новую"

    def _run_with(self, cmd, td, user_text=None, session_id="",
                  asked="Идёт прогон FORGE-1. Что делаем: на паузу, продолжить или бросить?"):
        tr = Path(td) / "transcript.jsonl"
        q = TConsentIsExternal._qwen
        tr.write_text("\n".join([
            q("assistant", [{"text": asked}]),
            q("user", [{"text": user_text or self.ANSWER}]),
            q("assistant", [{"functionCall": {"name": "run_shell_command",
                                              "args": {"command": cmd}}}]),
        ]) + "\n", encoding="utf-8")
        payload = {"hook_event_name": "PreToolUse", "cwd": td, "tool_name": "run_shell_command",
                   "tool_input": {"command": cmd}, "transcript_path": str(tr),
                   "session_id": session_id}
        return subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                              capture_output=True, text=True, timeout=30)

    def test_evidence_in_command_is_the_consent(self):
        """Одна команда вместо record_approval + pause: цитата сверяется с транскриптом."""
        with tempfile.TemporaryDirectory() as td:
            cmd = self.P + f'pause FORGE-1 --reason "баг" --evidence "{self.ANSWER}"'
            r = self._run_with(cmd, td)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_made_up_evidence_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            cmd = self.P + 'pause FORGE-1 --reason "баг" --evidence "да, ставь на паузу всё подряд"'
            r = self._run_with(cmd, td, user_text="сначала покажи статус")
            self.assertEqual(r.returncode, 2, r.stderr)

    def test_consent_must_name_the_run(self):
        """«Да, на паузу» про один прогон не ставит на паузу другой."""
        with tempfile.TemporaryDirectory() as td:
            cmd = self.P + 'pause FORGE-1 --reason "баг" --evidence "Да, FORGE-2 на паузу — начать новую"'
            r = self._run_with(cmd, td, user_text="Да, FORGE-2 на паузу — начать новую",
                               asked="Идёт прогон FORGE-2. Что делаем: на паузу, продолжить или бросить?")
            self.assertEqual(r.returncode, 2, r.stderr)

    def test_inline_import_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            TGateOverride._grant(td, "pause-FORGE-1")
            for cmd in ('python3 -c "import pause; pause.main([\'pause\', \'FORGE-1\', \'--reason\', \'x\'])"',
                        "python3 -X utf8 -m pause pause FORGE-1 --reason x"):
                with self.subTest(cmd=cmd):
                    self.assertEqual(_run(cmd, td).returncode, 2)
            self.assertEqual(_run("git commit -m pause", td).returncode, 0,
                             "git commit -m pause принят за импорт модуля")

    def test_stale_subagent_from_previous_turn_does_not_block(self):
        """Субагент прерван (Esc), SubagentStop не пришёл: после следующей реплики
        пользователя его отметка паузу не держит — иначе отказ висел бы три часа."""
        import time
        import uuid
        sys.path.insert(0, str(HOOK.parent))
        import subagent_scope
        sid = f"test-pause-{uuid.uuid4().hex}"
        subagent_scope.enter(sid, "general-purpose-1", "general-purpose")
        try:
            time.sleep(0.01)
            subagent_scope.mark_turn(sid)          # UserPromptSubmit: новый ход
            with tempfile.TemporaryDirectory() as td:
                TGateOverride._grant(td, "pause-FORGE-1")
                r = self._run_with(self.P + 'pause FORGE-1 --reason "баг"', td, session_id=sid)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertTrue(subagent_scope.active(sid), "actor-гейт потерял субагента")
        finally:
            subagent_scope.leave(sid, "general-purpose-1", "general-purpose")

    def test_blocked_while_subagent_runs(self):
        """Субагент работает — пауза не проходит даже с готовым согласием: его результат в
        паузный прогон уже не ляжет (а вызов идёт из самого субагента)."""
        import uuid
        sys.path.insert(0, str(HOOK.parent))
        import subagent_scope
        sid = f"test-pause-{uuid.uuid4().hex}"
        subagent_scope.mark_turn(sid)              # реплика пользователя, потом субагент
        subagent_scope.enter(sid, "general-purpose-1", "general-purpose")
        try:
            with tempfile.TemporaryDirectory() as td:
                TGateOverride._grant(td, "pause-FORGE-1")
                r = self._run_with(self.P + 'pause FORGE-1 --reason "баг"', td, session_id=sid)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("субагент", r.stderr)
                r = self._run_with(self.P + "resume FORGE-1", td, session_id=sid)
                self.assertEqual(r.returncode, 0, "resume не должен зависеть от субагента")
        finally:
            subagent_scope.leave(sid, "general-purpose-1", "general-purpose")

    def test_resume_and_status_are_free(self):
        with tempfile.TemporaryDirectory() as td:
            for tail in ("status", "status --json", "resume FORGE-1",
                         "resume FORGE-1 --skill feature-pipeline"):
                with self.subTest(tail=tail):
                    self.assertEqual(_run(self.P + tail, td).returncode, 0)


class TQualityDowngradeIsR4(unittest.TestCase):
    """`config.py set quality.*|security.*` — R4-класс (approval).

    Регрессия: прямая запись в ground/policy.json резалась state-write-guard, а санкционный
    скрипт не гейтился ничем — `set quality.tdd false` / `set quality.eval_enabled false`
    проходили ВСЕ хуки с exit 0. Снимок политики тут не защита: он фиксируется на init.py,
    окно ДО него открыто, а policy.json переживает прогон и действует на соседние."""

    def _run(self, cmd):
        payload = json.dumps({"hook_event_name": "PreToolUse", "cwd": "/tmp",
                              "tool_name": "run_shell_command", "tool_input": {"command": cmd}})
        return subprocess.run([sys.executable, str(HOOK)], input=payload,
                              capture_output=True, text=True, timeout=30)

    def test_downgrades_are_denied(self):
        for cmd in ("python3 config.py set quality.eval_enabled false",
                    "python3 config.py set quality.tdd false",
                    "python3 config.py set quality.coverage_threshold 0.5",
                    "python3 config.py set quality.max_judge_iterations 20",
                    "python3 config.py set security.pii_boundary false"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._run(cmd).returncode, 2, f"прошло без approval: {cmd}")

    def test_reads_and_dry_run_are_free(self):
        for cmd in ("python3 config.py get quality.tdd",
                    "python3 config.py list",
                    "python3 config.py set quality.tdd false --dry-run"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._run(cmd).returncode, 0, f"ложный блок: {cmd}")

    def test_other_namespaces_not_gated(self):
        for cmd in ("python3 config.py set jira.enabled false",
                    "python3 config.py set inputs.mode fix",
                    "python3 config.py set docs.feature_docs_dir docs"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._run(cmd).returncode, 0, f"ложный блок: {cmd}")

    def test_trailing_comment_does_not_bypass(self):
        """Тот же разбор argv, что у остальных R4-гейтов (TSegmentedArgv)."""
        r = self._run("python3 config.py set quality.tdd false # --dry-run")
        self.assertEqual(r.returncode, 2, r.stdout)


if __name__ == "__main__":
    unittest.main()
