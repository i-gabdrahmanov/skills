"""Соглашения сборки Forge UI о сетевых моках и названиях компонентов."""
from __future__ import annotations

import re
from pathlib import Path

from . import config as CFG
from .ds import csf, lex

_MOCK_DIRS = ("mocks", "mock", "__mocks__", "src/mocks", "src/mock", "src/__mocks__", "src/shared/mocks")
_MOCK_LIBS = {"msw", "msw/browser", "msw/node", "axios-mock-adapter", "fetch-mock", "mock-service-worker"}
_PLACEHOLDER = re.compile(r"(?:Frame|Section|Group|Component|Block|Local|Untitled|NewComponent|Layer|Rectangle|Instance|Temp)\d*", re.I)


def placeholder(name: str) -> bool:
    return bool(_PLACEHOLDER.fullmatch(name.replace("-", "").replace("_", "")))


def mock_candidates(root: Path) -> list:
    """Ищем общие папки проекта, не сканируя локальные моки отдельных экранов."""
    base = root.resolve()
    return [rel for rel in _MOCK_DIRS if (base / rel).is_dir() and base in (base / rel).resolve().parents]


def request_mocks(root: Path) -> dict:
    configured = CFG.load(root)["config"]["project"].get("requestMocksDir")
    if configured:
        try:
            return {"directory": CFG.request_mocks_path(configured, root)}
        except (ValueError, OSError, RuntimeError) as exc:
            return {"directory": None, "problem": str(exc)}
    candidates = mock_candidates(root)
    if len(candidates) > 1:
        return {"directory": None, "candidates": candidates}
    return {"directory": candidates[0] if candidates else None}


def _mock_imports(tokens, imports):
    for item in imports.values():
        module = item["from"]
        if module == "msw" and item.get("named") not in ("http", "rest", "graphql", None):
            continue
        if module in _MOCK_LIBS:
            yield module
    for i in range(tokens.n - 3):
        if ((tokens.is_id(i, "require") or tokens.is_id(i, "import")) and tokens.is_p(i + 1, "(")
                and tokens.kind(i + 2) == lex.STR and tokens.is_p(i + 3, ")")
                and tokens.t[i + 2].v in _MOCK_LIBS):
            yield tokens.t[i + 2].v


def _expression(tokens, a, b):
    """Снимаем внешние скобки и приведения TS, не заходя в аргументы и тело функции."""
    while a < b:
        cut = tokens.find_top(a, b, lambda t: t.t == lex.ID and t.v in ("as", "satisfies"))
        if cut > a and not tokens.is_p(cut - 1, "."):
            b = cut
        if not tokens.is_p(a, "(") or tokens.close(a) != b - 1:
            break
        a, b = a + 1, b - 1
    return a, b


def _handler_arrays(tokens, handlers):
    """Только литерал массива из общих импортов в const на уровне модуля."""
    for start, end in tokens.statements():
        if tokens.is_id(start, "export"):
            start += 1
        if not tokens.is_id(start, "const"):
            continue
        for name, (a, b) in csf.declarators(tokens, start + 1, end):
            a, b = _expression(tokens, a, b)
            if not tokens.is_p(a, "[") or tokens.close(a) != b - 1:
                continue
            items = tokens.split_top(a + 1, b - 1)
            if items and all(j - i == (2 if tokens.is_p(i, "...") else 1)
                             and tokens.is_id(j - 1) and tokens.t[j - 1].v in handlers for i, j in items):
                yield name


def _shared_registration(tokens, imports, path, shared):
    """Реестр вне папки моков передаёт импортированные из неё обработчики в MSW."""
    if not shared or any(t.t == lex.JSX for t in tokens.t):
        return False
    setup = {name for name, item in imports.items()
             if (item["from"], item["named"]) in (("msw/browser", "setupWorker"), ("msw/node", "setupServer"))}
    handlers = set()
    for name, item in imports.items():
        if item["from"].startswith("."):
            target = (path.parent / item["from"]).resolve()
            if target == shared or shared in target.parents:
                handlers.add(name)
    arrays = set(_handler_arrays(tokens, handlers))
    for i, token in enumerate(tokens.t):
        if token.t == lex.ID and token.v in setup and tokens.is_p(i + 1, "("):
            end = tokens.close(i + 1)
            if any(t.t == lex.ID and t.v in handlers for t in tokens.t[i + 2:end]):
                return True
            if any(b == a + 2 and tokens.is_p(a, "...") and tokens.is_id(a + 1) and tokens.t[a + 1].v in arrays
                   for a, b in tokens.split_top(i + 2, end)):
                return True
    return False


_WRAPPERS = {"memo", "forwardRef", "observer"}


def _jsx_function(tokens, a, b, wrappers):
    """Снимаем скобки и обёртки компонента, оставляя колбэки map и других вызовов внутри них."""
    while a < b:
        a, b = _expression(tokens, a, b)
        wrapper = a + 2 if tokens.is_id(a) and tokens.is_p(a + 1, ".") else a
        if not tokens.is_id(wrapper) or tokens.t[wrapper].v not in (wrappers if wrapper == a else _WRAPPERS):
            break
        call = wrapper + 1
        if tokens.is_p(call, "<"):
            call = tokens.skip_angle(call)
        if not tokens.is_p(call, "(") or tokens.close(call) != b - 1:
            return False
        args = tokens.split_decls(call + 1, b - 1)
        if not args:
            return False
        a, b = args[0]
    if tokens.is_id(a, "async"):
        a += 1
    if not tokens.is_id(a, "function"):
        arrow = tokens.find_top(a, b, lambda t: t.t == lex.P and t.v == "=>")
        if arrow < 0:
            return False
        a = arrow + 1
    return any(t.t == lex.JSX for t in tokens.t[a:b])


def _jsx_components(tokens, imports):
    """Проверяем JSX в теле самого объявления, включая стрелки и обёртки memo/forwardRef."""
    wrappers = _WRAPPERS | {local for local, item in imports.items() if item["named"] in _WRAPPERS}
    for i, token in enumerate(tokens.t):
        if token.t != lex.ID or token.v not in ("function", "class", "const", "let", "var"):
            continue
        if not tokens.is_id(i + 1):
            continue
        end = tokens.stmt_end(i)
        if token.v in ("function", "class"):
            start = tokens.find_top(i + 2, end, lambda t: t.t == lex.P and t.v == "{")
            if start >= 0 and any(t.t == lex.JSX for t in tokens.t[start:tokens.close(start)]):
                yield tokens.t[i + 1].v
            continue
        for name, (a, b) in csf.declarators(tokens, i + 1, end):
            if _jsx_function(tokens, a, b, wrappers):
                yield name


def output_problems(root: Path, frame: dict, outputs: list) -> list:
    """Проверяем зарегистрированные исходники и соседние файлы с данными макета."""
    from .verify import evidence
    from .verify import tsx_scan

    root = root.resolve()
    directory = request_mocks(root)["directory"]
    shared = (root / directory).resolve() if directory else None
    problems = []
    for rel in evidence.source_paths(root, sorted(set(outputs))):
        path = (root / rel).resolve()
        if root not in path.parents or re.search(r"\.(?:spec|test|stories)\.", path.name):
            continue
        source = rel in (frame.get("sources") or [])
        suffix = path.suffix.lower()
        if not source and suffix in tsx_scan.JS_SUFFIXES + tsx_scan.STYLE_SUFFIXES and placeholder(path.name.split(".")[0]):
            problems.append(f"{rel}: назови файл по назначению, например OrderHistory.tsx")
        if shared in path.parents or suffix not in tsx_scan.JS_SUFFIXES:
            continue
        try:
            if not path.is_file() or path.stat().st_size > 1024 * 1024:
                continue
            tokens = lex.Toks(path.read_text(encoding="utf-8-sig"), lex.is_jsx_file(rel))
            imports = csf.collect_imports(tokens)
            libraries = set(_mock_imports(tokens, imports))
            if (libraries and libraries <= {"msw/browser", "msw/node"} and rel in outputs
                    and not source and _shared_registration(tokens, imports, path, shared)):
                libraries.clear()
            names = [] if source or not any(t.t == lex.JSX for t in tokens.t) else list(_jsx_components(tokens, imports))
        except (OSError, *tsx_scan.PARSE_ERRORS):
            continue
        if libraries:
            destination = directory or "общий каталог проекта (project.requestMocksDir)"
            problems.append(f"{rel}: перенеси моки запросов ({', '.join(sorted(libraries))}) в {destination} и подключи через общий реестр")
        for name in names:
            if name[0].isupper() and placeholder(name):
                problems.append(f"{rel}: имя {name} не объясняет назначение компонента")
    return problems
