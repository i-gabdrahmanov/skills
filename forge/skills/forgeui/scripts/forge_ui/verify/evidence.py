"""Связь результата проверки с кадром, адресом реализации и файлами сборки."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .. import track as TR


def executed(directory):
    return any((directory / name).is_file() for name in
               ("snapshot.json", "compare-summary.json", "code-summary.json", "actual.png"))


def pending(directory, last_n):
    if not directory.is_dir():
        return []
    return sorted(int(m[1]) for path in directory.iterdir()
                  if (m := re.fullmatch(r"iter-(\d+)", path.name)) and int(m[1]) > last_n and executed(path))


def problem(root, manifest, name, paths, history):
    if any(not isinstance(h, dict) or not isinstance(h.get("clean"), bool) for h in history):
        return "повреждён verify-state.json: ожидается history[] с clean true/false"
    if not history:
        return None
    last = history[-1]
    number = last.get("iteration", len(history))
    if type(number) is not int or number < 1:
        return "повреждён verify-state.json: неверный номер итерации"
    waiting = pending(paths["verify"], number)
    if waiting:
        return f"итерация {waiting[0]} исполнена, но не записана — нужен forge_ui_verify_state_record"
    return changed(root, manifest, name, paths, last)


def inputs(manifest, name):
    frame = TR.get_frame(manifest, name)
    return {"requirement": (frame.get("requirement") or {}).get("sha256"),
            "frameUrl": frame.get("frameUrl"), "url": TR.implementation_url(manifest, name)}


def build_digest(root: Path, paths: dict):
    """Хеш состояния и содержимого выходов. Переезд папки кадра сам по себе его не меняет."""
    path = paths["buildState"]
    if not path.is_file():
        return None
    data = path.read_bytes()
    build = json.loads(data)
    digest = hashlib.sha256(data)
    outputs = {value for section in build["sections"] for value in section.get("outputs") or []}
    for value in sorted(outputs):
        output = (root / value).resolve()
        output.relative_to(root.resolve())
        digest.update(TR.sha256_file(output).encode("ascii"))
    return digest.hexdigest()


def stamp(root, manifest, name, paths):
    return dict(inputs(manifest, name), build=build_digest(root, paths))


def changed(root, manifest, name, paths, last):
    """Старые записи без отпечатка сохраняются, пока не изменились их входы."""
    try:
        if TR.requirement_status(root, manifest, name) != "ok":
            return "требование отсутствует или изменено"
        now = stamp(root, manifest, name, paths)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "состояние сборки или файлы outputs недоступны"
    previous = last.get("inputs")
    # Legacy entries can attest only to their requirement and addresses.
    if previous is not None and previous != now and previous != inputs(manifest, name):
        return "изменились требование, адрес или сборка"
    return None


def bind_legacy(root, previous, manifest, edit):
    """Перед сменой URL или DSL сохраняем прежние входы старой истории в той же транзакции."""
    names = {f["name"] for f in previous["frames"]}
    for frame in manifest["frames"]:
        name = frame["name"]
        if name not in names or inputs(previous, name) == inputs(manifest, name):
            continue
        path = TR.frame_paths(root, manifest, name)["verifyState"]
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_bytes())
            last = data["history"][-1]
        except (ValueError, TypeError, KeyError, IndexError):
            continue
        if isinstance(last, dict) and "inputs" not in last:
            TR.check_frame_storage(root, manifest, name)
            last["inputs"] = inputs(previous, name)
            edit.write(path, (json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8"))
