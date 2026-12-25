"""Связь результата проверки с кадром, адресом реализации и файлами сборки."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .. import config as CFG
from .. import track as TR

CAPTURE_PENDING = "capture.pending"
REFERENCE_PENDING = "reference.pending"
# Менять при несовместимых изменениях захвата или сравнения. Версия входит и в историю, и в артефакты итерации.
VERIFY_RULES_VERSION = 7
RETAKE = "Захват не завершён — повтори forge_ui_screenshot и forge_ui_verify_compare в этой папке"
RETAKE_REFERENCE = "Захват эталона не завершён — повтори forge_ui_render_reference, затем обнови визуальные проверки"


def executed(directory):
    return any((directory / name).is_file() for name in
               (CAPTURE_PENDING, "snapshot.json", "compare-summary.json", "code-summary.json", "actual.png",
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
        if (paths["verify"] / f"iter-{waiting[0]}" / CAPTURE_PENDING).exists():
            return f"итерация {waiting[0]}. {RETAKE}"
        return f"итерация {waiting[0]} исполнена, но не записана — нужен forge_ui_verify_state_record"
    return changed(root, manifest, name, paths, last)


def recipe_digest(frame):
    # Раньше отсутствие open имело отпечаток {}. Сохраняем его для уже закреплённых рецептов.
    recipe = frame.get("open")
    return digest({} if recipe is None else {"actions": [], **recipe})


def inputs(manifest, name):
    frame = TR.get_frame(manifest, name)
    return {"scope": frame.get("scope") or "change", "open": recipe_digest(frame),
            "requirement": (frame.get("requirement") or {}).get("sha256"),
            "frameUrl": frame.get("frameUrl"), "url": TR.implementation_url(manifest, name)}


def target_problem(url, frame, capture):
    problem = "URL или рецепт снимка не соответствует манифесту — повтори forge_ui_screenshot и forge_ui_verify_compare"
    if not isinstance(capture, dict) or capture.get("target", "implementation") != "implementation":
        return problem
    actual = capture.get("recipe", {})
    if not isinstance(actual, dict) or (url and capture.get("url") != url):
        return problem
    expected = frame.get("open")
    if expected is not None:
        # Отсутствие open позволяет подобрать рецепт. Явный {} запрещает дополнительные действия.
        if actual.get("actions", []) != expected.get("actions", []):
            return problem
        if any(actual.get(k) != v for k, v in expected.items() if k != "actions"):
            return problem
    return None


def truncation_problem(snapshot):
    cut = snapshot.get("truncated") or {}
    if not isinstance(cut, dict):
        return "Некорректный признак усечения DOM в snapshot.json. Повтори захват"
    if cut.get("depth") or cut.get("nodes"):
        limit = "глубине" if cut.get("depth") else "числу узлов"
        return (f"DOM усечён по {limit}. Проверь clipSelector и выбери корень всего проверяемого блока. "
                "Если область верна, остановись и сообщи об ограничении. Увеличение waitMs не восстановит пропущенные узлы.")
    if cut.get("text"):
        return ("DOM усечён по длине текста. Сравнить полный текст невозможно. Проверь clipSelector и повтори захват. "
                "Если область верна и текст снова усечён, остановись и сообщи об ограничении.")
    return None


def viewport_problem(checked, configured):
    if isinstance(checked, dict) and checked != configured:
        return (f"проверен viewport {checked.get('width')}×{checked.get('height')}, в verify.viewport сейчас "
                f"{configured['width']}×{configured['height']}. Верни закреплённый размер для этого цикла "
                "или начни проверку в отдельном кадре с новым размером")
    return None


def source_paths(root: Path, outputs: list) -> list:
    from .tsx_scan import JS_SUFFIXES
    found = []
    dirs = sorted({str(Path(o).parent) for o in outputs} | {str(Path(o).parent.parent) for o in outputs})
    for d in dirs:
        for suffix in JS_SUFFIXES:
            rel = (Path(d) / ("mocks" + suffix)).as_posix()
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
    return outputs_digest(root, outputs, data, required)


def outputs_digest(root, outputs, data=b"", required=(), *, hashes=None):
    result = hashlib.sha256(data)
    for value in source_paths(root, outputs):
        output = (root / value).resolve()
        output.relative_to(root.resolve())
        if value in required or output.is_file():
            if hashes is None:
                sha = TR.sha256_file(output)
            else:
                if output not in hashes:
                    hashes[output] = TR.sha256_file(output)
                sha = hashes[output]
            result.update(digest([value, sha]).encode("ascii"))
    return result.hexdigest() if data or outputs else None


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def page_sources(root, frame):
    hashes = {}
    for rel in frame["sources"]:
        path = (root / rel).resolve()
        path.relative_to(root.resolve())
        hashes[rel] = TR.sha256_file(path) if path.is_file() else None
    return hashes


def visual_inputs(ground, frame, design, actual, *, automatic=True):
    def sha256(image):
        return TR.sha256_file(image) if isinstance(image, Path) else hashlib.sha256(image).hexdigest()

    return {"ground": ground, "automatic": automatic, "design": sha256(design), "actual": sha256(actual),
            "frameBox": frame.get("frameBox") if ground == "goal" else None}


def visual_problem(paths, frame, directory, gates):
    for key, tool in (("visualDiff", "forge_ui_visual_diff"), ("review", "forge_ui_visual_review")):
        gate = gates.get(key) or {}
        if gate.get("status") != "pass":
            continue
        previous = gate.get("visualInputs")
        if isinstance(previous, dict):
            automatic = previous.get("automatic")
            goal = frame.get("raster") and paths["raster"].is_file()
            ground = ("goal" if goal else "reference") if automatic else previous.get("ground")
            design = paths["raster"] if ground == "goal" else directory / "reference.png"
            try:
                if (ground != "goal" or goal) and previous == visual_inputs(
                        ground, frame, design, directory / "actual.png", automatic=automatic):
                    continue
            except OSError:
                pass
        return f"Изменились изображения или frameBox, либо нет отпечатка сравнения. Повтори {tool}"
    return None


def measurement(root, manifest, name, paths, *, baseline=False, verify=None):
    from .. import build_state as BS
    reuse = []
    frame = TR.get_frame(manifest, name)
    if verify is None:
        verify = CFG.load(root)["config"]["verify"]
    # До съёмки базы ещё нет регионов правки, по которым строится новый план.
    if not baseline and paths["plan"].is_file():
        from .. import outline
        plan = json.loads(paths["plan"].read_bytes())
        if paths["canonical"].is_file() or plan.get("projectReuse"):
            _, _, _, env, _ = outline._load(root, manifest["track"], frame["name"])
            reuse = BS.checked_reuse(root, paths, plan, env["root"])
    result = dict(inputs(manifest, name), verifyRules=VERIFY_RULES_VERSION,
                  build=build_digest(root, paths, manifest, frame), projectReuse=digest(reuse),
                  tolerances=verify["tolerances"], viewport=verify["viewport"])
    if baseline and TR.is_page(frame):
        result["pageSources"] = page_sources(root, frame)
    if not baseline and TR.page_captured(frame):
        if frame.get("baselineUrlChange"):
            result["baselineUrlChange"] = frame["baselineUrlChange"]
        base = paths["baseline"]
        if (base / CAPTURE_PENDING).exists():
            raise ValueError("baseline: " + RETAKE)
        snapshot = base / "snapshot.json"
        result["pageSnapshot"] = TR.sha256_file(snapshot) if snapshot.is_file() else None
    return result


def stamp(root, manifest, name, paths, loaded=None, *, with_e2e=False):
    from . import decisions
    if loaded is None:
        loaded = decisions.load(root, manifest, name)
    result = dict(measurement(root, manifest, name, paths),
                  decisions=digest([loaded["decisions"], loaded["marks"]]))
    if with_e2e:
        from . import e2e
        result["e2e"] = digest(e2e.current_inputs(root, manifest["track"]))
    return result


def junit_problem(directory, result):
    from . import e2e
    expected = result.get("junitSha256")
    try:
        raw = (directory / e2e.JUNIT).read_bytes() if expected else None
        if ((raw is not None and hashlib.sha256(raw).hexdigest() != expected)
                or (raw is None and result.get("status") == "pass")):
            return "Нет исходного отчёта JUnit или он изменился. Повтори forge_ui_e2e_run"
        # При записи сверяем сводку с самим XML. После записи в истории
        # остаётся отпечаток именно того файла, который прошёл сверку.
        if "planInputs" in result:
            parsed = e2e.parse_junit(raw.decode("utf-8-sig")) if raw is not None else None
            coverage = e2e.coverage(result["planInputs"], parsed["cases"] if parsed else [])
            if any(result.get(k) != v for k, v in coverage.items()):
                return "Список выполненных сценариев расходится с JUnit. Повтори forge_ui_e2e_run"
            if parsed and (any(result.get(k) != parsed[k] for k in ("tests", "passed", "failed", "skipped"))
                           or result.get("defects") != parsed["failed"]):
                return "Итоги прогона расходятся с JUnit. Повтори forge_ui_e2e_run"
    except (OSError, ValueError) as exc:
        return f"Не удалось проверить JUnit ({exc}). Повтори forge_ui_e2e_run"
    return None


def changed(root, manifest, name, paths, last):
    try:
        if TR.requirement_status(root, manifest, name) != "ok":
            return "требование отсутствует или изменено"
        previous = last.get("inputs")
        now = stamp(root, manifest, name, paths, with_e2e=isinstance(previous, dict) and "e2e" in previous)
        directory = paths["verify"] / f"iter-{last['iteration']}"
        if why := visual_problem(paths, TR.get_frame(manifest, name), directory, last.get("gates") or {}):
            return why + " в новой итерации"
        if why := junit_problem(directory, (last.get("gates") or {}).get("e2e") or {}):
            return why + " в новой итерации"
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return f"не удалось проверить входы: {exc}"
    if isinstance(previous, dict):
        if previous.get("verifyRules") != now["verifyRules"]:
            return "Изменились правила проверки — в новой итерации повтори forge_ui_screenshot и forge_ui_verify_compare"
        if previous.get("e2e") != now.get("e2e"):
            return "Изменились спецификация, план, конфигурация Playwright, тесты E2E или их импорты. Повтори forge_ui_e2e_run в новой итерации"
        why = viewport_problem(previous.get("viewport"), now["viewport"])
        if why:
            return why
    if previous != now:
        return "нет актуального отпечатка входов проверки — нужна новая итерация"
    return None
