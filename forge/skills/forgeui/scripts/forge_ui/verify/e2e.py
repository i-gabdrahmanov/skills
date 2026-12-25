"""e2e.py — гейт e2e: сценарии ui-spec становятся тестами playwright (спека §14.8, §11.2; задача 5.5; INV-C36, B19, F15, QG-N17).

Два инструмента:
  • `forge_ui_e2e_plan(track)` — из разобранных спек (`forge_ui_spec`) список `{id, file, title, body, context, line, skip?}`. Имя файла детерминировано по id сценария
    (`ui-spec#2` → `ui-spec-2.e2e.spec.ts`), повторный прогон заменяет СВОИ файлы. Сценарий с контекстом REMOVED описывает удаляемое поведение: тест не пишется,
    в плане он есть с `skip` и причиной (чтобы агент сказал, что скипнуто). Нет сценариев (`hasE2e: false`) — гейт `skipped`, об этом говорится один раз.
    Тела тестов пишет агент (ассерты — по общим мокам запросов и текстам макета): код сценарии не «понимает», он решает, КАКИЕ файлы нужны и где они лежат.
  • `forge_ui_e2e_run(track, iterationDir)` — прогон `playwright test <файлы> --reporter=junit` и разбор JUnit-отчёта в дефекты итерации. Пишет в папку итерации
    `e2e-summary.json` (статус гейта), `e2e-defects.json` (падения), `e2e-junit.xml`. Статус гейта в `forge_ui_verify_state_record` берётся из этих файлов, слова агента
    проигрывают (как у дифф-гейта и обзора).

Каталог тестов — вне `project.outputDir` (`ui-guard` запрещает любую запись в outputDir вне шага ui-build, в том числе тестов): `testDir` из `playwright.config.*`, иначе `e2e/`;
каталог внутри outputDir отклоняется поимённо (запасной — `e2e/`).

Для `pass` нужны код 0, отсутствие падений и выполненный тест для каждого обязательного файла.
При `skipped` сохраняется причина. Пропуск обязательных сценариев блокирует clean. Ничего не ставится и не скачивается.
Сводка хранит отпечатки спецификаций, сценариев и тестовых файлов на момент запуска. `fail` — есть падения (каждое — дефект `zone: e2e`, `severity: major`), прогон не дошёл до тестов (нет отчёта,
конфиг сломан) или не уложился во время: падения называются, не глушатся. Файлов, названных планом и не найденных, в прогон не берём — они в ответе `notWritten`.

Не проверено данными (боевого playwright-проекта нет): формат JUnit разных версий playwright (разбираем `testsuite/testcase/failure|error|skipped`), `webServer` и `baseURL` репо (их
задаёт `playwright.config`, а не движок), время прогона реального набора. Если статически определить `testDir` нельзя, план требует уточнения до записи файлов.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .. import capabilities as CA
from .. import config as CFG
from .. import proc as P
from .. import track as TR
from ..ds import csf, lex, value
from . import capture as CP

SUFFIX = ".e2e.spec.ts"
DEFAULT_DIR = "e2e"
SUMMARY = "e2e-summary.json"
DEFECTS = "e2e-defects.json"
JUNIT = "e2e-junit.xml"
RUN_TIMEOUT = 600.0
MAX_MESSAGE = 600
CONFIGS = ("playwright.config.ts", "playwright.config.js", "playwright.config.mts", "playwright.config.mjs", "playwright.config.cts", "playwright.config.cjs")


class E2eError(ValueError):
    """Вызов не годится — сообщение называет причину."""


# ── план ─────────────────────────────────────────────────────────────────────────────────────────────

def file_name(scenario_id: str) -> str:
    """Имя файла теста по id сценария: `#` → `-`, всё, кроме букв, цифр, `.`, `_`, `-`, → `_` (имя без каталогов); детерминировано."""
    stem = re.sub(r"[^\w.\-]", "_", scenario_id.replace("#", "-")).strip(".") or "scenario"
    return stem + SUFFIX


def _inside(root: Path, rel: str) -> Optional[Path]:
    if not rel or os.path.isabs(rel) or ".." in Path(rel).parts:
        return None
    p = (root / rel).resolve()
    try:
        p.relative_to(root.resolve())
    except ValueError:
        return None
    return p


def _config(root: Path) -> Optional[Path]:
    return next((root / name for name in CONFIGS if (root / name).is_file()), None)


_UNKNOWN_DIR = "Не удалось однозначно определить testDir в экспортируемой конфигурации Playwright"


def _literal_dir(path: Path, warnings: List[str]) -> Optional[str]:
    """Читаем только корневой testDir экспортированной конфигурации без выполнения JS."""
    t = lex.Toks(path.read_text(encoding="utf-8-sig"), False)
    env = value.Env(t)
    exports = []
    for i, j in t.statements():
        j -= int(t.is_p(j - 1, ";"))
        if t.is_id(i, "export") and t.is_id(i + 1, "default"):
            exports.append((i + 2, j))
        elif t.is_id(i, "module") and t.is_p(i + 1, ".") and t.is_id(i + 2, "exports") and t.is_p(i + 3, "="):
            exports.append((i + 4, j))
        else:
            i += int(t.is_id(i, "export"))
            if t.is_id(i, "const"):
                env.consts.update(csf.declarators(t, i + 1, j))
    factories = {"defineConfig"} | {name for name, imp in csf.collect_imports(t).items()
                                    if imp["named"] == "defineConfig" and imp["from"] in ("@playwright/test", "playwright/test")}
    # None означает отсутствие ключа. Неразрешимое значение может быть
    # перекрыто последующим явным свойством или аргументом defineConfig.
    def resolve(i, j, stack=()):
        i, j = env.ev._trim(i, j)
        if (i, j) in stack or len(stack) >= 32:
            return value.OPAQUE
        stack += ((i, j),)
        if j == i + 1 and t.is_id(i) and t.t[i].v in env.consts:
            return resolve(*env.consts[t.t[i].v], stack)
        factory = t.is_id(i) and t.t[i].v in factories and t.is_p(i + 1, "(") and t.close(i + 1) == j - 1
        if not factory and not (t.is_p(i, "{") and t.close(i) == j - 1):
            return value.OPAQUE
        result = None
        explicit = False
        for a, b in t.split_top(i + 2 if factory else i + 1, j - 1):
            if factory or t.is_p(a, "..."):
                update = resolve(a if factory else a + 1, b, stack)
                if update is not None:
                    result = update
            elif t.is_p(a, "["):
                result = value.OPAQUE
            elif t.kind(a) in (lex.ID, lex.STR) and t.t[a].v == "testDir":
                if explicit:
                    return value.OPAQUE
                explicit = True
                val = env.ev.ev(a + 2 if t.is_p(a + 1, ":") else a, b)
                result = val if isinstance(val, str) and val.strip() else value.OPAQUE
        return result

    directory = resolve(*exports[0]) if len(exports) == 1 else value.OPAQUE
    if isinstance(directory, str):
        return os.path.normpath(directory.strip()).replace(os.sep, "/")
    if directory is value.OPAQUE:
        warnings.append(_UNKNOWN_DIR)
    return None


def test_dir(root: Path) -> Tuple[str, List[str]]:
    """(каталог тестов от корня репо, предупреждения): `testDir` из playwright.config, иначе `e2e`; внутри outputDir нельзя."""
    warnings: List[str] = []
    out_dir = str(CFG.load(root)["config"]["project"]["outputDir"])
    output = (root / out_dir).resolve()
    path = _config(root)
    try:
        found = _literal_dir(path, warnings) if path else None
    except (OSError, ValueError, RecursionError) as exc:
        raise E2eError(f"Не удалось прочитать playwright.config: {exc}") from exc
    for candidate in dict.fromkeys((found, DEFAULT_DIR, "tests/e2e")):
        if not candidate:
            continue
        directory = _inside(root, candidate)
        if directory is None or directory == root.resolve():
            warnings.append(f"testDir «{candidate}» вне репо или указывает на его корень")
        elif directory == output or output in directory.parents:
            warnings.append(f"testDir «{candidate}» внутри project.outputDir ({out_dir}) — туда пишет только ui-build")
        else:
            if warnings and _UNKNOWN_DIR not in warnings:
                warnings.append(f"Тесты кладутся в {candidate}/ — направь testDir на этот каталог")
            return candidate, warnings
    raise E2eError("Не найден каталог тестов вне project.outputDir. Укажи testDir в playwright.config")


def plan(root: Any, track: str, spec: Dict[str, Any]) -> Dict[str, Any]:
    """`forge_ui_e2e_plan`: список сценариев с путями файлов. `spec` — ответ `forge_ui_spec` (разбор спек трека)."""
    root = Path(root).resolve()
    directory, warnings = test_dir(root)
    used: Dict[str, str] = {}
    scenarios: List[Dict[str, Any]] = []
    for sc, removed in [(s, False) for s in spec.get("e2e") or []] + [(s, True) for s in spec.get("removedScenarios") or []]:
        name = file_name(sc["id"])
        if name in used and used[name] != sc["id"]:             # разные id дали одно имя после очистки — различаем детерминированно
            name = file_name(sc["id"] + "-" + hashlib.sha1(sc["id"].encode("utf-8")).hexdigest()[:6])
        used[name] = sc["id"]
        item: Dict[str, Any] = {"id": sc["id"], "file": f"{directory}/{name}", "title": sc.get("title"), "body": sc.get("body"),
                                "context": sc.get("context") or [], "line": sc.get("line"), "spec": sc.get("file")}
        if removed:
            item["skip"] = "контекст REMOVED Requirements: поведение удаляется — тест не пишется"
        scenarios.append(item)
    scenarios.sort(key=lambda s: s["id"])
    live = [s for s in scenarios if "skip" not in s]
    out: Dict[str, Any] = {"track": track, "hasE2e": bool(spec.get("hasE2e")), "dir": directory, "scenarios": scenarios,
                           "files": [s["file"] for s in live], "skipped": [{"id": s["id"], "reason": s["skip"]} for s in scenarios if "skip" in s]}
    if warnings:
        out["warnings"] = warnings
    if live and _UNKNOWN_DIR in warnings:
        out.update(needsInput="testDir", files=[], nextStep="Согласуй testDir и укажи его явно в конфигурации Playwright. "
                   "Повтори forge_ui_e2e_plan до создания файлов.")
        return out
    if not live:
        out["gate"] = {"status": "skipped", "reason": ("в спеках нет сценариев (hasE2e: false)" if not scenarios
                                                       else "все сценарии описывают удаляемое поведение (REMOVED) — тестов нет")}
        out["nextStep"] = "e2e-гейт: skipped — " + out["gate"]["reason"] + "; скажи об этом ОДИН раз и иди дальше (в gates e2e — skipped с этой причиной)"
    else:
        out["nextStep"] = (f"напиши тесты playwright по сценариям в {directory}/ — по одному файлу на сценарий, имена из поля file; ассерты — по данным общих моков запросов "
                           f"и текстам макета. Повторный прогон заменяет эти файлы. Скипнутые (skipped) не пиши, но скажи, что они скипнуты и почему. Потом forge_ui_e2e_run")
    return out


# ── разбор JUnit ─────────────────────────────────────────────────────────────────────────────────────

def _clip(text: Optional[str]) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= MAX_MESSAGE else t[:MAX_MESSAGE - 1] + "…"


def parse_junit(text: str) -> Dict[str, Any]:
    """JUnit playwright → {tests, passed, failed, skipped, cases[{file, title, status, message?, line?}]}. Негодный XML — E2eError."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise E2eError(f"JUnit-отчёт не разбирается как XML: {e}")
    cases: List[Dict[str, Any]] = []
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    for suite in suites:
        for tc in suite.findall("testcase"):
            file = tc.get("file") or tc.get("classname") or suite.get("name") or ""
            title = tc.get("name") or ""
            fail = tc.find("failure")
            err = tc.find("error")
            bad = fail if fail is not None else err
            c: Dict[str, Any] = {"file": file, "title": title, "status": "failed" if bad is not None else ("skipped" if tc.find("skipped") is not None else "passed")}
            if bad is not None:
                c["message"] = _clip(bad.get("message") or bad.text or bad.get("type") or "тест упал")
                # Для решения важен и хвост сообщения, который не помещается в карточку.
                details = [bad.tag, bad.get("type"), bad.get("message"), bad.text]
                c["failure"] = hashlib.sha256(json.dumps(details).encode()).hexdigest()
                m = re.search(r"\.(?:ts|tsx|js|mjs):(\d+)(?::\d+)?", bad.text or "")
                if m:
                    c["line"] = int(m.group(1))
            cases.append(c)
    return {"tests": len(cases), "passed": sum(c["status"] == "passed" for c in cases), "failed": sum(c["status"] == "failed" for c in cases),
            "skipped": sum(c["status"] == "skipped" for c in cases), "cases": cases}


def _scenario_of(file: str, planned: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    # Playwright пишет classname относительно testDir. Не приравниваем
    # чужой относительный путь к файлу плана только по последнему компоненту.
    reported = Path(file.replace("\\", "/")).as_posix()
    for s in planned:
        if "skip" not in s and reported in (s["file"], Path(s["file"]).name):
            return s
    return None


def coverage(inputs: dict, cases: Sequence[dict]) -> dict:
    """Один выполненный тест подтверждает только свой существующий файл плана."""
    required = inputs["required"]
    executed = set()
    for case in cases:
        sc = _scenario_of(case["file"], required)
        if sc and inputs["tests"].get(sc["file"]) is not None and case["status"] != "skipped":
            executed.add(sc["id"])
    return {"executedScenarios": [sc for sc in required if sc["id"] in executed],
            "missingScenarios": [sc for sc in required if sc["id"] not in executed]}


def defects_of(parsed: Dict[str, Any], planned: Sequence[Dict[str, Any]], inputs: Optional[dict] = None) -> List[Dict[str, Any]]:
    """Падения → дефекты итерации: `zone: e2e`, `severity: major`, id — от сценария и названия теста (стабилен между итерациями)."""
    out: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    for c in parsed["cases"]:
        if c["status"] != "failed":
            continue
        sc = _scenario_of(c["file"], planned)
        key = f"{(sc or {}).get('id') or c['file']}|{c['title']}"
        did = "e2e-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]
        seen[did] = seen.get(did, 0) + 1
        if seen[did] > 1:
            did += f"-{seen[did]}"
        d: Dict[str, Any] = {"id": did, "code": "E2E_FAIL", "layer": "behavior", "severity": "major", "zone": "e2e", "source": "e2e", "element": c["title"] or c["file"],
                             "message": f"e2e упал: {c['message']}", "rule": (sc or {}).get("id")}
        file = (sc or {}).get("file") or c["file"]
        d["location"] = {"file": file, "line": c.get("line") or 1}
        if inputs is not None:
            from . import evidence as EV
            d["e2eFailure"] = EV.digest([c["failure"], sc, inputs["tests"].get(file), inputs["config"],
                                         inputs if sc is None else None])
        if sc is None:
            d["message"] += f" (файл {c['file']} не из плана сценариев)"
        out.append(d)
    return out


# ── прогон ───────────────────────────────────────────────────────────────────────────────────────────

Runner = Callable[[Path, List[str], Path, float], Tuple[Optional[int], str, bool]]


def run_playwright(root: Path, files: List[str], junit: Path, timeout: float) -> Tuple[Optional[int], str, bool]:
    """(код возврата, хвост вывода, не уложился во время). `npx --no-install`: ничего не скачивается (INV-F11)."""
    npx = shutil.which("npx")
    if npx is None:
        return None, "npx не найден в PATH", False
    env = dict(os.environ, PLAYWRIGHT_JUNIT_OUTPUT_FILE=str(junit), CI="1")
    # Playwright применяет CLI-фильтры как RegExp к абсолютным путям.
    filters = ["^" + re.escape(str(root / file)) + "$" for file in files]
    cli = root / "node_modules/@playwright/test/cli.js"
    node = shutil.which("node")
    # На Windows npx.cmd повторно разбирает спецсимволы через cmd.exe.
    launcher = [node, str(cli)] if os.name == "nt" and node and cli.is_file() else [npx, "--no-install", "playwright"]
    cmd = [*launcher, "test", *filters, "--reporter=junit"]
    try:
        proc = P.popen_group(cmd, cwd=str(root), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as e:
        return None, f"{npx}: не запустился ({e.strerror or e})", False
    try:
        out, _ = proc.communicate(timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        P.kill_group(proc)
        out, _ = proc.communicate()
        timed_out = True
    tail = (out or b"").decode("utf-8", "replace")[-1500:]
    return (None if timed_out else proc.returncode), tail, timed_out


def _write(path: Path, data: Dict[str, Any]) -> None:
    CP._atomic_write(path, (json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def _relative_imports(path: Path, data: bytes):
    """Литеральные импорты, реэкспорт и require. Пакеты и вычисляемые пути не разрешаем."""
    t = lex.Toks(data.decode("utf-8-sig"), lex.is_jsx_file(path.name))
    for i, token in enumerate(t.t):
        if token.t not in (lex.STR, lex.TPL) or not token.v or not token.v.startswith(("./", "../")):
            continue
        if (t.is_id(i - 1, "from") or t.is_id(i - 1, "import")
                or (t.is_p(i - 1, "(") and (t.is_id(i - 2, "require") or t.is_id(i - 2, "import"))
                    and (t.is_p(i + 1, ")") or t.is_p(i + 1, ",")))):
            yield token.v


def _local_modules(root: Path, path: Path, data: bytes):
    from .tsx_scan import JS_SUFFIXES

    if path.suffix not in JS_SUFFIXES:
        return
    for spec in set(_relative_imports(path, data)):
        base = path.parent / spec
        candidates = [base]
        # В TypeScript путь с расширением .js может ссылаться на исходник .ts или .tsx.
        equivalents = {".js": (".ts", ".tsx"), ".jsx": (".tsx",), ".mjs": (".mts",), ".cjs": (".cts",)}
        candidates.extend(base.with_suffix(ext) for ext in equivalents.get(base.suffix, ()))
        if base.suffix not in JS_SUFFIXES + (".json",):
            for ext in JS_SUFFIXES + (".json",):
                candidates.extend((Path(str(base) + ext), base / ("index" + ext)))
        for candidate in candidates:
            if not candidate.is_file():
                continue
            target = candidate.resolve()
            if root in target.parents and "node_modules" not in target.relative_to(root).parts:
                yield target


def _module_digest(root: Path, entry: Path, cache: dict) -> str:
    """Учитываем транзитивные зависимости каждой точки входа, включая циклы."""
    from . import evidence as EV
    pending = [entry]
    modules = {}
    while pending:
        path = pending.pop()
        rel = path.relative_to(root).as_posix()
        if rel in modules:
            continue
        if path not in cache:
            data = path.read_bytes()
            cache[path] = hashlib.sha256(data).hexdigest(), set(_local_modules(root, path, data))
        modules[rel], deps = cache[path]
        pending.extend(deps)
    return EV.digest(modules)


def plan_inputs(root: Path, spec: dict, planned: dict) -> dict:
    """Фиксируем и отсутствующие тесты, чтобы их появление тоже требовало нового прогона."""
    from . import evidence as EV
    root = root.resolve()
    tests, cache = {}, {}
    for rel in planned["files"]:
        path = _inside(root, rel)
        if path is None:
            raise E2eError(f"Файл сценария вне проекта: {rel}")
        tests[rel] = _module_digest(root, path, cache) if path.is_file() else None
    config = _config(root) if planned["files"] else None
    return {"config": {"path": config.name, "sha256": _module_digest(root, config, cache)} if config else None,
            "required": [{"id": sc["id"], "file": sc["file"]} for sc in planned["scenarios"] if "skip" not in sc],
            "scenarios": [{"id": sc["id"], "file": sc["file"], "sha256": EV.digest(sc)} for sc in planned["scenarios"]],
            "tests": tests,
            "specs": {item["path"]: item["sha256"] for item in spec.get("files", [])}}


def current_inputs(root: Path, track: str) -> dict:
    # Тот же список зарегистрированных и автоматически найденных спек, что у forge_ui_e2e_run.
    from .. import tools
    try:
        spec = tools.t_spec(root, {"feature": track})
    except (tools.ToolError, ImportError) as exc:
        raise E2eError(f"Не удалось проверить план E2E: {exc}") from exc
    return plan_inputs(root, spec, plan(root, track, spec))


def run(root: Any, track: str, frame: Optional[str], iteration_dir: Path, spec: Dict[str, Any], *, runner: Optional[Runner] = None,
        timeout: float = RUN_TIMEOUT) -> Dict[str, Any]:
    """`forge_ui_e2e_run`: гейт e2e итерации."""
    root = Path(root).resolve()
    manifest = TR.load(root, track)
    if manifest is None:
        raise E2eError(f"трек «{track}» не найден")
    f = TR.get_frame(manifest, frame)
    paths = TR.frame_paths(root, manifest, f["name"])
    if not CP.iteration_dir_ok(paths, iteration_dir):
        raise E2eError(f"iterationDir: папка итерации лежит под «verify» (или «baseline») кадра, а не «{iteration_dir}»")
    from . import evidence as EV
    EV.ensure_writable(paths, iteration_dir, E2eError)
    iteration_dir.mkdir(parents=True, exist_ok=True)
    try:
        measured = EV.measurement(root, manifest, f["name"], paths)
        pl = plan(root, track, spec)
        if pl.get("needsInput"):
            raise E2eError(pl["nextStep"])
        inputs = plan_inputs(root, spec, pl)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise E2eError(f"Не удалось проверить входы: {exc}") from exc
    marker = iteration_dir / "e2e.pending"
    required = inputs["required"]
    CP._atomic_write(marker, json.dumps({"required": required, "version": EV.digest(inputs)}).encode())
    parsed: Optional[Dict[str, Any]] = None

    def finish(out, defects):
        out.update(coverage(inputs, parsed["cases"] if parsed else []))
        if out["missingScenarios"]:
            missing_names = ", ".join(f"{s['id']} ({s['file']})" for s in out["missingScenarios"])
            if out["status"] == "pass":
                out["status"] = "fail"
            out["reason"] = (out.get("reason", "") + " Не выполнены обязательные сценарии: " + missing_names).strip()
            out["nextStep"] = ("Проверь файлы плана, testIgnore, testMatch, grep и skip. "
                               "Повтори forge_ui_e2e_run для всех обязательных сценариев.")
        _write(iteration_dir / DEFECTS, {"defects": defects})
        _write(iteration_dir / SUMMARY, dict(out, inputs=measured, planInputs=inputs))
        marker.unlink()
        return out

    def skipped(reason, **extra):
        return finish({"status": "skipped", "ran": False, "reason": reason,
                       "nextStep": "e2e-гейт: skipped — " + reason + "; в gates e2e — skipped с этой причиной, вслух", **extra}, [])

    if "gate" in pl:
        return skipped(pl["gate"]["reason"], files=[])
    files = pl["files"]
    present = [x for x in files if inputs["tests"][x] is not None]
    missing = [x for x in files if x not in present]
    if not present:
        return skipped("сценарии есть, а тестов нет: ни одного файла плана не написано — напиши их (forge_ui_e2e_plan) и повтори", files=[], notWritten=missing)
    pw = CA._playwright(root)
    if not pw["found"] and not pw["installed"]:
        return skipped("в package.json репо нет @playwright/test — прогонять нечем (ничего не ставлю: это решение команды)", files=present, notWritten=missing)
    if not pw["installed"]:
        return skipped("@playwright/test объявлен в package.json, но не установлен (нет node_modules/@playwright/test) — установи зависимости сам, я не ставлю",
                        files=present, notWritten=missing)
    junit = iteration_dir / JUNIT
    if junit.exists():
        junit.unlink()
    rc, tail, timed_out = (runner or run_playwright)(root, present, junit, timeout)
    out: Dict[str, Any] = {"files": present, "notWritten": missing, "ran": True}
    if rc is None and not timed_out:
        return skipped(f"прогон не запустился: {tail}", files=present, notWritten=missing)
    if timed_out:
        out.update(status="fail", reason=f"прогон не уложился в {int(timeout)} с и остановлен — это не «прошёл»; хвост вывода: {tail.strip()[-300:] or 'пусто'}")
        out["nextStep"] = "e2e упал по времени: найди зависание (webServer, ожидание) — гейт fail, итерация не чистая"
        return finish(out, [])
    if junit.is_file():
        try:
            raw = junit.read_bytes()
            parsed = parse_junit(raw.decode("utf-8-sig"))
            out["junitSha256"] = hashlib.sha256(raw).hexdigest()
        except (E2eError, OSError, UnicodeDecodeError) as e:
            out.update(status="fail", reason=f"отчёт JUnit не читается ({e}): прогон нельзя засчитать; хвост вывода: {tail.strip()[-300:] or 'пусто'}")
    if parsed is None and "status" not in out:
        out.update(status="fail", reason=f"прогон закончился кодом {rc} без JUnit-отчёта — до тестов не дошёл (конфиг, зависимости, webServer); хвост вывода: {tail.strip()[-300:] or 'пусто'}")
    defects: List[Dict[str, Any]] = []
    if parsed is not None:
        defects = defects_of(parsed, pl["scenarios"], inputs)
        out.update(tests=parsed["tests"], passed=parsed["passed"], failed=parsed["failed"], skipped=parsed["skipped"], exitCode=rc)
        if parsed["failed"]:
            out["status"] = "fail"
            out["reason"] = f"упало тестов: {parsed['failed']} из {parsed['tests']}"
        elif rc != 0:
            out["status"] = "fail"
            out["reason"] = f"код возврата {rc} при чистом отчёте — прогон не засчитан; хвост вывода: {tail.strip()[-300:] or 'пусто'}"
        elif parsed["tests"] == 0:
            out["status"] = "fail"
            out["reason"] = "в отчёте нет ни одного теста: файлы плана не содержат test() — прогон не засчитан"
        elif not parsed["passed"]:
            out.update(status="skipped", reason="все тесты пропущены, ни один не выполнен", defects=0,
                       nextStep="E2E пропущен. Проверь условия skip в тестах и повтори forge_ui_e2e_run")
            return finish(out, [])
        else:
            out["status"] = "pass"
    out["defects"] = len(defects)
    out["nextStep"] = (f"e2e: прошли {parsed['passed']}, пропущены {parsed['skipped']}" if out["status"] == "pass" else
                       "e2e упал: падения — дефекты итерации (zone: e2e, у каждого file:line); чини код или тест по ТЕКСТУ падения, не глуши и не удаляй тесты")
    return finish(out, defects)
