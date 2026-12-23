"""Связь результата проверки с кадром, адресом реализации и файлами сборки."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .. import track as TR


def executed(directory):
    return any((directory / name).is_file() for name in
               ("snapshot.json", "compare-summary.json", "code-summary.json", "actual.png",
                "code-defects.json", "e2e-summary.json", "e2e-defects.json", "e2e-junit.xml", "e2e.pending"))


def iteration_number(folder):
    match = re.fullmatch(r"iter-([0-9]+)", folder.name, re.IGNORECASE)
    if not match:
        return None
    number = int(match[1])
    expected = folder.with_name(f"iter-{number}")
    if number < 1 or (folder.name != expected.name and not (expected.is_dir() and expected.samefile(folder))):
        raise ValueError(f"iterationDir: неверное имя {folder.name}, нужен iter-N без ведущих нулей (N ≥ 1)")
    return number


def pending(directory, last_n, error=ValueError):
    if not directory.is_dir():
        return []
    try:
        return sorted({n for path in directory.iterdir() if path.is_dir() and executed(path)
                       and (n := iteration_number(path)) is not None and n > last_n})
    except (ValueError, OSError) as exc:
        raise error(str(exc)) from exc


def valid_entry(item):
    return (isinstance(item, dict) and type(item.get("iteration")) is int
            and item["iteration"] > 0 and isinstance(item.get("clean"), bool))


def ensure_writable(paths, directory, error):
    real = directory.resolve()
    base = paths["verify"].resolve()
    if base not in real.parents:
        return
    folder = base / real.relative_to(base).parts[0]
    try:
        number = iteration_number(folder)
    except (ValueError, OSError) as exc:
        raise error(str(exc)) from exc
    if not paths["verifyState"].is_file():
        return
    try:
        history = json.loads(paths["verifyState"].read_bytes())["history"]
        if not isinstance(history, list) or not all(map(valid_entry, history)):
            raise ValueError("history")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise error("повреждён verify-state.json") from exc
    if number is not None and number <= max((h["iteration"] for h in history), default=0):
        raise error("итерация уже записана — открой новую через forge_ui_verify_state")


def problem(root, manifest, name, paths, history):
    if not all(map(valid_entry, history)):
        return "повреждён verify-state.json: ожидается history[] с iteration и clean true/false"
    if not history:
        return None
    last = history[-1]
    number = last["iteration"]
    try:
        waiting = pending(paths["verify"], number)
    except ValueError as exc:
        return str(exc)
    if waiting:
        return f"итерация {waiting[0]} исполнена, но не записана — нужен forge_ui_verify_state_record"
    return changed(root, manifest, name, paths, last)


def inputs(manifest, name):
    frame = TR.get_frame(manifest, name)
    return {"scope": frame.get("scope") or "change", "open": digest(frame.get("open") or {}),
            "requirement": (frame.get("requirement") or {}).get("sha256"),
            "frameUrl": frame.get("frameUrl"), "url": TR.implementation_url(manifest, name)}


def source_paths(root: Path, outputs: list) -> list:
    found = []
    dirs = sorted({str(Path(o).parent) for o in outputs} | {str(Path(o).parent.parent) for o in outputs})
    for d in dirs:
        for name in ("mocks.ts", "mocks.tsx", "mocks.js"):
            rel = (Path(d) / name).as_posix()
            if rel not in outputs and rel not in found and (root / rel).is_file():
                found.append(rel)
    return outputs + found


def source_sections(root, manifest, frame, current):
    from .. import baseline as BL
    if TR.is_page(frame):
        layers = [[{"id": "page", "outputs": sorted(frame["sources"])}]]
    else:
        layers = BL.version_sections(root, manifest, frame["name"])
    return BL.code_sections(layers + [current])


def build_digest(root: Path, paths: dict, manifest: dict, frame: dict):
    """Текущие outputs обязательны. Удалённые ревизией файлы старых версий код-гейт пропускает."""
    path = paths["buildState"]
    exists = path.is_file()
    data = path.read_bytes() if exists else b""
    sections = json.loads(data)["sections"] if exists else []
    required = {value for section in sections for value in section.get("outputs") or []}
    sources = source_sections(root, manifest, frame, [s for s in sections if s.get("outputs")])
    outputs = sorted({o for s in sources for o in s["outputs"]})
    result = hashlib.sha256(data)
    for value in source_paths(root, outputs):
        output = (root / value).resolve()
        output.relative_to(root.resolve())
        if value in required or output.is_file():
            result.update(digest([value, TR.sha256_file(output)]).encode("ascii"))
    return result.hexdigest() if data or outputs else None


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def measurement(root, manifest, name, paths):
    from .. import build_state as BS
    reuse = []
    frame = TR.get_frame(manifest, name)
    if paths["plan"].is_file():
        from .. import outline
        plan = json.loads(paths["plan"].read_bytes())
        if paths["canonical"].is_file() or plan.get("projectReuse"):
            _, _, _, env, _ = outline._load(root, manifest["track"], frame["name"])
            reuse = BS.checked_reuse(root, paths, plan, env["root"])
    return dict(inputs(manifest, name), build=build_digest(root, paths, manifest, frame), projectReuse=digest(reuse))


def stamp(root, manifest, name, paths, loaded=None):
    from . import decisions
    if loaded is None:
        loaded = decisions.load(root, manifest, name)
    return dict(measurement(root, manifest, name, paths),
                decisions=digest([loaded["decisions"], loaded["marks"]]))


def changed(root, manifest, name, paths, last):
    try:
        if TR.requirement_status(root, manifest, name) != "ok":
            return "требование отсутствует или изменено"
        now = stamp(root, manifest, name, paths)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return f"не удалось проверить входы: {exc}"
    if last.get("inputs") != now:
        return "нет актуального отпечатка входов проверки — нужна новая итерация"
    return None
