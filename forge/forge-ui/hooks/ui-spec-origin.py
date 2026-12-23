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
        if (value.get("isError") or value.get("is_error") or value.get("error")
                or value.get("success") is False or value.get("status") in ("failed", "error", "async_launched", "cancelled")):
            return None
        if "step_id" in value:
            return value
        for key in ("llmContent", "content", "output", "result", "text", "response"):
            if key in value:
                return _agent_result(value[key])
        return None
    if isinstance(value, list):
        text = "\n".join(part if isinstance(part, str) else part["text"] for part in value
                         if isinstance(part, str) or (isinstance(part, dict) and part.get("type", "text") == "text"
                                                     and isinstance(part.get("text"), str)))
        return recorder["_extract_json"](text)
    return None


def _record_agent_result(data: dict) -> None:
    if data.get("hook_event_name") not in ("PostToolUse", "postToolUse"):
        return
    if (data.get("tool_name") not in ("agent", "Agent", "Task") or data.get("error")
            or data.get("is_error") or data.get("isError")):
        return
    response = data.get("tool_response", data.get("tool_result"))
    obj = _agent_result(response)
    if not obj or obj.get("step_id") != "ui-spec" or obj.get("judge"):
        return
    if (obj.get("status") != "completed" or obj.get("pending_questions") or obj.get("skill", "forgeui") != "forgeui"
            or recorder["_status_from"](obj) != "completed"):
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
