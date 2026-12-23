#!/usr/bin/env python3
"""state-recorder.py — SubagentStop-хук: авто-запись результата субагента в pipeline-state.

Снимает зависимость пайплайна от того, что МОДЕЛЬ сама вызовет update.py после субагента.

Логика (детерминированная, без угадывания):
  1. Берём финальный JSON субагента — из last_assistant_message, иначе из хвоста
     agent_transcript_path (последний валидный ```json``` блок или {…}).
  2. Если в нём есть поле "step_id" (контракт субагентов пайплайна) — пишем шаг напрямую
     через update.py в namespace прогона, которому принадлежит шаг (каждый SubagentStop —
     отдельный процесс, поэтому буферизация между вызовами невозможна; прежний FlushGate
     был мёртвым кодом).
  3. Если step_id нет — origin и состояние не пишем, сообщаем диагностическую причину в stderr. Никакого
     дампа вывода на диск: субагенты вне контракта пайплайна не оставляют артефактов.

Никогда не роняет прогон: всегда exit 0 (это пост-событие, блокировать смысла нет).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

# Используем _project.py для стабильного разрешения путей
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _project import skills_dir, resolve_skill_path, active_feature as _active_feature
import forge_events as FE

SKILL = "feature-pipeline"
SKILLS_DIR = skills_dir()
UPDATE = resolve_skill_path("pipeline-state", "scripts", "update.py")

_FAIL_WORDS = {"fail", "failed", "error", "blocked", "false"}


def _resolve_active_feature(root: Path) -> str:
    """Активная фича = самый свежий manifest (делегирует в _project.active_feature).

    feature-pipeline namespace'ит state по slug, поэтому передавать update.py пустую
    строку или дефолт 'pipeline' нельзя — иначе запись уходит не в тот namespace.
    """
    return _active_feature(root, SKILL)


def _project_root(cwd: str) -> Path:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd or None, capture_output=True, text=True, timeout=3,
        )
        top = out.stdout.strip()
        if out.returncode == 0 and top:
            return Path(top)
    except Exception:
        pass
    return Path(cwd or os.getcwd())


def _extract_json(text: str) -> dict | None:
    """ФИНАЛЬНЫЙ ответ субагента: последний JSON-объект верхнего уровня, отвечающий контракту
    пайплайна (есть `step_id`); если такого нет — просто последний валидный объект.

    Раньше кандидаты сортировались ПО ДЛИНЕ и брался самый длинный. Субагенты печатают в ответе
    не только контрактный JSON: вывод record_gate, отчёт покрытия, эхо task-plan. Любой из них
    длиннее контрактного (тот короткий: step_id/status/пара полей) — и «финальным ответом»
    становился он. `step_id` в нём нет → хук молча не делал НИЧЕГО: ни origin-evidence, ни
    закрытия шага. Фаза оставалась открытой, хотя субагент отработал.

    Вложенные объекты отбрасываются по СПАНУ (а не по длине): иначе `{"step_id": …,
    "coverage": {…}}` мог отдать внутренний объект и потерять и step_id, и status.
    """
    if not text:
        return None
    parsed: list[dict] = []
    decoder = json.JSONDecoder()
    pos = 0
    while pos < len(text):
        # Decode complete values, including escaped quotes/braces in strings.
        # Skip an entire valid container so its nested objects cannot impersonate a result.
        m = re.search(r"[\[{]", text[pos:])
        if m is None:
            break
        start = pos + m.start()
        try:
            obj, end = decoder.raw_decode(text, start)
        except ValueError:
            pos = start + 1
            continue
        if isinstance(obj, dict):
            parsed.append(obj)
        pos = end
    if not parsed:
        return None
    contract = [o for o in parsed if o.get("step_id")]
    return contract[-1] if contract else parsed[-1]


def _read_transcript_tail(path: str, limit: int = 20000) -> str:
    try:
        data = Path(path).read_text(encoding="utf-8", errors="replace")
        messages = []
        for line in data.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            message = event.get("message") if isinstance(event.get("message"), dict) else event
            if event.get("type") == "assistant" or message.get("role") == "assistant":
                value = _message_text(message.get("content"))
                messages.append(value)
        # An earlier assistant result must not close the current step.
        return messages[-1][-limit:] if messages else data[-limit:]
    except Exception:
        return ""


def _message_text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(v["text"] for v in value if isinstance(v, dict)
                         and v.get("type") == "text" and isinstance(v.get("text"), str))
    if isinstance(value, dict):
        return _message_text(value.get("content"))
    return ""


_UNIT_STATUSES = frozenset(("unit", "unit-done", "progress"))


def _status_from(obj: dict) -> str:
    for key in ("status", "result", "ok", "passed"):
        v = obj.get(key)
        if isinstance(v, str) and v.strip().lower() in _FAIL_WORDS:
            return "failed"
        if isinstance(v, bool) and v is False:
            return "failed"
    return "completed"


def _owner_run(root: Path, step_id: str) -> "tuple[str, str] | None":
    """(skill, feature) прогона, в манифесте которого ЕСТЬ этот шаг; None — такого нет."""
    try:
        from _project import iter_runs
        from _config_loader import run_is_live
        owners = []
        for _mt, skill, feature, mp in iter_runs(root):           # свежие первыми
            try:
                man = json.loads(mp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            steps = man.get("steps") if isinstance(man, dict) else None
            if isinstance(steps, list) and any(isinstance(s, dict) and s.get("id") == step_id
                                               for s in steps):
                owners.append((run_is_live(man), skill, feature))
    except Exception:  # noqa: BLE001
        return None
    if not owners:
        return None
    live = [o for o in owners if o[0]]
    _, skill, feature = (live or owners)[0]
    return skill, feature


def _ui_spec_owner(root: Path, obj: dict) -> tuple[str, bool] | None:
    """Оба хука выбирают одну задачу по ключу и статусу самого ui-spec."""
    from _config_loader import run_is_live
    from _project import iter_runs

    if obj.get("skill", "forgeui") != "forgeui":
        return None
    owners = []
    for _, _, key, path in iter_runs(root, skill="forgeui"):
        if "feature" in obj and obj["feature"] != key:
            continue
        try:
            manifest = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        steps = manifest.get("steps") if isinstance(manifest, dict) else None
        if not isinstance(steps, list):
            continue
        for step in steps:
            if isinstance(step, dict) and step.get("id") == "ui-spec":
                owners.append((key, run_is_live({"steps": [step]})))
    live = [owner for owner in owners if owner[1]]
    # Если первый хук уже закрыл шаг, второй ещё может оставить идентификатор доставки.
    candidates = live or owners
    return candidates[0] if len(candidates) == 1 else None


def _record_ui_spec_origin(root: Path, obj: dict, data: dict, *, post: bool = False) -> str | None:
    """Вернуть ключ для update.py только при новой доставке в активный шаг."""
    from _project import exclusive_lock

    owner = _ui_spec_owner(root, obj)
    if not owner:
        print("[state-recorder] ui-spec: не найден единственный активный прогон для ответа agent", file=sys.stderr)
        return None
    feature, active = owner
    run = (root, "forgeui", feature)
    call_id = data.get("tool_use_id") or data.get("tool_call_id")
    if post:
        payload = dict(source="PostToolUse", tool_name=data["tool_name"], tool_use_id=call_id)
        id_key = "tool_use_id"
    else:
        payload = dict(agent_id=data.get("agent_id"), agent_type=data.get("agent_type"),
                       agent_transcript_path=data.get("agent_transcript_path"), tool_use_id=call_id)
        id_key = "agent_id" if data.get("agent_id") else "tool_use_id"
    with exclusive_lock(FE.events_path(*run).with_name("manifest.lock")):
        events = FE.read_events(*run)
        origin = FE.origin(*run, "ui-spec", events)
        delivery = payload[id_key]
        for event in events:
            if event.get("step_id") != "ui-spec" or event.get("kind") not in ("origin", "origin-delivery"):
                continue
            if delivery and event.get(id_key) == delivery and event.get("source") == payload.get("source"):
                return None
            if origin is None and call_id and event.get("tool_use_id") == call_id:
                return None  # вызов до reopen не может снова подтвердить шаг через другой хук
        if origin is not None:
            if delivery:
                FE.append_event(*run, "origin-delivery", step_id="ui-spec", **payload)
        elif active:
            FE.append_event(*run, "origin", step_id="ui-spec", **payload)
            if post:
                print(f"[state-recorder] ui-spec ({feature}): origin записан по ответу agent", file=sys.stderr)
        return feature if active else None


def main() -> int:
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            return 0
        print("[state-recorder] SubagentStop получен", file=sys.stderr)

        # Закрываем границу субагента (её открыл context-injector на SubagentStart). Снимаем
        # ДО всей остальной обработки: даже если разбор JSON-выхода ниже уйдёт в return,
        # маркер обязан быть снят, иначе actor-гейт останется выключенным до конца сессии.
        try:
            import subagent_scope
            subagent_scope.leave(str(data.get("session_id") or ""),
                                 str(data.get("agent_id") or ""),
                                 str(data.get("agent_type") or ""))
        except Exception:
            pass

        root = _project_root(data.get("cwd", ""))

        text = _message_text(data.get("last_assistant_message"))
        obj = _extract_json(text)
        if obj is None or not obj.get("step_id"):
            fallback = _extract_json(_read_transcript_tail(data.get("agent_transcript_path", "")))
            if fallback and fallback.get("step_id"):
                obj = fallback

        if not isinstance(obj, dict):
            print("[state-recorder] SubagentStop получен, но финальный JSON с step_id не найден; origin не записан", file=sys.stderr)
            return 0
        judge_name = obj.get("judge")
        if isinstance(judge_name, str) and judge_name in FE.SCOPED_JUDGES:
            # step_id вердикта адресует проверяемую задачу. Запись вердикта делает run_judge.
            return 0

        step_id = obj.get("step_id")
        if step_id:
            status = _status_from(obj)
            # Единица работы шага (spec-graph: черновик файла, связи заметки, карточка): субагент
            # отчитывается о своей части, а шаг закрывает оркестратор по гейту. Origin пишем —
            # шаг прошёл через субагентов, — но update.py не зовём: закрывать шаг нечем.
            unit = str(obj.get("status") or "").strip().lower() in _UNIT_STATUSES
            if step_id == "ui-spec":
                feature = _record_ui_spec_origin(root, obj, data)
                if feature and not unit:
                    _direct_update(root, "forgeui", feature, step_id, status, obj)
                return 0
            run = _owner_run(root, str(step_id))
            if run is None:
                # Шага нет ни в одном читаемом манифесте: писать некуда. Раньше запись уходила
                # в активный прогон (чужой журнал засорялся origin'ом шага, которого у него
                # нет), а на пустом проекте — в фантомный feature-pipeline/pipeline, который
                # хук сам и создавал (боевой прогон v0.4.6, track F P3-1/P3-2).
                print(f"[state-recorder] шаг '{step_id}' не найден ни в одном манифесте "
                      f"прогона — evidence не записано", file=sys.stderr)
                return 0
            skill, feature = run
            # Evidence-маркер происхождения: пишем ДО update.py, т.к. его _check_subagent_origin
            # теперь требует наличия _origins/<step_id>.json (а не доверяет --closed-by).
            # Это единственное место, где маркер рождается — на реальном SubagentStop.
            _write_origin_marker(root, skill, feature, step_id, data, obj)
            if unit:
                return 0
            # SubagentStop вызывается отдельным процессом на каждый шаг — буферизация
            # между вызовами невозможна (была мёртвая абстракция FlushGate). Пишем напрямую.
            _direct_update(root, skill, feature, step_id, status, obj)
            return 0

        # No contract: diagnostic only, never invent origin evidence or a namespace.
        print("[state-recorder] финальный JSON не содержит step_id; origin не записан", file=sys.stderr)
        return 0
    except Exception as e:
        print(f"[state-recorder] ошибка обработки SubagentStop: {type(e).__name__}: {e}", file=sys.stderr)
        return 0
    return 0


def _write_origin_marker(root: Path, skill: str, feature: str, step_id: str, data: dict, output: dict | None = None) -> None:
    """Записать evidence «шаг закрыл реальный SubagentStop» — строкой в журнал прогона.
    update._check_subagent_origin требует его для subagent-фаз.

    Раньше это был отдельный файл _origins/<step_id>.json — по файлу на шаг, содержимое
    которого читатель не смотрел вовсе (чистый .exists()). Теперь одна строка с провенансом,
    и свёртка её проверяет. Никогда не роняет прогон (хук пост-событийный)."""
    test_files = (output or {}).get("test_files") if step_id.startswith("04-test-") else None
    extra = {"test_files": [p for p in test_files if isinstance(p, str)]} if isinstance(test_files, list) else {}
    try:
        FE.append_event(root, skill, feature, "origin",
                        step_id=step_id,
                        agent_id=data.get("agent_id"),
                        agent_type=data.get("agent_type"),
                        agent_transcript_path=data.get("agent_transcript_path"), **extra)
    except Exception as e:
        print(f"[state-recorder] не удалось записать origin-evidence для '{step_id}': {e}",
              file=sys.stderr)


def _direct_update(root: Path, skill: str, feature: str, step_id: str, status: str, obj: dict) -> None:
    """Прямая запись в pipeline-state (fallback, когда FlushGate неактивен).

    Пишет в namespace прогона, которому принадлежит шаг (--skill/--feature, см. _owner_run),
    чтобы обслуживать и feature-pipeline, и forgefix. Ошибки не глушим: при ненулевом коде
    логируем stderr update.py (иначе судейная блокировка остаётся незаметной).
    """
    if UPDATE.exists():
        try:
            r = subprocess.run(
                [sys.executable, "-X", "utf8", str(UPDATE),
                 "--project", str(root), "--skill", skill, "--feature", feature,
                 "--step-id", str(step_id), "--status", status,
                 # SubagentStop → запись пришла ОТ субагента: снимает блок «фаза должна идти
                 # через agent()» в update._check_subagent_origin (бывший subagent-enforcer).
                 "--closed-by", "subagent",
                 "--output-json", json.dumps(obj, ensure_ascii=False)],
                capture_output=True, text=True, encoding="utf-8", timeout=20,
            )
            if r.returncode == 3:
                # ESCALATE от брейка ре-итераций (quality.max_step_reopens) — печатаем
                # баннер целиком, чтобы оркестратор увидел «стоп-и-спроси», а не глухой rc=3.
                print(f"[state-recorder] ⛔ ESCALATE (exit 3) от update.py для шага "
                      f"'{step_id}' (feature={feature}):\n{(r.stderr or '').strip()}",
                      file=sys.stderr)
            elif r.returncode != 0:
                print(f"[state-recorder] update.py failed for step '{step_id}' "
                      f"(feature={feature}, rc={r.returncode}): "
                      f"{(r.stderr or '').strip()[:500]}", file=sys.stderr)
        except Exception as e:
            print(f"[state-recorder] update.py error for step '{step_id}': {e}",
                  file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
