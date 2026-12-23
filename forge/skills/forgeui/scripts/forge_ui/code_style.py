"""Evidence-backed style profile captured during project initialization."""
from __future__ import annotations

import hashlib
from pathlib import Path

PROFILE = ".forge-ui/code-style.md"
CONFIG_NAMES = {".editorconfig", ".prettierrc", ".prettierrc.json", "prettier.config.js",
                "prettier.config.cjs", "eslint.config.js", "eslint.config.mjs", ".eslintrc.json",
                ".eslintrc.js", "tsconfig.json", "package.json", "CONTRIBUTING.md", "AGENTS.md"}
SOURCE_EXTENSIONS = {".tsx", ".ts", ".jsx", ".js", ".vue", ".less", ".scss", ".css"}
SKIP = {"node_modules", "dist", "build", "coverage", "vendor"}


def discover(root: Path) -> dict:
    configs, examples = [], []
    stack, visited = [root], 0
    while stack and visited < 3000:
        directory = stack.pop()
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            continue
        for path in entries:
            visited += 1
            if visited > 3000:
                break
            if path.is_symlink():
                continue
            rel = path.relative_to(root)
            if path.is_dir():
                if path.name not in SKIP and not path.name.startswith("."):
                    stack.append(path)
            elif path.name in CONFIG_NAMES or path.name.startswith((".prettierrc", ".eslintrc", "eslint.config.", "prettier.config.")):
                configs.append(rel.as_posix())
            elif rel.parts[0] == "src" and path.suffix in SOURCE_EXTENSIONS and len(examples) < 20:
                examples.append(rel.as_posix())
    return {"configFiles": configs, "exampleFiles": examples, "scanLimited": bool(stack) or visited > 3000,
            "required": True,
            "instruction": "Прочитай настройки и несколько репрезентативных файлов. Передай codeStyle: "
                           "{rules: [правила с областью действия], references: [изученные пути]}. "
                           "Опиши форматирование, импорты, нейминг, компоненты, типы, состояние, API, "
                           "стили и тесты. Настройки сильнее примеров; различия модулей сохрани. "
                           "Если примеров нет, согласуй правила с пользователем; не выдумывай существующий стиль."}


def render(root: Path, value) -> str:
    if not isinstance(value, dict):
        raise ValueError("codeStyle: нужен анализ стиля на этапе init: {rules: [...], references: [...]} ")
    rules, refs = value.get("rules"), value.get("references")
    if not isinstance(rules, list) or not rules or any(not isinstance(r, str) or not r.strip() for r in rules):
        raise ValueError("codeStyle.rules: нужен непустой список правил стиля")
    if not isinstance(refs, list) or any(not isinstance(r, str) or not r.strip() for r in refs):
        raise ValueError("codeStyle.references: нужен список изученных файлов")
    if not refs:
        raise ValueError("codeStyle.references: укажи изученные файлы; для пустого проекта — файл согласованных конвенций")
    evidence = []
    for ref in dict.fromkeys(refs):
        path = (root / ref).resolve()
        if Path(ref).is_absolute() or not path.is_relative_to(root.resolve()) or not path.is_file():
            raise ValueError(f"codeStyle.references: не найден файл внутри проекта: {ref}")
        evidence.append(f"- `{path.relative_to(root.resolve()).as_posix()}` (SHA256: {hashlib.sha256(path.read_bytes()).hexdigest()})")
    return ("# Стиль кода проекта\n\nПрофиль определён на этапе init. Применяй при разработке и исправлениях.\n"
            "Настройки форматтера/линтера и явные конвенции сильнее примеров. "
            "Сохраняй локальные особенности модуля; не переформатируй посторонний код.\n\n"
            "## Правила\n\n" + "\n".join(f"- {r.strip()}" for r in rules) +
            "\n\n## Изученные файлы\n\n" + "\n".join(evidence) + "\n")
