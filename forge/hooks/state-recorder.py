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

    После корректного объекта продолжаем с его конца, включая вложенные поля и строки.
    """
    if not text:
        return None
    decoder = json.JSONDecoder()
    end = 0
    parsed: list[dict] = []
    for candidate in re.finditer(r"\{", text):
        if candidate.start() < end:
            continue
        try:
            obj, end = decoder.raw_decode(text, candidate.start())
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict):
            parsed.append(obj)
    if not parsed:
        return None
    contract = [o for o in parsed if o.get("step_id") or o.get("pending_questions")
                or o.get("status") in ("needs_input", "needs_scope")]
    return contract[-1] if contract else parsed[-1]


def _read_transcript_tail(path: str, limit: int = 256 * 1024) -> str:
    """Достаёт последний текст ассистента из ограниченного хвоста JSONL."""
    try:
        with Path(path).open("rb") as stream:
            start = max(0, stream.seek(0, os.SEEK_END) - limit)
            stream.seek(start)
            lines = stream.read(limit).splitlines()
    except OSError:
        return ""
    for line in reversed(lines[1:] if start else lines):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("type") not in {"assistant", "model"}:
            continue
        message = record.get("message", record)
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str) and content:
            return content
        blocks = message.get("parts") or content or []
        if isinstance(blocks, list):
            text = "\n".join(part["text"] for part in blocks
                             if isinstance(part, dict) and isinstance(part.get("text"), str)
                             and not part.get("thought") and part.get("type", "text") == "text")
            if text:
                return text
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


def _status_from(obj: dict) -> str | None:
    status = str(obj.get("status") or "").strip().lower()
    if obj.get("pending_questions") or status in ("needs_input", "needs_scope"):
        return None
    for key in ("status", "result", "ok", "passed"):
        v = obj.get(key)
        if isinstance(v, str) and v.strip().lower() in _FAIL_WORDS:
            return "failed"
        if isinstance(v, bool) and v is False:
            return "failed"
    if status in _UNIT_STATUSES:
        return "unit"
    if status == "completed":
        return "completed"
    # Два старых контракта возвращали предметный результат без status.
    if "status" not in obj:
        if obj.get("step_id") == "cover-gaps" and obj.get("coverage_ok") is True:
            return "completed"
        if str(obj.get("step_id")).startswith("00-brd") and obj.get("brd_path"):
            return "completed"
    return None


def _step_active(manifest_path: Path, step_id: str) -> bool:
    from _config_loader import run_is_live
    try:
        manifest = json.loads(manifest_path.read_bytes())
    except (OSError, ValueError):
        return False
    steps = manifest.get("steps") if isinstance(manifest, dict) else None
    return isinstance(steps, list) and any(
        isinstance(step, dict) and step.get("id") == step_id and run_is_live({"steps": [step]})
        for step in steps)


def _owner_run(root: Path, step_id: str, *, owner_slug: str | None = None,
               owner_skill: str | None = None) -> "tuple[str, str] | None":
    """Однозначный владелец шага, с учётом namespace из ответа субагента."""
    try:
        from _project import iter_runs
        owners = []
        for _mt, skill, feature, mp in iter_runs(root):
            if (owner_slug and owner_slug != feature) or (owner_skill and owner_skill != skill):
                continue
            if _step_active(mp, step_id):
                owners.append((skill, feature))
    except Exception:  # noqa: BLE001
        return None
    if not owners:
        return None
    if len(owners) != 1:
        names = ", ".join(f"{skill}/{feature}" for skill, feature in owners)
        print(f"[state-recorder] шаг '{step_id}' неоднозначен ({names}); "
              "укажи feature_slug и skill в ответе субагента", file=sys.stderr)
        return None
    return owners[0]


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
        if isinstance(step_id, str) and step_id:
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
            if status is None:
                return 0
            feature_slug = obj.get("feature_slug")
            run = _owner_run(root, step_id, owner_slug=feature_slug, owner_skill=obj.get("skill"))
            if run is None:
                # Шага нет ни в одном читаемом манифесте: писать некуда. Раньше запись уходила
                # в активный прогон (чужой журнал засорялся origin'ом шага, которого у него
                # нет), а на пустом проекте — в фантомный feature-pipeline/pipeline, который
                # хук сам и создавал (боевой прогон v0.4.6, track F P3-1/P3-2).
                print(f"[state-recorder] не удалось однозначно определить прогон шага '{step_id}'. "
                      "Origin не записан.", file=sys.stderr)
                return 0
            skill, feature = run
            attempt = _record_delivery(root, skill, feature, step_id, data, obj, status)
            if attempt is not None and status != "unit":
                _direct_update(root, skill, feature, step_id, status, obj, attempt)
            return 0

        # No contract: diagnostic only, never invent origin evidence or a namespace.
        print("[state-recorder] финальный JSON не содержит step_id; origin не записан", file=sys.stderr)
        return 0
    except Exception as exc:
        print(f"[state-recorder] ошибка обработки ответа: {exc}", file=sys.stderr)
    return 0


def _record_delivery(root: Path, skill: str, feature: str, step_id: str,
                     data: dict, obj: dict, status: str) -> int | None:
    """Засчитать вызов один раз и только в попытке, в которой он начался."""
    from _project import exclusive_lock, iter_runs, run_paused
    run = (root, skill, feature)
    identity = FE.agent_identity(data)
    identified = identity.keys() - {"session_id"}
    folder = FE.events_path(*run).parent
    with exclusive_lock(folder / "manifest.lock"):
        if run_paused(folder) or not _step_active(folder / "manifest.json", step_id):
            return None
        events = FE.read_events(*run)
        boundary = FE.attempt_boundary(events, step_id)
        for index, kind in FE.agent_events(events, identity):
            if kind != "agent-start" or index <= boundary:
                return None

        # В старых клиентах нет Start. Даже после закрытия или паузы задачи её Stop
        # не может стать подтверждением для следующей задачи с таким же step_id.
        for _, sk, key, path in iter_runs(root, include_paused=True):
            if (sk, key) == (skill, feature):
                continue
            if identified:
                if any(FE.agent_events(FE.read_events(root, sk, key), identity)):
                    return None
            elif not obj.get("feature_slug"):
                other = json.loads(path.read_bytes())
                if any(isinstance(s, dict) and s.get("id") == step_id for s in other.get("steps", [])):
                    print("[state-recorder] нет ID вызова, укажи feature_slug в ответе", file=sys.stderr)
                    return None
        if not identified and boundary >= 0:
            print("[state-recorder] для повторной попытки нужен идентификатор вызова", file=sys.stderr)
            return None

        test_files = obj.get("test_files") if step_id.startswith("04-test-") else None
        extra = {"test_files": [p for p in test_files if isinstance(p, str)]} if isinstance(test_files, list) else {}
        identity.setdefault("agent_transcript_path", data.get("agent_transcript_path"))
        FE.append_event(*run, "agent-failed" if status == "failed" else "origin", step_id=step_id,
                        agent_type=data.get("agent_type"), **identity, **extra)
        return boundary


def _direct_update(root: Path, skill: str, feature: str, step_id: str, status: str, obj: dict,
                   attempt: int) -> None:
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
                 "--step-id", str(step_id), "--status", status, "--expected-attempt", str(attempt),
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
