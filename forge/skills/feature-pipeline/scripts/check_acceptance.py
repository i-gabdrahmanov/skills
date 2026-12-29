#!/usr/bin/env python3
"""check_acceptance.py — каждый критерий приёмки задачи подтверждён своим тестом.

Зачем. Критерии приёмки (`task-plan.tasks[].acceptance`) — единственное проверяемое «что
должно работать». Раньше их связь с кодом держалась только на словах: evals общие (compile,
coverage, «сьют зелёный»), RED-гейт мерил «все новые тесты падают», а какой тест какой критерий
проверяет — знал лишь LLM-судья. Задача закрывалась зелёной, хотя критерий мог не иметь ни
одного теста, и merge нёс его в мастер как сделанное.

Связь — МАРКЕР В КОДЕ ТЕСТА, рядом с тест-методом (комментарий или javadoc над ним):

    // @acceptance STOR-100:T1.2
    @Test
    void shouldRejectEmptyPeriod() { ... }

ID критерия — `<фича>:<задача>.<номер>`: фича — имя каталога доков с task-plan.json (у фикса —
ключ бага), номер — позиция в `acceptance[]` с единицы. Префикс фичи обязателен: ID задач
(`T1`, `T2`) повторяются от фичи к фиче, а маркеры старых фич остаются в тестах навсегда.
Полный список ID печатает `--list`. Один тест может закрывать несколько критериев
(`@acceptance STOR-100:T1.1, STOR-100:T1.3`).

Режимы:
  --list                  ID и тексты критериев (для тестописателя)
  (по умолчанию, static)  у каждого критерия ≥1 маркированный тест; маркеров на несуществующие
                          критерии фичи нет. Тесты не запускаются.
  --expect green          static + прогон маркированных тестов задачи: каждый выполнился и
                          ПРОШЁЛ (по-тестово, JUnit XML). Плюс артефакты задачи на диске
                          (check_build). Это гейт закрытия 04-build-<id> / fix-green.
  --expect red            static + прогон: каждый маркированный тест выполнился и УПАЛ.

НЕ ВСЁ ПРОВЕРЯЕТСЯ ТЕСТОМ (вид в UI, формат лога, нагрузка, поведение внешней системы,
документация). Такой критерий в task-plan — объект, решение принимается на дизайне и видно
пользователю при утверждении плана:

    {"text": "в аудит-логе пишется оператор и период", "verify": "manual",
     "reason": "формат лога проверяет сопровождение на стенде, юнит-тестом не ловится"}

Ручной критерий тест не требует, но и «просто так» не закрывается: на `--expect green` нужен
согласованный человеком маркер `acceptance-<ID>` (record_approval.py, в журнале approvals —
подделать его записью мимо скрипта нельзя). В evidence согласия — КАК проверено.
check_taskplan.py не пускает ручной критерий без reason и задачу с кодом, у которой ни одного
критерия под тестом.

Освобождённые от тестов задачи (no_test / слои из quality.no_test_layers): их тестовые
критерии печатаются как `exempt`, и /forge-merge пишет это в мастер как есть.

Usage:
    check_acceptance.py <task-plan.json> [--root .] [--task T1] [--list]
        [--expect green|red] [--test-cmd CMD] [--json]
Exit: 0 = pass, 2 = fail (нет теста у критерия / тест не прошёл / не выполнился).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

_SELF = Path(__file__).resolve().parent
for _p in (_SELF, _SELF.parents[1] / "pipeline-state" / "scripts", _SELF.parents[2] / "hooks"):
    if str(_p) not in sys.path and _p.is_dir():
        sys.path.insert(0, str(_p))

MARKER_RE = re.compile(r"@acceptance\s+((?:[\w.-]+:[\w-]+\.\d+)(?:\s*,\s*[\w.-]+:[\w-]+\.\d+)*)")
_ID_RE = re.compile(r"[\w.-]+:[\w-]+\.\d+")
# Объявление тест-метода: Java `void name(`, Kotlin `fun name(` / fun `name with spaces`(
_METHOD_RE = re.compile(r"\b(?:void|fun)\s+(`[^`]+`|[A-Za-z_]\w*)\s*\(")
_DISPLAY_RE = re.compile(r'@(?:org\.junit\.jupiter\.api\.)?DisplayName\(\s*"((?:[^"\\]|\\.)*)"\s*\)')
_PKG_RE = re.compile(r"^\s*package\s+([\w.]+)", re.M)
_TEST_EXT = (".java", ".kt")
_SKIP = {"build", "out", "target", ".gradle", ".idea", "node_modules", ".git"}
_GRADLEW = "gradlew.bat" if sys.platform == "win32" else "./gradlew"


def feature_of(plan_path: Path) -> str:
    """Фича для ID критериев — имя каталога доков (как у стейта прогона и /forge-merge)."""
    return Path(plan_path).resolve().parent.name


def normalize(item) -> dict:
    """Критерий task-plan → {text, verify: test|manual, reason}. Строка — тестовый критерий."""
    if isinstance(item, dict):
        verify = str(item.get("verify") or "test").strip().lower()
        return {"text": str(item.get("text") or "").strip(),
                "verify": "manual" if verify == "manual" else "test",
                "reason": str(item.get("reason") or "").strip()}
    return {"text": str(item or "").strip(), "verify": "test", "reason": ""}


def items(task: dict) -> list:
    """Непустые критерии задачи в нормальной форме, в порядке плана."""
    raw = task.get("acceptance") or []
    if isinstance(raw, (str, dict)):
        raw = [raw]                  # одиночный критерий вместо массива — не разбирать посимвольно
    return [c for c in (normalize(a) for a in raw) if c["text"]]


def criteria(feature: str, task: dict) -> list:
    """[(id, текст)] критериев задачи; номер — позиция в acceptance[] с единицы."""
    tid = str(task.get("id") or "?")
    return [(f"{feature}:{tid}.{i}", c["text"]) for i, c in enumerate(items(task), 1)]


def approval_key(ac: str) -> str:
    """Ключ согласия ручного критерия — уже в форме, в которой его хранит record_approval."""
    return "acceptance-" + (re.sub(r"[^A-Za-z0-9._-]+", "-", ac).strip("-") or "x")


def manual_approval(root: Path, ac: str) -> "dict | None":
    try:
        import forge_events as FE
        return FE.approval(Path(root), approval_key(ac))
    except Exception:  # noqa: BLE001 — журнала нет: согласия нет
        return None


def _test_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP and not d.startswith(".")]
        parts = Path(dirpath).parts
        if "test" not in parts:
            continue
        for f in filenames:
            if f.endswith(_TEST_EXT):
                yield Path(dirpath) / f


_NON_CODE = re.compile(r'//[^\n]*|/\*.*?\*/|""".*?"""|"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'', re.S)


def _method_context(text: str, outer: str):
    """Контекст строки для двоичного имени JUnit @Nested и параметризованных тестов."""
    masked = _NON_CODE.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), text)
    depth, stack = 0, []
    nested = parameterized = False
    name = None
    for line in masked.splitlines():
        if re.search(r"@(?:[\w.]+\.)?Nested\b", line):
            nested = True
        if nested and (match := re.search(r"\bclass\s+([\w$]+)", line)):
            name = match[1]
        if re.search(r"@(?:[\w.]+\.)?ParameterizedTest\b", line):
            parameterized = True
        yield outer + "".join("$" + cls for _, cls in stack), parameterized
        if _METHOD_RE.search(line):
            parameterized = False
        for token in re.findall("[{}]", line):
            if token == "{":
                depth += 1
                if name:
                    stack.append((depth, name))
                    nested, name = False, None
            else:
                depth -= 1
                while stack and stack[-1][0] > depth:
                    stack.pop()


def scan(root: Path, feature: "str | None" = None) -> dict:
    """{id критерия: [{"test": "pkg.Class.method", "class": "pkg.Class", "file": rel}]}.

    Маркер привязывается к БЛИЖАЙШЕМУ следующему объявлению метода в файле. Маркер без метода
    ниже (висит в конце файла) — в ключе "" не попадает никуда: такой тест не существует."""
    root = Path(root)
    out: dict = {}
    for f in _test_files(root):
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "@acceptance" not in text:
            continue
        m = _PKG_RE.search(text)
        outer = (m.group(1) + "." if m else "") + f.stem
        pending = []
        display_name = None
        aliases = {}
        entries = []
        for line, (cls, parameterized) in zip(text.splitlines(), _method_context(text, outer)):
            mk = MARKER_RE.search(line)
            if mk:
                pending += _ID_RE.findall(mk.group(1))
                continue
            display = _DISPLAY_RE.search(line)
            if display:
                try:
                    display_name = json.loads('"' + display.group(1) + '"')
                except ValueError:
                    display_name = None
                line = line[display.end():]
            mm = _METHOD_RE.search(line)
            if not mm:
                if "{" in line and display_name:
                    display_name = None
                continue
            name = mm.group(1).strip("`")
            entry = {"test": f"{cls}.{name}", "class": cls, "method": name,
                     "file": f.relative_to(root).as_posix()}
            if parameterized:
                entry["parameterized"] = True
            if display_name:
                entry["display_name"] = display_name
                aliases.setdefault((cls, display_name), set()).add(name)
            entries.append((pending, entry))
            pending, display_name = [], None
        for ids, entry in entries:
            display = entry.get("display_name")
            candidates = aliases.get((entry["class"], display), set())
            if len(candidates) > 1:
                entry["display_candidates"] = sorted(candidates)
            for ac in ids:
                if not feature or ac.startswith(feature + ":"):
                    out.setdefault(ac, []).append(entry)
    return out


def _cfg(root: Path) -> dict:
    try:
        from _config_loader import load_project_config
        return load_project_config(root) or {}
    except Exception:  # noqa: BLE001
        return {}


def _exempt(task: dict, cfg: dict) -> bool:
    try:
        import pipeline_phases as PP
        return (not PP.task_touches_code(task)) or PP.task_is_test_exempt(task, cfg)
    except Exception:  # noqa: BLE001 — предикат не поднялся: не освобождаем (fail-closed)
        return False


def analyze(plan: dict, feature: str, found: dict, cfg: dict, task_id: "str | None" = None) -> dict:
    """Матрица «критерий → тесты» по задачам плана + нарушения (static-слой)."""
    tasks = [t for t in (plan.get("tasks") or []) if isinstance(t, dict)]
    if task_id and not any(str(task.get("id")) == task_id for task in tasks):
        return {"rows": [], "errors": [f"задачи '{task_id}' нет в task-plan"]}
    known = {ac for t in tasks for ac, _ in criteria(feature, t)}
    rows, errors = [], []
    for t in tasks:
        if task_id and str(t.get("id")) != task_id:
            continue
        exempt = _exempt(t, cfg)
        for (ac, text), c in zip(criteria(feature, t), items(t)):
            tests = found.get(ac, [])
            if c["verify"] == "manual":
                st = "manual"
                if not c["reason"]:
                    errors.append(f"{ac} «{text}»: ручная проверка без reason — почему не тестом?")
            else:
                st = "exempt" if exempt else ("covered" if tests else "no-test")
            if st == "no-test":
                errors.append(f"{ac} «{text}»: нет теста с маркером `@acceptance {ac}` "
                              f"(не проверяется тестом — это решение дизайна: "
                              f"verify:\"manual\" + reason в task-plan)")
            rows.append({"id": ac, "task": str(t.get("id")), "text": text, "status": st,
                         "reason": c["reason"], "tests": [x["test"] for x in tests]})
    scoped = {ac for ac in found if not task_id or ac.split(":", 1)[1].startswith(f"{task_id}.")}
    for ac in sorted(scoped - known):
        errors.append(f"маркер `@acceptance {ac}` ссылается на несуществующий критерий "
                      f"({', '.join(x['test'] for x in found[ac])}) — номер устарел после правки плана?")
    return {"rows": rows, "errors": errors}


def is_default_gradle_test(command: str | None) -> bool:
    return command in (None, "", "./gradlew test", "gradlew.bat test",
                       "./gradlew test jacocoTestReport", "gradlew.bat test jacocoTestReport")


def test_module(entry: dict) -> str:
    return entry["file"].partition("src/test/")[0].strip("/")


def gradle_test_groups(found: dict, tests: set[str], *, methods: bool = False) -> dict[str, set[str]]:
    groups: dict[str, set[str]] = {}
    for entries in found.values():
        for entry in entries:
            if entry["test"] in tests:
                directory = test_module(entry)
                module = ":" + directory.replace("/", ":") if directory else ""
                groups.setdefault(module, set()).add(entry["test" if methods else "class"])
    return groups


def gradle_batches(found: dict, tests: set[str]):
    """Обычные методы запускаются вместе, параметризованные — по одному на свежий XML."""
    selectors = gradle_test_groups(found, tests, methods=True)
    isolated = {entry["test"] for entries in found.values() for entry in entries
                if entry.get("parameterized")}
    for module, methods in sorted(selectors.items()):
        if methods - isolated:
            yield module, methods - isolated, None
        for method in sorted(methods & isolated):
            yield module, {method}, method


def _test_cmd(cfg: dict, classes: list, override: "str | None") -> str:
    base = override or (cfg.get("quality") or {}).get("test_command") or ""
    maven = ((cfg.get("project") or {}).get("build_system") == "maven")
    if not base:
        base = "mvn -q test" if maven else f"{_GRADLEW} test"
    if maven:
        names = ",".join(c.rsplit(".", 1)[-1] for c in classes)
        return f"{base} -Dtest={shlex.quote(names)} -Dsurefire.failIfNoSpecifiedTests=false"
    filters = "".join(f" --tests {shlex.quote(c)}" for c in classes)
    # В простом Gradle-вызове параметры задачи должны идти до следующей задачи.
    if re.fullmatch(r"(?:gradle|\./gradlew|gradlew\.bat)(?:[ \t]+[\w:.-]+)+", base):
        words = base.split()
        for i, word in enumerate(words[1:], 1):
            if word.startswith("-"):
                continue
            task = word.rsplit(":", 1)[-1].lower()
            if task == "itkafka" or (
                    task.endswith("test") and not task.startswith("clean")):
                return " ".join(words[:i + 1]) + filters + (
                    " " + " ".join(words[i + 1:]) if words[i + 1:] else "")
    return base + filters


def report_states(found: dict, report: dict) -> dict[str, str]:
    """Связывает результаты JUnit с методами, на которые указывают маркеры."""
    cases = report.get("cases")
    if cases is None:
        cases = [(cls, name, state)
                 for key, state in (("red", "failed"), ("green", "passed"))
                 for cls, _, name in (item.rpartition(".") for item in report.get(key, []))]
    result = {}
    for entries in found.values():
        for entry in entries:
            cls, method = entry["class"], entry["method"]
            display = entry.get("display_name")
            states = set()
            ambiguous = []
            for xml_class, xml_name, state in cases:
                if xml_class != cls and xml_class != cls.rsplit(".", 1)[-1]:
                    continue
                if xml_name == display and entry.get("display_candidates"):
                    ambiguous = entry["display_candidates"]
                elif xml_name == display or xml_name.split("(", 1)[0] == method:
                    states.add(state)
            if ambiguous:
                result[entry["test"]] = f"неоднозначный @DisplayName: {', '.join(ambiguous)}"
            elif "error" in states:
                result[entry["test"]] = "error"
            elif "skipped" in states:
                result[entry["test"]] = "skipped"
            elif states:
                result[entry["test"]] = "failed" if "failed" in states else "passed"
    return result


def run_check(root: Path, rows: list, found: dict, cfg: dict, expect: str,
              test_cmd: "str | None", timeout: int = 1800) -> list:
    """Прогон маркированных тестов; проставляет rows[].result. Возвращает нарушения."""
    import junit_report
    scoped_found = {row["id"]: found[row["id"]] for row in rows if row["status"] == "covered"}
    tests = sorted({t for r in rows if r["status"] == "covered" for t in r["tests"]})
    if not tests:
        return []
    classes = sorted({t.rsplit(".", 1)[0] for t in tests})
    quality = cfg.get("quality") or {}
    maven = (cfg.get("project") or {}).get("build_system") == "maven"
    groups = gradle_test_groups(scoped_found, set(tests))
    if groups and not maven and is_default_gradle_test(test_cmd or quality.get("test_command")):
        commands = [
            (_test_cmd(cfg, sorted(group), f"{_GRADLEW} {shlex.quote(module + ':cleanTest')} "
                                           f"{shlex.quote(module + ':test')}"),
             [root / module.lstrip(":").replace(":", "/")],
             {method.rsplit(".", 1)[0] for method in group}, isolated)
            for module, group, isolated in gradle_batches(scoped_found, set(tests))
        ]
    else:
        roots = [root / module.lstrip(":").replace(":", "/") for module in groups]
        commands = [(_test_cmd(cfg, classes, test_cmd), roots, classes, None)]
    failed_commands = []
    cases_by_module = {}
    with junit_report.test_run_lock(root):
        for cmd, roots, expected_classes, isolated in commands:
            before = junit_report.snapshot(root, roots)
            try:
                completed = subprocess.run(cmd, shell=True, cwd=str(root), capture_output=True,
                                           text=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                return [f"прогон тестов не уложился в {timeout} с: {cmd}"]
            if bool(completed.returncode) != (expect == "red"):
                tail = (completed.stderr or completed.stdout).strip()[-1500:]
                failed_commands.append(f"Команда завершилась с кодом {completed.returncode}: {cmd}\n{tail}")
            reports = junit_report.changed_reports(before, junit_report.snapshot(root, roots))
            for path in reports:
                module = junit_report.report_module(path)
                if module in roots:
                    cases = junit_report.tally([path], classes=expected_classes,
                                               isolated_method=isolated)["cases"]
                    cases_by_module.setdefault(module, []).extend(cases)

    errors = []
    want = "passed" if expect == "green" else "failed"
    for r in rows:
        if r["status"] != "covered":
            continue
        res = {}
        for entry in scoped_found[r["id"]]:
            method = entry["test"]
            state = report_states({r["id"]: [entry]},
                                  {"cases": cases_by_module.get(root / test_module(entry), [])})
            actual = state.get(method, "not-run")
            if res.get(method, want) == want:
                res[method] = actual
        r["result"] = res
        bad = [f"{x} ({s})" for x, s in res.items() if s != want]
        if bad:
            errors.append(f"{r['id']} «{r['text']}»: тест не {'прошёл' if want == 'passed' else 'упал'}"
                          f" — {', '.join(bad)}")
    return failed_commands + errors


def argument_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(allow_abbrev=False, description="Критерии приёмки ↔ тесты.")
    ap.add_argument("plan")
    ap.add_argument("--root", default=".")
    ap.add_argument("--task", default=None)
    ap.add_argument("--list", action="store_true", help="напечатать ID и тексты критериев")
    ap.add_argument("--expect", choices=("green", "red"), default=None)
    ap.add_argument("--test-cmd", default=None, help="базовая команда тестов (без фильтра)")
    ap.add_argument("--json", action="store_true")
    return ap


def main(argv=None) -> int:
    args = argument_parser().parse_args(argv)

    root = Path(args.root).resolve()
    plan_path = Path(args.plan)
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"✗ task-plan нечитаем: {e}", file=sys.stderr)
        return 2
    feature = feature_of(plan_path)
    cfg = _cfg(root)

    if args.list:
        if args.task and not any(isinstance(t, dict) and str(t.get("id")) == args.task
                                 for t in plan.get("tasks") or []):
            print(f"задачи '{args.task}' нет в task-plan", file=sys.stderr)
            return 2
        for t in plan.get("tasks") or []:
            if args.task and str(t.get("id")) != args.task:
                continue
            ex = " (задача освобождена от тестов — маркер не нужен)" if _exempt(t, cfg) else ""
            for (ac, text), c in zip(criteria(feature, t), items(t)):
                tail = (f" (ручная проверка, тест не нужен: {c['reason']})"
                        if c["verify"] == "manual" else ex)
                print(f"{ac}\t{text}{tail}")
        return 0

    found = scan(root, feature)
    res = analyze(plan, feature, found, cfg, args.task)
    errors = list(res["errors"])

    if args.expect == "green":
        import check_build
        for t in plan.get("tasks") or []:
            if args.task and str(t.get("id")) != args.task:
                continue
            for art in t.get("artifacts") or []:
                if check_build.find_artifact(root, str(art)) is None:
                    errors.append(f"{t.get('id')}: нет артефакта задачи в коде — {art}")
    if args.expect and not res["errors"]:
        errors += run_check(root, res["rows"], found, cfg, args.expect, args.test_cmd)
    if args.expect == "green":
        rp = Path(__file__).resolve().parents[2] / "pipeline-state" / "scripts" / "record_approval.py"
        for r in res["rows"]:
            if r["status"] != "manual":
                continue
            ok = manual_approval(root, r["id"])
            r["approval"] = ({k: ok.get(k) for k in ("approved_by", "evidence", "reason", "ts")}
                             if ok else None)
            if not ok:
                errors.append(
                    f"{r['id']} «{r['text']}»: ручная проверка не подтверждена человеком. "
                    f"Покажи пользователю критерий и что именно проверить, спроси, проверено ли "
                    f"и как; на его ответ — python3 {rp} --project {root} --key "
                    f"{approval_key(r['id'])} --kind acceptance --approver user --evidence "
                    f"\"<дословная фраза пользователя: как проверено>\" --reason \"<кратко>\". "
                    f"Цитата сверяется с транскриптом — своими словами не пройдёт")

    out = {"status": "fail" if errors else "pass", "feature": feature, "task": args.task,
           "expect": args.expect or "static", "criteria": res["rows"], "errors": errors}
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"Acceptance gate ({out['expect']}): {'✓ PASS' if not errors else '✗ FAIL'}")
        for r in res["rows"]:
            mark = {"covered": "✓", "exempt": "·", "no-test": "✗", "manual": "✋"}[r["status"]]
            tail = (", ".join(r["tests"]) if r["tests"] and r["status"] != "manual"
                    else f"ручная проверка ({r['reason']})" if r["status"] == "manual"
                    else r["status"])
            print(f"  {mark} {r['id']} «{r['text']}» — {tail}")
        for e in errors:
            print(f"  ✗ {e}")
    return 2 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
