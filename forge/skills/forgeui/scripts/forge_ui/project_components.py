"""Index exported project TS/TSX components alongside (not instead of) the design system."""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import ds_requirements as DS
from .ds import merge

INDEX = Path(".forge-ui/project-components.json")


def build(root: Path, paths: list) -> dict:
    root = Path(root).resolve()
    if not paths:
        raise ValueError("укажите каталоги глобальных компонентов через --paths")
    candidates, skipped = DS.discover(root, paths, "sources")
    entries = DS.read_entries(root, candidates, skipped)
    components = []
    warnings = []
    for entry in entries:
        facts, ok = DS.scan_py(entry)
        if not ok:
            warnings.append(f"неполный разбор {entry.path}")
        # Each file has its own namespace: identically named components must not merge.
        parsed = merge.merge([facts])
        exported = {c["name"]: c for c in facts["components"]}
        for name, component in sorted(parsed["components"].items()):
            if name not in exported:
                continue
            contract = component["contract"]
            components.append({"id": entry.path + "#" + name, "name": name, "file": entry.path,
                               "props": contract["props"], "propsClosed": contract["propsClosed"],
                               "description": exported[name].get("doc"),
                               "import": contract["import"], "details": component["details"]})
        warnings.extend(parsed["warnings"])
    if not components:
        raise ValueError("экспортируемые компоненты не найдены: поддержаны именованные TS/TSX-компоненты и .d.ts; уточните пути")
    document = {"schema": 1, "scanPaths": paths, "sha256": DS.sources_hash(entries),
                "components": sorted(components, key=lambda c: c["id"]),
                "warnings": warnings, "skipped": skipped}
    DS._write(root, INDEX, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    return {"index": INDEX.as_posix(), "components": len(components), "files": len(entries),
            "warnings": warnings[:20], "skipped": skipped[:20],
            "next": "поиск через --query; перед переиспользованием проверь исходник, public export и import проекта"}


def query(root: Path, text: str, limit: int = 8) -> dict:
    root = Path(root).resolve()
    document = json.loads((root / INDEX).read_text(encoding="utf-8"))
    if document.get("schema") != 1:
        raise ValueError("неизвестная схема индекса — перестройте индекс")
    candidates, skipped = DS.discover(root, document["scanPaths"], "sources")
    if DS.sources_hash(DS.read_entries(root, candidates, skipped)) != document["sha256"]:
        raise ValueError("индекс устарел: компоненты добавлены, изменены или удалены — повторите --paths")
    if not text.strip():
        raise ValueError("--query не должен быть пустым")
    terms = set(re.findall(r"\w+", re.sub(r"([a-z])([A-Z])", r"\1 \2", text).casefold()))
    hits = []
    for component in document["components"]:
        fields = " ".join((component["name"], component["file"], str(component.get("description") or "")))
        hay = re.sub(r"([a-z])([A-Z])", r"\1 \2", fields).casefold()
        score = 100 if text.casefold() == component["name"].casefold() else 0
        score += sum(10 for word in terms if word in hay)
        if score:
            hits.append(dict(component, score=score))
    hits.sort(key=lambda c: (-c["score"], c["id"]))
    return {"candidates": hits[:limit], "total": len(hits), "truncated": len(hits) > limit,
            "note": "Совпадение имени — кандидат. Проверь поведение и пропсы, импорт возьми из public export/кода. "
                    "После подтверждения пользователя добавь правило карты с outcome: component; local означает новую реализацию."}
