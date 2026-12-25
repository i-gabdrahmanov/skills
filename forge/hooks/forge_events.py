#!/usr/bin/env python3
"""forge_events.py — append-only журнал evidence пайплайна.

ЗАЧЕМ. Каждый факт о прогоне («шаг закрыл реальный субагент», «детерминированный гейт
прошёл», «судья вынес вердикт», «человек сказал да») раньше был ОТДЕЛЬНЫМ файлом:
_origins/<step>.json, gates/<step>.json, judges/<judge>.json, overrides/<name>.json,
approvals/<key>.json. На прогон фичи это ~30 файлов по сотне байт, и раскладка была не
прихотью, а следствием топологии: факты пишут ШЕСТЬ независимых процессов в разное время
(хук на SubagentStop, record_gate по exit-коду, run_judge, record_approval), а верифицирует
их один — update.py. Файл-на-факт давал lock-free запись без гонок за общий файл.

Append-only лог даёт то же свойство другим примитивом: несколько писателей дописывают
строки под общим замком (flock/msvcrt), read-modify-write общего файла ни у кого нет.
Взамен получаем то, чего у россыпи файлов не было:

  • Провенанс обязателен ПО КОНСТРУКЦИИ. Раньше проверялся неровно: approval-маркер
    сверялся по produced_by, а origin-маркер — простым .exists() (файл-пустышка по нужному
    пути засчитывался). Здесь запись без ожидаемого produced_by не видна свёртке вообще.
  • Переоткрытие шага — событие, а не файловая хирургия. rollback раньше руками переносил
    в архив _origins/X.json, gates/X.json и каждый judges/*.json. Теперь пишется одна
    запись kind="reopen", и свёртка перестаёт видеть evidence шага, сделанное ДО неё.
    История при этом остаётся на диске и читаема — раньше она уезжала в архив.
  • Один путь под защитой state-write-guard вместо шести regex-паттернов раскладки.

ДВА ЛОГА, ПО ДВУМ ОБЛАСТЯМ ВИДИМОСТИ (не сливаем — это разный скоуп):
  • ground/statements/<skill>/<feature>/events.jsonl — evidence прогона фичи;
  • ground/approvals.jsonl — согласия человека; часть ключей не привязана к фиче
    (human-approval, security-review, change-advisory), поэтому лог проектный.

СОВМЕСТИМОСТЬ. Читатели сначала смотрят лог, потом — старые файлы. Прогон, начатый до
обновления, дочитывается со старой раскладки; писатели в неё больше не пишут.

НЕ ТРОГАЕМ здесь: journal/files.jsonl и phases/agent-evidence.jsonl — они и так по одному
файлу на прогон, к «россыпи мелких файлов» отношения не имеют.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _project import (append_locked, approvals_dir, feature_docs_dir, gate_result_path,  # noqa: E402
                      ground_dir, judge_path, origin_path, override_path, safe_slug, state_dir)

EVENTS_FILE = "events.jsonl"
APPROVALS_FILE = "approvals.jsonl"

# kind → скрипт/хук, которому разрешено этот факт порождать. Запись с чужим (или
# отсутствующим) produced_by свёрткой игнорируется: подделать evidence, дописав строку
# мимо писателя, нельзя — а прямая запись в лог инструментами блокируется
# state-write-guard'ом, как раньше блокировались каталоги-маркеры.
PRODUCERS = {
    "origin": "state-recorder",
    "origin-delivery": "state-recorder",  # второй хук того же шага, не самостоятельное подтверждение
    "origin-conflict": "state-recorder",
    "agent-start": "context-injector",
    "agent-failed": "state-recorder",
    "retry": "update",
    "gate": "record_gate",
    "judge": "run_judge",
    "override": "override_judge",
    "reopen": "rollback",
    "revalidate": "add_steps",
    "approval": "record_approval",
    "approval-revoked": "rollback",
    "grounding": "grounding-evidence",
    # Переснятие снимка политики под идущим прогоном (config.py repin). Факт о прогоне:
    # без него разбор «почему шаг закрылся под другим порогом» упирается в пустоту.
    "repin": "config.py",
    # Снимок «до» tech-ветки (check_invariants.py snapshot): предусловие правки targets —
    # tech-guard не пускает запись, пока снимка нет. Тело снимка — файл в snapshots/,
    # запись журнала несёт его sha256 (подменённый файл снимком не считается).
    "tech-snapshot": "check_invariants",
}


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── Пути ──────────────────────────────────────────────────────────────────────

def events_path(root: Path, skill: str, feature: str) -> Path:
    return state_dir(root, skill, feature) / EVENTS_FILE


def approvals_path(root: Path) -> Path:
    return ground_dir(root) / APPROVALS_FILE


# ── Запись ────────────────────────────────────────────────────────────────────

# Поля, которые проставляет журнал и которые payload перебить НЕ может. Иначе вердикт
# судьи с полем "produced_by" в теле сам себе назначал бы провенанс — ровно та подделка,
# от которой защищает свёртка.
_CONTROL_FIELDS = ("ts", "kind", "produced_by")


def _append(path: Path, kind: str, produced_by: str, payload: dict) -> dict:
    rec = {k: v for k, v in payload.items() if v is not None and k not in _CONTROL_FIELDS}
    rec.update({"ts": _iso_now(), "kind": kind, "produced_by": produced_by})
    # Одна строка одним write под замком: частично записанной строки в логе не бывает.
    append_locked(path, json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


# Параметры позиционно-обязательные (`/`): иначе payload с ключом "kind"/"produced_by"
# — а он приезжает как **verdict от run_judge — падал бы TypeError'ом вместо того, чтобы
# быть отброшенным как служебное поле.
def append_event(root: Path, skill: str, feature: str, kind: str, /, **payload) -> dict:
    """Дописать факт в лог прогона. produced_by берётся из PRODUCERS по kind."""
    if kind not in PRODUCERS:
        raise ValueError(f"неизвестный kind события: {kind!r} (ожидается {sorted(PRODUCERS)})")
    return _append(events_path(root, skill, feature), kind, PRODUCERS[kind], payload)


def append_approval(root: Path, key: str, /, **payload) -> dict:
    """Дописать согласие человека в проектный лог approvals."""
    payload.pop("key", None)
    if key.startswith(UI_SPEC_APPROVAL) and "bound_sha256" not in payload:
        payload.update(file_binding(root, ui_spec_file(root, key)))
    return _append(approvals_path(root), "approval", PRODUCERS["approval"],
                   {"key": key, **payload})


# ── Чтение ────────────────────────────────────────────────────────────────────

_reported_invalid_logs: dict[Path, int] = {}


def read_log(path: Path) -> list[dict]:
    """Строки лога как список dict. Битая строка пропускается с предупреждением, а не
    роняет чтение: лог append-only, повреждение одной строки не должно ослеплять гейт
    по остальным (полное отсутствие evidence и так означает блокировку).

    Декодирование — построчное. Файл целиком читался как UTF-8, и один не-UTF8 байт обнулял
    ВЕСЬ журнал молча: origin/gate/judge прогона пропадали, а свежее согласие record_approval
    писал «успешно» в журнал, которого гейт уже не видел (боевой прогон v0.4.6, STATE-1)."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return []
    out: list[dict] = []
    invalid: dict[str, list[int]] = {}
    for i, bline in enumerate(raw.splitlines(), 1):
        try:
            line = bline.decode("utf-8").strip()
        except UnicodeDecodeError:
            invalid.setdefault("не UTF-8", []).append(i)
            continue
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            invalid.setdefault("не JSON", []).append(i)
            continue
        if isinstance(rec, dict):
            out.append(rec)
    if invalid and _reported_invalid_logs.get(path) != hash(raw):
        _reported_invalid_logs[path] = hash(raw)
        summaries = []
        for reason, numbers in invalid.items():
            lines = ", ".join(map(str, numbers[:5]))
            if len(numbers) > 5:
                lines += f", …, {numbers[-1]}"
            summaries.append(f"{reason} — {len(numbers)} (строки {lines})")
        print(f"[forge-events] {path}: пропущены записи ({'; '.join(summaries)}). "
              f"Прочитано объектов: {len(out)}.", file=sys.stderr)
    return out


def read_events(root: Path, skill: str, feature: str) -> list[dict]:
    return read_log(events_path(root, skill, feature))


def _authentic(rec: dict, kind: str) -> bool:
    """Запись засчитывается только с ожидаемым для этого kind провенансом."""
    return rec.get("kind") == kind and rec.get("produced_by") == PRODUCERS.get(kind)


def _reopen_boundary(events: Iterable[dict], *, step: Optional[str] = None,
                     judge_name: Optional[str] = None,
                     override_target: Optional[str] = None) -> int:
    """Индекс ПОСЛЕДНЕГО переоткрытия, обнуляющего это evidence: всё до него не считается.

    Переоткрытие (rollback, ре-итерация после FAIL) обязано снимать доказательства шага —
    иначе откаченный шаг снова закроется по origin/gate от прошлой попытки. Раньше это
    делалось переносом файлов в архив; здесь — граница в логе, история остаётся видимой.

    Шаг обнуляет своё origin/gate по step_id, а вердикты судей и overrides — по спискам
    judges/overrides в самой записи reopen: судья привязан к фазе, а не к шагу, и его
    имя из step_id не выводится.
    """
    boundary = -1
    for i, rec in enumerate(events):
        if not (_authentic(rec, "reopen") or _authentic(rec, "revalidate") or _authentic(rec, "retry")):
            continue
        if step is not None and rec.get("step_id") == step:
            boundary = i
        elif judge_name is not None and judge_name in (rec.get("judges") or []):
            boundary = i
        elif override_target is not None and override_target in (rec.get("overrides") or []):
            boundary = i
    return boundary


def attempt_boundary(events: list[dict], step_id: str) -> int:
    """Позиция в журнале, не время (несколько попыток возможны за одну секунду)."""
    return _reopen_boundary(events, step=step_id)


def agent_identity(data: dict) -> dict:
    """Идентификаторы даёт рантайм. agent_type общий для нескольких одновременных вызовов."""
    values = {"session_id": data.get("session_id"), "agent_id": data.get("agent_id"),
              "tool_use_id": data.get("tool_use_id") or data.get("tool_call_id")}
    # Берём именно файл субагента. Общий transcript_path одинаков для всей сессии.
    if not values["agent_id"] and not values["tool_use_id"]:
        values["agent_transcript_path"] = data.get("agent_transcript_path")
    return {k: v for k, v in values.items() if isinstance(v, str) and v}


def agent_events(events: list[dict], identity: dict):
    """Ищем и до отката: повтор доставки не становится новым вызовом из-за смены попытки."""
    for i, event in enumerate(events):
        kind = event.get("kind")
        if kind not in ("agent-start", "origin", "origin-delivery", "origin-conflict", "agent-failed") or not _authentic(event, kind):
            continue
        if (identity.get("session_id") and event.get("session_id")
                and identity["session_id"] != event["session_id"]):
            continue
        if any(identity.get(k) and identity[k] == event.get(k) for k in ("agent_id", "tool_use_id", "agent_transcript_path")):
            yield i, kind


def _last(events: list[dict], kind: str, *, step_id: Optional[str] = None,
          match: Optional[dict] = None, boundary: int = -1) -> Optional[dict]:
    """Последняя аутентичная запись нужного вида (позже — важнее: ре-прогон судьи или
    гейта перекрывает прежний вердикт, ровно как раньше перезапись файла)."""
    found = None
    for i, rec in enumerate(events):
        if i <= boundary or not _authentic(rec, kind):
            continue
        if step_id is not None and rec.get("step_id") != step_id:
            continue
        if match and any(rec.get(k) != v for k, v in match.items()):
            continue
        found = rec
    return found


# ── Свёртка: вопросы, которые задают гейты ────────────────────────────────────

def origin(root: Path, skill: str, feature: str, step_id: str,
           events: Optional[list[dict]] = None) -> Optional[dict]:
    """Evidence «шаг закрыл реальный SubagentStop». None — нет.
    Фолбэк на старую раскладку _origins/<step>.json для прогонов до миграции."""
    ev = events if events is not None else read_events(root, skill, feature)
    rec = _last(ev, "origin", step_id=step_id,
                boundary=_reopen_boundary(ev, step=step_id))
    if rec is not None:
        return rec
    if _reopen_boundary(ev, step=step_id) >= 0:
        return None  # шаг переоткрыт — старый файл-маркер тоже не считается
    return _legacy_marker(origin_path(root, skill, feature, step_id), require_provenance=False)


def ui_spec_conflict(events: list[dict]) -> bool:
    """Разные ответы текущей попытки требуют явного закрытия оркестратором."""
    return _last(events, "origin-conflict", step_id="ui-spec", boundary=attempt_boundary(events, "ui-spec")) is not None


def gate(root: Path, skill: str, feature: str, step_id: str,
         events: Optional[list[dict]] = None) -> Optional[dict]:
    """Результат детерминированного гейта шага (record_gate). None — гейт не запускался."""
    ev = events if events is not None else read_events(root, skill, feature)
    boundary = _reopen_boundary(ev, step=step_id)
    rec = _last(ev, "gate", step_id=step_id, boundary=boundary)
    if rec is not None:
        return rec
    if boundary >= 0:
        return None  # шаг переоткрыт — гейт надо прогнать заново
    return _legacy_marker(gate_result_path(root, skill, feature, step_id),
                          produced_by="record_gate")


TASK_JUDGES = frozenset(("build-judge", "reuse-judge"))
SCOPED_JUDGES = TASK_JUDGES | {"red-judge"}


def judge(root: Path, skill: str, feature: str, name: str,
          events: Optional[list[dict]] = None, *, layer: Optional[str] = None,
          step_id: Optional[str] = None) -> Optional[dict]:
    """Вердикт судьи (run_judge). None — судья не отработал.

    `layer` — какой СЛОЙ вердикта нужен. У гибридного судьи их два, и оба живут в одном
    потоке записей под одним именем судьи:
      • "llm"   — вердикт, пришедший ОТ СУБАГЕНТА (run_judge --from-output);
      • "final" — свёртка «детерминированный пол AND вердикт субагента», которую run_judge
                  пишет обратно тем же именем.
    Без `layer` (контракт update.py и гейтов) отдаётся ПОСЛЕДНЯЯ запись — то есть итог.

    Фильтр нужен, потому что гибрид читает собственный сохранённый LLM-слой, чтобы смержить
    его заново на `--recheck`. Без фильтра он вычитывал свою же свёртку и AND-ил её с полом
    второй раз: детерминированный FAIL превращался в вечный «LLM-FAIL», и уже исправленный
    артефакт не мог получить PASS никаким числом перепрогонов.

    Записи БЕЗ поля layer (прогоны до тегирования) считаются входными — совместимость.
    """
    ev = events if events is not None else read_events(root, skill, feature)
    if step_id is not None:
        boundary = _reopen_boundary(ev, step=step_id)
        return next((record for record in reversed(ev[boundary + 1:])
                     if _authentic(record, "judge") and record.get("judge") == name
                     and record.get("step_id") == step_id
                     and (layer is None or record.get("layer") == layer)), None)
    boundary = _reopen_boundary(ev, judge_name=name)
    if layer is None:
        rec = _last(ev, "judge", match={"judge": name}, boundary=boundary)
    else:
        rec = None
        for i, r in enumerate(ev):
            if i <= boundary or not _authentic(r, "judge") or r.get("judge") != name:
                continue
            if r.get("layer", layer) == layer:
                rec = r
    if rec is not None:
        return rec
    if boundary >= 0:
        return None  # фаза откачена — вердикт прошлой попытки не засчитывается
    return _legacy_marker(judge_path(root, skill, feature, name), produced_by="run_judge")


def legacy_completed_red(root: Path, skill: str, feature: str, step: str,
                         events: list[dict]) -> Optional[dict]:
    """Совместимость для зависимости, закрытой до привязки RED-вердиктов к задаче."""
    if _reopen_boundary(events, step=step) >= 0:
        return None
    boundary = _reopen_boundary(events, judge_name="red-judge")
    verdict = _last(events, "judge",
                    match={"judge": "red-judge", "step_id": None}, boundary=boundary)
    if verdict is not None or boundary >= 0:
        return verdict
    return _legacy_marker(judge_path(root, skill, feature, "red-judge"), produced_by="run_judge")


def override(root: Path, skill: str, feature: str, name: str,
             events: Optional[list[dict]] = None, *, step_id: Optional[str] = None) -> Optional[dict]:
    """Ручное снятие блокировки (override_judge, R4). None — нет либо отозван.

    Отзыв (бывший `--remove`, удалявший файл) — это запись revoked:true: снятие гейта
    остаётся в истории, а не исчезает бесследно."""
    ev = events if events is not None else read_events(root, skill, feature)
    if step_id is None:
        boundary = _reopen_boundary(ev, override_target=name)
        rec = _last(ev, "override", match={"target": name}, boundary=boundary)
    else:
        boundary = _reopen_boundary(ev, step=step_id)
        rec = next((r for r in reversed(ev[boundary + 1:]) if _authentic(r, "override")
                    and r.get("target") == name
                    and (r.get("step_id") == step_id
                         or (r.get("revoked") and not r.get("step_id")))), None)
    if rec is not None:
        return None if rec.get("revoked") else rec
    if boundary >= 0:
        return None  # откат забрал и снятие гейта: новое согласие — новый override
    legacy = _legacy_marker(override_path(root, skill, feature, name), require_provenance=False)
    if step_id is not None and (not legacy or legacy.get("step_id") != step_id):
        return None
    return legacy


def overrides(root: Path, skill: str, feature: str,
              events: Optional[list[dict]] = None) -> list[dict]:
    """Все ДЕЙСТВУЮЩИЕ overrides прогона (последняя запись на target, отозванные — вне)."""
    ev = events if events is not None else read_events(root, skill, feature)
    latest: dict[str, dict] = {}
    for rec in ev:
        if _authentic(rec, "override") and isinstance(rec.get("target"), str):
            latest[rec["target"]] = rec
    out = [r for r in latest.values() if not r.get("revoked")]
    # Прогон до миграции: overrides лежат файлами.
    legacy_dir = override_path(root, skill, feature, "x").parent
    if legacy_dir.is_dir():
        for f in sorted(legacy_dir.glob("*.json")):
            if f.stem in latest:
                continue
            d = _legacy_marker(f, require_provenance=False)
            if d:
                out.append({**d, "target": d.get("judge", f.stem)})
    return sorted(out, key=lambda r: str(r.get("target", "")))


def grounding_read(root: Path, skill: str, feature: str,
                   events: Optional[list[dict]] = None) -> bool:
    """Сверялся ли агент с grounding-excerpt. Снимает блок фазы 01-grounding в gate-guard.

    Раньше жило отдельным файлом ground/phases/<feature>/agent-evidence.jsonl рядом с
    производным кэшем фазовой машины; кэш снят, а evidence переехало сюда — к остальным
    фактам о прогоне, с тем же провенанс-контролем.
    """
    ev = events if events is not None else read_events(root, skill, feature)
    if _last(ev, "grounding") is not None:
        return True
    # Прогон до миграции: строки в ground/phases/<feature>/agent-evidence.jsonl.
    legacy = ground_dir(root) / "phases" / feature / "agent-evidence.jsonl"
    if not legacy.exists():
        legacy = ground_dir(root) / "phases" / "agent-evidence.jsonl"
    for rec in read_log(legacy):
        if rec.get("event") == "read_grounding":
            return True
    return False


def approval(root: Path, key: str) -> Optional[dict]:
    """Согласие человека по ключу (record_approval). None — нет либо отозвано откатом.

    key внутри записи обязан совпадать с запрошенным: переименованная/чужая запись
    не засчитывается (инвариант сохранён с файловой раскладки).

    Отзыв — отдельный вид записи (produced_by:"rollback"), а не удаление: одно согласие
    = один откат, и потребление согласия обязано быть видно в истории. Лог approvals
    проектный, поэтому пофичная граница reopen сюда не дотягивается.
    """
    log = read_log(approvals_path(root))
    # Позиции считаем в обходе, а не через list.index(): две выдачи одного согласия в
    # пределах секунды дают ИДЕНТИЧНЫЕ записи (ts посекундный), и index() возвращал бы
    # позицию первой — свежее согласие после отзыва выглядело бы уже потраченным.
    granted_at, revoked_at = -1, -1
    granted = None
    for i, rec in enumerate(log):
        if _authentic(rec, "approval") and rec.get("key") == key:
            granted, granted_at = rec, i
        elif _authentic(rec, "approval-revoked") and rec.get("key") == key:
            revoked_at = i
    if granted is not None:
        return None if revoked_at > granted_at else granted
    if revoked_at >= 0:
        return None  # согласие лежало файлом старой раскладки и уже потреблено откатом
    legacy = _legacy_marker(approvals_dir(root) / f"{_safe(key)}.json",
                            produced_by="record_approval")
    return legacy if (legacy is None or legacy.get("key") == key) else None


# Классы согласий, которые СНИМАЮТ enforcement либо уничтожают работу: для них
# record_approval требует --evidence с дословной фразой пользователя, gate-guard сверяет её
# с репликами пользователя в транскрипте. Список один на оба слоя: две копии в gate-guard и
# record_approval уже разъехались — `policy-downgrade` доки называли классом с цитатой, а
# код его не знал, и `set quality.tdd false` выписывался без единого слова человека.
#   abandon-<feature>       — archive.py abandon: снимает живой прогон и удаляет его чекпойнты;
#   archive-force-<slug>    — archive.py put --force: то же для прогона с доками;
#   acceptance-<ID>         — ручное подтверждение критерия приёмки заменяет его тест;
#   git-discard             — git reset --hard / clean -f / checkout . стирают незакоммиченное.
CONSENT_PREFIXES = ("gate-override", "rollback", "skip-judges", "policy-repin",
                    "policy-downgrade", "acceptance", "abandon", "archive-force", "git-discard",
                    "security-review", "human-approval", "change-advisory", "jira-create",
                    # pause-<F>: прогон на паузе выпадает из резолва активного — гейты его
                    # фазы перестают действовать. Самовыписанная пауза = сам снял с себя TDD/SoD.
                    "pause",
                    # tech-plan-<F>: утверждение плана техзадачи ЗАДАЁТ скоуп записи (targets)
                    # и разрешённый diff (expected_changes). Самовыписанное согласие = сам себе
                    # расширил, что можно менять, — тот же класс, что снятие гейта.
                    "tech-plan",
                    # forge-ui: ui-plan-<F> — подпись плана секций (задаёт, что строится);
                    # ui-map-<F> — правило в командную карту компонентов (меняет решения всех
                    # будущих экранов); ui-accept-<F> — стоп verify-цикла с открытыми дефектами
                    # (шаг закрывается не по clean); ui-resolve-<F> — человек увидел
                    # эвристические вердикты резолва (low — всегда) и согласился: какой
                    # компонент библиотеки встанет на узел, решает он, а не слабая модель
                    # (привязано к sha256 resolution-report.md). Все четыре — решения, которые
                    # модель не вправе выписать себе сама.
                    "ui-plan", "ui-map", "ui-resolve", "ui-accept",
                    # ui-dsl-scripts-<F>: обход штатного чтения макета скриптами, только с цитатой пользователя.
                    "ui-dsl-scripts",
                    # spec-graph: graph-catalog-<K> — каталог узлов и scope (что вообще станет
                    # заметками; до нарезки); graph-edges-<K> — отчёт связей (какие рёбра граф
                    # утверждает); graph-accept-<K> — приёмка графа (после неё пользователь решает
                    # судьбу плоской спеки); graph-ontology-<K> — локальное расширение онтологии
                    # (меняет схему всего vault). Решения человека — модель их себе не выписывает.
                    "graph-catalog", "graph-edges", "graph-accept", "graph-ontology",
                    # spec-entity-<Имя> — аналитик утвердил имя в форме класса сущностью
                    # предметной области: линтер имён (sdd/impl_names) его больше не валит.
                    # Самовыписанное = модель сама сняла гейт с любого `ClaimService`.
                    "spec-entity",
                    # Согласия ПЛАНА/документа: раньше считались «двигающими прогон вперёд» и шли без
                    # цитаты — модель выписывала их себе сама, и человеческая точка «покажи и спроси»
                    # держалась одной прозой (аудит 2026-11-07). jira-plan — перед созданием задач во
                    # внешнем трекере (необратимо), fix-plan — утверждение фикс-плана, brd/sdd-approved —
                    # закрытие документных гейтов. UI-ключи (ui-spec-approved-*) — отдельной задачей.
                    "jira-plan", "fix-plan", "brd-approved", "sdd-approved", "design-approved",
                    "merge-plan", "edit-plan")


def consent_required(key: str) -> bool:
    """Нужна ли для ключа цитата пользователя (см. CONSENT_PREFIXES). Без учёта регистра:
    `GATE-OVERRIDE-x` записывался без цитаты (гейты такой ключ не спрашивают, но журнал
    согласий не должен содержать «согласие» без слов пользователя)."""
    k = str(key).lower()
    return any(k == p or k.startswith(p + "-") for p in CONSENT_PREFIXES)


# ── Цитата обязана БЫТЬ согласием, а не просто словами пользователя ─────────────────
# Сверка с транскриптом доказывала одно: фразу написал пользователь. Что это ОТВЕТ «да» на
# вопрос о снятии защиты — не проверялось ничем, и согласие собиралось из любой реплики:
# отказ «никогда не откатывай прогон автоматически» проходил как согласие на git-discard,
# постановка задачи — как согласие на что угодно (боевой прогон v0.4.6, E-CONSENT-MINE).
# Поэтому цитата сама обязана выражать согласие: слово согласия, без отрицания перед ним или
# сразу за ним («да нет», «давай не будем»), не вопрос. Список — эвристика, и ошибается он в
# безопасную сторону: на ответе без явного слова модель переспросит, а не выпишет маркер.
CONSENT_WORDS = frozenset((
    "да", "ага", "конечно", "разумеется", "согласен", "согласна", "согласны", "соглашаюсь",
    "подтверждаю", "подтверждаем", "подтверждено", "разрешаю", "разрешаем", "разрешено",
    "одобряю", "одобрено", "утверждаю", "утверждено", "ок", "окей", "ладно", "хорошо",
    # выбранный вариант ask_user_question — инфинитив-кнопка («Утвердить (Рекомендуется)»): на прогоне
    # GLM нажатое «Утвердить» не засчитывалось, и человека спрашивали второй раз о том же
    "утвердить", "утверждаем", "одобрить", "подтвердить", "принять", "разрешить",
    "давай", "давайте", "валяй", "действуй", "делай", "можно",
    # acceptance-<ID>: человек подтверждает, что проверил критерий руками
    "проверено", "проверил", "проверила", "проверили", "работает", "выполнено",
    "принимаю", "принято",
    "yes", "yeah", "yep", "yup", "ok", "okay", "sure", "agree", "agreed", "approve",
    "approved", "confirm", "confirmed", "lgtm", "proceed", "verified", "accepted",
))
CONSENT_PHRASES = ("go ahead", "do it")
NEGATION_WORDS = frozenset((
    "не", "нет", "ни", "никогда", "нельзя", "запрещаю", "запрещено", "отказываюсь", "отказ",
    "отмена", "отменяю", "стоп", "погоди", "подожди",
    "no", "not", "don't", "dont", "never", "nope", "cancel", "stop", "wait",
))
_WORD_RE = re.compile(r"[\w']+")


def consent_words(text: str) -> "list[str]":
    """Слова фразы в нижнем регистре (кавычки-апострофы по краям сняты)."""
    return [w for w in (t.strip("'") for t in _WORD_RE.findall(text.lower())) if w]


def consent_quote_problem(quote: str) -> Optional[str]:
    """Почему фраза не годится как согласие; None — годится.

    Общая проверка обоих слоёв: gate-guard (вдобавок сверяет фразу с транскриптом) и
    record_approval (держит её и мимо харнеса — в батче и когда транскрипта нет)."""
    if "?" in quote:
        return "цитата — вопрос, а не ответ"
    words = consent_words(quote)
    hits = [i for i, w in enumerate(words) if w in CONSENT_WORDS]
    for phrase in CONSENT_PHRASES:
        pw = phrase.split()
        hits += [i for i in range(len(words) - len(pw) + 1) if words[i:i + len(pw)] == pw]
    at = min(hits) if hits else None
    if at is None:
        return ("в цитате нет слова согласия («да», «согласен», «подтверждаю», «разрешаю», "
                "«ок», «давай»…) — это не ответ «да», а просто слова пользователя")
    neg = next((w for w in words[:at] if w in NEGATION_WORDS), None)
    if neg is None and at + 1 < len(words) and words[at + 1] in NEGATION_WORDS:
        neg = words[at + 1]
    if neg is not None:
        return f"в цитате отрицание («{neg}») — это отказ или оговорка, а не согласие"
    return None


def file_sha256(path: Path) -> str:
    """sha256 содержимого файла (привязка согласия/снимка к конкретной версии артефакта)."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


UI_SPEC_APPROVAL = "ui-spec-approved-"


def file_binding(project: Path, path: Path) -> dict:
    """Согласие привязано к содержимому файла. Документы могут жить в отдельном репозитории."""
    try:
        name = path.resolve().relative_to(project).as_posix()
    except ValueError:
        name = path.as_posix()
    return {"bound_file": name, "bound_sha256": file_sha256(path)}


def ui_spec_file(project: Path, key: str) -> Path:
    return feature_docs_dir(project) / safe_slug(key[len(UI_SPEC_APPROVAL):]) / "ui-spec.md"


def design_approval_digest(project: Path, feature: str) -> str:
    """SHA-256 пары канонических артефактов 02-design для этой фичи."""
    return _design_digest(feature_docs_dir(project) / safe_slug(feature))


def _design_digest(directory: Path) -> str:
    return hashlib.sha256(
        bytes.fromhex(file_sha256(directory / "tech-design.md"))
        + bytes.fromhex(file_sha256(directory / "task-plan.json"))
    ).hexdigest()


def design_judge_inputs(directory: Path) -> dict:
    """Хеши артефактов и версия обязательных проверок design-judge."""
    return {"design_sha256": _design_digest(directory),
            "sdd_sha256": file_sha256(directory / "sdd.md"),
            "design_check_version": 1}


def revoke_approval(root: Path, key: str, reason: str = "") -> dict:
    """Потребить/снять согласие (rollback).

    Файл старой раскладки НЕ удаляем: запись отзыва и так перекрывает его при чтении
    (см. approval()), а откат обязан evidence архивировать, а не уничтожать."""
    return _append(approvals_path(root), "approval-revoked", PRODUCERS["approval-revoked"],
                   {"key": key, "reason": reason})


def _safe(key: str) -> str:
    from _project import safe_component
    return safe_component(key)


def _legacy_marker(path: Path, *, produced_by: Optional[str] = None,
                   require_provenance: bool = True) -> Optional[dict]:
    """Файл-маркер старой раскладки. Возвращает его содержимое (или {} для маркеров,
    у которых содержимое никогда не читалось — _origins/overrides)."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        d = json.loads(raw)
    except json.JSONDecodeError:
        return {} if not require_provenance else None
    if not isinstance(d, dict):
        return None
    if require_provenance and produced_by and d.get("produced_by") != produced_by:
        return None
    return d


def has_legacy_layout(root: Path, skill: str, feature: str) -> bool:
    """Есть ли на диске каталоги-маркеры прежней раскладки (для диагностики/доктора)."""
    base = state_dir(root, skill, feature)
    return any((base / d).is_dir() for d in ("_origins", "gates", "judges", "overrides")) \
        or approvals_dir(root).is_dir()
