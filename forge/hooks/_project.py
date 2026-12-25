#!/usr/bin/env python3
"""
_project.py — Единый resolver для всех хуков (ПРОЕКТНАЯ модель).

База кода — каталог, где физически лежат hooks/ и skills/ ЭТОГО проекта, выводится из
расположения самого хук-файла. НИКАКОЙ зависимости от ~/.gigacode: всё живёт в проекте
и управляется git. В развёрнутом проекте база = <project>/.gigacode; в source-репо — корень.

project_root (для ДАННЫХ: ground/, docs/) ищется отдельно по live-файлам
(.git, build.gradle, pipeline.json).

Usage:
    from _project import gigacode_dir, skills_dir, find_project_root
"""
# PEP 604 (`X | None`) в аннотациях этого модуля вычисляется лениво только с этим импортом.
# Без него на Python 3.9 модуль падает TypeError ещё на import — а его тянут risk_ladder и
# forge_events, то есть ВСЕ блокирующие хуки. Крэш на импорте = exit 1, а блок = exit 2:
# рантайм пропускает вызов, и весь enforcement молча выключается. Держать первым импортом.
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

try:
    import fcntl  # POSIX
except ImportError:  # Windows
    fcntl = None
    import errno
    import msvcrt
    import time


def gigacode_dir() -> Path:
    """База кода: каталог с hooks/ и skills/ этого проекта.

    Хук-файл лежит в <base>/hooks/_project.py → база = parents[1].
    Развёрнутый проект: <project>/.gigacode. Source-репо: корень репо.
    """
    return Path(__file__).resolve().parents[1]


# Обратная совместимость: имя сохранено, но теперь это ПРОЕКТНАЯ база (не ~/.gigacode).
def gigacode_home() -> Path:
    return gigacode_dir()


def install_rel() -> str:
    """Каталог установки forge от корня проекта — для подсказок модели и человеку.

    Extension: `.gigacode/extensions/<forge|forge-ui>` (база — этот каталог); старая раскладка и
    source-репо — `.gigacode` (тексты подсказок остаются прежними)."""
    base = gigacode_dir()
    if base.parent.name == "extensions" and base.parent.parent.name == ".gigacode":
        return f".gigacode/extensions/{base.name}"
    return ".gigacode"


def skills_dir() -> Path:
    """Путь к скиллам: <project>/.gigacode/skills/<skill>/scripts/..."""
    return gigacode_dir() / "skills"


def hooks_dir() -> Path:
    """Путь к хукам: <project>/.gigacode/hooks/"""
    return gigacode_dir() / "hooks"


def resolve_skill_path(skill_name: str, *subpaths: str) -> Path:
    """Резолвит путь к скиллу: <база>/skills/<skill>/<subpaths> (ПРОЕКТНАЯ модель,
    база выводится из расположения хука — не ~/.gigacode).

    Пример: resolve_skill_path("pipeline-state", "scripts", "update.py")
    → <project>/.gigacode/skills/pipeline-state/scripts/update.py
    """
    return skills_dir().joinpath(skill_name, *subpaths)


def resolve_hook_path(hook_name: str) -> Path:
    """Резолвит путь к хуку: <база>/hooks/<hook>.py (проектная база, не ~/.gigacode)."""
    return hooks_dir() / f"{hook_name}.py"


# Критерии корня проекта, СТРОГО по убыванию приоритета. Каждый критерий проверяется по
# ВСЕЙ цепочке предков, и только потом берётся следующий.
#
# Порядок обхода тут — не косметика. Раньше цикл шёл по уровням и проверял все три критерия
# на каждом, то есть уровень побеждал приоритет: в мульти-модульном Gradle-репо путь
# <repo>/module-a/src отдавал <repo>/module-a (там build.gradle) вместо <repo> (там .git),
# и ground/ заводился внутри модуля. Сторона скриптов (skill_paths) build.gradle не смотрела
# вовсе и отдавала <repo> — хуки и скрипты расходились в том, где лежат ДАННЫЕ пайплайна.
#
# Третий критерий — любой из ground/{policy.json, pipeline.json}: новые v2-проекты ходят
# по policy.json, легаси v1 — по pipeline.json. Список маркеров берётся из _config_loader
# (там же, где load_project_config), чтобы определение было одно для всех хуков и скиллов.
from _config_loader import project_root_marker_paths  # noqa: E402


def _is_ground_marker(p) -> bool:
    return any((p / "ground" / m).exists() for m in project_root_marker_paths())


_ROOT_MARKERS = (
    lambda p: (p / ".git").exists(),
    lambda p: (p / "build.gradle").exists() or (p / "settings.gradle").exists()
    or (p / "pom.xml").exists(),
    _is_ground_marker,
)


def find_project_root(cwd: Optional[Path] = None) -> Path:
    """Корень проекта для ДАННЫХ (ground/, docs/): вверх от cwd.

    Критерии по убыванию приоритета: .git → build.gradle/settings.gradle/pom.xml →
    ground/<policy.json|pipeline.json>. Ничего не найдено — сам cwd (legacy fallback).

    Backwards-compat wrapper: delegates the algorithm to
    :func:`_config_loader.find_project_root` (Phase 0 v2 consolidation) and only
    keeps the ``or start`` fallback here, so callers that always assumed a non-None
    ``Path`` keep working. Behaviour identical to the pre-refactor implementation.
    """
    start = Path(cwd) if cwd is not None else Path.cwd()
    # Относительный путь ('.') не имеет предков — резолвим. Абсолютный не трогаем:
    # resolve() разворачивал бы симлинки (macOS /var → /private/var) и менял ответ.
    if not start.is_absolute():
        start = start.resolve()
    from _config_loader import find_project_root as _canonical_find_project_root
    return _canonical_find_project_root(start) or start


# ── Конкурентно-безопасный append ────────────────────────────────────────────
# Общий файловый хелпер. Исходные потребители (log-agent/budget-meter, писавшие
# agents.log/.jsonl, и каталог прогона ground/ai-logs/run-<key>/) удалены; остаётся
# только `append_locked` — его использует file-journal.py и покрывает кросс-платформенный
# тест файл-лока (test_windows_file_lock_fallback).

def git_toplevel(cwd: str = "") -> str:
    """Корень репо: git toplevel от cwd, иначе cwd/pwd."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd or None, capture_output=True, text=True, timeout=3,
        )
        top = out.stdout.strip()
        if out.returncode == 0 and top:
            return top
    except Exception:
        pass
    return cwd or os.getcwd()


@contextmanager
def _file_lock(f):
    if fcntl:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
    else:
        # LK_LOCK делает всего одну попытку в секунду. При одновременном завершении
        # многих агентов часть писателей не успевает даже для коротких записей JSONL.
        f.seek(0)
        deadline = time.monotonic() + 10
        while True:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
    try:
        yield
    finally:
        if fcntl:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        else:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def append_locked(path, text: str) -> None:
    """Конкурентно-безопасный append под flock (POSIX) / msvcrt.locking (Windows).

    Запись идёт под единым замком (несколько писателей в один файл), каталог
    создаётся при необходимости.
    """
    path = str(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f, _file_lock(f):
        f.write(text)
        f.flush()


@contextmanager
def exclusive_lock(path):
    """Эксклюзивный замок на время блока — для read-modify-write общего файла.

    Замок держится на ОТДЕЛЬНОМ файле `path`, а не на самом файле данных: тот заменяется
    атомарно (os.replace), и замок на его старом inode не держал бы ничего. Платформы — как
    у append_locked (flock на POSIX, msvcrt.locking на Windows)."""
    path = str(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a+", encoding="utf-8") as f, _file_lock(f):
        yield


def replace_file(tmp, path) -> None:
    """На Windows даже краткое чтение без FILE_SHARE_DELETE мешает атомарной замене."""
    for attempt in range(11):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 10:
                raise
            time.sleep(0.01 * (attempt + 1))


def locked_json_update(path, mutate) -> dict:
    """Read-modify-write JSON-файла под замком `<path>.lock` (у манифеста — manifest.lock, тот
    же, что держит update.py). mutate(data) правит СВЕЖУЮ копию, прочитанную уже под замком, —
    запись соседа между чтением и записью не теряется. Tmp свой на процесс. → данные.

    mutate вернул False — менять нечего, файл не пишется: лишняя запись двигает mtime, а по нему
    резолвится активный прогон."""
    path = Path(path)
    with exclusive_lock(path.with_suffix(".lock")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if mutate(data) is False:
            return data
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        replace_file(tmp, path)
    return data


# ── Пути control-plane (ground/) — ЕДИНЫЙ резолвер ───────────────────────────
# Раньше каждый писатель и читатель складывал путь руками (`project / "ground" /
# "statements" / skill / feature / ...`) — 60+ мест. Расхождение писателя и читателя тут
# не падает, а молча теряет evidence: гейт не находит маркер и либо блокирует прогон,
# либо (хуже) считает, что проверять нечего. Прецедент — approvals: record_approval писал
# имя через safe_key, а update._approval_marker_valid читал сырой ключ.
#
# Поэтому и имя компонента пути, и сам путь берутся отсюда — обеими сторонами.

GROUND = "ground"


def safe_component(value) -> str:
    """Имя файла/каталога из произвольного id (step_id, ключ approval, компонент git-ref).

    ЕДИНСТВЕННАЯ реализация: писатель и читатель обязаны санитайзить одинаково, иначе
    evidence пишется под одним именем, а ищется под другим. Пустой результат → 'x'
    (иначе получался бы файл вида '.json').
    """
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(value)).strip("-") or "x"


def ground_dir(root: Path) -> Path:
    """<project>/ground — корень control-plane."""
    return Path(root) / GROUND


def statements_dir(root: Path, skill: str) -> Path:
    """ground/statements/<skill>/ — все прогоны скилла."""
    return ground_dir(root) / "statements" / skill


def state_dir(root: Path, skill: str, feature: str) -> Path:
    """ground/statements/<skill>/<feature>/ — состояние одного прогона."""
    return statements_dir(root, skill) / feature


def archived_dir(root: Path, skill: str) -> Path:
    """ground/statements/<skill>/archived/ — прогоны, вытесненные --force."""
    return statements_dir(root, skill) / "archived"


def state_archive_dir(root: Path, skill: Optional[str] = None) -> Path:
    """ground/archive/[<skill>/] — стейт ЗАВЕРШЁННЫХ прогонов (archive.py).

    Сиблинг statements/, а не `statements/<skill>/archived/`. Каждый резолвер активной фичи
    обходит именно `ground/statements/*` (risk_ladder.active_manifest, state-recorder,
    active_feature_with_skill, config._has_active_feature) — из сиблинга заархивированный
    прогон выпадает у всех сразу, а не у тех, кто не забыл пропустить папку по имени.
    `archived/` при этом занято другим смыслом: туда `init.py --force` ВЫТЕСНЯЕТ прогон при
    переиспользовании слага, в любом статусе.
    """
    base = ground_dir(root) / "archive"
    return base / skill if skill else base


def manifest_path(root: Path, skill: str, feature: str) -> Path:
    return state_dir(root, skill, feature) / "manifest.json"


PAUSE_MARKER = "paused.json"


def pause_marker_path(root: Path, skill: str, feature: str) -> Path:
    """paused.json — прогон на паузе (пишет и снимает ТОЛЬКО pipeline-state/scripts/pause.py)."""
    return state_dir(root, skill, feature) / PAUSE_MARKER


def run_paused(run_dir: Path) -> bool:
    """Стоит ли прогон в каталоге run_dir на паузе.

    Засчитывается только маркер с провенансом pause.py: пауза снимает с прогона enforcement
    всех хуков, и рукописный paused.json (state-write-guard его и так режет) не должен этого
    добиваться. Нечитаемый маркер — не пауза: прогон остаётся под гейтами (fail-closed)."""
    try:
        data = json.loads((Path(run_dir) / PAUSE_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("produced_by") == "pause"


def step_output_path(root: Path, skill: str, feature: str, step_id: str) -> Path:
    """<step-id>.json — содержательный выход субагента."""
    return state_dir(root, skill, feature) / f"{safe_component(step_id)}.json"


def origins_dir(root: Path, skill: str, feature: str) -> Path:
    """_origins/ — evidence «фазу закрыл реальный SubagentStop» (пишет state-recorder)."""
    return state_dir(root, skill, feature) / "_origins"


def origin_path(root: Path, skill: str, feature: str, step_id: str) -> Path:
    return origins_dir(root, skill, feature) / f"{safe_component(step_id)}.json"


def gates_dir(root: Path, skill: str, feature: str) -> Path:
    """gates/ — evidence «детерминированный гейт шага реально прошёл» (пишет record_gate)."""
    return state_dir(root, skill, feature) / "gates"


def gate_result_path(root: Path, skill: str, feature: str, step_id: str) -> Path:
    return gates_dir(root, skill, feature) / f"{safe_component(step_id)}.json"


def judges_dir(root: Path, skill: str, feature: str) -> Path:
    """judges/ — вердикты судей (пишет run_judge)."""
    return state_dir(root, skill, feature) / "judges"


def judge_path(root: Path, skill: str, feature: str, judge: str) -> Path:
    return judges_dir(root, skill, feature) / f"{safe_component(judge)}.json"


def overrides_dir(root: Path, skill: str, feature: str) -> Path:
    """overrides/ — ручные снятия блокировок (R4, пишет override_judge)."""
    return state_dir(root, skill, feature) / "overrides"


def override_path(root: Path, skill: str, feature: str, name: str) -> Path:
    return overrides_dir(root, skill, feature) / f"{safe_component(name)}.json"


def journal_path(root: Path, skill: str, feature: str) -> Path:
    """journal/files.jsonl — журнал изменённых файлов (пишет file-journal)."""
    return state_dir(root, skill, feature) / "journal" / "files.jsonl"


def approvals_dir(root: Path) -> Path:
    """ground/approvals/ — маркеры человеческого «да» (пишет record_approval).
    Не привязаны к фиче в пути: ключ уже несёт слаг (<doc>-approved-<feature>)."""
    return ground_dir(root) / "approvals"


def approval_path(root: Path, key: str) -> Path:
    return approvals_dir(root) / f"{safe_component(key)}.json"


def active_feature(root: Path, skill: str = "feature-pipeline") -> str:
    """Активная фича ОДНОГО namespace = самый свежий manifest.json в
    ground/statements/<skill>/<feature>/. 'pipeline' (back-compat), если манифестов нет.
    Должна совпадать с pipeline_phases.active_feature (проверяется тестом).

    Внимание: здесь, в отличие от resolve_active_run, фильтра живости НЕТ — только mtime.
    Функция скоупится одним skill и связана пином равенства с pipeline_phases.active_feature,
    поэтому менять предикат надо в обеих или ни в одной. Кросс-namespace читателям (гейты,
    config.py, risk_ladder) нужен resolve_active_run, а не она."""
    base = statements_dir(root, skill)
    if not base.is_dir():
        return "pipeline"
    best, best_mtime = None, -1.0
    for d in base.iterdir():
        if not d.is_dir() or d.name == "archived":
            continue
        mp = d / "manifest.json"
        if not mp.exists():
            continue
        try:
            mtime = mp.stat().st_mtime
        except OSError:
            continue
        if mtime > best_mtime:
            best, best_mtime = d.name, mtime
    return best or "pipeline"


def pipeline_config_path(root: Path) -> Path:
    """ground/pipeline.json — DEPRECATED legacy-файл (read-only fallback).

    Целевая модель: общая конфигурация проекта → ground/policy.json (прогон едет по снимку
    этого файла в своём манифесте, а не по запрету на запись);
    per-feature входы/решения → manifest.json активной фичи. Старый pipeline.json читается
    через dual-read fallback в risk_ladder.config_get, но НЕ пишется (config.py валит запись
    в этот файл, кроме как в резолв под file-key "pipeline" — см. config.py.resolve_file).
    Оставлен для обратной совместимости со старыми проектами и авто-миграции."""
    return ground_dir(root) / "pipeline.json"


def load_pipeline_config(root: Optional[Path] = None) -> dict:
    """DEPRECATED: legacy-ридер pipeline.json. Для нового кода — load_active_policy().

    Возвращает dict или {} (с дефолтами). Никогда не бросает. Используется:
    - config.py: legacy-fallback при чтении inputs.*/decisions.* из манифеста;
    - init.py манифеста: авто-миграция v1→v2 (читает sources.* / pipeline.mode* / autonomy.*);
    - hook'и через risk_ladder.pipeline_cfg() — теперь это dual-read (manifest → policy → legacy).
    """
    root = Path(root) if root else find_project_root()
    cfg_path = pipeline_config_path(root)
    try:
        if cfg_path.exists():
            return json.loads(cfg_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        pass
    return {}


# ── policy.json — общая конфигурация проекта ──────────────────────────────────
# Целевая модель: pipeline.json разделён на два файла с разной семантикой:
#   policy.json — общая конфигурация проекта (build-система, conventions, docs, jira,
#                  quality-пороги, gates, risk-policy). ПИШЕТСЯ и во время прогона: сам
#                  прогон едет по СНИМКУ этого файла (policy_snapshot в манифесте, кладёт
#                  init.py), поэтому правка долетает до следующего прогона, а к текущему
#                  применяется только явным `config.py repin` (R4, по approval).
#                  Прежний запрет «есть манифест → set валится» снят (см. a3820bb): он
#                  блокировал конфиг второго прогона в репозитории, а правку файла мимо
#                  config.py — руками, редактором — не ловил вовсе. Пороги, которыми харнес
#                  меряет СЕБЯ (quality.*/security.*), держит не иммутабельность, а R4:
#                  approval-маркер с провенансом record_approval (config._is_enforcement_switch).
#   manifest.json — per-feature входы (inputs.*) и решения (decisions.*) — мутабельны
#                  в процессе прогона, конкурируют по скиллам (forgefix vs
#                  feature-pipeline), но НЕ друг с другом (отдельный файл на фичу).
#
# Запись в policy.json — через config.py с file-key "policy" (config-helper роутит
# pipeline.* / quality.* / conventions.* / docs.* / jira.* / autonomy.level / gates.*
# в policy.json; sources.* / pipeline.mode* / autonomy.criticality+auto_max_risk —
# в манифест активной фичи; см. config.py.resolve_file).

POLICY_FILENAME = "policy.json"


def policy_path(root: Path) -> Path:
    """ground/policy.json — общая конфигурация проекта (прогон читает её через снимок)."""
    return ground_dir(root) / POLICY_FILENAME


def load_active_policy(root: Optional[Path] = None) -> dict:
    """Читает policy.json; если отсутствует — fallback на pipeline.json (legacy).

    Приоритет:
      1. policy.json (новая модель)
      2. pipeline.json (legacy, для совместимости со старыми проектами)
      3. {} (свежий init, ещё ничего не записано)

    Возвращает dict или {} (с дефолтами). Никогда не бросает. Используется всеми читателями
    общей конфигурации проекта (gate-guard, risk_ladder, update.py, resolve_phases)."""
    root = Path(root) if root else find_project_root()
    p = policy_path(root)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    # Legacy fallback: ещё не мигрировали на policy.json — читаем старый файл.
    return load_pipeline_config(root)


# ── manifest.json — per-feature входы и решения (v2) ────────────────────────────
# С версии 2 manifest хранит три раздельных секции:
#   inputs.*     — per-feature входы (story, spec, spec_anchor, mode). Пишутся ДО прогона.
#   decisions.*  — per-feature решения по ходу (mode_task, criticality, auto_max_risk).
#   context.*    — свободный контекст прогона (deprecated как носитель данных, остаётся
#                  для backward-compat с eval-guard / pipeline_phases fallback).
# Авто-миграция v1→v2 идёт в init.py при первом чтении — копирует legacy-поля
# из pipeline.json в inputs/decisions, ставит version=2 и audit в manifest.migration.

MANIFEST_VERSION = 2


def manifest_for(root: Path, skill: str, feature: str) -> dict:
    """Читает manifest.json конкретной фичи; {} если не существует.

    Авто-миграция v1→v2 НЕ выполняется здесь — её делает init.py / record_gate.py явно,
    потому что миграция требует записи (audit) и решения о том, чей legacy-стейт брать."""
    root = Path(root) if root else find_project_root()
    mp = manifest_path(root, skill, feature)
    if not mp.exists():
        return {}
    try:
        return json.loads(mp.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def iter_runs(root: Path, skill: Optional[str] = None, include_paused: bool = False) -> list:
    """[(mtime, skill, feature, manifest_path)] прогонов ground/statements/<skill>/<feature>/,
    новые первыми. `archived/` пропускается: туда init.py --force ВЫТЕСНЯЕТ прогон при
    переиспользовании слага, активным он уже не считается.

    Прогоны на паузе (paused.json от pause.py) пропускаются по умолчанию: пауза и есть
    «этот прогон сейчас не активен», и выпасть он обязан у ВСЕХ резолверов сразу — иначе
    гейты его фазы продолжали бы применяться к другой задаче. Видеть их нужно только
    самому pause.py и init.py (кого предложить на паузу) — им include_paused=True.

    Единственный обход дерева прогонов для всех кросс-namespace резолверов ниже. До этого
    обход был скопирован в load_active_manifest, active_feature_with_skill и
    risk_ladder.active_manifest — три копии одного предиката «кто активен», которые могли
    разойтись молча."""
    root = Path(root)
    base = statements_dir(root, skill) if skill else ground_dir(root) / "statements"
    if not base.is_dir():
        return []
    out = []
    try:
        skill_dirs = [base] if skill else [d for d in base.iterdir() if d.is_dir()]
        for sd in skill_dirs:
            if not sd.is_dir():
                continue
            sname = skill if skill else sd.name
            for d in sd.iterdir():
                if not d.is_dir() or d.name == "archived":
                    continue
                mp = d / "manifest.json"
                try:
                    mt = mp.stat().st_mtime      # нет файла → OSError → прогоном не считается
                except OSError:
                    continue
                if not include_paused and run_paused(d):
                    continue
                out.append((mt, sname, d.name, mp))
    except OSError:
        return out
    out.sort(key=lambda r: (-r[0], r[1], r[2]))
    return out


def resolve_active_run(root, skill: Optional[str] = None) -> dict:
    """Активный прогон: свежайший ЖИВОЙ, а если живых нет — свежайший вообще.

    {"path", "skill", "feature", "live": [(skill, feature), …], "ambiguous": bool}

    `live` — прогоны, живые ПО СТАТУСУ шагов (может быть пусто). `ambiguous` — что выбор
    между кандидатами сделан тай-брейком, а не однозначно: кандидаты это живые, если они
    есть, иначе все найденные прогоны. Writer per-feature значений смотрит на `ambiguous`,
    хуки — только на `path`.

    Раньше каждый резолвер брал просто свежайший манифест по mtime. Брошенный прогон —
    чужой, подтянутый git'ом, или свой, умерший на первом шаге — становился так «активной
    фичей» для config.py, gate-guard и risk_ladder, и per-feature вход НОВОЙ фичи молча
    уезжал в ЕГО манифест. mtime к тому же не факт, а догадка: checkout, rebase и `cp -a`
    переставляют его как угодно.

    Фильтр живости выбивает завершённые прогоны, но НЕ брошенные: у брошенного шаги остались
    `pending`, и по статусу он живой. Поэтому вторая половина защиты — `live`/`ambiguous`:
    писатель per-feature значений (config.py set inputs.*/decisions.*) на неоднозначности
    ОТКАЗЫВАЕТ вместо угадывания, а убрать лишний прогон есть чем — archive.py abandon.
    Хуки на неоднозначности не блокируют: им нужно ответить хоть что-то, и тай-брейком
    остаётся mtime — уборка стейта не должна валить прогон.

    Ровно один прогон — манифест не парсится вообще: цена резолва остаётся такой же, как
    была (один stat на каталог), а решать там нечего.
    """
    runs = iter_runs(root, skill)
    if not runs:
        return {"path": None, "skill": None, "feature": None, "live": [], "ambiguous": False}
    if len(runs) == 1:
        live = runs          # прогон один — решать нечего, манифест не читаем
    else:
        try:
            from _config_loader import run_is_live
        except Exception:  # noqa: BLE001 — предиката нет: считаем кандидатами всех, как было
            run_is_live = None
        live = []
        if run_is_live is None:
            live = list(runs)
        else:
            for rec in runs:
                try:
                    man = json.loads(rec[3].read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    continue    # битый манифест активным прогоном не делает
                if run_is_live(man):
                    live.append(rec)
    # Кандидаты — живые, если такие есть; иначе все найденные (хуки обязаны ответить).
    candidates = live or runs
    mt, sk, ft, mp = candidates[0]
    return {"path": mp, "skill": sk, "feature": ft,
            "live": [(s, f) for _, s, f, _ in live],
            "ambiguous": len(candidates) > 1}


def live_runs(root, exclude: "tuple[str, str] | None" = None) -> list:
    """Живые прогоны НЕ на паузе, кроме exclude=(skill, feature): [{"skill", "feature",
    "step", "status"}], свежие первыми. `step` — первый незакрытый шаг (где прогон стоит).

    Это те, кто перехватил бы резолв активного прогона у нового: init.py отказывает, пока
    такой есть, а pause.py resume — пока он есть у возвращаемого. Битый манифест считается
    живым: молча пропустить чужой прогон опаснее, чем лишний раз спросить."""
    try:
        from _config_loader import run_is_live, _LIVE_STEP_STATUSES
    except Exception:  # noqa: BLE001 — предиката нет: не гейтим (fail-open, как резолвер)
        return []
    out = []
    for _mt, sk, ft, mp in iter_runs(Path(root)):
        if exclude and (sk, ft) == tuple(exclude):
            continue
        try:
            man = json.loads(mp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            out.append({"skill": sk, "feature": ft, "step": None, "status": "манифест нечитаем"})
            continue
        if not run_is_live(man):
            continue
        open_steps = [s for s in man.get("steps", [])
                      if isinstance(s, dict) and s.get("status") in _LIVE_STEP_STATUSES]
        cur = next((s for s in open_steps if s.get("status") == "in_progress"), None) \
            or (open_steps[0] if open_steps else {})
        out.append({"skill": sk, "feature": ft, "step": cur.get("id"),
                    "status": cur.get("status")})
    return out


def load_active_manifest(root: Optional[Path] = None, skill: Optional[str] = None) -> tuple[Path | None, dict]:
    """Возвращает (manifest_path, manifest_dict) активного прогона (см. resolve_active_run).

    skill=None → ищет по всем namespace (feature-pipeline, forgefix,
    system-analyst, minor-defect-fix) — аналог risk_ladder.active_manifest.

    НЕ выполняет миграцию (для этого см. init.py — migrate_manifest_if_needed). Если
    манифест v1 — возвращает как есть, callers решают, мигрировать ли."""
    root = Path(root) if root else find_project_root()
    newest = resolve_active_run(root, skill)["path"]
    if newest is None:
        return None, {}
    try:
        return newest, json.loads(newest.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return newest, {}


def active_feature_with_skill(root: Path) -> tuple[str, str] | None:
    """(skill, feature) активного прогона среди всех namespace (см. resolve_active_run).
    None если манифестов нет.

    Используется gate-guard и risk_ladder для чтения inputs.*/decisions.* с правильным
    feature/skill в config_get."""
    try:
        run = resolve_active_run(Path(root))
    except Exception:  # noqa: BLE001 — резолвер не поднялся: как раньше, отвечаем None
        return None
    if run["path"] is None:
        return None
    return run["skill"], run["feature"]


# ── Резолв базы ДОКУМЕНТНЫХ артефактов (docs) ─────────────────────────
# ОБЩИЙ контракт со стороной скриптов (skill_paths.py: docs_base/feature_docs_dir/
# system_analysis_dir/scan_dir/grounding_excerpt_path). Синхронность пинится
# test_docs_resolver_consistency.py. См. ground/pipeline.json секцию `docs`.

# Сегменты-директории, считающиеся «тестовыми» (PII/код можно, гейты пропускают).
_TEST_DIR_SEGMENTS = {"test", "tests", "__tests__", "fixtures", "fixture", "testfixtures", "spec", "specs"}
# Имя файла теста. Явные формы — case-insensitive; CamelCase-суффикс Java (FooTest) —
# СТРОГО case-sensitive, иначе "Contest.java"/"Latest.java" ложно ловятся как тесты.
_TEST_FILE_RE = re.compile(r"(?i)(?:^test_.+\.py$|_test\.(?:py|go)$|\.(?:test|spec)\.[a-z0-9]+$)")
_TEST_FILE_CAMEL = re.compile(r"(?:[a-z0-9]Tests?|[a-z0-9]IT|ITCase)\.[a-z]+$")


def is_test_path(path) -> bool:
    """True, если путь — тест/фикстура. По СЕГМЕНТАМ пути и имени файла, не по подстроке —
    чтобы `src/main/testimonials/Foo.java` НЕ считался тестом (это был обход гейтов)."""
    if not isinstance(path, str) or not path:
        return False
    p = path.replace("\\", "/")
    segs = [s for s in p.split("/") if s and s not in (".", "..")]
    if not segs:
        return False
    # maven/gradle: src/test/...
    if "/src/test/" in f"/{p}" or p.startswith("src/test/"):
        return True
    # любая директория-сегмент из тест-набора (кроме самого имени файла)
    for s in segs[:-1]:
        if s.lower() in _TEST_DIR_SEGMENTS:
            return True
    fn = segs[-1]
    return bool(_TEST_FILE_RE.search(fn) or _TEST_FILE_CAMEL.search(fn))


def _docs_cfg(cfg: Optional[dict], root: Path) -> dict:
    if cfg is None:
        # v2: canonical reader с dual-read fallback (policy.json → pipeline.json → {})
        from _config_loader import load_project_config
        cfg = load_project_config(root)
    docs = cfg.get("docs") if isinstance(cfg, dict) else None
    return docs if isinstance(docs, dict) else {}


def _is_safe_segment(name) -> bool:
    """Простое имя подпапки/слага: строка, без разделителей/traversal/абсолюта."""
    return (isinstance(name, str) and name not in ("", ".", "..")
            and "/" not in name and "\\" not in name and ".." not in name
            and not name.startswith(("~", "/")))


def _clean_subdir(val, default: str) -> str:
    if _is_safe_segment(val):
        return val
    if val is not None and val != default:
        print(f"[forge-paths] docs: небезопасное имя подпапки {val!r} → '{default}'", file=sys.stderr)
    return default


def _clean_rel(val, root: Path, default: str) -> Path:
    if isinstance(val, str) and val.strip():
        s = val.strip()
        if not s.startswith(("/", "~")) and ".." not in Path(s).parts:
            return Path(root) / s
        print(f"[forge-paths] docs: путь {val!r} выходит за проект → '{default}'", file=sys.stderr)
    elif val is not None:
        print(f"[forge-paths] docs: путь не строка ({val!r}) → '{default}'", file=sys.stderr)
    return Path(root) / default


def safe_slug(slug) -> str:
    """Валидный слаг фичи (один компонент пути). ValueError на traversal/разделителях."""
    if not _is_safe_segment(slug):
        raise ValueError(f"небезопасный feature-slug: {slug!r} (запрещены '/', '..', '~', абсолютный, пустой)")
    return slug


def docs_base(root: Optional[Path] = None, cfg: Optional[dict] = None) -> Path:
    """База feature-pipeline/ и system-analysis/.
    in-repo → root/docs.docs_path ('docs', под проектом); separate-repo → docs.repo_path."""
    root = Path(root) if root else find_project_root()
    docs = _docs_cfg(cfg, root)
    if docs.get("mode") == "separate-repo":
        rp = docs.get("repo_path")
        if isinstance(rp, str) and rp.strip():
            p = Path(rp.strip()).expanduser()
            return p if p.is_absolute() else (Path(root) / p)
    return _clean_rel(docs.get("docs_path"), root, "docs")


def feature_docs_dir(root: Optional[Path] = None, cfg: Optional[dict] = None) -> Path:
    """<docs_base>/feature-pipeline (или legacy docs.feature_docs_path)."""
    root = Path(root) if root else find_project_root()
    docs = _docs_cfg(cfg, root)
    legacy = docs.get("feature_docs_path")
    if (isinstance(legacy, str) and legacy and docs.get("mode") != "separate-repo"
            and not legacy.startswith(("/", "~")) and ".." not in Path(legacy).parts):
        return Path(root) / legacy
    return docs_base(root, cfg) / _clean_subdir(docs.get("feature_subdir"), "feature-pipeline")


def tech_docs_dir(root: Optional[Path] = None, task: str = "", cfg: Optional[dict] = None) -> Path:
    """Каталог артефактов ТЕХЗАДАЧИ (tech-ветка): <feature-docs>/tech/<task>.

    Техзадача (апгрейд библиотек, правка конфигурации) не меняет поведение системы и не
    правит мастер-спеку: стори у неё нет, дельты `sdd.md` тоже (её документ — `tech-sdd.md`,
    его /forge-spec не подхватывает). Отдельный подкаталог `tech/` держит такие задачи вне
    ряда фич и фиксов. Одна реализация на хук (tech-guard) и скрипты (skill_paths)."""
    root = Path(root) if root else find_project_root()
    return feature_docs_dir(root, cfg) / "tech" / safe_slug(task)


def archive_docs_dir(root: Optional[Path] = None, cfg: Optional[dict] = None) -> Path:
    """Доки ЗАВЕРШЁННЫХ строек — СИБЛИНГ каталога доков (при дефолтной раскладке docs/archive).

    Сиблинг feature_docs_dir(), а НЕ подпапка внутри неё. Причина не косметическая: дельты
    (`sdd.md`) ищутся обходом <docs_base>/feature-pipeline/ (spec_cli._features), и архив внутри
    этого каталога продолжал бы попадать в `/forge-spec status` — заархивированное требование
    предлагалось бы слить повторно. Сиблингом архив выпадает из обхода сам собой, и spec-judge
    («в docs/feature-pipeline только текущая фича») наконец выполним.
    """
    root = Path(root) if root else find_project_root()
    docs = _docs_cfg(cfg, root)
    # Сиблинг КАТАЛОГА ДОКОВ, а не docs_base: legacy `docs.feature_docs_path` уводит доки в
    # своё дерево (documentation/features), и архив, привязанный к docs_base, оказался бы в
    # ДРУГОМ (docs/archive) — форж завёл бы постороннюю папку в корне проекта.
    fdir = feature_docs_dir(root, cfg)
    name = _clean_subdir(docs.get("archive_subdir"), "archive")
    if name == fdir.name:      # архив внутри самого себя — переносить было бы некуда
        print(f"[forge-paths] docs: archive_subdir={name!r} совпал с каталогом доков → 'archive'",
              file=sys.stderr)
        name = "archive"
    return fdir.parent / name


def _master_base(root: Optional[Path] = None, cfg: Optional[dict] = None) -> Path:
    """База МАСТЕРА (system-analysis + specs/). По умолчанию = docs_base (дельты рядом),
    но docs.master.{mode,repo_path} держит мастер в отдельном (в т.ч. удалённом) репо."""
    root = Path(root) if root else find_project_root()
    docs = _docs_cfg(cfg, root)
    m = docs.get("master")
    if isinstance(m, dict):
        mode = m.get("mode", docs.get("mode"))
        if mode == "separate-repo":
            rp = m.get("repo_path") or docs.get("repo_path")
            if isinstance(rp, str) and rp.strip():
                p = Path(rp.strip()).expanduser()
                return p if p.is_absolute() else (Path(root) / p)
    return docs_base(root, cfg)


def system_analysis_dir(root: Optional[Path] = None, cfg: Optional[dict] = None) -> Path:
    """<master_base>/system-analysis (или legacy docs.system_analysis_path)."""
    root = Path(root) if root else find_project_root()
    docs = _docs_cfg(cfg, root)
    legacy = docs.get("system_analysis_path")
    if (isinstance(legacy, str) and legacy and docs.get("mode") != "separate-repo"
            and not legacy.startswith(("/", "~")) and ".." not in Path(legacy).parts):
        return Path(root) / legacy
    return _master_base(root, cfg) / _clean_subdir(docs.get("system_analysis_subdir"), "system-analysis")


def inventory_dir(root: Optional[Path] = None, cfg: Optional[dict] = None) -> Path:
    """ground/inventory — ЭФЕМЕРНЫЙ инвентарь проекта (топливо детерминированных гейтов).

    Не документация и не артефакт поставки: снимается заново скриптом за секунды, в git не
    едет (каталог самоигнорирующийся). Раньше жил в docs/system-analysis рядом с человеческим
    обзором — оттуда и брались вечные конфликты: производный файл, переписываемый на каждой
    фиче, лежал в общем спек-репо. Человеческий обзор (MD + диаграммы system-analyst) остался
    в system_analysis_dir(); сюда переехало только машинное.
    """
    return ground_dir(Path(root) if root else find_project_root()) / "inventory"


def scan_dir(root: Optional[Path] = None, cfg: Optional[dict] = None) -> Path:
    """ground/inventory/scan — per-category ground truth от scan_all."""
    return inventory_dir(root, cfg) / "scan"


def grounding_excerpt_path(root: Optional[Path] = None, cfg: Optional[dict] = None) -> Path:
    """ground/inventory/grounding-excerpt.json — срез системы, производный от scan."""
    return inventory_dir(root, cfg) / "grounding-excerpt.json"


def architecture_ground_path(root: Optional[Path] = None, cfg: Optional[dict] = None) -> Path:
    """ground/inventory/architecture-ground.json — граф межмодульных зависимостей."""
    return inventory_dir(root, cfg) / "architecture-ground.json"


def test_conventions_path(root: Optional[Path] = None, cfg: Optional[dict] = None) -> Path:
    """ground/inventory/test-conventions.json — кеш конвенций тестовой базы."""
    return inventory_dir(root, cfg) / "test-conventions.json"


def spec_conventions_path(root: Optional[Path] = None, cfg: Optional[dict] = None) -> Path:
    """ground/inventory/spec-conventions.json — детект формата требований-мастера.

    Производное от мастер-спеки, а не документация: как и остальной инвентарь, снимается
    заново (analyze_spec.py) и в git не едет. Подтверждённые ручки живут отдельно — в
    policy.json (spec.grammar.*), потому что их правит человек и они снапшотятся на прогон.
    """
    return inventory_dir(root, cfg) / "spec-conventions.json"


def spec_map_path(root: Optional[Path] = None, cfg: Optional[dict] = None) -> Path:
    """ground/spec-map.json — КАРТА мастер-спеки: какие сервисы, где чей файл, какой формы.

    В отличие от spec-conventions.json это не кэш, а подтверждённое человеком описание
    структуры: merge по чужому мастеру идёт только по нему. Поэтому живёт в ground/ рядом с
    policy.json и едет в git, а не в самоигнорирующемся inventory/.
    """
    return ground_dir(Path(root) if root else find_project_root()) / "spec-map.json"


_DEFAULT_SPEC_TPL = "specs/{capability}/spec.md"


def _spec_tpl(root: Path, cfg: Optional[dict] = None) -> str:
    """docs.master.spec_path — путь мастера относительно <master_base>, шаблон с {capability}.

    Форже-дефолт `specs/<cap>/spec.md` был зашит литералом, и мастер проекта, который лежит
    иначе (`requirements/SRS.md`), не резолвился вовсе — merge молча считал, что мастера нет,
    и создавал свой по шаблону. Небезопасный шаблон (абсолютный путь, `..`) игнорируется.
    """
    docs = _docs_cfg(cfg, root)
    m = docs.get("master")
    tpl = m.get("spec_path") if isinstance(m, dict) else None
    if isinstance(tpl, str) and tpl.strip():
        s = tpl.strip().replace("\\", "/")
        if not s.startswith(("/", "~")) and ".." not in Path(s).parts:
            return s
        print(f"[forge-paths] docs.master.spec_path {tpl!r} выходит за базу мастера → "
              f"'{_DEFAULT_SPEC_TPL}'", file=sys.stderr)
    return _DEFAULT_SPEC_TPL


def master_specs_dir(root: Optional[Path] = None, cfg: Optional[dict] = None) -> Path:
    """Каталог требований-мастера — статический префикс docs.master.spec_path.

    Для дефолтного шаблона это прежний `<master_base>/specs`. Обход капабилити ходит сюда,
    поэтому берём часть пути ДО первого плейсхолдера: `specs/{capability}/spec.md` → `specs`,
    `requirements/SRS.md` → `requirements`.
    """
    root = Path(root) if root else find_project_root()
    parts = []
    for seg in Path(_spec_tpl(root, cfg)).parts[:-1]:
        if "{" in seg:
            break
        parts.append(seg)
    base = _master_base(root, cfg)
    return base.joinpath(*parts) if parts else base


def master_capability(root: Optional[Path] = None, cfg: Optional[dict] = None) -> str:
    """docs.master.capability → project.name → 'capability'."""
    root = Path(root) if root else find_project_root()
    # v2: canonical reader через _docs_cfg (который уже использует load_project_config)
    docs = _docs_cfg(cfg, root)
    m = docs.get("master")
    cap = m.get("capability") if isinstance(m, dict) else None
    if not (isinstance(cap, str) and cap.strip()):
        # fallback на project.name — читаем полный cfg
        if cfg is None:
            from _config_loader import load_project_config
            cfg = load_project_config(root)
        proj = cfg.get("project") if isinstance(cfg, dict) else None
        cap = proj.get("name") if isinstance(proj, dict) else None
    return _clean_subdir(cap.strip(), "capability") if isinstance(cap, str) and cap.strip() else "capability"


def master_spec_path(root: Optional[Path] = None, cfg: Optional[dict] = None,
                     capability: Optional[str] = None) -> Path:
    """Мастер-спека по шаблону docs.master.spec_path (дефолт specs/<capability>/spec.md)."""
    root = Path(root) if root else find_project_root()
    cap = capability if (isinstance(capability, str) and capability.strip()) \
        else master_capability(root, cfg)
    rel = _spec_tpl(root, cfg).format(capability=_clean_subdir(cap, "capability"))
    return _master_base(root, cfg) / rel


def master_adr_dir(root: Optional[Path] = None, cfg: Optional[dict] = None) -> Path:
    """<master_base>/<adr_subdir> (дефолт 'adr') — каталог архитектурных решений."""
    root = Path(root) if root else find_project_root()
    docs = _docs_cfg(cfg, root)
    m = docs.get("master")
    sub = m.get("adr_subdir") if isinstance(m, dict) else None
    return _master_base(root, cfg) / _clean_subdir(sub, "adr")


def master_adr_path(root: Optional[Path] = None, cfg: Optional[dict] = None,
                    adr_id: str = "") -> Path:
    """<master_base>/adr/<adr_id>.md."""
    return master_adr_dir(root, cfg) / f"{safe_slug(adr_id)}.md"


def verify_environment() -> bool:
    """Проверяет, что код форжа на месте: skills/ + hooks/ + проводка хуков.

    Проводка — `hooks/hooks.json` (extension) либо `hooks/settings.hooks.json` (раскладка
    прежнего deploy.sh). Проверять только legacy-имя нельзя: в extension'е его нет, и
    функция всегда возвращала бы False.
    """
    base = gigacode_dir()
    return all([
        base.exists(),
        (base / "skills").exists(),
        (base / "hooks").exists(),
        ((base / "hooks" / "hooks.json").exists()
         or (base / "hooks" / "settings.hooks.json").exists()),
    ])


def verify_project(root: Optional[Path] = None) -> bool:
    """Проверяет, что проект корректен: конфиг армлен (нет _incomplete) И есть манифест фичи.

    Поддерживает обе модели:
      - legacy: ground/pipeline.json без _incomplete (старый init_pipeline_config.py scaffold);
      - новая: ground/policy.json без _incomplete (новый scaffold без per-feature дефолтов).

    Дополнительно — хотя бы один manifest.json должен существовать в ground/statements/
    (иначе проект не запущен, и preflight должен это показать как not-armed)."""
    root = root or find_project_root()
    cfg = load_active_policy(root)
    if cfg.get("_incomplete"):
        return False
    if not (root / "ground" / "statements").exists():
        return False
    for skill_dir in (root / "ground" / "statements").iterdir():
        if not skill_dir.is_dir():
            continue
        for feat_dir in skill_dir.iterdir():
            if not feat_dir.is_dir() or feat_dir.name == "archived":
                continue
            if (feat_dir / "manifest.json").exists():
                return True
    return False
