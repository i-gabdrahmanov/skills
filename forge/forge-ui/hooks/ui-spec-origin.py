#!/usr/bin/env python3
"""Подтверждение ui-spec по ответу agent, если рантайм не доставил SubagentStop.

Только для поставки forge-ui. Закрытие шага, гейт и согласование остаются в update.py.
"""
from __future__ import annotations

import json
from pathlib import Path
import runpy
import sys

HOOKS = Path(__file__).resolve().parent
sys.path.insert(0, str(HOOKS))

# Используем тот же разбор финального ответа, что и основной обработчик SubagentStop.
recorder = runpy.run_path(str(HOOKS / "state-recorder.py"))


def _agent_result(value):
    """Только вывод вызова agent. Не ищем JSON в промпте, метаданных или общем транскрипте."""
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except ValueError:
            return recorder["_extract_json"](value)
        return _agent_result(decoded) if isinstance(decoded, (dict, list)) else None
    if isinstance(value, dict):
        if recorder["_blocked_result"](value):
            return None
        if "step_id" in value:
            return value
        for key in ("llmContent", "content", "output", "result", "text", "response"):
            if key in value:
                return _agent_result(value[key])
        return None
    if isinstance(value, list):
        return recorder["_extract_json"](recorder["_message_text"](value))
    return None


def _record_agent_result(data: dict) -> None:
    if data.get("hook_event_name") not in ("PostToolUse", "postToolUse"):
        return
    if (data.get("tool_name") not in ("agent", "Agent", "Task") or data.get("error")
            or data.get("is_error") or data.get("isError")):
        return
    response = data.get("tool_response", data.get("tool_result"))
    obj = _agent_result(response)
    if not obj or obj.get("step_id") != "ui-spec":
        return
    root = recorder["_project_root"](data.get("cwd", ""))
    recorder["_record_ui_spec_origin"](root, obj, data, post=True)


if __name__ == "__main__" and HOOKS.parent.name == "forge-ui":
    try:
        payload = json.load(sys.stdin)
        if isinstance(payload, dict):
            _record_agent_result(payload)
    except Exception as exc:
        print(f"[ui-spec-origin] ошибка обработки события: {exc}", file=sys.stderr)
