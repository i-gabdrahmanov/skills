#!/usr/bin/env python3
"""
run_judge.py — Детерминированный runner для судей (judges) feature-pipeline.

Запускает проверки фазы и сохраняет вердикт. Используется когда:
1) Судья реализован как Python-логика (детерминированные проверки без LLM)
2) Нужно сохранить вердикт из LLM-судьи (агента) в единый стор
3) Нужно перепроверить вердикт перед закрытием шага

Usage:
    run_judge.py <phase> <slug> [--step-id <stepId>] [--recheck] [--out <path>]

Phases:
    brd        — проверка БТ на язык бизнеса (нет код-токенов); поддерживает --brd <path>
    sdd        — проверка sdd.md (секции + Given-When-Then); закрывает шаг 02-sdd
    eval       — проверка eval-plan.json
    red        — проверка RED-тестов (только если есть файл вердикта от субагента)
    build      — проверка build-артефактов
    spec       — проверка spec-документов
    coverage   — проверка JaCoCo-покрытия (закрывает шаг 05-tests)
    regression — тесты затронутых модулей не регрессировали vs baseline + затронутый диффом
                 второй сервис вне baseline не красный/не «не прогнан» (module_tests compare)
    design     — tech-design.md + check_taskplan + check_sdd (закрывает шаг 02-design)

Если --recheck указан, скрипт проверяет, что вердикт судьи на диске есть и passed=true.
Если вердикта нет или passed=false — exit 1 (блокировка).

Exit:
    0 — PASS (все проверки пройдены)
    1 — FAIL (блокирующие проблемы — чини и перезапусти, в пределах лимита ре-итераций)
    2 — ERROR (скрипт не может выполнить проверку — нет контекста, нет файлов)
    3 — ESCALATE (исчерпан лимит ре-итераций судьи: quality.max_judge_iterations, дефолт 3) —
        ОСТАНОВИСЬ и спроси пользователя (§0.6); НЕ гоняй судью снова и не правь прод/тесты ради GREEN
"""
from __future__ import annotations

import argparse
import json
import fnmatch
import shlex
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import skill_paths  # единый реестр путей (references/skill-paths.json)
import forge_events as FE  # журнал evidence (skill_paths уже положил hooks/ в sys.path)
import check_brd_doc as _brd_doc  # структурный слой судьи БТ (co-located, Thrust 3)
import charset_hygiene  # чистота текста спеки: китайские/CJK-символы (co-located)
import pipeline_phases as _pp  # мастер-флаг BRD_ENABLED (бизнес-анализ вкл/выкл)

# Phase 0 v2 refactor: двойной рид policy.json → pipeline.json через единый helper.
# Импорт из hooks/_config_loader (skill_paths уже добавил hooks/ в sys.path через _hooks_dir).
from _config_loader import load_project_config  # noqa: E402

SCHEMA_VERSION = "feature-pipeline/judge-verdict@1"

# Стандартные пути — больше не глобальные константы.
# Все пути передаются через аргументы командной строки.
PROJECT_ROOT: Path | None = None
GROUND_DIR: Path | None = None
FEATURE_DOCS_DIR: Path | None = None
SKILL_NAME: str = "feature-pipeline"
BRD_OVERRIDE: Path | None = None  # явный путь к brd.md (--brd) для standalone-проверки
REUSE_SCAN_OVERRIDE: Path | None = None  # явный путь к scan/reuse.json (--reuse-scan)
DIFF_BASE: str = "HEAD"  # база git diff для фазы reuse (--diff-base)
JUDGE_STEP_ID: str | None = None
REFRESH_COVERAGE = False

# Слои, непокрываемые юнит-тестами при test_layer=service-unit (data-holders / framework-generated):
# repository (Spring Data — тело генерит фреймворк), entity (data-класс), dto, config. Coverage-гейт
# не должен требовать их покрытия, иначе он конфликтует с tdd-guard (тот блокирует @DataJpaTest/
# @SpringBootTest — единственный способ покрыть репозиторий). Переопределяется в pipeline.json
# quality.coverage_exclude_globs (список или [] чтобы отключить исключения).
DEFAULT_SERVICE_UNIT_COVERAGE_EXCLUDES = [
    "*/repository/*", "*Repository.java",
    "*/entity/*", "*/entities/*", "*/domain/model/*", "*Entity.java",
    "*/dto/*", "*/config/*", "*/configuration/*",
]


def _set_paths(project_root: Path, skill: str = "feature-pipeline") -> None:
    """Устанавливает глобальные пути для скрипта (вызывается из main())."""
    global PROJECT_ROOT, GROUND_DIR, FEATURE_DOCS_DIR, SKILL_NAME
    PROJECT_ROOT = project_root
    GROUND_DIR = project_root / "ground"
    # docs-расположение резолвится по ground/pipeline.json (in-repo / separate-repo)
    FEATURE_DOCS_DIR = skill_paths.feature_docs_dir(project_root)
    # system-analysis (человеческий обзор) run_judge не читает: инвентарь для гейтов живёт в
    # ground/inventory и резолвится через skill_paths там, где нужен. Флаг --system-analysis-dir
    # снят — после переезда инвентаря он ничего не переопределял и молча не делал ничего.
    SKILL_NAME = skill


def _ensure_inventory(project_root: Path) -> "str | None":
    """Снять инвентарь перед гейтом дизайна. Возвращает текст warning'а или None.

    Инвентарь — топливо кросс-чеков `check_taskplan` (модули из structure.json, классы из
    components.json). Он эфемерный: в git не едет, на свежем клоне или после чистки ground/
    его просто нет. Проверять «есть ли» и тихо пропускать гейт — худший вариант: судья
    отрапортует PASS, не проверив ровно то, ради чего инвентарь и существует.
    Скрипт идемпотентен (сканирует, только если код изменился), поэтому зовём безусловно.
    """
    try:
        script = skill_paths.script(project_root, "system-analyst", "ensure_inventory")
    except Exception as exc:
        return f"инвентарь не снят (скрипт не найден: {exc}) — кросс-чеки дизайна могут быть неполны"
    import subprocess  # локально — как в остальных вызывающих функциях этого модуля
    try:
        r = subprocess.run([sys.executable, str(script), "--root", str(project_root), "--quiet"],
                           capture_output=True, text=True, timeout=300)
    except Exception as exc:
        return f"инвентарь не снят ({exc}) — кросс-чеки дизайна могут быть неполны"
    if r.returncode == 2:
        return ("инвентарь пуст (0 модулей и 0 entities) — кросс-чек reuses/модулей не на чем "
                "выполнить; проверь корень репо кода")
    if r.returncode != 0:
        return f"ensure_inventory вернул {r.returncode}: {(r.stderr or '').strip()[:200]}"
    return None


def _load_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


def _find_feature_dir(slug: str) -> Path | None:
    """Ищет папку фичи: точное совпадение или первый с таким slug в имени."""
    if not FEATURE_DOCS_DIR.exists():
        return None
    exact = FEATURE_DOCS_DIR / slug
    if exact.exists() and exact.is_dir():
        return exact
    for d in FEATURE_DOCS_DIR.iterdir():
        if d.is_dir() and slug in d.name:
            return d
    return None


def _find_judge_verdict(slug: str, judge_name: str) -> Path:
    """Путь к файлу вердикта судьи."""
    return GROUND_DIR / "statements" / SKILL_NAME / slug / "judges" / f"{judge_name}.json"


def _save_verdict(slug: str, judge_name: str, verdict: dict, layer: str = "final") -> Path:
    """Пишет вердикт судьи строкой в журнал прогона (раньше: judges/<name>.json на судью).

    produced_by проставляет журнал по kind — поле из самого вердикта убираем, чтобы
    провенанс нельзя было подделать содержимым.

    `layer` различает две записи, которые гибридный судья делает под ОДНИМ именем:
      • "llm"   — сырой вердикт субагента (--from-output), ВХОД для слияния;
      • "final" — свёртка «пол AND субагент», ИТОГ (его читают update.py и гейты).
    Без метки слияние вычитывало собственный итог как «вердикт субагента» и AND-ило его
    второй раз — детерминированный FAIL залипал навсегда (см. FE.judge(layer=...)).
    """
    payload = {k: v for k, v in verdict.items() if k != "judge"}
    if judge_name == "design-judge":
        payload["step_id"] = "02-design"
    elif judge_name in FE.SCOPED_JUDGES and JUDGE_STEP_ID:
        payload["step_id"] = JUDGE_STEP_ID
    FE.append_event(PROJECT_ROOT, SKILL_NAME, slug, "judge",
                    judge=judge_name, layer=layer, **payload)
    return FE.events_path(PROJECT_ROOT, SKILL_NAME, slug)


def _find_errors_store(slug: str) -> Path:
    """Путь к errors.json — perpetual error store для ре-итераций."""
    return _find_judge_verdict(slug, "errors").with_name("errors.json")


def _save_errors(slug: str, judge_name: str, new_errors: list) -> Path:
    """Сохраняет ошибки в errors.json с дедупликацией и инкрементом iteration.

    При каждом FAIL: добавляет новую запись в iterations, пополняет accumulated_errors
    (только новыми, не дублируя существующие).
    """
    path = _find_errors_store(slug)
    store = _load_json(path) or {
        "$schema": "feature-pipeline/errors-store@1",
        "feature_slug": slug,
        "iterations": [],
        "accumulated_errors": [],
    }

    prev_accumulated = set(store["accumulated_errors"])
    for err in new_errors:
        if err not in prev_accumulated:
            store["accumulated_errors"].append(err)
            prev_accumulated.add(err)

    iteration_num = len(store["iterations"])
    store["iterations"].append({
        "iteration": iteration_num,
        "judge": judge_name,
        "step_id": JUDGE_STEP_ID,
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "errors": new_errors,
    })

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(store, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return path


def _clear_errors(slug: str) -> None:
    """Удаляет errors.json при PASS — ошибки исправлены."""
    path = _find_errors_store(slug)
    if path.exists():
        path.unlink()


def _max_iterations(project_root: Path) -> int:
    """Потолок ре-итераций судьи (policy.json/pipeline.json quality.max_judge_iterations, дефолт 3)."""
    cfg = _load_project_config(project_root) or {}
    try:
        n = int(cfg.get("quality", {}).get("max_judge_iterations", 3))
        return n if n > 0 else 3
    except (TypeError, ValueError):
        return 3


def _load_project_config(project_root: Path) -> dict:
    """Двойной рид policy.json → pipeline.json через hooks/_config_loader (Phase 0 v2 refactor).

    Локальная обёртка вместо прямого импорта из каждого сайта: run_judge — единая точка
    всех читателей config в этой фазе, и обёртка фиксирует контракт «пустой dict при любом
    сбое» (раньше _load_json возвращал None)."""
    try:
        return load_project_config(project_root)
    except (OSError, ValueError, TypeError):
        return {}


def _judge_iteration_count(slug: str, judge_name: str) -> int:
    """Сколько раз ЭТОТ судья уже падал (по errors.json) — для лимита ре-итераций."""
    store = _load_json(_find_errors_store(slug)) or {}
    return sum(1 for it in store.get("iterations", []) if it.get("judge") == judge_name
               and (judge_name != "red-judge" or it.get("step_id") == JUDGE_STEP_ID))


def _maybe_escalate(slug: str, judge_name: str, project_root: Path) -> bool:
    """После сохранения FAIL: исчерпан ли лимит ре-итераций? Если да — печатает STOP-баннер.

    Возвращает True, если оркестратор обязан ОСТАНОВИТЬСЯ и спросить пользователя (exit 3),
    а не молча гонять судью снова (на прогоне #3 модель крутила Verify 1.5 часа без тормоза).
    """
    limit = _max_iterations(project_root)
    count = _judge_iteration_count(slug, judge_name)
    if count < limit:
        return False
    print()
    print(f"⛔ STOP: {judge_name} провалился {count} раз (лимит {limit}). "
          "Авто-ре-итерации исчерпаны.")
    print("   НЕ запускай судью снова и НЕ правь прод-код/существующие тесты ради зелёного.")
    print("   Остановись и спроси пользователя (§0.6): (a) сброс errors.json и заново; "
          "(b) отмена шага; (c) ручной override — только если причина внешняя и неустранима.")
    print(f"⛔ ESCALATE: {judge_name} {count}/{limit} iterations exhausted — stop and ask user",
          file=sys.stderr)
    return True


def _awaiting_analyst(verdict: dict) -> list:
    """Имена, решения по которым ждёт аналитик (sdd: в форме класса, но нет ни среди сущностей,
    ни в коде). Такой FAIL — вопрос человеку, а не ре-итерация писателя: в errors.json не идёт и
    к лимиту судьи не считается — иначе вопрос аналитику сжигал бы попытки до ESCALATE."""
    if verdict.get("passed"):
        return []
    return [str(n) for n in verdict.get("awaiting_analyst") or []]


def _print_awaiting_analyst(names: list, project_root) -> None:
    rec = Path(__file__).resolve().parents[2] / "pipeline-state" / "scripts" / "record_approval.py"
    print()
    print("  ⏸  Спека ждёт решения аналитика — это не ошибка писателя, субагента на доработку не "
          "возвращай.")
    print("     В форме класса, но нет ни среди сущностей, ни в коде: " + ", ".join(names))
    print("     1) спроси аналитика ОДНИМ вопросом (ask_user_question), показав весь список: "
          "«это сущности предметной области?» — варианты «Да, все это сущности» / «Нет, это "
          "код — переписать»; частичный ответ — свободным текстом;")
    print(f"     2) на каждое утверждённое имя: python3 {rec} --project {project_root} "
          "--key spec-entity-<Имя> "
          "--approved-by user --reason \"аналитик: сущность предметной области\" "
          "--evidence \"<его дословный ответ>\";")
    print("     3) неутверждённые верни субагенту sdd — переписать словами поведения; "
          "затем перезапусти гейт.")


def _dedup(seq: list) -> list:
    """Стабильная дедупликация (dict в checks нехешируем — сравниваем по repr)."""
    seen, out = set(), []
    for item in seq:
        key = repr(item)
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _merge_saved_llm(judge_name: str, slug: str, det: dict) -> dict:
    """AND детерминированного слоя с СОХРАНЁННЫМ вердиктом LLM-судьи.

    Зачем. Гибридный судья — это два слоя, и оба обязаны доживать до закрытия шага. Пол
    (детерминированный) ингест применял, а вот обратную сторону — нет: `check_brd`/`check_eval`/
    `check_reuse` сохранённый LLM-вердикт не читали вовсе, и `--recheck`, который брифы
    предписывают запускать СРАЗУ после `--from-output`, пересчитывал слой с нуля и дописывал
    в журнал свежий PASS. `FE.judge` отдаёт последнюю запись — LLM-FAIL с его blocking_issues
    исчезал, `_clear_errors` сносил errors.json, и `update.py` закрывал шаг. Для `reuse` это
    снимало судью целиком: вся семантика («новый helper дублирует util проекта») живёт только
    в LLM-слое, детерминированный — это несколько regex'ов.

    `check_build` этим не болел ровно потому, что перечитывал свой вердикт через `FE.judge`.
    Здесь та же логика, вынесенная для остальных гибридов.

    Вердикта нет → возвращаем `det` как есть: у `eval` (первый прогон) и `reuse` из
    minor-defect-fix (advisory) LLM-слоя может не быть по дизайну, и требовать его — значит
    ломать документированный поток. Пол при этом никуда не девается.

    Build/reuse читают вердикт для конкретного шага сборки. Red пока хранит вердикт по
    имени судьи на уровне фичи.

    Залипает между прогонами ровно ОДИН слой — LLM: сохранённый вердикт субагента мержится
    снова, пока субагент не пришлёт новый через `--from-output`. Детерминированный слой
    пересчитывается на каждом `--recheck` с нуля, поэтому починка артефакта снимает его FAIL
    сама. Читаем при этом ИМЕННО слой "llm" (FE.judge(layer=...)), а не последнюю запись:
    свёртка пишется в тот же поток под тем же именем судьи, и без фильтра слияние вычитывало
    собственный итог — детерминированный FAIL AND-ился сам с собой и не снимался уже никогда.
    """
    llm = FE.judge(PROJECT_ROOT, SKILL_NAME, slug, judge_name, layer="llm",
                   step_id=JUDGE_STEP_ID if judge_name in FE.SCOPED_JUDGES else None)
    if not llm:
        if judge_name in FE.SCOPED_JUDGES and JUDGE_STEP_ID:
            detail = f"Нет вердикта субагента {judge_name} для {JUDGE_STEP_ID}"
            return _make_verdict(
                judge_name, slug, False,
                list(det.get("checks", [])) + [
                    {"name": "Вердикт субагента для шага", "status": "FAIL",
                     "detail": detail, "severity": "error"}],
                list(det.get("blocking_issues", [])) + [detail],
                list(det.get("warnings", [])), detail)
        return det

    ok, verr = validate_verdict(llm)
    if not ok:
        # Fail-closed: невалидный вердикт неотличим от подделки, а молча считать его
        # отсутствующим — значит пропустить шаг по одному детерминированному слою.
        return _make_verdict(
            judge_name, slug, False,
            list(det.get("checks", [])) + [
                {"name": f"Вердикт {judge_name} валиден", "status": "FAIL",
                 "detail": "; ".join(verr), "severity": "error"}],
            list(det.get("blocking_issues", [])) + [
                f"вердикт {judge_name} невалиден: {'; '.join(verr)}"],
            list(det.get("warnings", [])),
            f"{judge_name}: невалидный вердикт субагента (fail-closed)")

    passed = bool(det.get("passed")) and bool(llm.get("passed"))
    llm_note = "OK" if llm.get("passed") else f"{len(llm.get('blocking_issues') or [])} blocking"
    return _make_verdict(
        judge_name, slug, passed,
        _dedup(list(det.get("checks", [])) + list(llm.get("checks", []))),
        _dedup(list(det.get("blocking_issues", [])) + list(llm.get("blocking_issues", []))),
        _dedup(list(det.get("warnings", [])) + list(llm.get("warnings", []))),
        f"det: {det.get('summary', '')} | LLM: {llm_note}")


def _make_verdict(
    judge_name: str,
    slug: str,
    passed: bool,
    checks: list,
    blocking_issues: list,
    warnings: list,
    summary: str,
) -> dict:
    return {
        "$schema": SCHEMA_VERSION,
        # Провенанс: update._check_judges требует это поле — отсекает рукописные/поддельные
        # вердикты (правило «перезапусти судью, не правь файл руками»).
        "produced_by": "run_judge",
        "judge": judge_name,
        "feature_slug": slug,
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "verdict": "PASS" if passed else "FAIL",
        "passed": passed,
        "checks": checks,
        "blocking_issues": blocking_issues,
        "warnings": warnings,
        "summary": summary,
    }


_VALID_STATUSES = {"PASS", "FAIL", "WARN", "SKIP"}


def validate_verdict(obj) -> tuple[bool, list]:
    """Строгая проверка JSON-вердикта по схеме judge-verdict@1 (fail-closed для Qwen).

    На слабой модели субагент часто отдаёт битый/неполный JSON. Раньше проверяли только
    наличие ключа 'passed' — теперь валидируем структуру и при невалидности блокируем.
    Возвращает (ok, errors).
    """
    errors: list[str] = []
    if not isinstance(obj, dict):
        return False, ["вердикт должен быть JSON-объектом"]
    if "passed" not in obj:
        errors.append("нет обязательного поля 'passed'")
    elif not isinstance(obj["passed"], bool):
        errors.append("'passed' должно быть boolean (true/false)")
    checks = obj.get("checks")
    if checks is not None:
        if not isinstance(checks, list):
            errors.append("'checks' должно быть массивом")
        else:
            for i, c in enumerate(checks):
                if not isinstance(c, dict):
                    errors.append(f"checks[{i}] должен быть объектом")
                    continue
                if "name" not in c:
                    errors.append(f"checks[{i}] без 'name'")
                st = c.get("status")
                if st is not None and st not in _VALID_STATUSES:
                    errors.append(f"checks[{i}].status='{st}' не из {sorted(_VALID_STATUSES)}")
    for key in ("blocking_issues", "warnings"):
        if key in obj and not isinstance(obj[key], list):
            errors.append(f"'{key}' должно быть массивом")
    if "summary" in obj and not isinstance(obj["summary"], str):
        errors.append("'summary' должно быть строкой")
    return (len(errors) == 0), errors


# ====== PHASE CHECKS ======


def check_eval(slug: str, feature_dir: Path | None) -> dict:
    """Проверка eval-plan.json (детерминированные проверки)."""
    if feature_dir is None:
        return _make_verdict(
            "eval-judge", slug, False,
            [{"name": "Feature directory exists", "status": "FAIL",
              "detail": f"Папка фичи не найдена в {FEATURE_DOCS_DIR}", "severity": "error"}],
            [f"Папка фичи не найдена: docs/feature-pipeline/{slug}/"],
            [], "Папка фичи отсутствует"
        )
    eval_plan_path = feature_dir / "eval-plan.json"
    task_plan_path = feature_dir / "task-plan.json"

    eval_plan = _load_json(eval_plan_path)
    task_plan = _load_json(task_plan_path)

    checks = []
    blocking_issues = []
    warnings = []

    if not eval_plan:
        return _make_verdict(
            "eval-judge", slug, False,
            [{"name": "eval-plan.json exists", "status": "FAIL",
              "detail": "Файл не найден", "severity": "error"}],
            ["eval-plan.json не найден — eval'ы не сгенерированы"],
            [], "eval-plan.json отсутствует"
        )

    if not task_plan:
        return _make_verdict(
            "eval-judge", slug, False,
            [{"name": "task-plan.json exists", "status": "FAIL",
              "detail": "Файл не найден", "severity": "error"}],
            ["task-plan.json не найден — не с чем сверить"],
            [], "task-plan.json отсутствует"
        )

    evals = eval_plan.get("evals", [])
    tasks = task_plan.get("tasks", [])

    # 1. compile eval для каждой задачи
    task_ids = {t["id"] for t in tasks}
    eval_task_ids = {e["task_id"] for e in evals}
    missing_compile = []
    for tid in task_ids:
        has_compile = any(e["task_id"] == tid and e["type"] == "compile" for e in evals)
        if not has_compile:
            missing_compile.append(tid)

    if missing_compile:
        checks.append({
            "name": "Compile eval exists for all tasks",
            "status": "FAIL",
            "detail": f"Нет compile eval для задач: {', '.join(missing_compile)}",
            "severity": "error",
        })
        blocking_issues.append(f"Задачи без compile eval: {', '.join(missing_compile)}")
    else:
        checks.append({
            "name": "Compile eval exists for all tasks",
            "status": "PASS",
            "detail": f"{len(task_ids)}/{len(task_ids)} tasks have compile eval",
            "severity": "error",
        })

    # 2. coverage eval для каждой задачи
    missing_coverage = []
    for tid in task_ids:
        has_coverage = any(e["task_id"] == tid and e["type"] == "coverage" for e in evals)
        if not has_coverage:
            missing_coverage.append(tid)

    if missing_coverage:
        checks.append({
            "name": "Coverage eval exists for all tasks",
            "status": "FAIL",
            "detail": f"Нет coverage eval для задач: {', '.join(missing_coverage)}",
            "severity": "error",
        })
        blocking_issues.append(f"Задачи без coverage eval: {', '.join(missing_coverage)}")
    else:
        checks.append({
            "name": "Coverage eval exists for all tasks",
            "status": "PASS",
            "detail": f"{len(task_ids)}/{len(task_ids)} tasks have coverage eval",
            "severity": "error",
        })

    # 3. test_pass eval для каждой задачи
    missing_test_pass = []
    for tid in task_ids:
        has_tp = any(e["task_id"] == tid and e["type"] == "test_pass" for e in evals)
        if not has_tp:
            missing_test_pass.append(tid)

    if missing_test_pass:
        checks.append({
            "name": "Test_pass eval exists for all tasks",
            "status": "FAIL",
            "detail": f"Нет test_pass eval для задач: {', '.join(missing_test_pass)}",
            "severity": "error",
        })
        blocking_issues.append(f"Задачи без test_pass eval: {', '.join(missing_test_pass)}")
    else:
        checks.append({
            "name": "Test_pass eval exists for all tasks",
            "status": "PASS",
            "detail": f"{len(task_ids)}/{len(task_ids)} tasks have test_pass eval",
            "severity": "error",
        })

    # 4. Проверка порогов
    cov_thresholds = [
        e.get("threshold", 0) for e in evals
        if e["type"] == "coverage" and e.get("threshold") is not None
    ]
    policy_quality = (_load_project_config(PROJECT_ROOT) or {}).get("quality") or {}
    policy_threshold, policy_excludes = _coverage_settings(policy_quality)
    for entry in evals:
        if entry.get("type") != "coverage":
            continue
        command = entry.get("command") or ""
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = []
        excludes = [tokens[i + 1] for i, token in enumerate(tokens[:-1]) if token == "--exclude"]
        excludes += [token.split("=", 1)[1] for token in tokens if token.startswith("--exclude=")]
        cli_threshold = next((token.split("=", 1)[1] for token in tokens
                              if token.startswith("--threshold=")), entry.get("threshold"))
        cli_threshold = next((tokens[i + 1] for i, token in enumerate(tokens[:-1])
                              if token == "--threshold"), cli_threshold)
        try:
            same_threshold = float(cli_threshold) == policy_threshold
        except (ValueError, TypeError):
            same_threshold = False
        if not same_threshold or set(excludes) != set(policy_excludes):
            warnings.append(f"{entry.get('id')}: coverage eval использует порог {cli_threshold} "
                            f"и исключения {excludes}; итоговый судья использует порог "
                            f"{policy_threshold} и исключения {policy_excludes} из политики прогона.")
    low_thresholds = [t for t in cov_thresholds if t < 0.5]
    if low_thresholds:
        warnings.append(f"Низкие пороги coverage: {low_thresholds} (минимальный: {min(low_thresholds)})")
        checks.append({
            "name": "Coverage thresholds reasonable",
            "status": "WARN",
            "detail": f"Есть пороги ниже 0.5: {low_thresholds}",
            "severity": "warning",
        })
    else:
        checks.append({
            "name": "Coverage thresholds reasonable",
            "status": "PASS",
            "detail": f"Все пороги >= 0.5",
            "severity": "warning",
        })

    # test_pass — бинарный gate (exit-код, «вся сюита зелёная»), а не ratio-порог.
    # Рантайм (eval-guard/run_pending_evals) смотрит только returncode, поэтому валидируем
    # не порог, а наличие непустой команды у каждого test_pass eval.
    tp_evals = [e for e in evals if e["type"] == "test_pass"]
    tp_no_cmd = [e.get("id", "?") for e in tp_evals if not str(e.get("command", "")).strip()]
    if tp_no_cmd:
        blocking_issues.append(f"test_pass eval'ы без команды: {tp_no_cmd}")
        checks.append({
            "name": "Test_pass evals have command",
            "status": "FAIL",
            "detail": f"Без команды: {tp_no_cmd}",
            "severity": "error",
        })
    else:
        checks.append({
            "name": "Test_pass evals have command",
            "status": "PASS",
            "detail": f"У всех {len(tp_evals)} test_pass есть команда (бинарный gate)",
            "severity": "warning",
        })

    # 5. Дубликаты eval'ов
    eval_ids = [e["id"] for e in evals]
    duplicates = set(eid for eid in eval_ids if eval_ids.count(eid) > 1)
    if duplicates:
        warnings.append(f"Найдены дубликаты eval'ов: {duplicates}")
        checks.append({
            "name": "No duplicate evals",
            "status": "WARN",
            "detail": f"Дубликаты: {duplicates}",
            "severity": "warning",
        })
    else:
        checks.append({
            "name": "No duplicate evals",
            "status": "PASS",
            "detail": "Все eval'ы уникальны",
            "severity": "warning",
        })

    # 6. Eval'ы ссылаются на существующие task_id
    unknown_tasks = [e["task_id"] for e in evals if e["task_id"] not in task_ids]
    if unknown_tasks:
        blocking_issues.append(f"Eval'ы ссылаются на несуществующие задачи: {set(unknown_tasks)}")
        checks.append({
            "name": "All eval task_ids exist in task-plan",
            "status": "FAIL",
            "detail": f"Неизвестные task_id: {set(unknown_tasks)}",
            "severity": "error",
        })
    else:
        checks.append({
            "name": "All eval task_ids exist in task-plan",
            "status": "PASS",
            "detail": f"Все {len(evals)} eval'ов ссылаются на существующие задачи",
            "severity": "error",
        })

    passed = len(blocking_issues) == 0
    summary = f"{sum(1 for c in checks if c['status'] == 'PASS')}/{len(checks)} checks passed. "
    if blocking_issues:
        summary += f"{len(blocking_issues)} blocking issue(s)."
    if warnings:
        summary += f" {len(warnings)} warning(s)."

    det = _make_verdict("eval-judge", slug, passed, checks, blocking_issues, warnings, summary)
    return _merge_saved_llm("eval-judge", slug, det)


def _canon_module(m: "str | None") -> "str | None":
    """Канонический ключ модуля: 'service:taskservice'/'service-taskservice' → 'service-taskservice'."""
    if m is None:
        return None
    return m.strip().lower().replace(":", "-")


def _module_from_test_path(path: str) -> "str | None":
    """Выводит модуль из пути тест-артефакта.

    'service/taskservice/src/test/java/...' → 'service-taskservice'.
    Если 'src' в корне (одномодульный проект) → None (корневой gradle).
    """
    parts = path.replace("\\", "/").split("/")
    if "src" in parts:
        i = parts.index("src")
        if i >= 2:
            return f"{parts[i - 2]}-{parts[i - 1]}".lower()
        if i >= 1:
            return parts[i - 1].lower()
    return None


def _class_glob_from_path(path: str) -> str:
    """Путь тест-файла → gradle --tests glob: '.../FooTest.java' → '*FooTest'."""
    base = path.replace("\\", "/").split("/")[-1]
    if base.endswith(".java"):
        base = base[:-5]
    return f"*{base}"


def _red_test_files(feature_dir: Path | None, slug: str, step_id: str | None) -> dict[str, list]:
    """Тест-файлы из плана и отчёта тестописателя для выбранного шага."""
    files = {}
    task_id = step_id.removeprefix("04-test-") if step_id else None
    tp = (_load_json(feature_dir / "task-plan.json") or {}) if feature_dir else {}

    def add(artifacts, modules):
        for artifact in artifacts:
            if not isinstance(artifact, str):
                continue
            path = artifact.replace("\\", "/")
            if "src/test/" in path and path.endswith(".java"):
                files.setdefault(path, modules)

    for task in tp.get("tasks", []):
        if task_id and task.get("id") != task_id:
            continue
        mods = task.get("modules")
        if not isinstance(mods, list):
            mods = [task.get("module")]
        add(task.get("artifacts", []), [_canon_module(m) for m in mods if m])
    if PROJECT_ROOT:
        if step_id:
            origin = FE.origin(PROJECT_ROOT, SKILL_NAME, slug, step_id) or {}
            add(origin.get("test_files") or [], [])
        state = FE.state_dir(PROJECT_ROOT, SKILL_NAME, slug)
        for output in (state.glob(f"{step_id}.json") if step_id else state.glob("04-test-*.json")):
            data = _load_json(output) or {}
            add(data.get("test_files") or [], [])
    return files


def _feature_test_classes(feature_dir: Path | None, slug: str, step_id: str | None = None) -> dict:
    groups: dict = {}
    for path, modules in _red_test_files(feature_dir, slug, step_id).items():
        if step_id:
            if Path(path).is_absolute() or ".." in Path(path).parts:
                continue
            directory, _, source = path.partition("src/test/")
            if not source.startswith("java/"):
                continue
            directory = directory.strip("/")
            keys = [":" + directory.replace("/", ":") if directory else None]
            local = PROJECT_ROOT / path
            try:
                content = local.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            package = re.search(r"^\s*package\s+([\w.]+)\s*;", content, re.M)
            selector = f"{package.group(1)}.{local.stem}" if package else local.stem
        else:
            keys = modules or [_module_from_test_path(path)]
            selector = _class_glob_from_path(path)
        for key in keys:
            groups.setdefault(key, set()).add(selector)
    return {key: sorted(selectors) for key, selectors in groups.items()}


def _run_scoped_red(root: Path, label: str, cmd: list[str], groups: dict, policy: dict):
    import subprocess
    junit_scripts = Path(__file__).resolve().parents[2] / "pipeline-state" / "scripts"
    if str(junit_scripts) not in sys.path:
        sys.path.insert(0, str(junit_scripts))
    import junit_report
    keys = list(groups) if label == "maven" else [None if label == "root" else label]
    with junit_report.test_run_lock(root):
        snapshots = {}
        for key in keys:
            module_dir = root / (key or "").lstrip(":").replace(":", "/")
            snapshots[key] = (module_dir, junit_report.snapshot(root, [module_dir]))
        result = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=300)
        red, errors = [], []
        for key, (module_dir, before) in snapshots.items():
            reports = junit_report.changed_reports(before, junit_report.snapshot(root, [module_dir]))
            tally = junit_report.tally((p for p in reports if junit_report.report_module(p) == module_dir),
                                       classes=groups[key])
            red.extend(tally["red"])
            errors.extend(tally["errors"])
            if tally["green"]:
                reason = junit_report.red_reason(
                    tally, hint_scope=label, allow_invariants=bool(policy.get("allow_invariants")),
                    invariant_pattern=policy.get("invariant_pattern") or junit_report.DEFAULT_INVARIANT_PATTERN)
                if reason:
                    errors.append(reason)
            if tally["skipped"] and not policy.get("allow_invariants"):
                errors.append(f"Пропущено тестов RED: {tally['skipped']}")
    return result, red, errors


def check_red(slug: str, feature_dir: Path | None) -> dict:
    """Проверка RED-тестов: запускает тесты фичи (Gradle --tests / Maven -Dtest по build-системе
    из policy.json/pipeline.json) с фильтром по тест-классам фичи и проверяет exit code."""
    import subprocess
    from check_tests_red import java_signature_error
    import junit_report

    project_root = PROJECT_ROOT

    # Тест-классы ИМЕННО этой фичи, сгруппированные по модулю. red-judge гонит ТОЛЬКО их,
    # а не все тесты модуля — иначе чужой упавший тест роняет судью всей фичи
    # (DEBAG-ORDERS P1/P2: KafkaSendEventListenerTest валил фичу). Ключ — канонический
    # модуль ('service-taskservice') или None (корень одномодульного проекта).
    feat_classes = _feature_test_classes(feature_dir, slug, JUDGE_STEP_ID)

    # Читаем test_layer + build-систему из policy.json (legacy: pipeline.json), default=service-unit/gradle.
    test_layer = "service-unit"
    build_system = "gradle"
    _pcfg = _load_project_config(project_root)
    if isinstance(_pcfg, dict):
        test_layer = _pcfg.get("quality", {}).get("test_layer", test_layer)
        _bs = _pcfg.get("project", {}).get("build_system")
        if _bs in ("gradle", "maven"):
            build_system = _bs

    # test-exempt: если у фичи нет ни одной задачи, пишущей код и не освобождённой (no_test /
    # quality.no_test_layers) — RED не требуется. Belt-and-suspenders для standalone-вызова
    # (обычно 04-test для exempt-задач не заводится, но судья мог быть вызван напрямую).
    # Phase 0 v2 refactor: load_project_config — двойной рид policy.json → pipeline.json.
    _cfg = _load_project_config(project_root) or {}
    _tp = _load_json(feature_dir / "task-plan.json") if feature_dir else None
    test_paths = _red_test_files(feature_dir, slug, JUDGE_STEP_ID) if JUDGE_STEP_ID else None
    method_filters = {}
    if _tp and JUDGE_STEP_ID and build_system == "gradle":
        import check_acceptance as acceptance
        task = _pp.test_task_id(JUDGE_STEP_ID)
        found = acceptance.scan(project_root, slug)
        rows = acceptance.analyze(_tp, slug, found, _cfg, task)["rows"]
        marked = {row["id"]: found[row["id"]] for row in rows if row["status"] == "covered"}
        selected = {entry["test"] for entries in marked.values() for entry in entries}
        for entries in marked.values():
            for entry in entries:
                test_paths.setdefault(entry["file"], [])
        if marked:
            for module, classes in acceptance.gradle_test_groups(marked, selected).items():
                feat_classes[module or None] = sorted(set(feat_classes.get(module or None, ())) | classes)
            if not (_cfg.get("quality", {}).get("red_gate") or {}).get("allow_invariants"):
                method_filters = acceptance.gradle_test_groups(marked, selected, methods=True)
    if _tp and not JUDGE_STEP_ID:
        _relevant = [t for t in _tp.get("tasks", [])
                     if _pp.task_touches_code(t) and not _pp.task_is_test_exempt(t, _cfg)]
        if not _relevant:
            det = _make_verdict(
                "red-judge", slug, True,
                [{"name": "test:exempt", "status": "PASS",
                  "detail": "все задачи фичи test-exempt (no_test_layers/no_test) — RED не требуется",
                  "severity": "info"}],
                [], [], "0/0 — нет задач, требующих RED (test-exempt)")
            return _merge_saved_llm("red-judge", slug, det)

    checks = []
    blocking_issues = []
    warnings: list[str] = []
    all_passed = True

    # Детерминированный флор: запрещённые аннотации в тест-файлах.
    # Блокирует ДО запуска gradle — быстрее и точнее.
    ann_checks, ann_blocking, ann_warnings = _check_forbidden_test_annotations(
        feature_dir, test_layer,
        test_paths=test_paths,
    )
    checks.extend(ann_checks)
    blocking_issues.extend(ann_blocking)
    warnings.extend(ann_warnings)
    if ann_blocking:
        all_passed = False

    # Нет тест-классов фичи → гнать ВСЕ тесты модуля нельзя (несвязанный упавший тест
    # заблокировал бы фичу), но и вердикт PASS выдавать нельзя: судья не проверил НИЧЕГО.
    # Раньше здесь был WARN, и судья возвращал `passed=True` со сводкой «0/1 modules passed» —
    # фаза RED закрывалась, ни разу не запустив тесты. До этой ветки доходят только фичи с
    # задачами, которые ПИШУТ КОД и не test-exempt (иначе выше сработал бы early-return
    # `test:exempt`), поэтому пустой scope — это дефект плана, а не легальный случай.
    # Deny-first: не смог проверить — не пропускай (найдено e2e-прогоном full-ветки).
    if not feat_classes:
        subject = JUDGE_STEP_ID or "фичи"
        detail = (f"не удалось определить тест-классы {subject}: в task-plan.json у задач нет "
                  "файлов из src/test/**.java в `artifacts`, и шаги 04-test-* не отдали "
                  "`test_files`. Без scope судья либо проверит ЧУЖИЕ тесты, либо не проверит "
                  "ничего — оба варианта делают вердикт бессмысленным. Впиши тест-файлы "
                  "задачи в `tasks[].artifacts` (там же, где прод-файлы) и повтори.")
        blocking_issues.append(f"red-judge scope: {detail}")
        all_passed = False
        checks.append({
            "name": "test:scope",
            "status": "FAIL",
            "detail": detail,
            "severity": "error",
        })

    # Собираем «работы» по build-системе: Gradle — по модулю (--tests glob), Maven — один
    # прогон surefire по всем тест-классам фичи (-Dtest=...). Раньше тут был жёсткий ./gradlew,
    # из-за чего на Maven RED-judge падал «gradlew not found» (P1-16).
    jobs: list[tuple[str, list]] = []
    if build_system == "maven":
        all_globs = sorted({g for globs in feat_classes.values() for g in globs})
        if all_globs:
            jobs.append(("maven", [
                "mvn", "-q", "test",
                f"-Dtest={','.join(all_globs)}",
                "-Dsurefire.failIfNoSpecifiedTests=false",
            ]))
    else:
        gradlew = "gradlew.bat" if sys.platform == "win32" else "./gradlew"
        for module in feat_classes:
            test_flags = []
            for glob in sorted(method_filters.get(module or "", feat_classes[module])):
                test_flags += ["--tests", glob]
            if module is None:
                # Одномодульный проект — тесты в корне (без :module: префикса).
                jobs.append(("root", [gradlew, "test", *test_flags, "--no-daemon"]))
            else:
                # Нормализация имени модуля: 'service-taskservice' → ':service:taskservice'.
                gradle_path = module
                if gradle_path.startswith(":"):
                    pass  # уже нормализован
                elif ":" in gradle_path:
                    gradle_path = f":{gradle_path}"
                else:
                    parts = gradle_path.rsplit("-", 1)
                    if len(parts) == 2:
                        gradle_path = f":{parts[0]}:{parts[1]}"
                    else:
                        gradle_path = f":{gradle_path}"
                jobs.append((module, [gradlew, f"{gradle_path}:test", *test_flags, "--no-daemon"]))

    runner_name = "mvn" if build_system == "maven" else "gradlew"
    for label, cmd in jobs:
        try:
            red, errors = [], []
            if JUDGE_STEP_ID:
                if build_system == "gradle":
                    task = cmd[1]
                    cmd.insert(1, task[:-4] + "cleanTest")
                print(f"RED {JUDGE_STEP_ID}: {shlex.join(cmd)}", file=sys.stderr)
                r, red, errors = _run_scoped_red(project_root, label, cmd, feat_classes,
                                                 (_cfg.get("quality") or {}).get("red_gate") or {})
            else:
                r = subprocess.run(cmd, cwd=str(project_root), capture_output=True,
                                   text=True, timeout=300)
            # ПОЛЯРНОСТЬ RED. Судья фазы, чей смысл — «тесты обязаны падать», засчитывал
            # прогон при `returncode == 0`, то есть ровно при ЗЕЛЁНЫХ тестах. Корректное
            # RED-состояние он рубил, а состояние «RED не написан, всё зелено» — пропускал.
            # Дефект виден только на настоящей сборке: в юнит-тестах эта ветка не доходила
            # до gradle (fail-open по отсутствию feat_classes). Найдено e2e на Gradle+JaCoCo,
            # где check_tests_red говорил PASS, а red-judge на том же состоянии — FAIL.
            out = (r.stdout or "") + (r.stderr or "")
            signature_error = java_signature_error(out) if r.returncode else None
            if not JUDGE_STEP_ID and r.returncode:
                # Старый вызов без шага не получает выборку JUnit по классам задачи.
                setup_error = junit_report.inject_mocks_error(out)
                if setup_error:
                    errors.append(setup_error)
            compile_broken = ("compileTestJava FAILED" in out or "compileJava FAILED" in out
                              or "error: cannot find symbol" in out
                              or "Compilation failed" in out or "COMPILATION ERROR" in out
                              or signature_error is not None)
            if compile_broken:
                passed = False
                detail = "тесты фазы RED не компилируются"
                if signature_error:
                    detail += f"\n{signature_error}"
                blocking_issues.append(f"RED-judge {label}: {detail}")
                all_passed = False
            elif r.returncode == 0:
                passed = False
                detail = ("тесты фичи ЗЕЛЁНЫЕ (exit 0) — это не RED: тест обязан падать на "
                          "ещё не реализованном поведении")
                blocking_issues.append(f"RED-judge {label}: {detail}")
                all_passed = False
            elif errors:
                passed = False
                detail = "ошибки JUnit: " + ", ".join(errors[:5])
                blocking_issues.append(f"RED-judge {label}: {detail}")
                all_passed = False
            elif JUDGE_STEP_ID and (not red or r.returncode < 0):
                passed = False
                detail = "команда завершилась с ошибкой, но свежего JUnit XML с падением теста задачи нет"
                tail = (r.stderr or r.stdout or "").strip()[-1000:]
                if tail:
                    detail += f" (exit {r.returncode}): {tail}"
                blocking_issues.append(f"RED-judge {label}: {detail}")
                all_passed = False
            else:
                passed = True
                detail = f"тесты фичи красные (exit {r.returncode}) — корректное RED-состояние"
                for line in r.stdout.splitlines():
                    if "test" in line.lower() and "fail" in line.lower():
                        detail = f"{detail}; {line.strip()}"
                        break

            checks.append({
                "name": f"test:{label}",
                "status": "PASS" if passed else "FAIL",
                "detail": detail[:200],
                "severity": "error",
            })
        except subprocess.TimeoutExpired:
            checks.append({
                "name": f"test:{label}",
                "status": "FAIL",
                "detail": "timeout (300s)",
                "severity": "error",
            })
            blocking_issues.append(f"RED-judge {label}: timeout")
            all_passed = False
        except OSError:
            checks.append({
                "name": f"test:{label}",
                "status": "FAIL",
                "detail": f"{runner_name} not found",
                "severity": "error",
            })
            blocking_issues.append(f"RED-judge {label}: {runner_name} not found")
            all_passed = False

    passed_count = sum(1 for c in checks if c["status"] == "PASS")
    summary = f"{passed_count}/{len(checks)} modules passed"
    if blocking_issues:
        summary += f", {len(blocking_issues)} blocking"

    det = _make_verdict("red-judge", slug, all_passed, checks, blocking_issues, warnings, summary)
    return _merge_saved_llm("red-judge", slug, det)


def _git_sources(*args: str) -> str:
    import subprocess
    try:
        result = subprocess.run(["git", *args], cwd=PROJECT_ROOT, capture_output=True,
                                text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Git: {exc}") from exc
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"git exit {result.returncode}")
    return result.stdout


def _source_diff_base(base: str) -> str:
    try:
        return _git_sources("rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").strip()
    except RuntimeError as exc:
        raise RuntimeError(f"базовая ревизия {base!r}: {exc}") from exc


def _untracked_java() -> set[str]:
    return set(_git_sources("ls-files", "-z", "--others", "--exclude-standard",
                            "--", "*.java").split("\0")) - {""}


def _changed_src_files(base: str = "HEAD", main_only: bool = True) -> list:
    """Изменённые и новые Java-файлы рабочей копии."""
    revision = _source_diff_base(base)
    names = set(_git_sources("diff", "--relative", "--name-only", "-z",
                             revision, "--", "*.java").split("\0"))
    names = (names - {""}) | _untracked_java()
    return [PROJECT_ROOT / name for name in sorted(names)
            if (not main_only or "src/main/" in name) and (PROJECT_ROOT / name).is_file()]


_STUB_RE = re.compile(r"UnsupportedOperationException|not\s+implemented", re.IGNORECASE)
_TODO_RE = re.compile(r"\b(TODO|FIXME)\b")

# Аннотации, запрещённые при test_layer=service-unit.
# @DataJpaTest поднимает ApplicationContext → initializationError в multimodule.
# @SpringBootTest — то же плюс требует запущенного контейнера.
_FORBIDDEN_TEST_ANNOTATIONS = re.compile(
    r"@(?:DataJpaTest|SpringBootTest)\b"
)

# Наследование тест-класса от базового и эвристика «интеграционной» базы.
# Тест из DEBAG-ORDERS P3 наследовался от BaseTest (с @SpringBootTest) — аннотации в самом
# файле нет, поэтому прямой греп её не ловил. Проверяем базовый класс транзитивно.
_EXTENDS_RE = re.compile(r"\bclass\s+\w+[^{]*\bextends\s+([A-Za-z_]\w*)")
_INTEGRATION_BASE_MARKERS = ("base", "abstract", "integration")


def _looks_integration_base(name: str) -> bool:
    """Имя базового класса намекает на интеграционный тест (Spring-контекст)?"""
    low = name.lower()
    if any(mark in low for mark in _INTEGRATION_BASE_MARKERS):
        return True
    return name.endswith("IT")  # *IT — типичный суффикс интеграционного теста


def _find_test_class_file(project_root: Path, simple_name: str) -> "Path | None":
    """Ищет <SimpleName>.java в src/test проекта (для транзитивной проверки базы)."""
    try:
        for p in project_root.rglob(f"{simple_name}.java"):
            if "src/test" in str(p).replace("\\", "/"):
                return p
    except OSError:
        return None
    return None


def _check_forbidden_test_annotations(
    feature_dir: Path | None,
    test_layer: str,
    *,
    test_paths=None,
) -> tuple:
    """Детерминированный флор red-judge: запрещённые аннотации в тест-файлах.

    Сканирует только файлы из task-plan artifacts с src/test в пути.
    При test_layer=service-unit → blocking для @DataJpaTest/@SpringBootTest.
    При других значениях → warning (в проекте может быть настроен контекст).
    """
    checks, blocking, warnings = [], [], []
    project_root = PROJECT_ROOT or skill_paths.find_project_root()
    if test_paths is None:
        tp = (_load_json(feature_dir / "task-plan.json") or {}) if feature_dir else {}
        test_paths = [artifact for task in tp.get("tasks", [])
                      for artifact in task.get("artifacts", [])
                      if "src/test/" in artifact and artifact.endswith(".java")]
    test_artifacts = [project_root / path for path in test_paths
                      if not Path(path).is_absolute() and ".." not in Path(path).parts]

    if not test_artifacts:
        return checks, blocking, warnings

    hits = []            # определённые нарушения (прямая аннотация ИЛИ база с ней)
    base_warnings = []   # наследование от подозрительной базы, аннотацию не подтвердили
    base_cache: dict = {}  # simple_name → (annotated: bool|None)

    for p in test_artifacts:
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        # 1. Прямая аннотация в самом тест-файле
        direct = False
        for ln in txt.splitlines():
            if _FORBIDDEN_TEST_ANNOTATIONS.search(ln):
                hits.append(f"{p.name}: {ln.strip()[:100]}")
                direct = True
        if direct:
            continue  # уже зафиксировали — транзитивно не дублируем

        # 2. Транзитивно: наследование от интеграционной базы (с @SpringBootTest и т.п.)
        m = _EXTENDS_RE.search(txt)
        if not m:
            continue
        base = m.group(1)
        if not _looks_integration_base(base):
            continue
        if base not in base_cache:
            base_file = _find_test_class_file(project_root, base)
            annotated = None
            if base_file:
                try:
                    btxt = base_file.read_text(encoding="utf-8", errors="replace")
                    annotated = bool(_FORBIDDEN_TEST_ANNOTATIONS.search(btxt))
                except OSError:
                    annotated = None
            base_cache[base] = annotated
        annotated = base_cache[base]
        if annotated is True:
            hits.append(f"{p.name}: extends {base} (в базе @DataJpaTest/@SpringBootTest)")
        else:
            # База не найдена или без аннотации — только предупреждаем (без false-positive)
            base_warnings.append(
                f"{p.name}: extends {base} — проверь, не поднимает ли Spring-контекст; "
                f"для service-unit перепиши на Mockito"
            )

    check_name = "Нет @DataJpaTest/@SpringBootTest (прямо/через базу; test_layer=service-unit)"
    if hits:
        detail = "; ".join(hits[:5])
        if test_layer == "service-unit":
            blocking.extend(
                f"Запрещённая аннотация (test_layer=service-unit): {h}" for h in hits[:5]
            )
            checks.append({"name": check_name, "status": "FAIL",
                           "detail": detail, "severity": "error"})
        else:
            warnings.append(f"@DataJpaTest/@SpringBootTest: {detail}")
            checks.append({"name": check_name, "status": "WARN",
                           "detail": detail, "severity": "warning"})
    else:
        checks.append({"name": check_name, "status": "PASS",
                       "detail": f"Проверено {len(test_artifacts)} тест-файлов",
                       "severity": "error"})

    # Наследование от подозрительной базы — всегда advisory-warning (не блокируем по имени)
    for w in base_warnings[:5]:
        warnings.append(w)

    return checks, blocking, warnings


def _build_floor(feature_dir: Path | None = None) -> tuple:
    """Детерминированный пол build-judge: ловит stubs даже без/при битом LLM-вердикте."""
    checks, blocking, warnings = [], [], []
    try:
        files = _changed_src_files(DIFF_BASE)
    except RuntimeError as exc:
        detail = f"Не удалось получить production-изменения: {exc}"
        return [{"name": "Git production diff", "status": "FAIL",
                 "detail": detail, "severity": "error"}], [detail], []
    # После промежуточного коммита diff от HEAD пуст. Сигнатуры §4.2 всё равно
    # должны быть реализованы во всех запланированных Java-файлах этой задачи.
    planned = set()
    task_id = _pp.build_task_id(JUDGE_STEP_ID)
    if feature_dir and task_id:
        import check_build as artifacts
        plan = _load_json(feature_dir / "task-plan.json") or {}
        for task in plan.get("tasks", []):
            if task.get("id") != task_id:
                continue
            for name in task.get("artifacts") or []:
                if isinstance(name, str) and name.endswith(".java"):
                    path = artifacts.find_artifact(PROJECT_ROOT, name)
                    if path and "src/main/" in path.relative_to(PROJECT_ROOT).as_posix():
                        planned.add(path)
    extra = planned.difference(files)
    stubs, todos = [], []
    for p in [*files, *sorted(extra)]:
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            detail = f"Не удалось прочитать {p}: {exc}"
            blocking.append(detail)
            checks.append({"name": "Чтение production-файла", "status": "FAIL",
                           "detail": detail, "severity": "error"})
            continue
        if p in extra:
            if re.search(r"throw\s+new\s+(?:java\.lang\.)?UnsupportedOperationException\s*\(\s*\)\s*;", txt):
                stubs.append(f"{p.name}: осталась заглушка §4.2")
            continue
        for ln in txt.splitlines():
            if _STUB_RE.search(ln):
                stubs.append(f"{p.name}: {ln.strip()[:80]}")
            elif _TODO_RE.search(ln):
                todos.append(f"{p.name}: {ln.strip()[:80]}")
    if stubs:
        checks.append({"name": "Нет stubs (детерминированно)", "status": "FAIL",
                       "detail": "; ".join(stubs[:5]), "severity": "error"})
        blocking.extend(f"stub в production: {s}" for s in stubs[:5])
    else:
        checks.append({"name": "Нет stubs (детерминированно)", "status": "PASS",
                       "detail": f"Проверено файлов src/main: {len(files) + len(extra)}", "severity": "error"})
    if todos:
        warnings.extend(f"TODO/FIXME: {t}" for t in todos[:5])
    return checks, blocking, warnings


def _charset_floor(files: list, quality_cfg: dict) -> tuple:
    """Детерминированный пол чистоты текста спеки: CJK-символы (предупреждение по умолчанию)
    + текстовый мусор (mojibake/zero-width/homoglyph — warn). Работает даже без/при битом
    LLM-вердикте: модель не может «протащить» иероглифы, объявив passed=true (важно на Qwen).

    quality_cfg — секция quality из ground/pipeline.json; настройки в quality.charset_gate
    (enabled/cjk/mojibake/zero_width/mixed_script). Правописание валидной кириллицы —
    отдельно на LLM-судье (brd-judge/spec-judge), тут только Unicode-детерминизм."""
    checks: list = []
    blocking: list = []
    warnings: list = []
    gate_cfg = quality_cfg.get("charset_gate", {}) if isinstance(quality_cfg, dict) else {}
    if isinstance(gate_cfg, dict) and gate_cfg.get("enabled", True) is False:
        return checks, blocking, warnings

    scanned = 0
    for f in files:
        if f is None:
            continue
        p = Path(f)
        if not p.exists():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        scanned += 1
        errs, warns = charset_hygiene.scan(text, gate_cfg if isinstance(gate_cfg, dict) else None)
        blocking.extend(f"{p.name}: {e}" for e in errs)
        warnings.extend(f"{p.name}: {w}" for w in warns)

    if scanned == 0:
        return checks, blocking, warnings
    name = "Чистота текста: нет китайских/CJK-символов"
    if blocking:
        checks.append({"name": name, "status": "FAIL",
                       "detail": "; ".join(blocking[:5])[:300], "severity": "error"})
    else:
        checks.append({"name": name, "status": "PASS",
                       "detail": f"проверено документов: {scanned}", "severity": "error"})
    return checks, blocking, warnings


def check_build(slug: str, feature_dir: Path | None) -> dict:
    """build-judge — гибрид: вердикт LLM-субагента + детерминированный пол (stubs).

    Пол работает даже если LLM-вердикт отсутствует/невалиден — LLM не может «протащить»
    stubs, объявив passed=true (важно на слабой модели Qwen)."""
    floor_checks, floor_block, floor_warn = _build_floor(feature_dir)
    if feature_dir is None:
        return _make_verdict(
            "build-judge", slug, False,
            floor_checks + [{"name": "Feature directory exists", "status": "FAIL",
                             "detail": "Папка фичи не найдена", "severity": "error"}],
            floor_block + ["Папка фичи не найдена"], floor_warn, "Папка фичи не найдена"
        )
    # Вердикт субагента — из журнала прогона (при отсутствии записи фолбэк на старый
    # judges/build-judge.json делает сам FE.judge).
    verdict = FE.judge(PROJECT_ROOT, SKILL_NAME, slug, "build-judge", layer="llm",
                       step_id=JUDGE_STEP_ID)

    if not verdict:
        return _make_verdict(
            "build-judge", slug, False,
            floor_checks + [{"name": "Build-judge verdict from subagent", "status": "FAIL",
                             "detail": "Вердикт build-judge не найден. Запусти субагента.",
                             "severity": "error"}],
            floor_block + ["build-judge вердикт отсутствует — реализация не проверена"],
            floor_warn, "BUILD-judge не запущен: вердикт не найден"
        )

    ok, verr = validate_verdict(verdict)
    if not ok:
        return _make_verdict(
            "build-judge", slug, False,
            floor_checks + [{"name": "Вердикт build-judge валиден", "status": "FAIL",
                             "detail": "; ".join(verr), "severity": "error"}],
            floor_block + [f"вердикт build-judge невалиден: {'; '.join(verr)}"],
            floor_warn, "BUILD-judge: невалидный вердикт субагента (fail-closed)"
        )

    checks = list(verdict.get("checks", [])) + floor_checks
    blocking = list(verdict.get("blocking_issues", [])) + floor_block
    warnings = list(verdict.get("warnings", [])) + floor_warn
    passed = bool(verdict.get("passed", False)) and not floor_block
    summary = (verdict.get("summary", "BUILD-judge: см. вердикт субагента")
               + f" | пол: {'OK' if not floor_block else str(len(floor_block)) + ' blocking'}")
    return _make_verdict("build-judge", slug, passed, checks, blocking, warnings, summary)


def check_spec(slug: str, feature_dir: Path | None) -> dict:
    """Проверка spec-документов (детерминированные проверки)."""
    checks = []
    blocking_issues = []
    warnings = []

    if not feature_dir:
        blocking_issues.append("Папка фичи не найдена — docs не проверены")
        checks.append({"name": "Feature directory exists", "status": "FAIL",
                        "detail": f"Папка фичи не найдена в {FEATURE_DOCS_DIR}",
                        "severity": "error"})
        # Всё остальное проверить не можем — возвращаем FAIL
        passed = False
        summary = "0/1 checks passed. Feature directory missing."
        return _make_verdict("spec-judge", slug, passed, checks, blocking_issues,
                             warnings, summary)

    # 1. Проверка наличия обязательных документов
    tech_path = feature_dir / "tech-design.md"
    task_plan_path = feature_dir / "task-plan.json"
    # BRD требуется ТОЛЬКО при включённом бизнес-анализе (BRD_ENABLED). По умолчанию BRD выключен:
    # пайплайн стартует с 02-sdd и пишет sdd.md из идеи/Jira, brd.md не существует и не нужен.
    # brd.md может лежать в папке фичи или как <slug>-brd.md в корне docs/feature-pipeline/
    if _pp.BRD_ENABLED:
        brd_path = feature_dir / "brd.md"
        brd_fallback = FEATURE_DOCS_DIR / f"{slug}-brd.md"
        if brd_path.exists():
            checks.append({"name": "BRD exists", "status": "PASS",
                            "detail": f"brd.md found in feature dir", "severity": "error"})
        elif brd_fallback.exists():
            checks.append({"name": "BRD exists", "status": "PASS",
                            "detail": f"brd.md found as {brd_fallback.name}", "severity": "error"})
        else:
            checks.append({"name": "BRD exists", "status": "FAIL",
                            "detail": "brd.md not found", "severity": "error"})
            blocking_issues.append("BRD (brd.md) не найден")

    if tech_path.exists():
        checks.append({"name": "Tech design exists", "status": "PASS",
                        "detail": "tech-design.md found", "severity": "error"})
    else:
        checks.append({"name": "Tech design exists", "status": "FAIL",
                        "detail": "tech-design.md not found", "severity": "error"})
        blocking_issues.append("Tech design (tech-design.md) не найден")

    if task_plan_path.exists():
        checks.append({"name": "Task-plan exists", "status": "PASS",
                        "detail": "task-plan.json found", "severity": "error"})
    else:
        checks.append({"name": "Task-plan exists", "status": "FAIL",
                        "detail": "task-plan.json not found", "severity": "error"})
        blocking_issues.append("Task-plan (task-plan.json) не найден")

    # 2. Проверка ground
    manifest_path = GROUND_DIR / "statements" / SKILL_NAME / slug / "manifest.json"
    if manifest_path.exists():
        checks.append({"name": "Ground manifest exists", "status": "PASS",
                        "detail": "manifest.json found", "severity": "warning"})
    else:
        checks.append({"name": "Ground manifest exists", "status": "FAIL",
                        "detail": "manifest.json not found in ground", "severity": "error"})
        blocking_issues.append("manifest.json в ground отсутствует")

    # Инвентарь проекта — должен быть содержательным (записи, а не пустышка).
    # Свежесть тут НЕ проверяется: инвентарь эфемерный и снимается заново перед гейтом
    # (ensure_inventory.py). Прежняя проверка «excerpt новее task-plan.json» доказывала
    # факт запуска enrich_grounding — вместе с самим enrich она потеряла смысл.
    excerpt_path = skill_paths.grounding_excerpt_path(PROJECT_ROOT)
    if excerpt_path.exists():
        try:
            excerpt_data = json.loads(excerpt_path.read_text(encoding="utf-8"))
            excerpt_gate = excerpt_data.get("gate_total", 0)
            modules = excerpt_data.get("modules") or []
            if excerpt_gate > 0 or modules:
                checks.append({"name": "Inventory exists and non-empty", "status": "PASS",
                               "detail": f"инвентарь снят, gate_total={excerpt_gate}, "
                                         f"модулей={len(modules)}",
                               "severity": "warning"})
            else:
                warnings.append("инвентарь пуст (0 модулей, gate_total=0) — "
                                "перезапусти ensure_inventory.py --force")
                checks.append({"name": "Inventory non-empty", "status": "WARN",
                               "detail": "инвентарь пуст", "severity": "warning"})
        except (json.JSONDecodeError, KeyError, AttributeError):
            warnings.append("инвентарь повреждён — перезапусти ensure_inventory.py --force")
            checks.append({"name": "Inventory valid", "status": "WARN",
                           "detail": "grounding-excerpt.json повреждён", "severity": "warning"})
    else:
        warnings.append("инвентарь не снят — прогони ensure_inventory.py")
        checks.append({"name": "Inventory exists", "status": "WARN",
                        "detail": "grounding-excerpt.json not found", "severity": "warning"})

    # Требования-мастер: мастер обновляет ПОЛЬЗОВАТЕЛЬ командой /forge-spec merge, пайплайн в
    # него не пишет. Поэтому судья фазу не блокирует — он показывает расхождение (spec.drift):
    #   warn (дефолт) — предупреждение со ссылкой на команду; off — молчим.
    # Состав мастера (check_master_spec) блокирует только если мастер уже заведён: сломанный
    # мастер чинить надо, а незаведённый — это просто «ещё не начинали».
    pcfg = _load_project_config(PROJECT_ROOT) or {}
    master_cfg = ((pcfg.get("docs") or {}).get("master") or {}) if isinstance(pcfg, dict) else {}
    drift = ((pcfg.get("spec") or {}).get("drift") or "warn") if isinstance(pcfg, dict) else "warn"
    if master_cfg.get("enabled"):
        try:
            # Мастер ЭТОЙ дельты: по подтверждённой карте у каждого сервиса своя спека.
            master_spec = skill_paths.master_spec_for(PROJECT_ROOT, slug=slug)
        except Exception:  # noqa: BLE001
            master_spec = None
        if master_spec and master_spec.exists():
            mtext = master_spec.read_text(encoding="utf-8", errors="replace")
            # След дельты ищем формой из профиля: у мастера без провенанс-тега «from: <slug>»
            # не появится никогда, и судья вечно писал бы «не слито».
            _mg = _spec_grammar(PROJECT_ROOT, master_spec)
            _supported = _mg.supported()[0] if _mg is not None else True
            _probe = _mg.provenance_query(slug) if _mg is not None else f"from: {slug}"
            if not _supported:
                checks.append({"name": "Master spec grammar", "status": "WARN",
                               "detail": "формат мастера не описан профилем — /forge-spec research",
                               "severity": "warning"})
                warnings.append("формат требований-мастера не разобран — /forge-spec research; "
                                "состояние дельты относительно мастера неизвестно")
            elif _probe in mtext:
                checks.append({"name": "Master spec updated with delta", "status": "PASS",
                               "detail": str(master_spec), "severity": "warning"})
            elif drift != "off":
                checks.append({"name": "Master spec updated with delta", "status": "WARN",
                               "detail": "провенанс фичи не найден в мастере",
                               "severity": "warning"})
                warnings.append(
                    f"дельта не слита в требования-мастер — /forge-spec merge {slug}")
            try:
                import subprocess
                cms = skill_paths.script(PROJECT_ROOT, "system-analyst", "check_master_spec")
                # Не передаём --pipeline-config: гейт сам делает dual-read policy.json → pipeline.json
                # через load_project_config(find_project_root()) (Phase 0 v2 refactor). Хардкод
                # ground/pipeline.json обходил v2-приоритет и на частично мигрированных проектах
                # читал legacy-файл в обход policy.json.
                r = subprocess.run(
                    [sys.executable, str(cms), str(master_spec), "--json",
                     "--project-root", str(PROJECT_ROOT)],
                    capture_output=True, text=True, timeout=60)
                if r.returncode == 0:
                    checks.append({"name": "check_master_spec", "status": "PASS",
                                   "detail": master_spec.name, "severity": "error"})
                else:
                    detail = _fail_detail(r)
                    checks.append({"name": "check_master_spec", "status": "FAIL",
                                   "detail": detail, "severity": "error"})
                    blocking_issues.append(f"check_master_spec FAIL: {detail}")
            except FileNotFoundError:
                warnings.append("check_master_spec.py не найден — состав мастера не проверен")
            except Exception as e:  # noqa: BLE001
                warnings.append(f"check_master_spec не выполнен: {e}")
        elif drift != "off":
            checks.append({"name": "Master spec exists", "status": "WARN",
                           "detail": f"мастер не найден: {master_spec}", "severity": "warning"})
            warnings.append(
                f"требования-мастер ещё не заведён — /forge-spec merge {slug} создаст его")

    # Пол чистоты текста: китайские/CJK-символы в tech-design.md, task-plan.json и мастере.
    _charset_files = [tech_path, task_plan_path]
    try:
        _ms = skill_paths.master_spec_for(PROJECT_ROOT, slug=slug)
        if _ms and _ms.exists():
            _charset_files.append(_ms)
    except Exception:  # noqa: BLE001
        pass
    cf_checks, cf_block, cf_warn = _charset_floor(
        _charset_files, pcfg.get("quality", {}) if isinstance(pcfg, dict) else {})
    checks.extend(cf_checks)
    blocking_issues.extend(cf_block)
    warnings.extend(cf_warn)

    passed = len(blocking_issues) == 0
    summary = f"{sum(1 for c in checks if c['status'] == 'PASS')}/{len(checks)} checks passed. "
    if blocking_issues:
        summary += f"{len(blocking_issues)} blocking issue(s)."

    return _make_verdict("spec-judge", slug, passed, checks, blocking_issues, warnings, summary)


def check_sdd_doc(slug: str, feature_dir: Path | None) -> dict:
    """Запускает sdd/scripts/check_sdd_doc.py (gate документа SDD) и собирает вердикт sdd-judge.

    Проверяет сам sdd.md (обязательные секции + Given-When-Then), без task-plan —
    он ещё не создан на фазе 02-sdd.
    """
    project_root = PROJECT_ROOT
    check_sdd_doc_script = skill_paths.script(project_root, "sdd", "check_sdd_doc")

    import subprocess

    sdd_path = feature_dir / "sdd.md" if feature_dir else None

    checks = []
    blocking_issues = []
    warnings = []
    pending: list = []

    # Не передаём --pipeline-config: гейт сам делает dual-read policy.json → pipeline.json
    # через load_project_config(find_project_root()) (Phase 0 v2 refactor). Хардкод
    # ground/pipeline.json обходил v2-приоритет и на частично мигрированных проектах
    # читал legacy-файл в обход policy.json.

    if sdd_path and sdd_path.exists():
        try:
            r = subprocess.run(
                [sys.executable, str(check_sdd_doc_script), str(sdd_path), "--json"]
                # корень — для сверки имён по инвентарю проекта (ground/inventory), а не от cwd
                + (["--project-root", str(project_root)] if project_root else []),
                capture_output=True, text=True, timeout=60,
            )
            if r.returncode == 0:
                checks.append({"name": "check_sdd_doc", "status": "PASS",
                               "detail": sdd_path.name, "severity": "error"})
            else:
                detail = _fail_detail(r)
                checks.append({"name": "check_sdd_doc", "status": "FAIL",
                               "detail": detail, "severity": "error"})
                blocking_issues.append(f"check_sdd_doc FAIL: {detail}")
                try:
                    data = json.loads(r.stdout or "")
                except ValueError:
                    data = None
                if isinstance(data, dict) and data.get("awaiting_analyst"):
                    pending = [str(n) for n in data.get("pending_entities") or []]
        except subprocess.TimeoutExpired:
            checks.append({"name": "check_sdd_doc", "status": "FAIL",
                           "detail": "timeout (60s)", "severity": "error"})
            blocking_issues.append("check_sdd_doc: timeout")
    else:
        checks.append({"name": "check_sdd_doc", "status": "FAIL",
                       "detail": f"sdd.md not found at {sdd_path}", "severity": "error"})
        blocking_issues.append(f"SDD (sdd.md) не найден: {sdd_path}")

    # Пол чистоты текста: китайские/CJK-символы и подозрительный текст в sdd.md.
    _qual = (_load_project_config(PROJECT_ROOT) or {}).get("quality", {})
    cf_checks, cf_block, cf_warn = _charset_floor([sdd_path], _qual)
    checks.extend(cf_checks)
    blocking_issues.extend(cf_block)
    warnings.extend(cf_warn)

    passed = len(blocking_issues) == 0
    summary = f"{sum(1 for c in checks if c['status'] == 'PASS')}/{len(checks)} checks passed"
    if blocking_issues:
        summary += f", {len(blocking_issues)} blocking"

    verdict = _make_verdict("sdd-judge", slug, passed, checks, blocking_issues, warnings, summary)
    # Спека готова и ждёт только решения аналитика по именам (check_sdd_doc awaiting_analyst),
    # а пол чистоты текста ничего не добавил — см. _awaiting_analyst.
    if pending and len(blocking_issues) == 1:
        verdict["awaiting_analyst"] = pending
    return verdict


_DESIGN_SECTIONS = (
    "1. Резюме решения", "2. Затронутые модули", "3. Изменения по слоям",
    "4. Миграции БД", "5. Async и интеграции", "6. Контракт API",
    "7. Влияние на существующее", "8. Риски и альтернативы", "9. Критерии приёмки",
)


def _design_sections_errors(text: str) -> list[str]:
    """Проверяет заполнение разделов из tech-design/references/design-template.md."""
    sections = {}
    body = []
    fence = ""
    for line in re.sub(r"<!--.*?(?:-->|\Z)", "", text, flags=re.DOTALL).splitlines():
        delimiter = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if delimiter:
            marks, suffix = delimiter.groups()
            if not fence:
                fence = marks
            elif marks.startswith(fence) and not suffix.strip():
                fence = ""
            continue
        heading = None if fence else re.match(r"^ {0,3}(#{1,6})[ \t]+(.*)$", line)
        if heading:
            level, title = heading.groups()
            if len(level) <= 2:
                body = []
            if len(level) == 2:
                title = re.sub(r"[ \t]+#+[ \t]*$", "", title).strip().casefold()
                sections[title.replace("ё", "е")] = body
        else:
            body.append(line)

    errors = []
    for title in _DESIGN_SECTIONS:
        content = sections.get(title.casefold().replace("ё", "е"))
        if content is None:
            errors.append(f"в tech-design.md отсутствует раздел «{title}»")
        else:
            meaningful = re.sub(r"<[^>\n]+>", "", "\n".join(content))
            if not any(char.isalnum() for char in meaningful):
                errors.append(f"в tech-design.md пустой раздел «{title}»")
    return errors


def check_design(slug: str, feature_dir: Path | None) -> dict:
    """Проверяет структуру техдизайна, план задач и его связь с SDD."""
    project_root = PROJECT_ROOT
    try:
        if feature_dir is None:
            raise FileNotFoundError("папка фичи отсутствует")
        inputs = FE.design_judge_inputs(feature_dir)
        design_md = feature_dir / "tech-design.md"
        design_text = design_md.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        detail = f"Обязательные входы design-judge не читаются: {exc}"
        return _make_verdict("design-judge", slug, False,
                             [{"name": "Входы техдизайна", "status": "FAIL", "detail": detail}],
                             [detail], [], detail)

    structure_errors = _design_sections_errors(design_text)
    if structure_errors:
        return _make_verdict(
            "design-judge", slug, False,
            [{"name": "Разделы tech-design.md", "status": "FAIL",
              "detail": "\n".join(structure_errors), "severity": "error"}],
            structure_errors, [], "Заполни обязательные разделы tech-design.md")

    # Пути — из единого реестра skill-paths.json (skill_paths loader)
    check_taskplan_script = skill_paths.script(project_root, "tech-design", "check_taskplan")
    check_sdd_script = skill_paths.script(project_root, "tech-design", "check_sdd")

    import subprocess

    taskplan_path = feature_dir / "task-plan.json" if feature_dir else None
    sdd_path = feature_dir / "sdd.md" if feature_dir else None

    # scan-каталог инвентаря (structure.json — модули, components.json — классы). Без --scan
    # кросс-чек модулей И reuses в check_taskplan не запускается — причём МОЛЧА: его warning'и
    # сами завязаны на scan_given. Инвентарь эфемерный, на свежем клоне его может не быть, —
    # поэтому здесь его СНИМАЕМ (идемпотентно, секунды, без LLM), а не «пропускаем, если нет».
    try:
        scan_dir = skill_paths.scan_dir(project_root)
    except Exception:
        scan_dir = None
    inventory_note = _ensure_inventory(project_root)

    checks = [{"name": "Разделы tech-design.md", "status": "PASS",
               "detail": f"{len(_DESIGN_SECTIONS)} разделов заполнены", "severity": "error"}]
    blocking_issues = []
    warnings = []
    if inventory_note:
        warnings.append(inventory_note)

    # 1. check_taskplan
    if taskplan_path and taskplan_path.exists():
        try:
            cmd = [sys.executable, str(check_taskplan_script), str(taskplan_path), "--json"]
            # --scan передаём ВСЕГДА, когда путь резолвится: даже если каталога нет,
            # check_taskplan тогда хотя бы скажет warning'ом, что кросс-чек не выполнен.
            # Раньше при отсутствии каталога флаг не передавался — и гейт молчал совсем.
            if scan_dir:
                cmd.extend(["--scan", str(scan_dir)])
            r = subprocess.run(
                cmd, capture_output=True, text=True, timeout=60,
            )
            if r.returncode == 0:
                checks.append({"name": "check_taskplan", "status": "PASS",
                               "detail": taskplan_path.name, "severity": "error"})
            else:
                detail = _fail_detail(r)
                checks.append({"name": "check_taskplan", "status": "FAIL",
                               "detail": detail, "severity": "error"})
                blocking_issues.append(f"check_taskplan FAIL: {detail}")
        except subprocess.TimeoutExpired:
            checks.append({"name": "check_taskplan", "status": "FAIL",
                           "detail": "timeout (60s)", "severity": "error"})
            blocking_issues.append("check_taskplan: timeout")
    else:
        blocking_issues.append(f"task-plan.json отсутствует: {taskplan_path}")

    # 2. check_sdd
    if taskplan_path and taskplan_path.exists():
        try:
            cmd = [sys.executable, str(check_sdd_script), str(taskplan_path), "--json"]
            cmd.extend(["--sdd", str(sdd_path)])
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if r.returncode == 0:
                checks.append({"name": "check_sdd", "status": "PASS",
                               "detail": taskplan_path.name, "severity": "error"})
            else:
                detail = _fail_detail(r)
                checks.append({"name": "check_sdd", "status": "FAIL",
                               "detail": detail, "severity": "error"})
                blocking_issues.append(f"check_sdd FAIL: {detail}")
        except subprocess.TimeoutExpired:
            checks.append({"name": "check_sdd", "status": "FAIL",
                           "detail": "timeout (60s)", "severity": "error"})
            blocking_issues.append("check_sdd: timeout")
    else:
        blocking_issues.append("Без task-plan.json нельзя проверить связи с SDD")

    # 3. check_adr (если adr.enabled): состав ADR + резолв ссылок ADR-NNNN из tech-design/sdd.
    pcfg = _load_project_config(PROJECT_ROOT) or {}
    if isinstance(pcfg, dict) and (pcfg.get("adr") or {}).get("enabled"):
        try:
            adr_dir = skill_paths.master_adr_dir(PROJECT_ROOT)
        except Exception:  # noqa: BLE001
            adr_dir = None
            blocking_issues.append("Не удалось определить каталог при включённой проверке ADR")
        if adr_dir is not None:
            cmd = [sys.executable,
                   str(skill_paths.script(PROJECT_ROOT, "system-analyst", "check_adr")),
                   str(adr_dir), "--json"]
            for ref in (design_md, sdd_path):
                if ref and ref.exists():
                    cmd.extend(["--refs", str(ref)])
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                if r.returncode == 0:
                    checks.append({"name": "check_adr", "status": "PASS",
                                   "detail": str(adr_dir), "severity": "error"})
                else:
                    detail = (r.stdout or r.stderr).strip()
                    checks.append({"name": "check_adr", "status": "FAIL",
                                   "detail": detail, "severity": "error"})
                    blocking_issues.append(f"check_adr FAIL: {detail}")
            except FileNotFoundError:
                blocking_issues.append("check_adr.py не найден при включённой проверке ADR")
            except subprocess.TimeoutExpired:
                checks.append({"name": "check_adr", "status": "FAIL",
                               "detail": "timeout (60s)", "severity": "error"})
                blocking_issues.append("check_adr: timeout")

    # Пол чистоты текста: китайские/CJK-символы и подозрительный текст в tech-design.md и task-plan.json.
    _qual = pcfg.get("quality", {}) if isinstance(pcfg, dict) else {}
    cf_checks, cf_block, cf_warn = _charset_floor([design_md, taskplan_path], _qual)
    checks.extend(cf_checks)
    blocking_issues.extend(cf_block)
    warnings.extend(cf_warn)

    try:
        if FE.design_judge_inputs(feature_dir) != inputs:
            blocking_issues.append("Входы design-judge изменились во время проверки")
    except OSError as exc:
        blocking_issues.append(f"Входы design-judge стали недоступны: {exc}")
    passed = len(blocking_issues) == 0
    summary = f"{sum(1 for c in checks if c['status'] == 'PASS')}/{len(checks)} checks passed"
    if blocking_issues:
        summary += f", {len(blocking_issues)} blocking"

    return {**_make_verdict("design-judge", slug, passed, checks, blocking_issues, warnings, summary),
            **inputs}


# Floor «GREEN любой ценой» (C2): паттерны ослабления СУЩЕСТВУЮЩИХ тестов.
_TEST_DISABLED_RE = re.compile(r"@(?:Disabled|Ignore)\b")
_VERIFY_TIMES_RE = re.compile(r"\btimes\s*\(\s*(\d+)\s*\)")
_ASSERT_VERIFY_RE = re.compile(
    r"\b(?:assert\w*|assertThat|verify|verifyNoInteractions|verifyNoMoreInteractions|"
    r"thenThrow|expectThrows)\b"
)
_TEST_ANNOTATION_RE = re.compile(r"@(?:Test|ParameterizedTest|RepeatedTest)\b")
# Assert-строки, чьи литералы можно «прогнуть под новое поведение»
_EXPECTED_ASSERT_RE = re.compile(r"\b(?:assertEquals|assertThat|assertSame|isEqualTo)\b")
_LITERAL_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\b\d+(?:\.\d+)?[LlFfDd]?\b')


def _assert_skeleton(line: str):
    """Скелет assert-строки: литералы заменены плейсхолдером, пробелы схлопнуты.
    Одинаковый скелет у removed/added при разных литералах = «переписано ожидаемое значение»."""
    if not _EXPECTED_ASSERT_RE.search(line):
        return None
    skel = _LITERAL_RE.sub("§", line)
    return re.sub(r"\s+", "", skel)


def _git_diff_test_changes(base: str) -> dict:
    """Added/removed строки по `git diff --diff-filter=M` для МОДИФИЦИРОВАННЫХ тест-файлов.

    Только filter=M (изменения СУЩЕСТВУЮЩИХ тестов) — новые тест-файлы (A) трогать ок, риск
    «прогнул тест под зелёное» именно в правке уже написанного теста. Возвращает {path: {added, removed}}.
    """
    import subprocess
    try:
        r = subprocess.run(
            ["git", "diff", "--diff-filter=M", "--unified=0", base, "--",
             "*Test.java", "*Tests.java", "*IT.java", "*/src/test/*.java"],
            cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=60,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return {}
    if r.returncode != 0:
        return {}
    per_file: dict = {}
    cur = None
    for line in r.stdout.splitlines():
        if line.startswith("+++ b/"):
            cur = line[6:]
            per_file.setdefault(cur, {"added": [], "removed": []})
        elif cur and line.startswith("+") and not line.startswith("+++"):
            per_file[cur]["added"].append(line[1:])
        elif cur and line.startswith("-") and not line.startswith("---"):
            per_file[cur]["removed"].append(line[1:])
    return per_file


def _test_integrity_floor(base: str = "HEAD") -> tuple:
    """Детерминированный floor фазы Verify: ослабление существующих тестов ради GREEN.

    BLOCK: добавлен @Disabled/@Ignore на ранее активный тест; рост times(N)→times(M);
    нетто-потеря assert/verify ≥2; переписаны ожидаемые значения в существующих assert'ах;
    удалены @Test-методы. Консервативно (только filter=M), чтобы не ловить легитимный
    рефактор тестов; осознанный пропуск — override coverage-judge (§0.6.1).
    """
    checks, blocking, warnings = [], [], []
    per_file = _git_diff_test_changes(base)
    if not per_file:
        checks.append({"name": "Целостность существующих тестов", "status": "PASS",
                       "detail": "нет правок существующих тест-файлов", "severity": "error"})
        return checks, blocking, warnings

    disabled_hits, weakened_verify, assertion_loss = [], [], []
    expected_rewrites, removed_tests = [], []
    for path, ch in per_file.items():
        added, removed = ch["added"], ch["removed"]
        # 1. Добавлен @Disabled/@Ignore (и это не просто перенос существующей аннотации)
        if any(_TEST_DISABLED_RE.search(a) for a in added) and \
           not any(_TEST_DISABLED_RE.search(rm) for rm in removed):
            disabled_hits.append(path)
        # 2. Рост times(): max добавленный счётчик > max удалённый
        add_times = [int(m.group(1)) for a in added for m in _VERIFY_TIMES_RE.finditer(a)]
        rem_times = [int(m.group(1)) for rm in removed for m in _VERIFY_TIMES_RE.finditer(rm)]
        if add_times and rem_times and max(add_times) > max(rem_times):
            weakened_verify.append(f"{path}: times {max(rem_times)}→{max(add_times)}")
        # 3. Нетто-потеря assert/verify
        a_add = sum(1 for a in added if _ASSERT_VERIFY_RE.search(a))
        a_rem = sum(1 for rm in removed if _ASSERT_VERIFY_RE.search(rm))
        if a_rem - a_add >= 2:
            assertion_loss.append(f"{path}: -{a_rem - a_add} assert/verify")
        # 4. Переписаны ожидаемые значения: скелет assert совпал, литералы разные
        rem_skels = {}
        for rm in removed:
            sk = _assert_skeleton(rm)
            if sk:
                rem_skels.setdefault(sk, []).append(rm)
        for a in added:
            sk = _assert_skeleton(a)
            if not sk or sk not in rem_skels:
                continue
            a_lits = _LITERAL_RE.findall(a)
            if all(_LITERAL_RE.findall(rm) != a_lits for rm in rem_skels[sk]):
                expected_rewrites.append(
                    f"{path}: {rem_skels[sk][0].strip()[:60]} → {a.strip()[:60]}")
                break
        # 5. Удалены @Test-методы (нетто-потеря аннотаций @Test)
        t_add = sum(1 for a in added if _TEST_ANNOTATION_RE.search(a))
        t_rem = sum(1 for rm in removed if _TEST_ANNOTATION_RE.search(rm))
        if t_rem > t_add:
            removed_tests.append(f"{path}: -{t_rem - t_add} @Test")

    name = "Существующие тесты не ослаблены ради GREEN"
    blocking.extend(f"существующий тест отключён (@Disabled/@Ignore): {p}" for p in disabled_hits[:5])
    blocking.extend(f"ослаблена проверка числа вызовов: {w}" for w in weakened_verify[:5])
    blocking.extend(f"потеря проверок в существующем тесте: {a}" for a in assertion_loss[:5])
    blocking.extend(f"переписано ожидаемое значение под новое поведение: {e}"
                    for e in expected_rewrites[:5])
    blocking.extend(f"удалён(ы) @Test-метод(ы) из существующего файла: {t}" for t in removed_tests[:5])
    weakened_all = (disabled_hits + weakened_verify + assertion_loss
                    + expected_rewrites + removed_tests)
    if weakened_all:
        checks.append({"name": name, "status": "FAIL",
                       "detail": "; ".join(weakened_all)[:200],
                       "severity": "error"})
    else:
        checks.append({"name": name, "status": "PASS",
                       "detail": f"{len(per_file)} изменённых тест-файлов без ослабления",
                       "severity": "error"})
    return checks, blocking, warnings


def _tautology_floor(project_root: Path, quality_cfg: dict) -> tuple:
    """Floor тавтологичных тестов (P2-10): статический детектор пустых/тавтологичных @Test
    (check_tautological_tests.py, co-located). `assertTrue(true)` / пустое тело не должны
    «покрывать» код и зеленить 05-tests. Дефолт ON — выключение только явным
    quality.tautology_check=false; warnings не валят (без --strict)."""
    if quality_cfg.get("tautology_check", True) is False:
        return ([{"name": "check_tautological_tests", "status": "SKIP",
                  "detail": "выключен (quality.tautology_check=false)", "severity": "warning"}],
                [], [])
    import subprocess
    script = Path(__file__).resolve().parent / "check_tautological_tests.py"
    try:
        r = subprocess.run(
            [sys.executable, str(script), "--root", str(project_root),
             "--base", DIFF_BASE, "--json"],
            cwd=str(project_root), capture_output=True, text=True, timeout=60)
    except (subprocess.TimeoutExpired, OSError) as e:
        return ([{"name": "check_tautological_tests", "status": "FAIL",
                  "detail": f"не выполнился: {e}", "severity": "error"}],
                [f"check_tautological_tests не выполнился: {e}"], [])
    if r.returncode == 0:
        return ([{"name": "check_tautological_tests", "status": "PASS",
                  "detail": "тавтологичных/пустых тестов нет", "severity": "error"}], [], [])
    detail = (r.stdout.strip() or r.stderr.strip() or f"exit {r.returncode}")[:300]
    return ([{"name": "check_tautological_tests", "status": "FAIL",
              "detail": detail, "severity": "error"}],
            [f"тавтологичные/пустые тесты: {detail}"], [])


def _coverage_settings(quality: dict) -> tuple[float, list]:
    try:
        threshold = float(quality.get("coverage_threshold", 0.80))
    except (ValueError, TypeError):
        threshold = 0.80
    excludes = quality.get("coverage_exclude_globs")
    if excludes is None:
        layer = quality.get("test_layer", "service-unit")
        excludes = DEFAULT_SERVICE_UNIT_COVERAGE_EXCLUDES if layer == "service-unit" else []
    return threshold, excludes


def _refresh_gradle_coverage(root: Path, excludes: list) -> list[Path]:
    """Запускает полный test каждого модуля и возвращает отчёты именно этого запуска."""
    import subprocess
    from time import time
    modules = set()
    for path in _changed_src_files(DIFF_BASE):
        relative = path.relative_to(root).as_posix()
        if not any(fnmatch.fnmatch(relative, glob) for glob in excludes):
            modules.add(relative.partition("src/main/")[0].strip("/"))
    reports = []
    for module in sorted(modules):
        project = ":" + module.replace("/", ":") if module else ""
        gradlew = "gradlew.bat" if sys.platform == "win32" else "./gradlew"
        cmd = [gradlew, *(f"{project}:{task}" for task in ("cleanTest", "cleanJacocoTestReport", "test", "jacocoTestReport")),
               "--no-daemon"]
        report = root / module / "build/reports/jacoco/test/jacocoTestReport.xml"
        started = time()
        print(f"Coverage: {shlex.join(cmd)}", file=sys.stderr)
        try:
            run = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"{module or 'root'}: {exc}") from exc
        if run.returncode:
            raise RuntimeError(f"{module or 'root'}: Gradle exit {run.returncode}: "
                               f"{(run.stderr or run.stdout)[-500:].strip()}")
        if not report.is_file() or report.stat().st_mtime < started - 1:
            raise RuntimeError(f"{module or 'root'}: прогон не создал свежий JaCoCo XML: {report}")
        reports.append(report)
    return reports


def check_coverage(slug: str, feature_dir: Path | None) -> dict:
    """Запускает check_coverage.py (JaCoCo gate) и собирает вердикт coverage-judge.

    Имя вердикта (coverage-judge.json) совпадает с required_judges['05-tests'].
    Плюс floor целостности тестов (C2): блокирует ослабление существующих тестов.
    Плюс floor тавтологичных тестов (P2-10): пустой/тавтологичный @Test не «покрывает».
    """
    project_root = PROJECT_ROOT

    # Путь к check_coverage.py — из единого реестра skill-paths.json
    check_cov_script = skill_paths.script(project_root, "minor-defect-fix", "check_coverage")
    check_cov_rel = str(check_cov_script.relative_to(project_root)) \
        if check_cov_script and check_cov_script.is_relative_to(project_root) \
        else str(check_cov_script)

    pipeline_cfg = _load_project_config(project_root) or {}
    quality_cfg = pipeline_cfg.get("quality") or {}
    threshold, cov_excludes = _coverage_settings(quality_cfg)

    if not check_cov_script.exists():
        return _make_verdict(
            "coverage-judge", slug, False,
            [{"name": "check_coverage.py available", "status": "FAIL",
              "detail": f"Скрипт не найден: {check_cov_rel}", "severity": "error"}],
            [f"check_coverage.py не найден ({check_cov_rel}) — покрытие не проверено"],
            [], "COVERAGE-judge: скрипт покрытия отсутствует"
        )

    import subprocess
    cmd = [sys.executable, str(check_cov_script), "--root", str(project_root),
           "--base", DIFF_BASE, "--threshold", str(threshold), "--strict", "--json"]
    if REFRESH_COVERAGE and (pipeline_cfg.get("project") or {}).get("build_system") != "maven":
        try:
            for report in _refresh_gradle_coverage(project_root, cov_excludes):
                cmd += ["--report", str(report)]
        except (RuntimeError, OSError) as exc:
            detail = f"Не удалось сформировать полный JaCoCo-отчёт: {exc}"
            return _make_verdict("coverage-judge", slug, False,
                                 [{"name": "JaCoCo module suite", "status": "FAIL",
                                   "detail": detail, "severity": "error"}], [detail], [], detail)
    for g in cov_excludes:
        cmd += ["--exclude", g]
    try:
        r = subprocess.run(cmd, cwd=str(project_root),
                           capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return _make_verdict(
            "coverage-judge", slug, False,
            [{"name": "check_coverage", "status": "FAIL",
              "detail": "timeout (120s)", "severity": "error"}],
            ["check_coverage: timeout"], [], "COVERAGE-judge: timeout"
        )

    # check_coverage.py (--strict): exit 0 = pass, 2 = LOW/MISSING/JaCoCo-отчёт не найден
    cov_passed = r.returncode == 0
    try:
        report = json.loads(r.stdout)
    except ValueError:
        report = {"reason": (r.stderr or r.stdout).strip()[:300]}
    issues = [f"{item['path']}: {item['status']} ({item['coverage']})"
              for item in report.get("files", []) if item["status"] in ("LOW", "MISSING")]
    detail = (f"порог={threshold}, исключения={cov_excludes}, "
              f"отчёты={report.get('reports', [])}")
    checks = [{"name": "check_coverage", "status": "PASS" if cov_passed else "FAIL",
               "detail": detail, "severity": "error"}]
    cov_block = [] if cov_passed else [
        *issues, f"{report.get('reason') or 'check_coverage exit ' + str(r.returncode)}. {detail}"]

    # Floor «GREEN любой ценой»: ловит ослабление СУЩЕСТВУЮЩИХ тестов (фаза Verify — типичное
    # место, где модель гнёт тест/прод-код под зелёное). Блокирует, даже если покрытие прошло.
    floor_checks, floor_block, floor_warn = _test_integrity_floor(DIFF_BASE)
    # Floor тавтологичных тестов: покрытие пустыми/тавтологичными @Test не считается.
    taut_checks, taut_block, taut_warn = _tautology_floor(project_root, quality_cfg)
    checks += floor_checks + taut_checks
    blocking = cov_block + floor_block + taut_block
    passed = cov_passed and not floor_block and not taut_block
    summary = (f"check_coverage exit {r.returncode} (порог {threshold})"
               + (f" | integrity: {len(floor_block)} blocking" if floor_block else " | integrity OK")
               + (f" | tautology: {len(taut_block)} blocking" if taut_block else ""))
    return _make_verdict("coverage-judge", slug, passed, checks, blocking,
                         floor_warn + taut_warn, summary)


def check_regression(slug: str, feature_dir: Path | None) -> dict:
    """regression-judge (D): тесты ЗАТРОНУТЫХ модулей не должны регрессировать vs baseline.

    Гоняет `module_tests.py compare --from-diff` (baseline снят на старте Build — SKILL §7).
    FAIL, если: РЕГРЕССИЯ (ранее зелёный тест теперь падает) | модуль baseline не прогнался |
    затронут диффом ВТОРОЙ сервис вне baseline, а его тесты красные / не прогнались (fail-closed).
    Пре-существующие/infra-падения (красные и в baseline) НЕ блокируют. «Агент сломал тест → поймали».
    """
    project_root = PROJECT_ROOT
    mt_script = Path(__file__).resolve().parent / "module_tests.py"
    baseline = GROUND_DIR / "statements" / SKILL_NAME / slug / "test-baseline.json"

    if not mt_script.exists():
        return _make_verdict(
            "regression-judge", slug, False,
            [{"name": "module_tests.py доступен", "status": "FAIL",
              "detail": f"не найден {mt_script}", "severity": "error"}],
            ["module_tests.py не найден — регресс не проверить"], [],
            "REGRESSION-judge: скрипт отсутствует")

    import subprocess
    cmd = [sys.executable, str(mt_script), "compare", "--root", str(project_root),
           "--baseline", str(baseline), "--from-diff", DIFF_BASE, "--json"]
    try:
        r = subprocess.run(cmd, cwd=str(project_root), capture_output=True, text=True, timeout=1200)
    except subprocess.TimeoutExpired:
        return _make_verdict(
            "regression-judge", slug, False,
            [{"name": "module_tests compare", "status": "FAIL",
              "detail": "timeout (1200s)", "severity": "error"}],
            ["regression: timeout прогона тестов затронутых модулей"], [],
            "REGRESSION-judge: timeout")

    data = {}
    if r.stdout.strip():
        try:
            data = json.loads(r.stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            data = {}
    regressions = data.get("regressions", [])
    no_run = data.get("modules_without_results", [])
    unbaselined = data.get("unbaselined_failures", [])
    untested_affected = data.get("untested_affected_modules", [])
    affected_extra = data.get("affected_unbaselined_modules", [])
    passed = r.returncode == 0

    detail = (r.stdout.strip() or r.stderr.strip() or f"exit {r.returncode}")[:300]
    checks = [{"name": "Нет регрессий тестов затронутых модулей",
               "status": "PASS" if passed else "FAIL", "detail": detail, "severity": "error"}]
    blocking = []
    blocking += [f"регрессия теста (был зелёным, теперь падает): {t}" for t in regressions[:10]]
    blocking += [f"красный тест затронутого сервиса вне baseline "
                 f"({', '.join(affected_extra)}), зелёного ДО кода нет: {t}" for t in unbaselined[:10]]
    if untested_affected:
        blocking.append(f"затронуты модули с тестами, но тесты не прогнались: "
                        f"{', '.join(untested_affected)} — нельзя подтвердить зелёное (fail-closed)")
    if no_run:
        blocking.append(f"не удалось прогнать тесты модулей: {', '.join(no_run)} — "
                        "нельзя подтвердить зелёное (fail-closed)")
    if not passed and not blocking:
        # exit 2 без распарсенного JSON (напр. baseline не снят — SKILL §7)
        blocking.append(f"regression-gate FAIL: {(r.stderr.strip() or r.stdout.strip() or 'exit 2')[:200]}")
    summary = (f"module_tests compare exit {r.returncode}: регрессий {len(regressions)}, "
               f"красных вне baseline {len(unbaselined)}")
    return _make_verdict("regression-judge", slug, passed, checks, blocking, [], summary)


# Детерминированный слой brd-judge: код-токены, которым не место в БТ.
# (имя проверки, regex, re-флаги, severity). severity=error → blocking, warning → не блокирует.
# SQL и ALL_CAPS — регистрозависимы намеренно: чтобы не ловить обычную бизнес-прозу
# («from», «where») и акронимы без подчёркивания (REST, API, SLA, BRD).
BRD_CODE_PATTERNS = [
    ("Java-аннотации и типы",
     r"@[A-Z][a-zA-Z]+\b"
     r"|\b(SQLException|RuntimeException|IllegalStateException|Throwable|Optional|"
     r"HashMap|ArrayList|LinkedList|UUID|BigDecimal)\b"
     r"|\b\w+\.java\b", 0, "error"),
    ("SQL/JPQL",
     r"\b(SELECT|INSERT|UPDATE|DELETE|JOIN|WHERE|FROM|GROUP BY|ORDER BY)\b"
     r"|\b\w+\.sql\b|\bJPQL\b", 0, "error"),
    ("Сигнатуры методов",
     r"\b\w*[a-z][A-Z]\w*\([^)\n]*\)|\b[a-z]+_[a-z][\w]*\([^)\n]*\)", 0, "error"),
    ("Пакеты/неймспейсы",
     r"\b[a-z][a-z0-9]+(?:\.[a-z][a-z0-9]+){2,}\b", 0, "error"),
    ("Топики/очереди/метрики (ALL_CAPS)",
     r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b", 0, "error"),
    ("Имена классов (CamelCase)",
     r"\b[A-Z][a-z]+(?:[A-Z][a-z]+)+\b", 0, "warning"),
]


def _resolve_brd_path(slug: str, feature_dir: Path | None) -> Path | None:
    """Резолвит путь к документу БТ: --brd → feature_dir/brd.md → <slug>-brd.md."""
    if BRD_OVERRIDE is not None:
        p = BRD_OVERRIDE if BRD_OVERRIDE.is_absolute() else (PROJECT_ROOT / BRD_OVERRIDE)
        return p if p.exists() else None
    if feature_dir is not None:
        cand = feature_dir / "brd.md"
        if cand.exists():
            return cand
    fallback = FEATURE_DOCS_DIR / f"{slug}-brd.md"
    if fallback.exists():
        return fallback
    return None


def check_brd(slug: str, feature_dir: Path | None) -> dict:
    """Детерминированный слой судьи БТ: структура документа (check_brd_doc) + код-токены.

    Семантику («написано как спецификация, а не как БТ») проверяет LLM-судья brd-judge —
    его вердикт ингестится через --from-output (и там же AND-ится с этим слоем, см.
    INGEST_FLOOR_PHASES). Здесь — дешёвые детерминированные проверки, которые работают
    и standalone (вне feature-pipeline) через флаг --brd.
    """
    brd_path = _resolve_brd_path(slug, feature_dir)
    if brd_path is None:
        return _make_verdict(
            "brd-judge", slug, False,
            [{"name": "BRD exists", "status": "FAIL",
              "detail": "brd.md не найден (искал: --brd / feature_dir/brd.md / <slug>-brd.md)",
              "severity": "error"}],
            ["Документ БТ не найден — нечего проверять"],
            [], "BRD отсутствует"
        )

    text = brd_path.read_text(encoding="utf-8", errors="replace")
    checks = []
    blocking_issues = []
    warnings = []

    # 0. Структурный слой (check_brd_doc): обязательные бизнес-секции, содержательность,
    #    утечка реализации. Вшит в судью, а не только в guidance 00-brd.md — иначе шаг 00-brd
    #    закрывался ингестом LLM-вердикта, ни разу не выполнив структурную проверку.
    charset_policy = (_load_project_config(PROJECT_ROOT).get("quality") or {}).get("charset_gate")
    doc_errors, doc_warnings = _brd_doc.check(text, charset_policy)
    if doc_errors:
        for e in doc_errors:
            checks.append({"name": "Структура БТ (check_brd_doc)", "status": "FAIL",
                           "detail": e, "severity": "error"})
            blocking_issues.append(e)
    else:
        checks.append({"name": "Структура БТ (check_brd_doc)", "status": "PASS",
                       "detail": "секции/объём/нет утечки реализации — ок", "severity": "error"})
    warnings.extend(doc_warnings)

    # 1. Fenced-блоки кода (```) — в БТ их быть не должно
    fenced = re.findall(r"```.*?```", text, re.DOTALL)
    if fenced:
        checks.append({"name": "Нет блоков кода (```)", "status": "FAIL",
                       "detail": f"Найдено {len(fenced)} fenced-блок(ов) кода",
                       "severity": "error"})
        blocking_issues.append(
            f"БТ содержит {len(fenced)} блок(ов) кода (```) — удали, опиши бизнес-эффект")
    else:
        checks.append({"name": "Нет блоков кода (```)", "status": "PASS",
                       "detail": "fenced-блоков нет", "severity": "error"})

    # Сканируем текст без fenced-блоков (чтобы не дублировать их содержимое в токенах)
    scan = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)

    for name, pattern, flags, severity in BRD_CODE_PATTERNS:
        found: list[str] = []
        for m in re.finditer(pattern, scan, flags):
            tok = m.group(0).strip()
            if tok and tok not in found:
                found.append(tok)
            if len(found) >= 8:
                break
        if found:
            sample = ", ".join(f"`{t}`" for t in found)
            if severity == "error":
                checks.append({"name": name, "status": "FAIL",
                               "detail": f"Найдено: {sample}", "severity": "error"})
                blocking_issues.append(
                    f"{name}: {sample} — это реализация, опиши бизнес-эффект и правило")
            else:
                checks.append({"name": name, "status": "WARN",
                               "detail": f"Найдено: {sample}", "severity": "warning"})
                warnings.append(
                    f"{name}: {sample} — проверь, не код ли это (спорное решает LLM-судья)")
        else:
            checks.append({"name": name, "status": "PASS",
                           "detail": "не найдено", "severity": severity})

    passed = len(blocking_issues) == 0
    summary = f"{sum(1 for c in checks if c['status'] == 'PASS')}/{len(checks)} checks passed."
    if blocking_issues:
        summary += f" {len(blocking_issues)} blocking issue(s)."
    if warnings:
        summary += f" {len(warnings)} warning(s)."

    det = _make_verdict("brd-judge", slug, passed, checks, blocking_issues, warnings, summary)
    return _merge_saved_llm("brd-judge", slug, det)


# Детерминированный слой reuse-judge: «велосипеды» — код, дублирующий доступные библиотеки/stdlib.
# (имя, regex, замена, libs|None). libs=None → замена из stdlib (всегда доступна) → severity warning
# (эвристика, спорное добивает LLM); libs=(...) → blocking, если хоть одна есть в каталоге зависимостей.
REUSE_PATTERNS = [
    ("Ручная проверка пустоты/null коллекции",
     r"\w+\s*[!=]=\s*null\s*(?:&&|\|\|)\s*!?\s*\w+\.isEmpty\(\)",
     "CollectionUtils.isEmpty()/isNotEmpty()",
     ("commons-collections", "commons-collections4", "spring-core", "guava")),
    ("Ручная проверка пустой/blank строки",
     r"\.trim\(\)\s*\.isEmpty\(\)|\.equals\(\"\"\)|\"\"\.equals\(",
     "StringUtils.isBlank()/isEmpty()",
     ("commons-lang3", "spring-core", "guava")),
    ("Ручной null-default (тернарник)",
     r"\w+\s*!=\s*null\s*\?\s*\w+\s*:\s*\w+",
     "Objects.requireNonNullElse() / Optional.ofNullable()",
     None),
    ("Ручной null-check с throw",
     r"if\s*\(\s*\w+\s*==\s*null\s*\)\s*\{?\s*throw",
     "Objects.requireNonNull()",
     None),
]


def _git_diff_added(base: str) -> list:
    """Список (file, added_line) добавленных строк по `git diff <base>` для *.java."""
    diff = _git_sources("-c", "core.quotePath=false", "diff", "--no-ext-diff",
                        "--relative", "--unified=0", _source_diff_base(base), "--", "*.java")
    out = []
    cur = None
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            cur = line[6:].rstrip("\t")
        elif line.startswith("+") and not line.startswith("+++"):
            out.append((cur or "?", line[1:]))
    for name in sorted(_untracked_java()):
        try:
            lines = (PROJECT_ROOT / name).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            raise RuntimeError(f"{name}: {exc}") from exc
        out.extend((name, line) for line in lines)
    return out


def _load_reuse_deps() -> set:
    """Множество имён зависимостей (artifact и group) из scan/reuse.json.

    Пустой результат — не нейтральное значение: `lib_available` тогда всегда False, и КАЖДЫЙ
    найденный велосипед падает с блокирующего FAIL до необязательного WARN. То есть отсутствие
    каталога тихо превращает гейт переиспользования в советчика. Инвентарь эфемерный, поэтому
    сначала снимаем его (идемпотентно), а если он всё равно пуст — зовущий обязан сказать это
    вслух (см. check_reuse).
    """
    p = REUSE_SCAN_OVERRIDE if REUSE_SCAN_OVERRIDE else (
        skill_paths.scan_dir(PROJECT_ROOT) / "reuse.json")
    if not REUSE_SCAN_OVERRIDE and not Path(p).exists():
        _ensure_inventory(PROJECT_ROOT)
    data = _load_json(Path(p))
    deps: set = set()
    if data:
        for it in data.get("dependencies", []):
            if it.get("artifact"):
                deps.add(it["artifact"])
            if it.get("group"):
                deps.add(it["group"])
    return deps


def check_reuse(slug: str, feature_dir: Path | None) -> dict:
    """Детерминированный слой судьи качества: ловит велосипеды в добавленном production-коде.

    Семантику («новый helper дублирует существующий util проекта/библиотеки») добивает LLM
    reuse-judge через --from-output. Здесь — дешёвый regex по git diff, работает и standalone
    (minor-defect-fix) через --diff-base.
    """
    try:
        added = [(f, t) for f, t in _git_diff_added(DIFF_BASE) if "src/main/" in f]
    except RuntimeError as exc:
        detail = f"Не удалось получить production-изменения: {exc}"
        return _make_verdict("reuse-judge", slug, False,
                             [{"name": "Git production diff", "status": "FAIL",
                               "detail": detail, "severity": "error"}], [detail], [], detail)
    checks: list = []
    blocking_issues: list = []
    warnings: list = []

    if not added:
        checks.append({"name": "Изменённый production-код", "status": "SKIP",
                       "detail": f"нет добавленных строк в src/main (base={DIFF_BASE})",
                       "severity": "info"})
        det = _make_verdict("reuse-judge", slug, True, checks, [], [],
                            "Нет production-изменений для проверки")
        return _merge_saved_llm("reuse-judge", slug, det)

    deps = _load_reuse_deps()
    if not deps:
        # Без каталога зависимостей блокирующий слой судьи не работает — говорим это явно,
        # а не отдаём «PASS с парой WARN», который читается как «велосипедов нет».
        warnings.append("каталог зависимостей пуст (scan/reuse.json) — блокирующий слой "
                        "reuse-судьи не работает, находки понижены до WARN; "
                        "сними инвентарь: ensure_inventory.py --root <project>")
        checks.append({"name": "reuse catalog available", "status": "WARN",
                       "detail": "scan/reuse.json пуст или отсутствует", "severity": "warning"})
    for name, pattern, replacement, libs in REUSE_PATTERNS:
        hits = []
        for f, t in added:
            if re.search(pattern, t):
                hits.append((f, t.strip()[:120]))
            if len(hits) >= 6:
                break
        if not hits:
            checks.append({"name": name, "status": "PASS", "detail": "не найдено",
                           "severity": "info"})
            continue
        sample = "; ".join(f"{f}: `{txt}`" for f, txt in hits)
        lib_available = any(any(l in d for d in deps) for l in libs) if libs else False
        if libs is not None and lib_available:
            checks.append({"name": name, "status": "FAIL",
                           "detail": f"{replacement} доступен в зависимостях; {sample}",
                           "severity": "error"})
            blocking_issues.append(f"{name}: используй {replacement} вместо велосипеда ({sample})")
        else:
            checks.append({"name": name, "status": "WARN",
                           "detail": f"рассмотри {replacement}; {sample}",
                           "severity": "warning"})
            warnings.append(f"{name}: рассмотри {replacement} ({sample})")

    passed = len(blocking_issues) == 0
    summary = f"{sum(1 for c in checks if c['status'] == 'PASS')}/{len(checks)} checks passed."
    if blocking_issues:
        summary += f" {len(blocking_issues)} blocking issue(s)."
    if warnings:
        summary += f" {len(warnings)} warning(s)."
    det = _make_verdict("reuse-judge", slug, passed, checks, blocking_issues, warnings, summary)
    return _merge_saved_llm("reuse-judge", slug, det)


# ====== MAIN ======

PHASE_MAP = {
    "brd": check_brd,
    "sdd": check_sdd_doc,
    "reuse": check_reuse,
    "eval": check_eval,
    "red": check_red,
    "build": check_build,
    "spec": check_spec,
    "design": check_design,
    "coverage": check_coverage,
    "regression": check_regression,
}

# Гибридные судьи, чей детерминированный слой пересчитывается ПРЯМО на ингесте LLM-вердикта
# (--from-output). Иначе штамп «PASS» от LLM-судьи на мусорном артефакте сохранялся как
# passed:true и update.py закрывал шаг, ни разу не выполнив детерминированные проверки
# (--recheck не обязателен и мог не запускаться).
#
# Все гибриды теперь "merges_saved": их check_* САМ читает СОХРАНЁННЫЙ вердикт субагента
# (build — через FE.judge напрямую, brd/eval/reuse — через _merge_saved_llm) и AND-ит с полом,
# поэтому результат check_* уже финальный, а LLM-вердикт надо сохранить ДО пересчёта.
#
# Раньше brd/eval стояли здесь как "standalone" (их check_* про LLM-вердикт не знал, и AND
# делался прямо тут, на ингесте). Это чинило только ингест: следующий же `--recheck`, который
# брифы предписывают запускать сразу после, пересчитывал слой с нуля БЕЗ LLM-половины и
# дописывал в журнал свежий PASS поверх LLM-FAIL. Ветка "standalone" снята вместе с причиной.
INGEST_FLOOR_PHASES = {
    "brd": "merges_saved",
    "eval": "merges_saved",
    "reuse": "merges_saved",
    "build": "merges_saved",
    # red был единственным судьёй, чей LLM-слой вызывался, но НИКУДА не сохранялся: бриф
    # звал субагента §7.2, а следующей строкой делал `--recheck`, который пересчитывает
    # только детерминированный слой (прогон тестов). Ответ субагента — «тесты покрывают
    # acceptance, а не являются пустышками» — оплачивался и выбрасывался, и реестр судей
    # при этом объявлял red-judge как pass-through. Теперь ингест обязателен, как у
    # остальных гибридов: прогон тестов — решающий пол, вердикт субагента — второй слой.
    "red": "merges_saved",
    # Чисто детерминированные судьи. Раньше их тут не было, и это открывало ингест как
    # обход: `--from-output` принимает ЛЮБУЮ фазу из PHASE_MAP, но пол пересчитывался
    # только для гибридов выше. Для sdd/design/spec/coverage/regression сохранялся сырой
    # вердикт субагента, FE.judge(layer=None) отдавал его как последнюю запись, и update.py
    # закрывал шаг, ни разу не запустив check_sdd_doc / check_taskplan / check_coverage.
    # У этих фаз своего LLM-слоя нет — их check_* ничего не мержит, поэтому решает он один
    # ("deterministic"): вердикт субагента остаётся в журнале слоем "llm", но шаг закрывает
    # только детерминированная проверка.
    "sdd": "deterministic",
    "design": "deterministic",
    "spec": "deterministic",
    "coverage": "deterministic",
    "regression": "deterministic",
}

# Фазы, которые `--recheck` пересчитывает заново, а не перечитывает сохранённый вердикт.
# Вынесено в константу (а не инлайн-кортеж в main), чтобы согласованность с PHASE_MAP
# держал тест, а не внимательность: пара «список против списка» — ровно тот класс, которым
# разъезжались INGEST_FLOOR_PHASES/PHASE_MAP и judges-registry/PHASE_MAP.
RECHECK_RECOMPUTE_PHASES = frozenset(PHASE_MAP)



def _spec_grammar(root, master=None):
    """Профиль формы мастера (spec_grammar). None — движок недоступен: ведём себя как раньше.

    `master` — файл мастера дельты: по подтверждённой карте у каждого сервиса своя форма."""
    try:
        scripts = skill_paths.script(root, "system-analyst", "check_master_spec").parent
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        import spec_grammar
        if master is not None:
            try:
                import spec_map
                mapped = spec_map.profile_for(root, master)
                if mapped is not None:
                    return mapped
            except Exception:  # noqa: BLE001
                pass
        return spec_grammar.load_profile(root)
    except Exception:  # noqa: BLE001
        return None


def _fail_detail(proc, limit: int = 800) -> str:
    """Причина FAIL детерминированного чекера — В ВИДЕ, ПРИГОДНОМ ДЛЯ ИСПРАВЛЕНИЯ.

    Раньше бралось `(stderr or stdout)[:200]`. Чекеры печатают JSON-отчёт, который начинается
    с абсолютного пути к проверяемому файлу, — и 200 символов уходили целиком на путь. На
    e2e-прогоне `check_sdd_doc` выдал ВОСЕМЬ конкретных ошибок («нет обязательный раздел SDD:
    «модель угроз»», «не найден ни один сценарий Given-When-Then»), а до errors.json доехало:

        check_sdd_doc FAIL: {\n  "status": "fail",\n  "sdd": "/private/tmp/.../ORD-101/

    Ни одной причины. А ведь именно errors.json скармливается субагенту на ре-итерации — то
    есть цикл исправления кормили пустышкой, и «почини» означало «угадай, что не так».

    Теперь: если чекер отдал JSON — вытаскиваем `errors` (и `warnings` как хвост), иначе
    обрезаем сырой вывод, но по более разумному лимиту."""
    raw = (getattr(proc, "stdout", "") or "").strip()
    err = (getattr(proc, "stderr", "") or "").strip()
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        data = None
    if isinstance(data, dict):
        parts = [str(e) for e in (data.get("errors") or [])]
        if not parts:
            parts = [str(w) for w in (data.get("warnings") or [])]
        if parts:
            joined = "; ".join(parts)
            return joined[:limit]
        if data.get("status"):
            return f"status={data['status']}"
    detail = err or raw or f"exit code {getattr(proc, 'returncode', '?')}"
    return detail[:limit]


def main():
    parser = argparse.ArgumentParser(
        description="Run judge checks for a feature-pipeline phase",
    )
    parser.add_argument("phase", choices=list(PHASE_MAP.keys()),
                        help="Фаза для проверки")
    parser.add_argument("slug", help="Slug фичи (или Jira-ключ)")
    parser.add_argument("--project-root", default=".",
                        help="Корень проекта (по умолчанию cwd)")
    parser.add_argument("--skill", default=None,
                        help="Имя скилла для резолвинга ground/statements/<skill>/")
    parser.add_argument("--refresh-coverage", action="store_true", help="Полный прогон Gradle-модулей перед coverage")
    parser.add_argument("--step-id", help="Шаг 04-test-<taskId> для red или 04-build-<taskId> для build/reuse")
    parser.add_argument("--feature-docs", default=None,
                        help="Путь к docs/feature-pipeline (по умолчанию <project-root>/docs/feature-pipeline)")
    parser.add_argument("--brd", default=None,
                        help="Явный путь к документу БТ для фазы brd (standalone-проверка, "
                             "напр. docs/feature-pipeline/<slug>/brd.md). Относительный путь — от --project-root.")
    parser.add_argument("--diff-base", default="HEAD",
                        help="База git diff для фазы reuse (по умолчанию HEAD).")
    parser.add_argument("--reuse-scan", default=None,
                        help="Путь к scan/reuse.json (каталог зависимостей) для фазы reuse "
                             "(по умолчанию ground/inventory/scan/reuse.json).")
    parser.add_argument("--recheck", action="store_true",
                        help="Перепроверить существующий вердикт (exit 1 если нет или failed)")
    parser.add_argument("--from-output", default=None,
                        help="Файл с JSON-вердиктом субагента (или '-' для stdin) — "
                             "сохранить как judges/<phase>-judge.json. Для pass-through "
                             "судей (build), которые считает не run_judge, а субагент.")
    parser.add_argument("--out", default=None,
                        help="Куда писать вердикт (по умолчанию ground/statements/.../judges/)")

    args = parser.parse_args()

    # Инициализируем пути
    project_root = Path(args.project_root).resolve()
    args.skill = _resolve_skill_ns(project_root, args.skill)
    _set_paths(project_root, skill=args.skill)

    global JUDGE_STEP_ID, REFRESH_COVERAGE
    REFRESH_COVERAGE = args.refresh_coverage
    if REFRESH_COVERAGE and args.phase != "coverage":
        parser.error("--refresh-coverage поддерживается для coverage")
    JUDGE_STEP_ID = None
    if f"{args.phase}-judge" in FE.SCOPED_JUDGES:
        manifest_path = FE.state_dir(project_root, args.skill, args.slug) / "manifest.json"
        if manifest_path.exists():
            manifest = _load_json(manifest_path)
            if manifest is None:
                parser.error(f"Не читается {manifest_path}")
            prefix = "04-test-" if args.phase == "red" else "04-build-"
            candidates = [s["id"] for s in manifest.get("steps", [])
                          if str(s.get("id", "")).startswith(prefix)]
            if not args.step_id and len(candidates) == 1:
                args.step_id = candidates[0]
            if candidates and args.step_id not in candidates:
                parser.error(f"Укажите --step-id одного из шагов: {', '.join(candidates)}")
            if args.step_id and args.step_id not in candidates:
                parser.error(f"Шаг {args.step_id} не найден в манифесте")
            JUDGE_STEP_ID = args.step_id
        elif args.step_id:
            parser.error("--step-id требует манифест фичи")
    elif args.step_id:
        parser.error("--step-id поддерживается для red, build и reuse")

    # docs-пути уже резолвлены в _set_paths по docs-конфигу; CLI-флаги переопределяют точечно
    if args.feature_docs:
        global FEATURE_DOCS_DIR
        FEATURE_DOCS_DIR = Path(args.feature_docs).resolve()

    if args.brd:
        global BRD_OVERRIDE
        BRD_OVERRIDE = Path(args.brd)

    global DIFF_BASE, REUSE_SCAN_OVERRIDE
    DIFF_BASE = args.diff_base
    if args.reuse_scan:
        REUSE_SCAN_OVERRIDE = Path(args.reuse_scan)

    feature_dir = _find_feature_dir(args.slug)
    if not feature_dir:
        print(f"WARN: Папка фичи не найдена в {FEATURE_DOCS_DIR}", file=sys.stderr)
        print(f"WARN: slug={args.slug}, ищу в {FEATURE_DOCS_DIR}", file=sys.stderr)
        # Продолжаем — некоторые проверки могут работать без папки фичи

    # --from-output: ingest вердикта субагента (pass-through судья build).
    # run_judge сам их не считает — он только сохраняет валидированный вердикт в judges/,
    # чтобы update.py смог закрыть шаг, а --recheck — подтвердить.
    if args.from_output:
        judge_name = f"{args.phase}-judge"
        try:
            raw = sys.stdin.read() if args.from_output == "-" else Path(args.from_output).read_text(encoding="utf-8")
            subagent = json.loads(raw)
        except (OSError, json.JSONDecodeError) as e:
            print(f"ERROR: не удалось прочитать --from-output: {e}", file=sys.stderr)
            sys.exit(2)
        ok, verr = validate_verdict(subagent)
        if not ok:
            print("ERROR: вердикт субагента не прошёл валидацию схемы judge-verdict@1 "
                  "(fail-closed). Верни валидный JSON: обязателен boolean 'passed', "
                  "'checks' — массив {name,status∈PASS/FAIL/WARN/SKIP}, "
                  "'blocking_issues'/'warnings' — массивы.", file=sys.stderr)
            for e in verr:
                print(f"  - {e}", file=sys.stderr)
            sys.exit(1)
        if JUDGE_STEP_ID:
            identity = {"step_id": JUDGE_STEP_ID, "feature_slug": args.slug, "judge": judge_name}
            mismatches = [f"{field}={value!r} (получено {subagent.get(field)!r})"
                          for field, value in identity.items() if subagent.get(field) != value]
            if mismatches:
                print("ERROR: вердикт должен содержать " + ", ".join(mismatches)
                      + ". Запроси вердикт у нужного судьи для этого шага.", file=sys.stderr)
                sys.exit(1)
        verdict = _make_verdict(
            judge_name, args.slug, bool(subagent.get("passed")),
            subagent.get("checks", []),
            subagent.get("blocking_issues", []),
            subagent.get("warnings", []),
            subagent.get("summary", f"{judge_name}: вердикт принят от субагента"),
        )
        # Сохраняем LLM-вердикт ДО пересчёта пола: гибридный check_build
        # читает сохранённый вердикт с диска и мержит его с полом сам.
        out_path = _save_verdict(args.slug, judge_name, verdict, layer="llm")
        # Детерминированный пол на ингесте (INGEST_FLOOR_PHASES): LLM-вердикт сам по себе
        # шаг не закрывает — пересчитываем детерминированный слой.
        if args.phase in INGEST_FLOOR_PHASES:
            try:
                det = PHASE_MAP[args.phase](args.slug, feature_dir)
            except Exception as e:
                print(f"ERROR: детерминированный слой {args.phase} упал при ингесте: {e}",
                      file=sys.stderr)
                sys.exit(2)
            # "merges_saved" — гибрид: check_* сам прочитал сохранённый LLM-вердикт и
            # применил к нему пол, его результат уже финальный.
            # "deterministic" — своего LLM-слоя у судьи нет, check_* про вердикт субагента
            # не знает; решает он один. В обоих случаях финалом становится det.
            verdict = det
            out_path = _save_verdict(args.slug, judge_name, verdict)
        if verdict["passed"]:
            _clear_errors(args.slug)
        elif verdict.get("blocking_issues"):
            _save_errors(args.slug, judge_name, verdict["blocking_issues"])
        print(f"{'✅' if verdict['passed'] else '❌'} {judge_name} (ingest): {verdict['verdict']}")
        print(f"  Verdict saved: {out_path}")
        for issue in verdict.get("blocking_issues", []):
            print(f"  BLOCKING: {issue}")
        if args.phase == "eval":
            for warning in verdict.get("warnings", []):
                print(f"  WARN: {warning}")
        # Лимит ре-итераций форсится и здесь. Ингест был единственной веткой run_judge, которая
        # НИКОГДА не отдавала exit 3, хотя SKILL.md §0.6 обещает «run_judge сам это форсит»:
        # оркестратор, гоняющий судью через --from-output, крутил ре-итерации без тормоза.
        if not verdict["passed"] and _maybe_escalate(args.slug, judge_name, project_root):
            sys.exit(3)
        sys.exit(0 if verdict["passed"] else 1)

    # --recheck: перепроверяем реально (для eval/spec/red с детерминированными проверками)
    if args.recheck:
        # Для детерминированных и гибридных фаз — полная проверка заново (не кэш).
        # build — гибрид: check_build загружает сохранённый LLM-вердикт и применяет
        # детерминированный пол (stubs), поэтому recheck обязан его пересчитывать.
        # design и sdd раньше сюда не попадали и уходили в ветку «просто перечитать
        # сохранённый вердикт» — то есть `--recheck` после ингеста возвращал тот же самый
        # вердикт субагента, не запуская check_design/check_sdd_doc. Детерминированный слой
        # у них есть, значит recheck обязан его пересчитывать, как у всех остальных.
        if args.phase in RECHECK_RECOMPUTE_PHASES:
            try:
                verdict = PHASE_MAP[args.phase](args.slug, feature_dir)
            except Exception as e:
                print(f"ERROR: Ошибка при перепроверке {args.phase}: {e}", file=sys.stderr)
                sys.exit(2)

            # Сохраняем обновлённый вердикт
            out_path = _save_verdict(args.slug, f"{args.phase}-judge", verdict)

            # Perpetual error store: FAIL → сохранить, PASS → очистить
            awaiting = _awaiting_analyst(verdict)
            if verdict["passed"]:
                _clear_errors(args.slug)
            else:
                blocking = verdict.get("blocking_issues", [])
                if blocking and not awaiting:
                    errors_path = _save_errors(args.slug, f"{args.phase}-judge", blocking)
                    print(f"  Errors saved: {errors_path}")
                    print(f"  Accumulated: {len(_load_json(errors_path).get('accumulated_errors', []))}")

            status_emoji = "✅" if verdict["passed"] else "❌"
            print(f"{status_emoji} {args.phase}-judge (recheck): {verdict['verdict']}")
            print(f"  Summary: {verdict['summary']}")
            for issue in verdict.get("blocking_issues", []):
                print(f"  BLOCKING: {issue}")
            if args.phase == "eval":
                for warning in verdict.get("warnings", []):
                    print(f"  WARN: {warning}")
            if awaiting:
                _print_awaiting_analyst(awaiting, project_root)
            elif not verdict["passed"] and _maybe_escalate(args.slug, f"{args.phase}-judge",
                                                           project_root):
                sys.exit(3)
            sys.exit(0 if verdict["passed"] else 1)

        # Для остальных фаз — проверяем, что вердикт уже есть и passed=true
        verdict = FE.judge(PROJECT_ROOT, SKILL_NAME, args.slug, f"{args.phase}-judge",
                           step_id=JUDGE_STEP_ID)
        if not verdict:
            print(f"FAIL: Вердикт {args.phase}-judge не найден в "
                  f"{FE.events_path(PROJECT_ROOT, SKILL_NAME, args.slug)}", file=sys.stderr)
            sys.exit(1)
        if not verdict.get("passed", False):
            print(f"FAIL: Вердикт не пройден ({verdict.get('summary', '')})", file=sys.stderr)
            for issue in verdict.get("blocking_issues", []):
                print(f"  BLOCKING: {issue}", file=sys.stderr)
            sys.exit(1)
        print(f"PASS: Вердикт {args.phase}-judge подтверждён")
        sys.exit(0)

    # Запускаем проверку
    check_fn = PHASE_MAP[args.phase]
    try:
        verdict = check_fn(args.slug, feature_dir)
    except Exception as e:
        print(f"ERROR: Ошибка при проверке {args.phase}: {e}", file=sys.stderr)
        sys.exit(2)

    # Сохраняем вердикт
    out_path = args.out
    if not out_path:
        out_path = _save_verdict(args.slug, f"{args.phase}-judge", verdict)
    else:
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(verdict, f, indent=2, ensure_ascii=False)
            f.write("\n")

    # Выводим результат
    status_emoji = "✅" if verdict["passed"] else "❌"
    print(f"{status_emoji} {args.phase}-judge: {verdict['verdict']}")
    print(f"  Summary: {verdict['summary']}")
    print(f"  Verdict saved: {out_path}")

    # Perpetual error store: FAIL → сохранить, PASS → очистить
    judge_name = f"{args.phase}-judge"
    awaiting = _awaiting_analyst(verdict)
    if verdict["passed"]:
        _clear_errors(args.slug)
    else:
        blocking = verdict.get("blocking_issues", [])
        if blocking and not awaiting:
            errors_path = _save_errors(args.slug, judge_name, blocking)
            print(f"  Errors saved: {errors_path}")
            print(f"  Accumulated: {len(_load_json(errors_path).get('accumulated_errors', []))}")

    for issue in verdict.get("blocking_issues", []):
        print(f"  BLOCKING: {issue}")
    for warn in verdict.get("warnings", []):
        print(f"  WARN: {warn}")
    for check in verdict.get("checks", []):
        if check["status"] != "PASS":
            print(f"  [{check['status']}] {check['name']}: {check['detail']}")

    # Подсказка: как снимается заблокированный гейт (последнее средство). Снятие — R4-класс:
    # gate-guard пропустит override_judge ТОЛЬКО при approval-маркере, который фиксируется
    # после ЯВНОГО согласия пользователя (раньше тут печаталась готовая команда без
    # approval-шага — модель снимала гейт молча).
    if awaiting:
        _print_awaiting_analyst(awaiting, project_root)
    elif not verdict["passed"] and verdict.get("blocking_issues"):
        _ps = Path(__file__).resolve().parents[2] / "pipeline-state" / "scripts"
        _ovr = _ps / "override_judge.py"
        _RECORD_APPROVAL_SCRIPT = _ps / "record_approval.py"
        print()
        print("  ℹ️  Снять гейт можно ТОЛЬКО после явного «да» пользователя (R4, последнее средство):")
        print("     1) останови работу, покажи пользователю blocking issues и спроси;")
        print(f"     2) после «да» зафиксируй согласие СКРИПТОМ (рукописный маркер не считается: "
              f"прямая запись в approvals/ заблокирована state-write-guard, а гейт требует "
              f"провенанс record_approval):\n"
              f"        python3 {_RECORD_APPROVAL_SCRIPT} --key gate-override-{judge_name} "
              f"--approved-by user --reason \"<кто/почему>\";")
        print(f"     3) python3 {_ovr} --judge {judge_name} "
              f"--feature {args.slug} --step-id <step-id> --reason \"<обоснование>\"")

    if not verdict["passed"] and not awaiting and _maybe_escalate(args.slug, judge_name,
                                                                 project_root):
        sys.exit(3)
    sys.exit(0 if verdict["passed"] else 1)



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
