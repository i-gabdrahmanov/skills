#!/usr/bin/env python3
from __future__ import annotations
"""
preflight-validate.py — проверка готовности шага к выполнению: фаза,
                      субагент, судьи, порядок прохождения.

Запускается оркестратором ПЕРЕД каждым agent()-вызовом фазы (Design, Build, Verify, Document).

Что проверяет:
2. Жёсткая блокировка: step-id должен соответствовать current_phase (из manifest).
   Если не соответствует — exit 1 (фаза пропущена или нарушен порядок).
3. Проверяет, что output предыдущего шага содержит step_id (признак субагента)
4. Проверяет, что все required_judges предыдущего шага пройдены

Usage:
    python3 preflight-validate.py --project <root> --feature <slug> --step-id <step_id>

Exit codes:
    0 — pass (шаг готов к субагенту или уже был сделан субагентом)
    1 — fail (шаг НЕ был сделан субагентом или данные отсутствуют)
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline_phases as pp
import skill_paths  # find_project_root — ре-экспорт из hooks/_project
import forge_events as FE

# Единый источник истины фаз — pipeline_phases.
PREFIX_PHASE = pp.PREFIX_PHASE
MAIN_PHASES = pp.MAIN_PHASES
_guess_phase = pp.guess_phase


def load_manifest(project_root: str, feature: str, skill: str = "feature-pipeline") -> dict | None:
    manifest_path = os.path.join(
        project_root,
        "ground",
        "statements",
        skill,
        feature,
        "manifest.json",
    )
    if not os.path.exists(manifest_path):
        print(f"preflight-validate: manifest not found at {manifest_path}", file=sys.stderr)
        return None
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        print(f"preflight-validate: manifest нечитаем/повреждён ({manifest_path}): {e}", file=sys.stderr)
        return None


def _check_prev_step_judges(manifest: dict, project_root: str, feature: str,
                              step_id: str, skill: str = "feature-pipeline") -> bool:
    """
    Проверяет, что у всех шагов, от которых зависит текущий (depends_on),
    если они имеют required_judges, все их судьи пройдены (verdict файлы с passed=true).
    """
    steps = manifest.get("steps", [])

    # Находим текущий шаг и его depends_on
    current_step = None
    for s in steps:
        if s.get("id") == step_id:
            current_step = s
            break
    if current_step is None:
        return True  # шаг не найден — нечего проверять

    depends_on = current_step.get("depends_on", []) or []
    if not depends_on:
        return True  # нет зависимостей — нечего проверять

    # Собираем статусы шагов для lookup
    step_map = {s["id"]: s for s in steps}

    root = Path(project_root)
    events = FE.read_events(root, skill, feature)

    all_ok = True
    for dep_id in depends_on:
        dep_step = step_map.get(dep_id)
        if dep_step is None:
            continue  # шаг зависимости не найден в manifest — не блокируем

        dep_status = dep_step.get("status", "")
        required = dep_step.get("required_judges", []) or []

        # Проверяем только completed шаги с required_judges
        if not required or dep_status != "completed":
            continue

        blocking = []
        for judge_name in required:
            task_scoped = judge_name in FE.TASK_JUDGES or (
                judge_name == "red-judge" and dep_id.startswith("04-test-"))
            scope = dep_id if task_scoped or judge_name == "design-judge" else None
            verdict = FE.judge(root, skill, feature, judge_name, events, step_id=scope)
            if verdict is None and judge_name == "red-judge" and task_scoped:
                verdict = FE.legacy_completed_red(root, skill, feature, dep_id, events)
            if verdict and verdict.get("layer") != "llm" and verdict.get("passed") is True:
                continue
            if FE.override(root, skill, feature, judge_name, events,
                           step_id=scope if task_scoped else None):
                continue
            problem = "вердикт не найден" if verdict is None else "нет итогового PASS"
            blocking.append(f"{judge_name}: {problem}")

        if blocking:
            all_ok = False
            print(
                f"preflight-validate: FAIL — зависимый шаг '{dep_id}' (completed) "
                f"требует судей, но не все пройдены. Проблемы: {'; '.join(blocking)}",
                file=sys.stderr,
            )

    return all_ok


def check_phase_subagent(manifest: dict, step_id: str, state: Path | None = None) -> bool:
    """Проверяет, что фазы Design/Build/Verify/Document делались через субагента."""
    # Соглашение «какие фазы требуют субагента» — единое, из pipeline_phases.
    if not pp.requires_subagent(step_id):
        # Шаг не требует субагента (00-brd, 01-grounding, 03-jira) — пропускаем
        return True

    # Ищем шаг в manifest
    for step in manifest.get("steps", []):
        if step.get("id") == step_id:
            status = step.get("status", "")

            # Если шаг ещё не завершён (in_progress/pending) — пропускаем (первый запуск)
            if status in ("in_progress", "pending", "skipped"):
                return True

            if status != "completed":
                print(f"preflight-validate: FAIL — шаг '{step_id}' в статусе {status!r}. "
                      "Для повторного запуска переоткрой шаг через update.py --status in_progress.",
                      file=sys.stderr)
                return False

            # Пробуем прочитать output: сначала из step.output, затем из output_file
            output = step.get("output", {})
            if not output and step.get("output_file"):
                import json as _json
                try:
                    output_file = Path(step["output_file"])
                    if state and not output_file.is_absolute():
                        output_file = state / output_file
                    if output_file.exists():
                        output = _json.loads(output_file.read_text(encoding="utf-8"))
                except Exception:
                    output = {}

            # Если шаг завершён — проверяем, есть ли step_id в output
            if isinstance(output, dict) and output.get("step_id") == step_id:
                return True

            # Шаг завершён, но step_id нет — inline!
            print(
                f"preflight-validate: FAIL — step '{step_id}' completed WITHOUT step_id in output. "
                f"Это признак inline-выполнения (байпас субагента). "
                f"Output keys: {list(output) if isinstance(output, dict) else []}",
                file=sys.stderr,
            )
            return False

    # Шаг не найден в manifest — возможно, не создан. Пропускаем.
    print(
        f"preflight-validate: WARN — step '{step_id}' not found in manifest, skipping check",
        file=sys.stderr,
    )
    return True


def _safe_read_json(path: str) -> dict | None:
    """Атомарное чтение JSON-файла с повторной попыткой при race condition.

    Некоторые файловые системы и параллельные хуки могут создавать
    временную inconsistent state. Делаем до 3 попыток с паузой.
    """
    import time
    for attempt in range(3):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, ValueError) as e:
            if attempt < 2:
                time.sleep(0.05 * (attempt + 1))
                continue
            print(f"preflight-validate: WARN — не удалось прочитать {path}: {e}", file=sys.stderr)
            return None
        except OSError as e:
            print(f"preflight-validate: WARN — не удалось открыть {path}: {e}", file=sys.stderr)
            return None
    return None


def _check_gate_phase(project_root: str, step_id: str, feature: str = "pipeline",
                      manifest: dict | None = None) -> bool:
    """Жёсткая блокировка: step-id должен соответствовать current_phase.

    Решение считаем из ЖИВОГО manifest — он и есть источник истины. Персистентный
    gate.json снят: он был кэшем этой же деривации и умел отставать, если sync
    пропущен/упал (P1-4), давая ложное «несоответствие стадий». Манифест не передан —
    не блокируем.

    Правила:
    - Точное совпадение step_id или его фазы с current_phase — разрешено.
    - Префиксное совпадение (например, "04-test-T1" в фазе "04-tdd") — разрешено.
    - Если current_phase пустая (все фазы завершены) — БЛОКИРУЕМ всё.
    - Повторный проход той же фазы (она уже completed) — разрешаем, но
      ТОЛЬКО если шаг относится к этой же фазе (не байпас через неё).
    - Во всех остальных случаях — БЛОКИРУЕМ (фаза пропущена).
    """
    # Решение — только из живого манифеста. Дисковый gate.json снят: он был кэшем
    # этой же деривации и мог отставать, давая ложное «несоответствие стадий».
    if manifest is None:
        return True  # манифеста нет — вне пайплайна, не блокируем
    decision = pp.live_phase_decision(manifest)
    gate = {"current_phase": decision["current_phase"], "phases": decision["phases"]}

    current_phase = gate.get("current_phase", "")
    expected_phase = _guess_phase(step_id)

    # Все фазы завершены
    if current_phase == "":
        print(
            f"preflight-validate: FAIL — все фазы завершены (current_phase=''), "
            f"шаг '{step_id}' (фаза '{expected_phase}') не может быть начат.",
            file=sys.stderr,
        )
        return False

    # Точное или префиксное совпадение с current_phase
    if expected_phase == current_phase:
        return True
    if expected_phase.startswith(current_phase) or current_phase.startswith(expected_phase):
        return True

    # Повторный проход: шаг относится к current_phase, которая уже completed
    current_phase_obj = next((p for p in gate.get("phases", []) if p["id"] == current_phase), None)
    if current_phase_obj and current_phase_obj.get("status") == "completed":
        return True

    # Повторный проход: шаг относится к уже завершённой фазе, 
    # НО ТОЛЬКО если эта фаза совпадает с current_phase
    expected_phase_obj = next((p for p in gate.get("phases", []) if p["id"] == expected_phase), None)
    if expected_phase_obj and expected_phase_obj.get("status") == "completed":
        # Байпас через завершённую фазу — блокируем
        print(
            f"preflight-validate: FAIL — байпас: шаг '{step_id}' относится к уже "
            f"завершённой фазе '{expected_phase}', но current_phase '{current_phase}' "
            f"ещё не завершена. Пропускать фазы нельзя.",
            file=sys.stderr,
        )
        return False

    # Блокировка
    print(
        f"preflight-validate: FAIL — жёсткая блокировка: шаг '{step_id}' "
        f"(фаза '{expected_phase}') не соответствует current_phase "
        f"'{current_phase}'. Предыдущая фаза не завершена. "
        f"Запустите preflight-validate с шагом, соответствующим '{current_phase}'.",
        file=sys.stderr,
    )
    return False


def main():
    parser = argparse.ArgumentParser(
        description="Проверка готовности шага: фаза, субагент, судьи"
    )
    parser.add_argument("--project", default=None, help="Корень проекта")
    parser.add_argument("--feature", required=True, help="Slug фичи")
    parser.add_argument("--step-id", required=True, help="ID шага для проверки")
    parser.add_argument("--skill", default=None,
                        help="Namespace (для резолвинга путей к manifest); по умолчанию — активного прогона")
    args = parser.parse_args()
    # Корень: явный --project > live-маркеры (.git/build.gradle/policy.json|pipeline.json) вверх от cwd.
    if not args.project:
        args.project = skill_paths.find_project_root()


    args.skill = _resolve_skill_ns(args.project, args.skill)
    manifest = load_manifest(args.project, args.feature, skill=args.skill)
    if manifest is None:
        print("preflight-validate: WARN — manifest not found, skipping", file=sys.stderr)
        sys.exit(0)

    # Проверка depends_on: все зависимости шага должны быть completed/skipped
    steps = manifest.get("steps", [])
    step = next((s for s in steps if s["id"] == args.step_id), None)
    if step:
        # ЕДИНЫЙ предикат с read.summarize (pp.deps_satisfied). Раньше здесь было
        # `if dep and ...`: зависимость на НЕСУЩЕСТВУЮЩИЙ шаг молча пропускалась, и preflight
        # объявлял готовым ровно тот шаг, который read.py считал неготовым навсегда.
        status_by_id = {s["id"]: s.get("status") for s in steps if s.get("id")}
        _ok, missing = pp.deps_satisfied(step, status_by_id)
        if missing:
            print(
                f"preflight-validate: FAIL — depends_on not satisfied for '{args.step_id}': "
                f"{', '.join(missing)}",
                file=sys.stderr,
            )
            sys.exit(1)

    # Жёсткая блокировка: проверка current_phase (решение из живого manifest, не с диска)
    if not _check_gate_phase(args.project, args.step_id, args.feature, manifest=manifest):
        sys.exit(1)

    # Проверка судей предыдущего шага
    if not _check_prev_step_judges(manifest, args.project, args.feature, args.step_id, skill=args.skill):
        sys.exit(1)

    result = check_phase_subagent(manifest, args.step_id,
                                 FE.state_dir(Path(args.project), args.skill, args.feature))
    if result:
        print(f"preflight-validate: PASS — step '{args.step_id}' ready for subagent")
        sys.exit(0)
    else:
        print(f"preflight-validate: FAIL — step '{args.step_id}'", file=sys.stderr)
        sys.exit(1)



def _resolve_skill_ns(project, explicit):
    """Namespace ground/statements/<skill>/ активного прогона (см. pipeline-state/_util).
    Хардкод "feature-pipeline" уводил forgefix в чужой каталог — молча."""
    if explicit:
        return str(explicit)
    try:
        import sys as _sys
        from pathlib import Path as _Path
        _hooks = _Path(__file__).resolve().parents[3] / "hooks"
        if str(_hooks) not in _sys.path:
            _sys.path.insert(0, str(_hooks))
        from _project import active_feature_with_skill
        found = active_feature_with_skill(_Path(project))
        if found:
            return found[0]
    except Exception:
        pass
    return "feature-pipeline"

if __name__ == "__main__":
    main()