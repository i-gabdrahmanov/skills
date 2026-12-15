"""Разрешение на создание минимальной Java-сигнатуры в активном шаге RED."""
from __future__ import annotations

import json
import re
from pathlib import Path

import forge_events as FE
import risk_ladder as R

_ID = r"[A-Za-z_$][\w$]*"
_QUALIFIED = rf"{_ID}(?:\.{_ID})*"
_TYPE = rf"{_QUALIFIED}(?:\[\])*"
_PARAM = rf"{_TYPE}\s+{_ID}"
_METHOD = re.compile(
    rf"(?:public|protected|private)\s+((?:static\s+)?{_TYPE}\s+)?({_ID})"
    rf"\(\s*(?:{_PARAM}(?:\s*,\s*{_PARAM})*)?\s*\)\s*"
    r"\{\s*throw\s+new\s+java\.lang\.UnsupportedOperationException\(\);\s*\}\s*"
)
_CLASS = re.compile(rf"(?:package\s+({_QUALIFIED});\s*)?public\s+class\s+({_ID})\s*\{{(.*)\}}", re.S)


def allows(root: Path, cwd: str, tool: str, payload: dict) -> bool:
    if tool not in ("Write", "WriteFile", "write_file"):
        return False
    target = payload.get("file_path") or payload.get("path")
    content = payload.get("content")
    if not isinstance(target, str) or not isinstance(content, str) or len(content) > 16000:
        return False
    step = R.current_step_id(root) or ""
    if not step.startswith("04-test-"):
        return False
    manifest = R.active_manifest(root)
    if not manifest:
        return False
    try:
        path = (Path(cwd or root) / target).resolve()
        relative = path.relative_to(root.resolve()).as_posix()
        _, separator, java_path = ("/" + relative).partition("/src/main/java/")
        if not separator:
            return False
        if path.exists() or "\\" in content:
            return False
        match = _CLASS.fullmatch(content.strip())
        if not match:
            return False
        package, cls, body = match.groups()
        expected = (package.replace(".", "/") + "/" if package else "") + cls + ".java"
        if java_path != expected:
            return False
        body = body.strip()
        while body:
            method = _METHOD.match(body)
            if not method or (method.group(1) is None and method.group(2) != cls):
                return False
            body = body[method.end():]
        from _project import feature_docs_dir
        skill, feature = manifest.parent.parent.name, manifest.parent.name
        origin = FE.origin(root, skill, feature, step) or {}
        if not any(isinstance(p, str) and not Path(p).is_absolute() and ".." not in Path(p).parts
                   and "/src/test/" in ("/" + p) and (root / p).is_file()
                   for p in origin.get("test_files", [])):
            return False
        plan = json.loads((feature_docs_dir(root) / feature / "task-plan.json").read_text(
            encoding="utf-8"))
        return any(task.get("id") == step.removeprefix("04-test-")
                   and relative in task.get("artifacts", []) for task in plan.get("tasks", []))
    except (OSError, ValueError, TypeError):
        return False
