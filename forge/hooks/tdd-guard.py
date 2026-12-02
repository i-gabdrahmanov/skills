#!/usr/bin/env python3
"""tdd-guard.py — PreToolUse TDD-gate: блокирует запись в src/main, пока нет RED-теста.

PDLC v3.5. Принцип deny-first: код в src/main/ не пишется, пока для задачи
не создан тест со статусом RED (pending). На src/test/ ограничений нет.

Дополнительно:
  • @DataJpaTest / @SpringBootTest блокируются при
    quality.block_jpa_test=true (по умолчанию true), кроме случаев когда
    test_layer=mixed (escape-hatch).
  • Интеграционные тесты (с @SpringBootTest / @EmbeddedKafka) исключаются
    из TDD-цикла: если все написанные тесты интеграционные — RED не требуется.
    Управляется quality.tdd_integration_skip=true (по умолчанию true).

Матчеры: (Write|Edit|WriteFile|NotebookEdit). Блок: exit 2 + stderr.
fail-open: если manifest не найден или tdd выключен — пропускает.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

# Импорт форж-модулей — fail-CLOSED. Крэш на импорте отдаёт exit 1, а блокировка —
# exit 2; рантайм читает exit 1 как «хук не возражает» и ВЫПОЛНЯЕТ вызов. Так уже молча
# выключался весь enforcement (PEP 604 без future-импорта в _project.py под python 3.9 —
# на КАЖДОМ tool-call, без единой строки пользователю). Несобранный бандл обязан быть
# громким отказом, а не тишиной. Инвариант «пол интерпретатора» держит test_python_floor.py.
try:
    import risk_ladder as R
    import _shell_targets as ST
    import _branches as BR
except Exception as _e:  # pragma: no cover — сломанный бандл/интерпретатор
    # Форточка на команды ВОССТАНОВЛЕНИЯ: сплошной deny запирал и починку бандла
    # (баннер советовал `bash .gigacode/deploy-local.sh`, а матчер ^Bash$ её же и резал).
    # _failclosed — stdlib-only; если не грузится и он, поведение прежнее (exit 2).
    try:
        from _failclosed import bundle_denied
    except Exception:
        print(f"[tdd-guard] DENY: бандл forge не грузится ({_e}). Проверь интерпретатор в "
              f"hooks/hooks.json установки forge (нужен python 3.9+ с рабочим expat), затем "
              f"перезапусти: bash .gigacode/extensions/<forge|forge-ui>/deploy-local.sh", file=sys.stderr)
        sys.exit(2)
    sys.exit(bundle_denied("tdd-guard", _e))

# Соглашения об id шагов — ЕДИНЫЙ источник pipeline_phases (co-located). best-effort импорт +
# inline-fallback (пинится test_phase_consistency), чтобы per-task TDD не отвалился молча.
_BUILD_STEP_PREFIX = "04-build-"
_TEST_STEP_PREFIX = "04-test-"
_pp = None            # предикат test-exemption (task_is_test_exempt) — None если импорт не удался
_skill_paths = None   # резолвер task-plan активной фичи — None если импорт не удался
try:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "feature-pipeline" / "scripts"))
    import pipeline_phases as _pp
    _build_task_id = _pp.build_task_id
    _BUILD_STEP_PREFIX = _pp.BUILD_STEP_PREFIX
    _TEST_STEP_PREFIX = _pp.TEST_STEP_PREFIX
    try:
        import skill_paths as _skill_paths
    except Exception:
        _skill_paths = None
except Exception:
    def _build_task_id(step_id):
        if isinstance(step_id, str) and step_id.startswith(_BUILD_STEP_PREFIX):
            return step_id[len(_BUILD_STEP_PREFIX):] or None
        return None


# Аннотации, которые делают тест "интеграционным" (непригодным для TDD RED)
INTEGRATION_ANNOTATIONS = [
    r"@SpringBootTest",
    r"@EmbeddedKafka",
    r"@Testcontainers",
    r"@DataJpaTest",
    r"@DataMongoTest",
    r"@JdbcTest",
]


def _block(reason: str) -> int:
    print(f"[tdd-guard] DENY: {reason}", file=sys.stderr)
    return 2


def _is_integration_test(content: str) -> bool:
    """Проверить, содержит ли контент интеграционные аннотации."""
    if not content:
        return False
    for pat in INTEGRATION_ANNOTATIONS:
        if re.search(pat, content):
            return True
    return False


def _scan_test_directory(test_dir: Path) -> dict:
    """Сканировать src/test/ на наличие unit и integration тестов.

    Возвращает:
        {"unit_count": N, "integration_count": M, "has_unit": bool, "has_integration": bool}
    """
    result = {"unit_count": 0, "integration_count": 0, "has_unit": False, "has_integration": False}
    if not test_dir.is_dir():
        return result

    java_files = list(test_dir.rglob("*.java"))
    for jf in java_files:
        try:
            content = jf.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        if _is_integration_test(content):
            result["integration_count"] += 1
        else:
            result["unit_count"] += 1

    result["has_unit"] = result["unit_count"] > 0
    result["has_integration"] = result["integration_count"] > 0
    return result


# ── test-exemption: RED не требуется для не-код/освобождённых задач (единый предикат) ──
# Хук независимо (defense-in-depth) вычисляет освобождение по task-plan активной фичи +
# quality.no_test_layers, а не полагается на «оркестратор не завёл 04-test». Не смог найти/
# распарсить план — fail-closed (RED требуется, как раньше).
def _load_active_task_plan(root: Path):
    """task-plan.json активной фичи (best-effort). None при недоступности резолвера/плана."""
    if _skill_paths is None:
        return None
    try:
        mp = R.active_manifest(root)
        if not mp:
            return None
        slug = mp.parent.name
        fdir = _skill_paths.feature_docs_dir(root)
        candidates = [fdir / slug / "task-plan.json"]
        if fdir.is_dir():  # фолбэк: каталог, содержащий slug в имени (как _find_feature_dir)
            for d in fdir.iterdir():
                if d.is_dir() and slug in d.name:
                    candidates.append(d / "task-plan.json")
        for c in candidates:
            if c.exists():
                return json.loads(c.read_text(encoding="utf-8"))
    except Exception:
        return None
    return None


def _task_of_target(plan, target: str) -> str | None:
    """Задача task-plan, которой принадлежит файл. ЕДИНЫЙ предикат — pipeline_phases
    (best-effort импорт + inline-фолбэк, как у остальных соглашений)."""
    if _pp is not None and hasattr(_pp, "task_of_artifact"):
        return _pp.task_of_artifact(plan, target)
    if not plan:
        return None
    t = target.replace("\\", "/")
    by_name: list[str] = []
    for task in plan.get("tasks", []) or []:
        tid = task.get("id")
        if not tid:
            continue
        for a in task.get("artifacts", []) or []:
            a_norm = str(a).replace("\\", "/").lstrip("./")
            if a_norm and t.endswith(a_norm):
                return tid
            if a_norm and a_norm.rsplit("/", 1)[-1] == t.rsplit("/", 1)[-1]:
                by_name.append(tid)
    return by_name[0] if len(set(by_name)) == 1 else None


def _task_exempt(plan, task_id: str, cfg: dict) -> bool:
    """Освобождена ли КОНКРЕТНАЯ задача task_id от RED (по единому предикату)."""
    if not plan or _pp is None:
        return False
    for t in plan.get("tasks", []):
        if t.get("id") == task_id:
            return _pp.task_is_test_exempt(t, cfg)
    return False


def _all_tasks_exempt(plan, cfg: dict) -> bool:
    """Нет ни одной задачи, пишущей код и не освобождённой (для плоской fix-ветки).
    ЕДИНЫЙ предикат — pipeline_phases.all_tasks_test_exempt (его же зовёт update.py, разрешая
    легальный `skipped` для RED-шага); inline-фолбэк — для повреждённого бандла."""
    if not plan or _pp is None:
        return False
    if hasattr(_pp, "all_tasks_test_exempt"):
        return _pp.all_tasks_test_exempt(plan, cfg)
    tasks = plan.get("tasks", [])
    if not tasks:
        return False
    return not any(_pp.task_touches_code(t) and not _pp.task_is_test_exempt(t, cfg) for t in tasks)


def main() -> int:
    raw = sys.stdin.read()
    try:
        data = json.loads(raw) if raw.strip() else {}
    except (json.JSONDecodeError, ValueError):
        return 0  # не-JSON stdin — fail-open, не роняем инструмент
    if not isinstance(data, dict):
        return 0

    cwd = data.get("cwd", "")
    # git-toplevel, как у соседей по цепочке (gate/sod/inline): при cwd=подкаталог
    # сырой Path(cwd) не находил ground/ и единственный форсер TDD молча fail-open'ил
    root = Path(R.project_root(cwd))
    tool_name = data.get("tool_name", "")
    tool_input = data.get("tool_input") or {}

    # Shell-запись в src/main — та же запись. Хук смотрел только на Write/Edit, и на фазе RED
    # `cat > src/main/java/Foo.java <<EOF` проходил все хуки: отказ write_file модель обходила
    # одной shell-командой (боевой прогон v0.4.6, L-17b). Каждую цель записи судим как Write;
    # содержимого у неё нет — проверки по аннотациям к ней не применяются.
    if tool_name in ("Bash", "run_shell_command"):
        writes = [(t, "") for t in ST.write_targets(str(tool_input.get("command") or ""), cwd)
                  if "src/" in t.replace("\\", "/")]
        if not writes:
            return 0
    else:
        writes = [(R._target_path(tool_name, tool_input),
                   tool_input.get("content") or tool_input.get("new_string") or "")]

    # Загружаем конфиг качества.
    # B3 fix: используем канонический v2-reader с dual-read fallback (policy.json → pipeline.json).
    # R.pipeline_cfg(root) читает ТОЛЬКО legacy pipeline.json → на v2-only проектах
    # (где есть только policy.json) возвращает {} и quality.{test_layer,block_jpa_test,tdd,tdd_integration_skip}
    # не работают. cfg также передаётся в _task_exempt / _all_tasks_exempt ниже — load_project_config
    # даёт ту же структуру dict, поэтому сигнатуры помощников не меняются.
    from _config_loader import load_project_config
    cfg = load_project_config(root)
    quality_cfg = cfg.get("quality") or {}

    if len(writes) == 1 and "src/main/java/" in str(writes[0][0]).replace("\\", "/"):
        from _tdd_stub import allows
        if allows(root, cwd, tool_name, tool_input):
            return 0
    for target, content in writes:
        rc = _check_write(root, cfg, quality_cfg, target, content)
        if rc:
            return rc
    return 0


def _check_write(root: Path, cfg: dict, quality_cfg: dict, target, content: str) -> int:
    """Решение по одной цели записи: 0 — пропустить, 2 — блок (сообщение уже в stderr)."""
    target_str = str(target).replace("\\", "/")

    # ── Гейт @DataJpaTest/@SpringBootTest — ТОЛЬКО для тестовых исходников ──
    # Проверка стояла до фильтра пути и срабатывала на любой файл, где аннотация просто
    # УПОМЯНУТА: `docs/tech-design.md` с фразой «@SpringBootTest поднимает контекст»
    # блокировался наравне с настоящим интеграционным тестом (tasks/011).
    if "src/test/" in target_str:
        test_layer = quality_cfg.get("test_layer", "unit")
        block_jpa = quality_cfg.get("block_jpa_test", True)
        has_jpa_annotation = re.search(r"@(DataJpaTest|SpringBootTest)", content)
        if has_jpa_annotation and block_jpa and test_layer != "mixed":
            return _block(
                "test_layer=service-unit + @DataJpaTest/@SpringBootTest запрещены "
                "(падают initializationError). Разреши командой config.py: "
                "config.py --project <root> set quality.block_jpa_test false "
                "(или quality.test_layer mixed) — прямая правка policy.json/pipeline.json "
                "заблокирована state-write-guard."
            )

    # ── src/test — разрешено (но проверяем TDD-цикл при интеграционных тестах) ──
    if "src/test/" in target_str:
        # Если пишем тест с интеграционными аннотациями — логируем предупреждение,
        # но не блокируем (тесты можно писать даже без TDD)
        if _is_integration_test(content):
            tdd_int_skip = quality_cfg.get("tdd_integration_skip", True)
            if tdd_int_skip:
                print("[tdd-guard] INFO: Интеграционный тест — TDD-цикл для него пропускается.",
                      file=sys.stderr)
        return 0

    # Только src/main/java — код под TDD. Ресурсы (src/main/resources: liquibase changeset,
    # application.yml, шаблоны) unit-тестами не покрываются → RED для них бессмыслен, не блокируем.
    # Матчим и относительный путь (рантайм Qwen может отдать relative).
    if "src/main/java/" not in target_str:
        return 0

    # TDD выключен — пропускаем
    tdd_enabled = quality_cfg.get("tdd", True)
    if not tdd_enabled:
        return 0

    tdd_int_skip = quality_cfg.get("tdd_integration_skip", True)

    # ── Эвристика: если ВСЕ существующие тесты интеграционные — TDD не обязателен ──
    if tdd_int_skip:
        # Определяем модуль цели
        # target = service/pprbulservice/src/main/java/...
        # ищем соответствующий src/test/
        parts = target_str.split("/")
        test_dir = None
        for i, part in enumerate(parts):
            if part == "src" and i + 1 < len(parts) and parts[i + 1] == "main":
                # Заменяем src/main на src/test
                test_parts = parts[:i] + ["src", "test"] + parts[i + 2:]
                # Убираем имя файла, оставляем директорию
                candidate = root / "/".join(test_parts)
                # Находим src/test/java/<package_path>
                test_dir = candidate.parent if candidate.suffix == ".java" else candidate
                while test_dir and "src" in test_dir.parts:
                    if (test_dir / "java").is_dir():
                        test_dir = test_dir / "java"
                        break
                    test_dir = test_dir.parent
                break

        if test_dir and test_dir.is_dir():
            scan = _scan_test_directory(test_dir)
            # Если есть unit-тесты — TDD-цикл активен, нужен RED
            # Если только интеграционные — пропускаем
            if scan["has_integration"] and not scan["has_unit"]:
                print(f"[tdd-guard] INFO: В {test_dir} найдены только интеграционные тесты "
                      f"({scan['integration_count']} шт.) — TDD пропущен.", file=sys.stderr)
                return 0

    # ── Проверка RED-теста в manifest ──
    steps = R.manifest_status(root)

    # Плоские ветки forge с RED-шагом (fix: forgefix) — один RED-шаг на прогон, из реестра.
    # Есть в манифесте → это её прогон; блок src/main, пока RED-шаг не completed.
    # (Full-манифест его не содержит → пропуск ниже, к per-task логике 04-build-<id>.)
    # Tech-ветка RED-шага не имеет: её запись держит tech-guard (снимок «до» + скоуп).
    for flat_red in BR.red_steps():
        status = steps.get(flat_red)
        if status is None:
            continue
        if status != "completed":
            # test-exempt: все задачи не требуют RED (миграция/data-holder/no_test) — не блокируем
            if _all_tasks_exempt(_load_active_task_plan(root), cfg):
                print(f"[tdd-guard] INFO: задача(и) прогона test-exempt (no_test_layers/no_test) — "
                      f"RED ({flat_red}) пропущен.", file=sys.stderr)
                return 0
            return _block(
                f"RED-шаг {flat_red} не завершён (status={status}). "
                f"Сначала падающий тест (src/test/), затем код (src/main/)."
            )
        return 0

    # Full-ветка (feature-pipeline): какую задачу строим? Сначала единый резолвер фазы
    # (in_progress на живых прогонах не проставляется), затем — владелец файла по task-plan,
    # и лишь потом консервативный фолбэк ниже.
    active_task = None
    if hasattr(R, "current_step_id"):
        active_task = _build_task_id(R.current_step_id(root) or "")
    if not active_task:
        for sid, st in steps.items():
            tid = _build_task_id(sid)
            if tid and st == "in_progress":
                active_task = tid
                break
    plan_for_target = None
    if not active_task:
        plan_for_target = _load_active_task_plan(root)
        active_task = _task_of_target(plan_for_target, target_str)

    if active_task:
        # test-exempt задача (no_test / все слои в quality.no_test_layers) — RED не требуется,
        # даже если оркестратор не завёл 04-test-<id>. Хук считает освобождение сам (тем же
        # предикатом, что check_tests_red) — не полагаемся на отсутствие шага.
        if _task_exempt(plan_for_target or _load_active_task_plan(root), active_task, cfg):
            print(f"[tdd-guard] INFO: задача {active_task} test-exempt (no_test_layers/no_test) — RED пропущен.",
                  file=sys.stderr)
            return 0
        # Привязка к КОНКРЕТНОЙ задаче: блок только если её собственный RED-тест не закрыт.
        # Раньше блокировал ЛЮБОЙ pending test-шаг → код задачи T2 ложно блокировался pending-тестом T1.
        test_step = f"{_TEST_STEP_PREFIX}{active_task}"
        if steps.get(test_step) != "completed":
            return _block(
                f"RED-тест задачи {active_task} ({test_step}) не завершён "
                f"(status={steps.get(test_step)}). Сначала тест (src/test/), потом код (src/main/)."
            )
        return 0

    # Владельца файла определить не удалось — консервативный fail-closed: любой pending
    # test-шаг блокирует код. Сообщение объясняет, чем снять неоднозначность, иначе на
    # мульти-задачной фиче блок выглядит необъяснимым.
    has_red = any(
        s == "pending" and ("test" in step_id.lower() or "tdd" in step_id.lower())
        for step_id, s in steps.items()
    )
    if has_red:
        return _block(
            "RED-тест для задачи ещё не завершён. Напиши сначала тест (src/test/), потом код "
            "(src/main/).\n  Если RED этой задачи уже закрыт, а блокирует чужой pending-шаг — "
            "укажи файл в `artifacts` её задачи в task-plan.json: по нему хук привязывает "
            "правку к задаче и смотрит ТОЛЬКО её RED-шаг."
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
