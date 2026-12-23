"""Read-only implementation discovery before init; suggestions always need user choice."""
from __future__ import annotations

import re
from pathlib import Path

SYSTEMS = ("rm-oc", "sbol-pro", "other")
SKIP = {"node_modules", ".git", "dist", "build", "coverage", ".next"}
EXTENSIONS = {".tsx", ".jsx", ".ts", ".js", ".vue"}


def discover(root: Path, context: dict) -> dict:
    root = Path(root).resolve()
    src = root / "src"
    text = "\n".join(context.get(k, "") for k in ("analytics", "task", "similarTask", "query"))
    # Exact literals (labels/routes/identifiers) are evidence, never proof of rendering.
    terms = list(dict.fromkeys(re.findall(r"[\w/-]{4,}", text.lower())))[:80]
    candidates = []
    visited = 0
    truncated = False
    stack = [src] if src.is_dir() and not src.is_symlink() else []
    while stack:
        directory = stack.pop()
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            continue
        for path in entries:
            visited += 1
            if visited > 5000:
                truncated = True
                break
            if path.is_symlink():
                continue
            if path.is_dir():
                if path.name not in SKIP and not path.name.startswith("."):
                    stack.append(path)
                continue
            if path.suffix not in EXTENSIONS:
                continue
            try:
                if path.stat().st_size > 250000:
                    continue
                lines = path.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeError):
                continue
            rel = path.relative_to(root).as_posix()
            evidence = []
            for number, line in enumerate(lines, 1):
                if any(term in line.lower() for term in terms):
                    evidence.append({"file": rel, "line": number, "text": line.strip()[:240]})
                    if len(evidence) == 3:
                        break
            if evidence or any(term in rel.lower() for term in terms):
                candidates.append({"value": path.parent.relative_to(root).as_posix(),
                                   "source": rel, "evidence": evidence or [{"file": rel}],
                                   "kind": "existing-candidate"})
        if truncated:
            break
    candidates.sort(key=lambda c: (-len(c["evidence"]), c["source"]))
    system = context.get("system")
    return {"system": system, "systems": [
                {"value": "rm-oc", "label": "РМ ОЦ"},
                {"value": "sbol-pro", "label": "СБОЛ.ПРО"},
                {"value": "other", "label": "Другая система (указать свою)"}],
            "candidates": candidates[:30], "truncated": truncated or len(candidates) > 30,
            "manual": {"root": "src", "allowed": True},
            "branches": ["change", "new"],
            "needsTask": system == "rm-oc" and (not context.get("analytics") or not candidates),
            "librarySource": "storybook-mcp" if system in ("rm-oc", "sbol-pro") else None,
            "next": "Прочитай кандидатов, маршруты и импорты: совпадение текста не доказывает рендеринг. "
                    "Покажи все найденные варианты, доработку или новый экран, и ручной путь внутри src. "
                    "При truncated уточни поиск. Решение принимает пользователь."}


def output_problem(root: Path, value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return "outputDir: выбери папку внутри src или введи свою"
    path = Path(value)
    if (path.is_absolute() or "\\" in value or ":" in value or value != value.strip()
            or any(ord(c) < 32 for c in value) or ".." in path.parts
            or not path.parts or path.parts[0] != "src"
            or (root / "src").is_symlink()
            or not (root / path).resolve().is_relative_to(root.resolve())
            or not (root / path).resolve().is_relative_to((root / "src").resolve())):
        return "outputDir: нужен относительный путь src или src/... внутри корневого src проекта"
    target = root / path
    for ancestor in (target, *target.parents):
        if ancestor.exists() and not ancestor.is_dir():
            return "outputDir: выбранный путь или его родитель является файлом, нужен каталог"
        if ancestor == root:
            break
    return None
