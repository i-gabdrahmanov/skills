#!/usr/bin/env python3
"""Тесты add_steps.py (feature-pipeline версия) — добавление шагов в manifest + ОБЯЗАТЕЛЬНАЯ
пересборка gate.json/phase-defs.json и проставление required_judges по маске. Раньше прямого
теста не было (логика косвенно пинилась test_phase_consistency). Здесь фиксируем поведение
рантайма: идемпотентность, маска судей для 04-build-*, синхронизацию gate.

Также покрываем п.9 KIDPPRB-9254: валидация task-id из step-id против task-plan.tasks[].id,
формат task-id (regex), warning при отсутствии plan, exit-коды (0/1/2).

Запуск:
  python3 test_add_steps.py            — script-style runner (PASSED/FAILED)
  python3 -m pytest test_add_steps.py  — pytest discovery (использует unittest.TestCase)
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "add_steps.py"
SKILL = "feature-pipeline"
FEATURE = "demo"
PASSED = 0
FAILED = 0


def _project(td: str) -> Path:
    project = Path(td)
    d = project / "ground" / "statements" / SKILL / FEATURE
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps({
        "skill": SKILL, "feature": FEATURE, "context": {},
        "steps": [{"id": "02-design", "status": "completed"}],
    }), encoding="utf-8")
    return project


def run(project: Path, steps: list, task_plan: str | None = None,
        extra_args: list | None = None):
    """add_steps использует Path.cwd() — запускаем с cwd=project."""
    argv = [sys.executable, str(SCRIPT), "--skill", SKILL, "--feature", FEATURE,
            "--steps", json.dumps(steps)]
    if task_plan:
        argv += ["--task-plan", task_plan]
    if extra_args:
        argv += list(extra_args)
    r = subprocess.run(argv, capture_output=True, text=True, cwd=str(project))
    try:
        parsed = json.loads(r.stdout.strip())
    except json.JSONDecodeError:
        parsed = {}
    return r.returncode, parsed, (r.stdout + r.stderr).strip()


def _manifest(project: Path) -> dict:
    return json.loads(
        (project / "ground" / "statements" / SKILL / FEATURE / "manifest.json").read_text(encoding="utf-8"))


def check(name: str, cond: bool, detail: str = ""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  OK {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}  {detail}")


# ──────────────────────────────────────────────────────────────────────────
# Pytest-стиль: класс с test_* методами. Запускается и через pytest, и через
# ручной `python3 test_add_steps.py` (см. main()).
# ──────────────────────────────────────────────────────────────────────────

class TestAddStepsValidation(unittest.TestCase):
    """П.9 KIDPPRB-9254: валидация task-id из id шага против task-plan.tasks[].id."""

    def _make_project(self, plan_tasks: list | None, plan_location: str = "docs") -> tuple[Path, Path]:
        """Создаёт временный проект с манифестом и (опционально) task-plan.json.
        plan_location: 'docs' | 'ground' | 'gigacode' | 'missing' | 'custom'."""
        td = tempfile.mkdtemp()
        project = _project(td)
        if plan_tasks is None:
            self.addCleanup(lambda: __import__("shutil").rmtree(td, ignore_errors=True))
            return project, Path(td)
        if plan_location == "docs":
            p = project / "docs" / SKILL / FEATURE / "task-plan.json"
        elif plan_location == "ground":
            p = project / "ground" / "statements" / SKILL / FEATURE / "task-plan.json"
        elif plan_location == "gigacode":
            p = project / ".gigacode" / "pipeline-state" / FEATURE / "task-plan.json"
        elif plan_location == "custom":
            p = project / "weird" / "place" / "task-plan.json"
        else:
            p = None
        if p is not None:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"tasks": [{"id": t} for t in plan_tasks]}), encoding="utf-8")
        self.addCleanup(lambda: __import__("shutil").rmtree(td, ignore_errors=True))
        return project, p

    # 1. Неизвестный task-id → exit 2 + error содержит имя таска и список доступных
    def test_add_steps_rejects_unknown_task_id(self):
        project, plan = self._make_project(["TASK1", "TASK2"], "docs")
        rc, j, out = run(project, [{"id": "04-test-TASK9", "title": "t"}], task_plan=str(plan))
        self.assertEqual(rc, 2, f"ожидался exit 2, получили {rc}; out={out!r}")
        self.assertEqual(j.get("status"), "error", out)
        self.assertEqual(j.get("error_class"), "validation", out)
        self.assertIn("not found in task-plan", j.get("error", ""), out)
        self.assertIn("TASK9", j.get("error", ""), out)

    # 2. Известный task-id → exit 0 + шаг добавился
    def test_add_steps_accepts_known_task_id(self):
        project, plan = self._make_project(["TASK1", "TASK2", "TASK3"], "docs")
        rc, j, out = run(project, [
            {"id": "04-test-TASK2", "title": "RED TASK2", "depends_on": ["02-design"]},
            {"id": "04-build-TASK2", "depends_on": ["04-test-TASK2"]},
        ], task_plan=str(plan))
        self.assertEqual(rc, 0, f"ожидался exit 0, получили {rc}; out={out!r}")
        self.assertEqual(j.get("status"), "ok", out)
        self.assertEqual(j.get("added"), 2, out)
        man = _manifest(project)
        ids = [s["id"] for s in man["steps"]]
        self.assertIn("04-test-TASK2", ids, str(ids))
        self.assertIn("04-build-TASK2", ids, str(ids))

    # 3. Малформедный task-id (формат не подходит) → exit 2
    def test_add_steps_rejects_malformed_task_id(self):
        project, plan = self._make_project(["TASK1"], "docs")
        # Слишком короткий: 'a' — 1 символ (<3)
        rc, j, out = run(project, [{"id": "04-test-a", "title": "x"}], task_plan=str(plan))
        self.assertEqual(rc, 2, f"short id: ожидался exit 2, получили {rc}; out={out!r}")
        self.assertIn("недопустим", j.get("error", "").lower(), out)
        # Запрещённый символ: точка (1.2.3) — формат не пропустит даже если id в плане
        rc2, j2, out2 = run(project, [{"id": "04-test-T1.x", "title": "x"}],
                            task_plan=str(plan))
        self.assertEqual(rc2, 2, f"dot id: ожидался exit 2, получили {rc2}; out={out2!r}")
        self.assertIn("формат", j2.get("error", "").lower(), out2)
        # Слишком длинный (>64)
        long_id = "a" + "x" * 70
        rc3, j3, out3 = run(project, [{"id": f"04-test-{long_id}"}],
                            task_plan=str(plan))
        self.assertEqual(rc3, 2, f"long id: ожидался exit 2, получили {rc3}; out={out3!r}")
        self.assertIn("длин", j3.get("error", "").lower(), out3)
        # Старт не с буквы: цифра в начале
        rc4, j4, out4 = run(project, [{"id": "04-test-1abc"}],
                            task_plan=str(plan))
        self.assertEqual(rc4, 2, f"digit-start id: ожидался exit 2, получили {rc4}; out={out4!r}")

    # 4. Нет task-plan → warning в stderr, exit 0 (НЕ падаем)
    def test_add_steps_warns_when_no_task_plan(self):
        project, _ = self._make_project(None)
        rc, j, _out, stderr = _run_capture(project, [{"id": "04-test-TASK1", "title": "RED"}])
        # plan отсутствует → строгая сверка пропускается, шаг добавляется
        self.assertEqual(rc, 0, f"ожидался exit 0, получили {rc}; out={_out!r}")
        self.assertEqual(j.get("status"), "ok", _out)
        self.assertIn("WARNING", stderr)
        self.assertIn("task-plan.json", stderr)
        self.assertIn(FEATURE, stderr)

    # 5. error-сообщение содержит список доступных id
    def test_add_steps_lists_available_ids_in_error_message(self):
        project, plan = self._make_project(["TASK1", "TASK2", "TASK3"], "docs")
        rc, j, out = run(project, [{"id": "04-test-TASK9"}], task_plan=str(plan))
        self.assertEqual(rc, 2, out)
        err = j.get("error", "")
        for expected in ("TASK1", "TASK2", "TASK3"):
            self.assertIn(expected, err, f"available-id '{expected}' отсутствует в error: {err!r}")
        # Префикс формата 'available: '
        self.assertIn("available:", err, err)
        # Feature-key в сообщении (для ориентации оператора)
        self.assertIn(FEATURE, err, err)

    # 6. (бонус) auto-discovery task-plan: план в ground/statements/.../ берётся без --task-plan
    def test_add_steps_auto_discovers_task_plan_in_ground(self):
        project, _ = self._make_project(["KID1", "KID2"], "ground")
        # БЕЗ --task-plan — скрипт должен сам найти план в ground/statements/...
        rc, j, out = run(project, [{"id": "04-test-KID1", "title": "x"}])
        self.assertEqual(rc, 0, f"ожидался exit 0, получили {rc}; out={out!r}")
        self.assertEqual(j.get("status"), "ok", out)
        self.assertEqual(j.get("added"), 1, out)


def _run_capture(project: Path, steps: list, task_plan: str | None = None,
                 extra_args: list | None = None):
    """Возвращает (rc, json, stdout, stderr) — нужно для теста warning в stderr."""
    argv = [sys.executable, str(SCRIPT), "--skill", SKILL, "--feature", FEATURE,
            "--steps", json.dumps(steps)]
    if task_plan:
        argv += ["--task-plan", task_plan]
    if extra_args:
        argv += list(extra_args)
    r = subprocess.run(argv, capture_output=True, text=True, cwd=str(project))
    try:
        parsed = json.loads(r.stdout.strip())
    except json.JSONDecodeError:
        parsed = {}
    return r.returncode, parsed, r.stdout.strip(), r.stderr.strip()


# ──────────────────────────────────────────────────────────────────────────
# Script-style runner (legacy) — запускается как `python3 test_add_steps.py`.
# Дублирует ключевые кейсы из TestAddStepsValidation в процедурном виде,
# чтобы прогон был виден и без pytest.
# ──────────────────────────────────────────────────────────────────────────

class TestDeriveFromTaskPlan(unittest.TestCase):
    """--from-task-plan: набор шагов и их зависимости выводятся из плана и конфига.

    Раньше шаги диктовались прозой брифа, и две ручки конфига влияли на НАЛИЧИЕ шага, но не
    на зависимость от него: при quality.tdd:false бриф предписывал не заводить 04-test-<id>
    и одновременно ссылаться на него из 04-build-<id>. Получался шаг, не готовый никогда, —
    read.py показывал пустой next_runnable, preflight-validate тот же шаг пропускал.
    """

    TASKS = [
        # migration+entity → test-exempt по quality.no_test_layers: RED не нужен
        {"id": "T1", "title": "Миграция", "layers": ["migration", "entity"],
         "artifacts": ["db/changelog/x.xml"]},
        {"id": "T2", "title": "Сервис", "layers": ["service"],
         "artifacts": ["src/main/java/a/S.java"]},
    ]

    def _project(self, quality: dict) -> Path:
        td = tempfile.mkdtemp()
        project = Path(td)
        (project / "ground").mkdir(parents=True)
        (project / "ground" / "policy.json").write_text(
            json.dumps({"quality": quality}), encoding="utf-8")
        d = project / "ground" / "statements" / SKILL / FEATURE
        d.mkdir(parents=True)
        (d / "manifest.json").write_text(json.dumps({
            "skill": SKILL, "feature": FEATURE, "context": {},
            "steps": [{"id": "02-design", "status": "completed"},
                      {"id": "05-tests", "status": "pending", "depends_on": []}],
        }), encoding="utf-8")
        docs = project / "docs" / SKILL / FEATURE
        docs.mkdir(parents=True)
        (docs / "task-plan.json").write_text(json.dumps({"tasks": self.TASKS}),
                                             encoding="utf-8")
        return project

    def _derive(self, quality: dict):
        project = self._project(quality)
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "--project-root", str(project),
             "--skill", SKILL, "--feature", FEATURE, "--from-task-plan"],
            capture_output=True, text=True, cwd=str(project))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        man = json.loads((project / "ground/statements" / SKILL / FEATURE /
                          "manifest.json").read_text(encoding="utf-8"))
        return {s["id"]: s.get("depends_on", []) for s in man["steps"]}

    def test_tdd_on_eval_on(self):
        steps = self._derive({"tdd": True, "eval_enabled": True})
        self.assertNotIn("04-test-T1", steps, "test-exempt задача получила RED-шаг")
        self.assertEqual(steps["04-build-T1"], ["02-eval-plan"])
        self.assertEqual(steps["04-test-T2"], ["02-design"])
        self.assertEqual(steps["04-build-T2"], ["04-test-T2", "02-eval-plan"])

    def test_tdd_off_drops_red_step_and_its_dependency(self):
        """Ядро регрессии: нет RED-шага — нет и ссылки на него."""
        steps = self._derive({"tdd": False, "eval_enabled": True})
        self.assertNotIn("04-test-T2", steps)
        self.assertEqual(steps["04-build-T2"], ["02-eval-plan"])

    def test_eval_off_drops_eval_step_and_its_dependency(self):
        steps = self._derive({"tdd": True, "eval_enabled": False})
        self.assertNotIn("02-eval-plan", steps)
        self.assertEqual(steps["04-build-T2"], ["04-test-T2"])
        self.assertEqual(steps["04-build-T1"], ["02-design"],
                         "без RED и без eval build обязан опереться на 02-design")

    def test_verify_step_wired_to_builds(self):
        steps = self._derive({"tdd": True, "eval_enabled": True})
        self.assertEqual(sorted(steps["05-tests"]), ["04-build-T1", "04-build-T2"])

    def test_existing_build_waits_for_new_red_after_layer_change(self):
        project = self._project({"tdd": True, "eval_enabled": False})
        self.addCleanup(shutil.rmtree, project)
        path = project / "ground/statements" / SKILL / FEATURE / "manifest.json"
        cmd = [sys.executable, "-B", str(SCRIPT), "--project-root", str(project),
               "--skill", SKILL, "--feature", FEATURE, "--from-task-plan"]
        subprocess.run(cmd, check=True, capture_output=True)
        manifest = json.loads(path.read_bytes())
        build = next(s for s in manifest["steps"] if s["id"] == "04-build-T1")
        build["status"] = "completed"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        plan = project / "docs" / SKILL / FEATURE / "task-plan.json"
        data = json.loads(plan.read_bytes())
        data["tasks"][0]["layers"] = ["service"]
        plan.write_text(json.dumps(data), encoding="utf-8")
        for _ in range(2):
            subprocess.run(cmd, check=True, capture_output=True)
            build = next(s for s in json.loads(path.read_bytes())["steps"] if s["id"] == "04-build-T1")
            self.assertEqual(build["status"], "pending")
            self.assertEqual(build["depends_on"].count("04-test-T1"), 1)

    def test_init_from_active_phases_uses_manifest_step_ids(self):
        project = self._project({"tdd": True, "eval_enabled": False})
        self.addCleanup(shutil.rmtree, project)
        shutil.rmtree(project / "ground/statements")
        init = SCRIPT.parents[2] / "pipeline-state/scripts/init.py"
        result = subprocess.run(
            [sys.executable, "-B", str(init), "--project", str(project), "--skill", SKILL,
             "--feature", "STOR-1", "--from-phases"], capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        path = project / "ground/statements" / SKILL / "STOR-1" / "manifest.json"
        steps = {step["id"]: step for step in json.loads(path.read_text(encoding="utf-8"))["steps"]}
        self.assertIn("02-design", steps)
        self.assertEqual(steps["06-spec"]["depends_on"], ["05-tests"])
        self.assertNotIn("04-tdd", steps)
        self.assertNotIn("03-jira", steps)

    def test_new_build_invalidates_legacy_verify_and_document_once(self):
        project = self._project({"tdd": False, "eval_enabled": False})
        self.addCleanup(shutil.rmtree, project)
        run_dir = project / "ground/statements" / SKILL / FEATURE
        path = run_dir / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["steps"] = [
            {"id": "02-design", "status": "completed"},
            {"id": "04-build-T1", "status": "completed"},
            {"id": "05-verify", "status": "completed", "depends_on": ["04-build-T1"]},
            {"id": "06-document", "status": "completed", "depends_on": ["05-verify"]},
        ]
        path.write_text(json.dumps(manifest), encoding="utf-8")
        command = [sys.executable, "-B", str(SCRIPT), "--project-root", str(project),
                   "--skill", SKILL, "--feature", FEATURE, "--from-task-plan"]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        updated = {s["id"]: s for s in json.loads(path.read_text(encoding="utf-8"))["steps"]}
        self.assertEqual(updated["05-verify"]["depends_on"], ["04-build-T1", "04-build-T2"])
        self.assertEqual(updated["04-build-T1"]["status"], "completed")
        self.assertEqual(updated["05-verify"]["status"], "pending")
        self.assertEqual(updated["06-document"]["status"], "pending")
        events = run_dir / "events.jsonl"
        journal = events.read_bytes()
        self.assertEqual([json.loads(line)["step_id"] for line in journal.splitlines()],
                         ["05-verify", "06-document"])
        retry = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(events.read_bytes(), journal)

    def test_no_dangling_deps_in_any_config(self):
        for quality in ({"tdd": True, "eval_enabled": True},
                        {"tdd": False, "eval_enabled": True},
                        {"tdd": True, "eval_enabled": False},
                        {"tdd": False, "eval_enabled": False}):
            with self.subTest(quality=quality):
                steps = self._derive(quality)
                for sid, deps in steps.items():
                    for d in deps:
                        self.assertIn(d, steps, f"{sid} зависит от несуществующего {d}")


class TestDependsOnValidation(unittest.TestCase):
    def test_unknown_dep_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            project = _project(td)
            rc, j, out = run(project, [{"id": "04-build-T1", "depends_on": ["04-test-T1"]}])
            self.assertEqual(rc, 2, out)
            self.assertEqual(j.get("error_class"), "validation", out)
            self.assertIn("depends_on", j.get("error", ""), out)

    def test_dep_within_same_batch_ok(self):
        with tempfile.TemporaryDirectory() as td:
            project = _project(td)
            rc, j, out = run(project, [{"id": "04-test-T1"},
                                       {"id": "04-build-T1", "depends_on": ["04-test-T1"]}])
            self.assertEqual(rc, 0, out)
            self.assertEqual(j.get("added"), 2, out)

    def test_canonical_task_id_T1_is_accepted(self):
        """`T1` — канонический пример во ВСЕХ доках (task-plan-schema, 🚨-баннер 02-design).
        Нижняя граница длины task-id стояла на 3 и отбивала именно его: любая фича с
        задачами T1/T2 падала на add_steps с exit 2."""
        with tempfile.TemporaryDirectory() as td:
            project = _project(td)
            rc, j, out = run(project, [{"id": "04-test-T1", "title": "RED T1"}])
            self.assertEqual(rc, 0, f"канонический task-id T1 отбит: {out}")
            self.assertEqual(j.get("added"), 1, out)


class TestProjectRootFlag(unittest.TestCase):
    def test_project_root_reaches_manifest(self):
        """--project-root уважался только при поиске task-plan; манифест искался от cwd."""
        with tempfile.TemporaryDirectory() as td_proj, tempfile.TemporaryDirectory() as td_cwd:
            project = _project(td_proj)
            r = subprocess.run(
                [sys.executable, str(SCRIPT), "--project-root", str(project),
                 "--skill", SKILL, "--feature", FEATURE,
                 "--steps", json.dumps([{"id": "04-test-T1"}])],
                capture_output=True, text=True, cwd=td_cwd)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            man = _manifest(project)
            self.assertIn("04-test-T1", [s["id"] for s in man["steps"]],
                          "шаг ушёл не в тот манифест")


def main() -> int:
    print("=== script-style sanity ===")

    # 1. Добавление новых шагов → added=2, фазы видны сразу (без ребилда кэша)
    with tempfile.TemporaryDirectory() as td:
        project = _project(td)
        rc, j, out = run(project, [
            {"id": "04-test-TASK1", "title": "RED TASK1", "depends_on": ["02-design"]},
            {"id": "04-build-TASK1", "title": "GREEN TASK1", "depends_on": ["04-test-TASK1"]},
        ])
        check("exit 0", rc == 0, out)
        check("added=2", j.get("added") == 2, out)
        check("phase_count>0", j.get("phase_count", 0) > 0, out)

        # required_judges проставлены по маске: 04-build-* → содержит build-judge
        man = _manifest(project)
        build_step = next(s for s in man["steps"] if s["id"] == "04-build-TASK1")
        check("04-build-TASK1 имеет required_judges", bool(build_step.get("required_judges")), str(build_step))
        check("04-build-TASK1 включает build-judge",
              "build-judge" in build_step.get("required_judges", []), str(build_step))

        # Кэш фазовой машины на диск НЕ пишется: состояние выводится из манифеста.
        gate_files = list(project.glob("ground/**/gate.json"))
        check("gate.json на диск не пишется", gate_files == [], str(gate_files))
        check("current_phase выведен из манифеста", bool(j.get("current_phase")), out)

        # 2. Идемпотентность: повторное добавление тех же id → added=0, skipped=2
        rc, j2, out2 = run(project, [
            {"id": "04-test-TASK1", "title": "RED TASK1"},
            {"id": "04-build-TASK1", "title": "GREEN TASK1"},
        ])
        check("повтор → added=0", j2.get("added") == 0, out2)
        check("повтор → skipped=2", j2.get("skipped") == 2, out2)
        # шаг не задублировался
        man2 = _manifest(project)
        ids = [s["id"] for s in man2["steps"]]
        check("нет дублей id", len(ids) == len(set(ids)), str(ids))

    # 3. Нет манифеста → status=error (infra)
    with tempfile.TemporaryDirectory() as td:
        rc, j, out = run(Path(td), [{"id": "04-test-TASK1"}])
        check("нет манифеста → error", j.get("status") == "error", out)

    # 4. Шаблонный суффикс id отклоняется (п.9 KIDPPRB-9254): 04-test-task вместо 04-test-TASK1
    with tempfile.TemporaryDirectory() as td:
        project = _project(td)
        rc, j, out = run(project, [{"id": "04-test-task", "title": "RED"}])
        check("шаблонный суффикс 'task' → error", j.get("status") == "error"
              and "зарезервированный суффикс" in j.get("error", ""), out)

    # 5. Строгая сверка с task-plan: несуществующий task-id → error (validation, exit 2)
    with tempfile.TemporaryDirectory() as td:
        project = _project(td)
        plan_path = project / "docs" / SKILL / FEATURE / "task-plan.json"
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text(json.dumps({"tasks": [{"id": "TASK1"}, {"id": "TASK2"}]}), encoding="utf-8")
        rc, j, out = run(project, [{"id": "04-test-TASK9", "title": "t"}],
                         task_plan=str(plan_path))
        check("task T9 не в плане → exit 2", rc == 2, out)
        check("task T9 не в плане → validation", j.get("error_class") == "validation", out)
        check("task T9 не в плане → error содержит 'not found in task-plan'",
              "not found in task-plan" in j.get("error", ""), out)
        check("task T9 не в плане → error содержит available-список",
              "available:" in j.get("error", "") and "TASK1" in j.get("error", ""), out)

        # а валидный task-id из плана добавляется
        rc, j2, out2 = run(project, [{"id": "04-test-TASK1", "title": "RED TASK1"},
                                     {"id": "04-build-TASK2", "depends_on": ["04-test-TASK1"]}])
        check("валидные task-id из плана добавляются", j2.get("added") == 2, out2)

    # 6. Малформедный task-id (точка/слишком короткий) → exit 2
    with tempfile.TemporaryDirectory() as td:
        project = _project(td)
        plan_path = project / "docs" / SKILL / FEATURE / "task-plan.json"
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text(json.dumps({"tasks": [{"id": "TASK1"}]}), encoding="utf-8")
        rc, j, out = run(project, [{"id": "04-test-a.b"}],
                         task_plan=str(plan_path))
        check("точка в task-id → exit 2", rc == 2, out)
        check("точка в task-id → validation", j.get("error_class") == "validation", out)

    # 7. Нет task-plan → warning в stderr, exit 0, шаг добавляется
    with tempfile.TemporaryDirectory() as td:
        project = _project(td)
        rc, j, _out, stderr = _run_capture(project, [{"id": "04-test-TASK1"}])
        check("нет plan → exit 0", rc == 0, f"{_out!r} / stderr={stderr!r}")
        check("нет plan → WARNING в stderr", "WARNING" in stderr, stderr)
        check("нет plan → шаг добавлен", j.get("added") == 1, _out)

    # 8. --strict-task-plan + нет plan → exit 2
    with tempfile.TemporaryDirectory() as td:
        project = _project(td)
        rc, j, _out, _stderr = _run_capture(project, [{"id": "04-test-TASK1"}],
                                            extra_args=["--strict-task-plan"])
        check("--strict-task-plan без plan → exit 2", rc == 2, _out)
        check("--strict-task-plan без plan → validation",
              j.get("error_class") == "validation", _out)

    print(f"\n{PASSED} passed, {FAILED} failed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
else:
    # При импорте через pytest — прогоняем unittest-кейсы здесь не нужно,
    # pytest сам найдёт TestAddStepsValidation.
    pass
