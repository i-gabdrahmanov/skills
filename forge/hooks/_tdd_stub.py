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
_DECL = re.compile(rf"(?:package\s+({_QUALIFIED});\s*)?public\s+(class|interface)\s+({_ID})\s*\{{(.*)\}}", re.S)
_ABSTRACT_METHOD = re.compile(
    rf"(?:public\s+)?{_TYPE}\s+{_ID}\(\s*(?:{_PARAM}(?:\s*,\s*{_PARAM})*)?\s*\)\s*;\s*"
)
_TYPE_ARGS = re.compile(rf"(?<=[\w$])<\s*{_TYPE}(?:\s*,\s*{_TYPE})*\s*>")
_INTERFACE_METHOD = re.compile(
    rf"(?:public\s+)?default\s+({_TYPE})\s+({_ID})"
    rf"\(\s*(?:{_PARAM}(?:\s*,\s*{_PARAM})*)?\s*\)\s*"
    r"\{\s*throw\s+new\s+java\.lang\.UnsupportedOperationException\(\);\s*\}\s*"
)
_JAVA_NON_CODE = re.compile(
    r'//[^\n]*|/\*.*?\*/|"(?:[^"\\\r\n]|\\.)*"|\'(?:[^\'\\\r\n]|\\.)*\'', re.S
)


def _erase_types(signature: str) -> str:
    """Снять только списки типов, сохранив строгую проверку тела и имени метода."""
    for _ in range(8):
        simple = _TYPE_ARGS.sub("", signature)
        if simple == signature:
            break
        signature = simple
    return signature


def _adds_signature(source: str, replacement: str, filename: str) -> bool:
    """Разрешён только новый метод непосредственно перед закрытием внешнего типа."""
    if '"""' in source or re.search(r"\\u+[\da-fA-F]{4}", source):
        return False
    code = _JAVA_NON_CODE.sub(lambda m: " " * len(m[0]), source)
    type_header = re.search(rf"\bpublic\s+(?:(?:abstract|final)\s+)?"
                            rf"(class|interface)\s+{re.escape(filename)}\b[^{{]*\{{", code)
    if not type_header or "{" in code[:type_header.start()]:
        return False
    depth = 1
    closing = None
    for token in re.finditer(r"[{}]", code[type_header.end():]):
        depth += 1 if token[0] == "{" else -1
        if depth == 0:
            closing = type_header.end() + token.start()
            break
    if closing is None or code[closing + 1:].strip():
        return False
    if not replacement.startswith(source[:closing]) or not replacement.endswith(source[closing:]):
        return False
    inserted = replacement[closing:len(replacement) - (len(source) - closing)].strip()
    pattern = _METHOD if type_header[1] == "class" else _INTERFACE_METHOD
    method = pattern.fullmatch(_erase_types(inserted))
    return bool(method and method[1])


def allows(root: Path, cwd: str, tool: str, payload: dict) -> bool:
    if tool not in ("Write", "WriteFile", "write_file"):
        return False
    target = payload.get("file_path") or payload.get("path")
    content = payload.get("content")
    if not isinstance(target, str) or not isinstance(content, str) or len(content) > 16000:
        return False
    manifest = R.active_manifest(root)
    if not manifest:
        return False
    try:
        path = (Path(cwd or root) / target).resolve()
        relative = path.relative_to(root.resolve()).as_posix()
        _, separator, java_path = ("/" + relative).partition("/src/main/java/")
        if not separator or path.suffix != ".java":
            return False
        if path.is_file():
            if not _adds_signature(path.read_bytes().decode("utf-8"), content, path.stem):
                return False
        else:
            if "\\" in content:
                return False
            match = _DECL.fullmatch(content.strip())
            if not match:
                return False
            package, kind, cls, body = match.groups()
            expected = (package.replace(".", "/") + "/" if package else "") + cls + ".java"
            if java_path != expected:
                return False
            body = _erase_types(body.strip())
            while body:
                method = _METHOD.match(body) if kind == "class" else _ABSTRACT_METHOD.match(body)
                if not method or (kind == "class" and method[1] is None and method[2] != cls):
                    return False
                body = body[method.end():]
        from _project import feature_docs_dir
        skill, feature = manifest.parent.parent.name, manifest.parent.name
        plan = json.loads((feature_docs_dir(root) / feature / "task-plan.json").read_text(
            encoding="utf-8"))
        # У нескольких задач может быть готов RED. Разрешение выдаёт только владелец
        # запланированного пути. Короткий путь допустим в одномодульном проекте.
        paths = {relative}
        if relative.startswith("src/main/java/"):
            paths.add(java_path)
        ready = set(R.ready_step_ids(root))
        candidates = {f"04-test-{task['id']}" for task in plan.get("tasks", [])
                      if isinstance(task, dict) and task.get("id")
                      and any(isinstance(a, str) and a.replace("\\", "/").removeprefix("./") in paths
                              for a in task.get("artifacts", []))} & ready
        if len(candidates) != 1:
            return False
        step = candidates.pop()
        origin = FE.origin(root, skill, feature, step) or {}
        return any(isinstance(p, str) and not Path(p).is_absolute() and ".." not in Path(p).parts
                   and "/src/test/" in ("/" + p) and (root / p).is_file()
                   for p in origin.get("test_files", []))
    except (OSError, ValueError, TypeError):
        return False
