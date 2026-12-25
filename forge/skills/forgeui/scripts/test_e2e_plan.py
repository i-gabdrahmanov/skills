"""test_e2e_plan.py — гейт e2e: план по сценариям ui-spec, прогон playwright, разбор JUnit (задача 5.5, спека §14.8, §11.2, INV-C36, B19, F15, QG-N17).

Пинит: имена файлов детерминированы по id сценария (`ui-spec#2` → `ui-spec-2.e2e.spec.ts`, без каталогов и странных символов, разные id не сливаются); контекст REMOVED → `skip` с
причиной и НЕТ в списке файлов (N17); `hasE2e: false` и «все сценарии удаляются» → гейт `skipped` с причиной, сказанной один раз; каталог тестов — `testDir` из playwright.config, иначе
`e2e/`, и никогда не внутри outputDir (там пишет только ui-build); разбор JUnit (passed / failed / error / skipped, вложенные наборы, строка из стека, обрезка длинного сообщения,
негодный XML); падения → дефекты `zone: e2e` со стабильным id; прогон: нет файлов / нет `@playwright/test` / не установлен / нет npx → `skipped` с причиной и без запуска, код 0 и отчёт → `pass`,
падения → `fail` с дефектами, прогон без отчёта и по таймауту → `fail` (не «прошёл»), чистый отчёт при коде ≠ 0 → `fail`; настоящий подпроцесс через поддельный `npx` в PATH; запись итерации берёт
статус и падения из `e2e-summary.json`: слова агента проигрывают, «pass» без прогона — `skipped`, падение блокирует clean, решение «ложное срабатывание» снимает блокировку; инструмент в реестре.
"""
from __future__ import annotations

import json
import os
import stat
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from forge_ui import tools as T  # noqa: E402
from forge_ui.verify import e2e as E  # noqa: E402
from forge_ui.verify import decisions as DEC  # noqa: E402
from test_verify_state import World, SKIPPED  # noqa: E402

JUNIT_FAIL = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites id="" name="" tests="3" failures="1" skipped="1" errors="0" time="1.2">
<testsuite name="ui-spec-1.e2e.spec.ts" timestamp="2026-10-26T10:00:00.000Z" hostname="x" tests="3" failures="1" skipped="1" errors="0" time="1.1">
<testcase name="заголовок виден" classname="ui-spec-2.e2e.spec.ts" time="0.4"></testcase>
<testcase name="кнопка отправляет" classname="ui-spec-1.e2e.spec.ts" time="0.5"><failure message="expect(locator).toHaveText(expected)" type="FAILURE"><![CDATA[Error: expect(locator).toHaveText
    at e2e/ui-spec-1.e2e.spec.ts:14:30]]></failure></testcase>
<testcase name="отложено" classname="ui-spec-1.e2e.spec.ts" time="0"><skipped/></testcase>
</testsuite>
</testsuites>"""
JUNIT_FIRST = """<testsuites><testsuite name="ui-spec-1.e2e.spec.ts" tests="1" failures="0"><testcase name="ok" classname="ui-spec-1.e2e.spec.ts"/></testsuite></testsuites>"""
JUNIT_PASS = JUNIT_FIRST.replace("</testsuites>", '<testsuite name="ui-spec-2.e2e.spec.ts"><testcase name="second"/></testsuite></testsuites>')

SPEC = """# Спека

## Сценарии

#### Scenario: заголовок виден
Given экран открыт
Then виден «Заголовок»

#### Scenario: кнопка отправляет
Given форма заполнена
When нажата кнопка
Then уходит запрос

## REMOVED Requirements

### Requirement: старая кнопка

#### Scenario: старая кнопка пропала
Given экран открыт
Then кнопки нет
"""


def sc(i, **kw):
    return dict({"id": i, "title": f"t-{i}", "body": f"b-{i}", "context": [], "line": 3, "file": "ui-spec.md"}, **kw)


class Names(unittest.TestCase):
    def test_file_name_follows_the_scenario_id(self):
        self.assertEqual(E.file_name("ui-spec#2"), "ui-spec-2.e2e.spec.ts")
        self.assertEqual(E.file_name("promo-spec#1"), "promo-spec-1.e2e.spec.ts")
        self.assertEqual(E.file_name("ui-spec#2"), E.file_name("ui-spec#2"))
        self.assertEqual(E.file_name("спека#3"), "спека-3.e2e.spec.ts", "кириллица в имени остаётся")

    def test_a_name_never_carries_directories_or_odd_characters(self):
        for bad in ("a/b#1", "..\\x#1", "a b:c#1", "../../etc#1", "x\n#1"):
            n = E.file_name(bad)
            self.assertNotIn("/", n)
            self.assertNotIn("\\", n)
            self.assertTrue(n.endswith(E.SUFFIX) and not n.startswith("."), n)
            self.assertEqual(Path(n).name, n)


class Plan(World):
    def plan(self, **spec):
        base = {"e2e": [], "removedScenarios": [], "hasE2e": False}
        base.update(spec)
        return E.plan(self.root, self.TB.TRACK, base)

    def test_scenarios_become_files_in_a_stable_order(self):
        p = self.plan(e2e=[sc("ui-spec#2"), sc("ui-spec#1")], hasE2e=True)
        self.assertEqual([s["id"] for s in p["scenarios"]], ["ui-spec#1", "ui-spec#2"])
        self.assertEqual(p["files"], ["e2e/ui-spec-1.e2e.spec.ts", "e2e/ui-spec-2.e2e.spec.ts"])
        self.assertEqual(p["dir"], "e2e")
        self.assertNotIn("gate", p)
        self.assertIn("e2e/", p["nextStep"])
        self.assertEqual(p, self.plan(e2e=[sc("ui-spec#1"), sc("ui-spec#2")], hasE2e=True), "порядок входа на план не влияет")

    def test_removed_behaviour_is_skipped_with_a_reason_and_has_no_file_to_write(self):
        p = self.plan(e2e=[sc("ui-spec#1")], removedScenarios=[sc("ui-spec#2", context=["REMOVED Requirements"])], hasE2e=True)
        by = {s["id"]: s for s in p["scenarios"]}
        self.assertIn("REMOVED", by["ui-spec#2"]["skip"])
        self.assertNotIn("skip", by["ui-spec#1"])
        self.assertEqual(p["files"], ["e2e/ui-spec-1.e2e.spec.ts"], "теста на удаляемое поведение нет в списке файлов (N17)")
        self.assertEqual([s["id"] for s in p["skipped"]], ["ui-spec#2"])
        self.assertIn("скипнут", p["nextStep"].lower().replace("скипнутые", "скипнут"))

    def test_no_scenarios_means_a_skipped_gate_with_the_reason(self):
        p = self.plan()
        self.assertEqual(p["gate"]["status"], "skipped")
        self.assertIn("hasE2e: false", p["gate"]["reason"])
        self.assertEqual((p["files"], p["scenarios"]), ([], []))
        self.assertIn("ОДИН раз", p["nextStep"])

    def test_only_removed_scenarios_also_skip_the_gate(self):
        p = self.plan(removedScenarios=[sc("ui-spec#1", context=["REMOVED Requirements"])])
        self.assertEqual(p["gate"]["status"], "skipped")
        self.assertIn("REMOVED", p["gate"]["reason"])
        self.assertEqual(p["files"], [])

    def test_names_that_collapse_to_one_file_stay_distinct(self):
        p = self.plan(e2e=[sc("a/b#1"), sc("a_b#1")], hasE2e=True)
        self.assertEqual(len(set(p["files"])), 2, p["files"])

    def test_the_test_dir_comes_from_the_playwright_config(self):
        (self.root / "playwright.config.ts").write_text("export default defineConfig({\n  testDir: './tests/e2e',\n});\n", encoding="utf-8")
        self.assertEqual(self.plan(e2e=[sc("s#1")], hasE2e=True)["files"], ["tests/e2e/s-1.e2e.spec.ts"])

    def test_only_active_test_dir_outside_output_is_used(self):
        from forge_ui import config
        (self.root / config.CONFIG_REL).write_text("project:\n  outputDir: e2e\n", encoding="utf-8")
        self.assertEqual(E.test_dir(self.root)[0], "tests/e2e")
        path = self.root / "playwright.config.ts"
        path.write_text("// testDir: 'old'\n/* testDir: 'legacy' */ export default { use: { baseURL: 'http://localhost' }, testDir: './checks' }", encoding="utf-8")
        self.assertEqual(E.test_dir(self.root)[0], "checks")

    def test_a_test_dir_inside_the_output_dir_is_refused_by_name(self):
        out = "src/modules"
        (self.root / "playwright.config.ts").write_text(f"export default {{ testDir: '{out}/tests' }}", encoding="utf-8")
        p = self.plan(e2e=[sc("s#1")], hasE2e=True)
        self.assertEqual(p["dir"], "e2e")
        self.assertTrue(any("outputDir" in w and out in w for w in p["warnings"]), p.get("warnings"))
        (self.root / "playwright.config.ts").write_text("export default { testDir: '.' }", encoding="utf-8")
        self.assertEqual(self.plan(e2e=[sc("s#1")], hasE2e=True)["dir"], "e2e", "весь репо = внутри outputDir")

    def test_only_exported_root_test_dir_applies(self):
        config = self.root / "playwright.config.ts"
        for source in ("const example={testDir:'sample'}; export default {metadata:{testDir:'old'},testDir:'checks'}",
                       "const cfg = defineConfig({testDir:'checks'}); export default cfg;",
                       "module.exports = {testDir:'checks'}",
                       "const base={workers:1}; export default {testDir:'checks', ...base}",
                       "export default {...unknown, testDir:'checks'}",
                       "const folder='./checks'; export default {testDir:folder}",
                       "import {defineConfig as cfg} from '@playwright/test'; export default cfg({testDir:'old'}, {testDir:'checks'})",
                       "const base={testDir:'checks'}; export default {testDir:'old', ...base}"):
            config.write_text(source, encoding="utf-8")
            self.assertEqual(E.test_dir(self.root), ("checks", []))
        config.write_text("export default {testDir:'old', testDir:'new'}", encoding="utf-8")
        directory, warnings = E.test_dir(self.root)
        self.assertEqual(directory, "e2e")
        self.assertTrue(warnings)
        config.write_text("export default {testDir:`./${name}/checks`}", encoding="utf-8")
        self.assertEqual(E.test_dir(self.root)[0], "e2e")
        config.write_text("export default {testDir:'old', ...unknown}", encoding="utf-8")
        self.assertEqual(self.plan(e2e=[sc("s#1")], hasE2e=True)["needsInput"], "testDir")

    def test_a_test_dir_outside_the_repo_or_not_a_literal_falls_back(self):
        (self.root / "playwright.config.ts").write_text("export default { testDir: '../outside' }", encoding="utf-8")
        p = self.plan(e2e=[sc("s#1")], hasE2e=True)
        self.assertEqual(p["dir"], "e2e")
        self.assertTrue(p.get("warnings"))
        (self.root / "playwright.config.ts").write_text("export default { testDir: path.join(__dirname, 'x') }", encoding="utf-8")
        p = self.plan(e2e=[sc("s#1")], hasE2e=True)
        self.assertEqual(p["dir"], "e2e")
        self.assertEqual((p["needsInput"], p["files"]), ("testDir", []))
        self.assertTrue(p["warnings"])


class Junit(unittest.TestCase):
    def test_failure_identity_preserves_spaces_in_message_and_body(self):
        for template in ('<failure message="{}"/>', '<failure><![CDATA[{}]]></failure>'):
            failures = set()
            for text in ("Send now", "Send  now", "Send\u00a0now"):
                xml = "<testsuite><testcase>" + template.format(text) + "</testcase></testsuite>"
                failures.add(E.parse_junit(xml)["cases"][0]["failure"])
            self.assertEqual(len(failures), 3)

    def test_passed_failed_skipped_and_the_line_from_the_stack(self):
        got = E.parse_junit(JUNIT_FAIL)
        self.assertEqual((got["tests"], got["passed"], got["failed"], got["skipped"]), (3, 1, 1, 1))
        bad = [c for c in got["cases"] if c["status"] == "failed"][0]
        self.assertEqual((bad["title"], bad["line"]), ("кнопка отправляет", 14))
        self.assertIn("toHaveText", bad["message"])

    def test_error_elements_count_as_failures_and_a_single_suite_root_is_read(self):
        got = E.parse_junit('<testsuite name="x.e2e.spec.ts"><testcase name="a"><error message="boom"/></testcase></testsuite>')
        self.assertEqual((got["tests"], got["failed"]), (1, 1))
        self.assertEqual(got["cases"][0]["message"], "boom")

    def test_a_long_message_is_clipped_and_whitespace_collapsed(self):
        got = E.parse_junit(f'<testsuite name="x"><testcase name="a"><failure message="{"слово " * 400}"/></testcase></testsuite>')
        m = got["cases"][0]["message"]
        self.assertLessEqual(len(m), E.MAX_MESSAGE)
        self.assertTrue(m.endswith("…"))

    def test_bad_xml_is_named_not_swallowed(self):
        with self.assertRaises(E.E2eError):
            E.parse_junit("<testsuites><testsuite>")

    def test_defects_have_stable_ids_zone_and_location_from_the_plan(self):
        planned = [{"id": "ui-spec#1", "file": "e2e/ui-spec-1.e2e.spec.ts"}]
        parsed = E.parse_junit(JUNIT_FAIL)
        a = E.defects_of(parsed, planned)
        b = E.defects_of(E.parse_junit(JUNIT_FAIL), planned)
        self.assertEqual(a, b, "id стабилен между прогонами")
        self.assertEqual(len(a), 1)
        d = a[0]
        self.assertEqual((d["zone"], d["source"], d["severity"], d["code"], d["rule"]), ("e2e", "e2e", "major", "E2E_FAIL", "ui-spec#1"))
        self.assertEqual(d["location"], {"file": "e2e/ui-spec-1.e2e.spec.ts", "line": 14})
        self.assertEqual(d["element"], "кнопка отправляет")
        self.assertTrue(d["id"].startswith("e2e-"))
        other = E.defects_of(parsed, [{"id": "ui-spec#9", "file": "e2e/ui-spec-1.e2e.spec.ts"}])
        self.assertNotEqual(other[0]["id"], d["id"], "другой сценарий — другой id")

    def test_two_failures_in_one_scenario_keep_their_own_ids_whatever_the_order(self):
        planned = [{"id": "ui-spec#1", "file": "e2e/ui-spec-1.e2e.spec.ts"}]
        one = '<testcase name="первый" classname="ui-spec-1.e2e.spec.ts"><failure message="a"/></testcase>'
        two = '<testcase name="второй" classname="ui-spec-1.e2e.spec.ts"><failure message="b"/></testcase>'
        a = {d["element"]: d["id"] for d in E.defects_of(E.parse_junit(f'<testsuite name="x">{one}{two}</testsuite>'), planned)}
        b = {d["element"]: d["id"] for d in E.defects_of(E.parse_junit(f'<testsuite name="x">{two}{one}</testsuite>'), planned)}
        self.assertEqual(a, b)
        self.assertEqual(len(set(a.values())), 2, "падения разных тестов одного сценария — разные пункты")

    def test_a_file_outside_the_plan_is_named_and_same_titles_get_distinct_ids(self):
        xml = ('<testsuite name="x"><testcase name="t" classname="foreign.spec.ts"><failure message="a"/></testcase>'
               '<testcase name="t" classname="foreign.spec.ts"><failure message="b"/></testcase></testsuite>')
        got = E.defects_of(E.parse_junit(xml), [])
        self.assertEqual(len(got), 2)
        self.assertEqual(len({d["id"] for d in got}), 2)
        self.assertIn("не из плана", got[0]["message"])


class Run(World):
    def setUp(self):
        super().setUp()
        self.spec_path = self.root / "spec" / "ui-spec.md"
        self.spec_path.parent.mkdir(parents=True, exist_ok=True)
        self.spec_path.write_text(SPEC, encoding="utf-8")
        T.call("forge_ui_track_manifest", self.root, {"track": self.TB.TRACK, "set": {"specs": ["spec/ui-spec.md"]}})
        self.it = self.fake_iteration(1)

    def rel(self):
        return self.it.relative_to(self.root).as_posix()

    def spec(self):
        return T.call("forge_ui_spec", self.root, {"feature": self.TB.TRACK})

    def tests(self, *names):
        for n in names:
            p = self.root / "e2e" / n
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("import { test } from '@playwright/test';\n", encoding="utf-8")

    def playwright(self, installed=True, declared=True):
        if declared:
            (self.root / "package.json").write_text(json.dumps({"devDependencies": {"@playwright/test": "^1.50.0"}}), encoding="utf-8")
        if installed:
            p = self.root / "node_modules" / "@playwright" / "test" / "package.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"version": "1.50.1"}), encoding="utf-8")

    def go(self, runner=None, **kw):
        return E.run(self.root, self.TB.TRACK, None, self.it, self.spec(), runner=runner, **kw)

    def summary(self):
        return json.loads((self.it / E.SUMMARY).read_text(encoding="utf-8"))

    def defects(self):
        return json.loads((self.it / E.DEFECTS).read_text(encoding="utf-8"))["defects"]

    @staticmethod
    def runner(xml=None, rc=1, tail="", timed_out=False, calls=None):
        def run(root, files, junit, timeout):
            if calls is not None:
                calls.append(list(files))
            if xml is not None:
                junit.write_text(xml, encoding="utf-8")
            return (None if timed_out else rc), tail, timed_out
        return run

    # --- планирование по настоящему разбору спек ---
    def test_the_plan_comes_from_the_real_parsed_spec_and_skips_removed(self):
        p = T.call("forge_ui_e2e_plan", self.root, {"track": self.TB.TRACK})
        self.assertTrue(p["hasE2e"])
        self.assertEqual(p["files"], ["e2e/ui-spec-1.e2e.spec.ts", "e2e/ui-spec-2.e2e.spec.ts"])
        self.assertEqual([s["id"] for s in p["skipped"]], ["ui-spec#3"], "сценарий из REMOVED Requirements скипнут и не пишется (N17)")
        self.assertEqual(p["scenarios"][0]["title"], "заголовок виден")
        self.assertIn("Заголовок", p["scenarios"][0]["body"])

    def test_without_specs_the_gate_is_skipped_once_with_a_reason_and_artifacts(self):
        self.spec_path.unlink()
        T.call("forge_ui_track_manifest", self.root, {"track": self.TB.TRACK, "set": {"specs": None}})
        p = T.call("forge_ui_e2e_plan", self.root, {"track": self.TB.TRACK})
        self.assertFalse(p["hasE2e"])
        self.assertEqual(p["gate"]["status"], "skipped")
        r = T.call("forge_ui_e2e_run", self.root, {"track": self.TB.TRACK, "iterationDir": self.rel()})
        self.assertEqual((r["status"], r["ran"]), ("skipped", False))
        self.assertIn("hasE2e: false", r["reason"])
        self.assertEqual(self.defects(), [])

    # --- пропуски ---
    def test_scenarios_without_written_tests_skip_and_name_the_files(self):
        calls = []
        r = self.go(self.runner(calls=calls))
        self.assertEqual((r["status"], r["ran"]), ("skipped", False))
        self.assertEqual(r["notWritten"], ["e2e/ui-spec-1.e2e.spec.ts", "e2e/ui-spec-2.e2e.spec.ts"])
        self.assertIn("тестов нет", r["reason"])
        self.assertEqual(calls, [], "без файлов прогон не запускается")

    def test_no_playwright_package_skips_with_the_reason_and_installs_nothing(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        calls = []
        r = self.go(self.runner(calls=calls))
        self.assertEqual(r["status"], "skipped")
        self.assertIn("package.json", r["reason"])
        self.assertEqual(calls, [])
        self.assertFalse((self.root / "node_modules").exists())

    def test_declared_but_not_installed_is_a_different_reason(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        self.playwright(installed=False)
        calls = []
        r = self.go(self.runner(calls=calls))
        self.assertEqual(r["status"], "skipped")
        self.assertIn("не установлен", r["reason"])
        self.assertEqual(calls, [])

    def test_an_npx_that_cannot_be_started_skips_with_its_own_reason(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        self.playwright()
        broken = self.root / "fakebin" / "npx"
        broken.parent.mkdir()
        broken.write_text("не исполняемый файл", encoding="utf-8")
        broken.chmod(0o755)
        with mock.patch.object(E.shutil, "which", return_value=str(broken)):
            r = self.go()
        self.assertEqual((r["status"], r["ran"]), ("skipped", False))
        self.assertIn("не запустился", r["reason"])

    def test_a_missing_npx_skips_with_its_own_reason(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        self.playwright()
        with mock.patch.object(E.shutil, "which", return_value=None):
            r = self.go()
        self.assertEqual(r["status"], "skipped")
        self.assertIn("npx", r["reason"])

    # --- прогон ---
    def test_only_written_files_are_run_and_missing_scenarios_block_pass(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        self.playwright()
        calls = []
        r = self.go(self.runner(JUNIT_FIRST, rc=0, calls=calls))
        self.assertEqual((r["status"], r["ran"], r["tests"], r["passed"], r["failed"]), ("fail", True, 1, 1, 0))
        self.assertEqual(calls, [["e2e/ui-spec-1.e2e.spec.ts"]])
        self.assertEqual(r["notWritten"], ["e2e/ui-spec-2.e2e.spec.ts"], "не написанное названо, а не замолчано")
        self.assertEqual(self.defects(), [])
        self.assertEqual(self.summary()["status"], "fail")
        self.assertFalse(self.record("pass")["clean"])

    def test_failures_become_defects_and_fail_the_gate(self):
        self.tests("ui-spec-1.e2e.spec.ts", "ui-spec-2.e2e.spec.ts")
        self.playwright()
        r = self.go(self.runner(JUNIT_FAIL, rc=1))
        self.assertEqual((r["status"], r["failed"], r["defects"]), ("fail", 1, 1))
        self.assertIn("упало тестов: 1", r["reason"])
        d = self.defects()[0]
        self.assertEqual((d["zone"], d["location"]["file"]), ("e2e", "e2e/ui-spec-1.e2e.spec.ts"))
        self.assertIn("не глуши", r["nextStep"])

    def test_a_run_without_a_report_fails_and_does_not_pass(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        self.playwright()
        r = self.go(self.runner(None, rc=1, tail="Error: Cannot find module 'x' в playwright.config"))
        self.assertEqual(r["status"], "fail")
        self.assertIn("без JUnit-отчёта", r["reason"])
        self.assertIn("Cannot find module", r["reason"])
        self.assertEqual(self.defects(), [])

    def test_a_clean_report_with_a_bad_exit_code_is_not_a_pass(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        self.playwright()
        r = self.go(self.runner(JUNIT_PASS, rc=2, tail="webServer exited"))
        self.assertEqual(r["status"], "fail")
        self.assertIn("код возврата 2", r["reason"])

    def test_an_empty_report_is_not_a_pass(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        self.playwright()
        r = self.go(self.runner("<testsuites></testsuites>", rc=0))
        self.assertEqual(r["status"], "fail")
        self.assertIn("ни одного теста", r["reason"])

    def test_a_broken_report_fails_with_the_parse_error(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        self.playwright()
        r = self.go(self.runner("<testsuites><testsuite>", rc=0))
        self.assertEqual(r["status"], "fail")
        self.assertIn("не читается", r["reason"])

    def test_a_timeout_fails_and_says_so(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        self.playwright()
        r = self.go(self.runner(None, timed_out=True, tail="waiting for webServer"), timeout=7)
        self.assertEqual(r["status"], "fail")
        self.assertIn("не уложился в 7 с", r["reason"])
        self.assertIn("waiting for webServer", r["reason"])

    def test_a_stale_report_from_an_earlier_run_is_not_read(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        self.playwright()
        (self.it / E.JUNIT).write_text(JUNIT_PASS, encoding="utf-8")
        r = self.go(self.runner(None, rc=0, tail="crash"))
        self.assertEqual(r["status"], "fail", "старый зелёный отчёт не засчитывается новому прогону")
        self.assertIn("без JUnit-отчёта", r["reason"])

    def test_a_folder_outside_verify_is_refused(self):
        with self.assertRaises(E.E2eError):
            E.run(self.root, self.TB.TRACK, None, self.root / "src", self.spec())
        with self.assertRaises(T.ToolError):
            T.call("forge_ui_e2e_run", self.root, {"track": self.TB.TRACK, "iterationDir": "src/x"})
        with self.assertRaises(T.ToolError):
            T.call("forge_ui_e2e_run", self.root, {"track": "NOPE-1", "iterationDir": self.rel()})

    @unittest.skipIf(os.name != "posix", "поддельный npx — shell-скрипт")
    def test_a_real_subprocess_through_a_fake_npx(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        self.playwright()
        bin_dir = self.root / "fakebin"
        bin_dir.mkdir()
        npx = bin_dir / "npx"
        npx.write_text('#!/bin/sh\necho "args: $@" >&2\ncat > "$PLAYWRIGHT_JUNIT_OUTPUT_FILE" <<\'XML\'\n' + JUNIT_FAIL + '\nXML\nexit 1\n', encoding="utf-8")
        npx.chmod(npx.stat().st_mode | stat.S_IXUSR)
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
            r = T.call("forge_ui_e2e_run", self.root, {"track": self.TB.TRACK, "iterationDir": self.rel()})
        self.assertEqual((r["status"], r["failed"], r["tests"]), ("fail", 1, 3), r)
        self.assertTrue((self.it / E.JUNIT).is_file())

    # --- запись итерации берёт факт ---
    def record(self, e2e):
        g = dict({"compare": "pass", "code": "skipped"}, **SKIPPED)
        g["e2e"] = e2e
        return T.call("forge_ui_verify_state_record", self.root, {"track": self.TB.TRACK, "iteration": 1, "gates": g})

    def green(self):
        self.tests("ui-spec-1.e2e.spec.ts", "ui-spec-2.e2e.spec.ts")
        self.playwright()
        self.assertEqual(self.go(self.runner(JUNIT_PASS, rc=0))["status"], "pass")

    def test_transitive_imports_and_cycles_invalidate_test_and_config(self):
        from forge_ui.verify import verify_gate
        self.tests("ui-spec-1.e2e.spec.ts", "ui-spec-2.e2e.spec.ts")
        self.playwright()
        directory = self.root / "e2e"
        (directory / "ui-spec-1.e2e.spec.ts").write_text("import './fixtures'", encoding="utf-8")
        fixtures = directory / "fixtures"
        fixtures.mkdir()
        (fixtures / "index.ts").write_text("export const values=import('../orders.js',)", encoding="utf-8")
        helper = directory / "orders.ts"
        helper.write_text("import './fixtures'; export const total=1", encoding="utf-8")
        (self.root / "playwright.config.ts").write_text("const url=require('./url',); export default {}", encoding="utf-8")
        config = self.root / "url.ts"
        config.write_text("export default 3000", encoding="utf-8")
        self.go(self.runner(JUNIT_PASS, rc=0))
        helper.write_text("export const total=2", encoding="utf-8")
        with self.assertRaisesRegex(T.ToolError, "forge_ui_e2e_run"):
            self.record("pass")
        self.go(self.runner(JUNIT_PASS, rc=0))
        self.assertTrue(self.record("pass")["clean"])
        self.assertFalse(verify_gate.check(self.root, self.TB.TRACK)["problems"])
        config.write_text("export default 4000", encoding="utf-8")
        self.assertTrue(verify_gate.check(self.root, self.TB.TRACK)["problems"])

    def test_every_planned_file_needs_an_executed_case(self):
        from forge_ui.verify import verify_gate
        self.tests("ui-spec-1.e2e.spec.ts", "ui-spec-2.e2e.spec.ts")
        self.playwright()
        for xml in (JUNIT_FIRST, JUNIT_PASS.replace('name="second"/>', 'name="second"><skipped/></testcase>'),
                    JUNIT_PASS.replace('ui-spec-2.', 'other/ui-spec-2.'), JUNIT_PASS.replace('ui-spec-2.', 'ui-spec-1.')):
            result = self.go(self.runner(xml, rc=0))
            self.assertEqual(result["status"], "fail")
            self.assertEqual(result["missingScenarios"], [{"id": "ui-spec#2", "file": "e2e/ui-spec-2.e2e.spec.ts"}])
            self.assertIn("ui-spec#2", result["reason"])
        result = self.record("pass")
        self.assertFalse(result["clean"])
        self.assertIn("ui-spec#2", (self.root / result["report"]).read_text(encoding="utf-8"))
        self.assertIn("ui-spec#2", str(verify_gate.check(self.root, self.TB.TRACK)["problems"]))

    def test_junit_must_be_current_before_and_after_recording(self):
        from forge_ui.verify import verify_gate
        self.green()
        path = self.it / E.JUNIT
        saved = path.read_bytes()
        path.write_text(JUNIT_FIRST, encoding="utf-8")
        with self.assertRaisesRegex(T.ToolError, "JUnit"):
            self.record("pass")
        path.write_bytes(saved)
        self.assertTrue(self.record("pass")["clean"])
        path.unlink()
        self.assertIn("JUnit", str(verify_gate.check(self.root, self.TB.TRACK)["problems"]))

    def test_summary_cannot_claim_a_scenario_missing_from_junit(self):
        self.tests("ui-spec-1.e2e.spec.ts", "ui-spec-2.e2e.spec.ts")
        self.playwright()
        self.go(self.runner(JUNIT_FIRST, rc=0))
        summary = self.summary()
        summary.update(status="pass", executedScenarios=summary["planInputs"]["required"], missingScenarios=[])
        (self.it / E.SUMMARY).write_text(json.dumps(summary), encoding="utf-8")
        with self.assertRaisesRegex(T.ToolError, "JUnit"):
            self.record("pass")

    def test_resolving_a_failure_does_not_excuse_a_missing_scenario(self):
        self.tests("ui-spec-1.e2e.spec.ts", "ui-spec-2.e2e.spec.ts")
        self.playwright()
        self.go(self.runner(JUNIT_FAIL.replace("ui-spec-2.", "ui-spec-1.")))
        failure = self.defects()[0]
        self.write_decisions([{"id": failure["id"], "verdict": "false_positive", "snapshot": DEC.snapshot_of(failure)}])
        self.assertFalse(self.record("pass")["clean"])

    def test_playwright_filters_match_full_literal_paths(self):
        file = "checks/[ui] (first)/ui-spec-1.e2e.spec.ts"
        with mock.patch.object(E.shutil, "which", return_value="npx"), mock.patch.object(E.P, "popen_group") as start:
            start.return_value.communicate.return_value = (b"", None)
            E.run_playwright(self.root, [file], self.it / E.JUNIT, 5)
        pattern = start.call_args[0][0][-2]
        path = str(self.root / file)
        self.assertRegex(path, pattern)
        self.assertNotRegex(path.replace(".e2e", "Xe2e"), pattern)
        self.assertNotRegex(path + ".bak", pattern)

    def test_modified_test_invalidates_run_before_record(self):
        self.green()
        path = self.root / "e2e/ui-spec-1.e2e.spec.ts"
        path.write_text("expect(1).toBe(2)", encoding="utf-8")
        self.assertIn("forge_ui_e2e_run", self.opened()["nextStep"])
        with self.assertRaisesRegex(T.ToolError, "forge_ui_e2e_run"):
            self.record("pass")
        self.go(self.runner(JUNIT_FAIL))
        self.assertFalse(self.record("pass")["clean"])

    def test_removed_test_or_changed_test_dir_invalidates_recorded_run(self):
        from forge_ui.verify import verify_gate
        self.green()
        self.assertTrue(self.record("pass")["clean"])
        self.assertFalse(verify_gate.check(self.root, self.TB.TRACK)["problems"])
        (self.root / "playwright.config.ts").write_text("export default {testDir: 'other'}", encoding="utf-8")
        self.assertTrue(verify_gate.check(self.root, self.TB.TRACK)["problems"])
        (self.root / "playwright.config.ts").unlink()
        for path in (self.root / "e2e").glob("*.spec.ts"):
            path.unlink()
        self.assertTrue(verify_gate.check(self.root, self.TB.TRACK)["problems"])

    def test_added_scenario_or_changed_body_invalidates_recorded_run(self):
        from forge_ui.verify import verify_gate
        self.green()
        self.assertTrue(self.record("pass")["clean"])
        for text in (SPEC.replace("уходит запрос", "виден отказ"),
                     SPEC.replace("## REMOVED", "#### Scenario: ещё один\nGiven открыта форма\n\n## REMOVED")):
            self.spec_path.write_text(text, encoding="utf-8")
            self.assertTrue(verify_gate.check(self.root, self.TB.TRACK)["problems"])

    def test_newly_written_file_invalidates_skipped_run(self):
        self.assertEqual(self.go()["status"], "skipped")
        self.tests("ui-spec-2.e2e.spec.ts")
        with self.assertRaisesRegex(T.ToolError, "forge_ui_e2e_run"):
            self.record("skipped")

    def test_all_skipped_is_not_a_pass(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        self.playwright()
        xml = '<testsuite><testcase name="pending"><skipped/></testcase></testsuite>'
        r = self.go(self.runner(xml, rc=0))
        self.assertEqual((r["tests"], r["passed"], r["skipped"], r["status"]), (1, 0, 1, "skipped"))
        self.assertIn("пропущены", r["reason"])
        self.assertFalse(self.record("pass")["clean"])

    def test_interrupted_rerun_cannot_reuse_pass(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        self.playwright()
        self.go(self.runner(JUNIT_PASS, rc=0))
        with mock.patch.object(E, "_write", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.go(self.runner(JUNIT_FAIL))
        with self.assertRaisesRegex(T.ToolError, "forge_ui_e2e_run"):
            self.record("pass")
        self.go(self.runner(JUNIT_FAIL))
        self.assertFalse(self.record("pass")["clean"])

    def test_e2e_rejects_ambiguous_iteration_and_stale_target(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        self.playwright()
        original = self.it
        self.it = original.parent / "iter-02"
        with self.assertRaisesRegex(E.E2eError, "iterationDir"):
            self.go(self.runner(JUNIT_FAIL))
        self.it = original
        self.go(self.runner(JUNIT_PASS, rc=0))
        T.call("forge_ui_track_manifest", self.root, {"track": self.TB.TRACK, "frame": "main", "set": {"url": "http://localhost/new"}})
        with self.assertRaisesRegex(T.ToolError, "forge_ui_e2e_run"):
            self.record("pass")

    def test_the_record_takes_the_status_and_the_failures_from_the_run(self):
        self.tests("ui-spec-1.e2e.spec.ts", "ui-spec-2.e2e.spec.ts")
        self.playwright()
        self.go(self.runner(JUNIT_FAIL, rc=1))
        res = self.record("pass")
        self.assertEqual(res["gates"]["e2e"], "fail")
        self.assertFalse(res["clean"])
        self.assertEqual(len(res["blockingIds"]), 1)
        self.assertTrue(any("gates.e2e" in w and "fail" in w for w in res["warnings"]), res.get("warnings"))
        h = self.state()["history"][0]
        self.assertEqual(h["gates"]["e2e"]["status"], "fail")
        self.assertEqual([d["zone"] for d in h["defects"]], ["e2e"])
        self.assertEqual(h["defects"][0]["source"], "e2e")

    def test_a_green_run_is_clean_and_an_unsupported_pass_is_skipped(self):
        self.tests("ui-spec-1.e2e.spec.ts", "ui-spec-2.e2e.spec.ts")
        self.playwright()
        self.go(self.runner(JUNIT_PASS, rc=0))
        res = self.record("skipped")
        self.assertEqual((res["gates"]["e2e"], res["clean"]), ("pass", True))

    def test_pass_without_a_required_run_is_blocked(self):
        res = self.record("pass")
        self.assertEqual((res["gates"]["e2e"], res["clean"]), ("fail", False))
        self.assertTrue(any("forge_ui_e2e_run не вызывался" in w for w in res["warnings"]), res.get("warnings"))
        self.assertEqual(len(res["missingScenarios"]), 2)

    def test_fail_without_a_run_stays_failed(self):
        res = self.record({"status": "fail", "reason": "руками упало"})
        self.assertEqual((res["gates"]["e2e"], res["clean"]), ("fail", False))

    def test_a_skipped_required_run_blocks_and_keeps_its_reason(self):
        self.go()
        res = self.record("skipped")
        self.assertEqual((res["gates"]["e2e"], res["clean"]), ("fail", False))
        self.assertIn("тестов нет", self.state()["history"][0]["gates"]["e2e"]["reason"])

    def test_a_human_false_positive_on_the_only_failure_lifts_the_block(self):
        self.tests("ui-spec-1.e2e.spec.ts", "ui-spec-2.e2e.spec.ts")
        self.playwright()
        self.go(self.runner(JUNIT_FAIL, rc=1))
        failure = self.defects()[0]
        decision = {"id": failure["id"], "verdict": "false_positive", "reviewer": "Анна", "snapshot": DEC.snapshot_of(failure)}
        (self.track_dir / "verify-decisions.json").write_text(json.dumps({"schema": 1, "decisions": [decision]}), encoding="utf-8")
        res = self.record("fail")
        self.assertEqual((res["clean"], res["blockingIds"]), (True, []))
        self.assertEqual(res["gates"]["e2e"], "pass")

    def test_an_e2e_decision_needs_the_same_test_scenario_and_failure(self):
        name = "ui-spec-1.e2e.spec.ts"
        self.tests(name, "ui-spec-2.e2e.spec.ts")
        self.playwright()
        self.go(self.runner(JUNIT_FAIL))
        self.assertEqual(self.summary()["missingScenarios"], [])
        failure = self.defects()[0]
        snap = DEC.snapshot_of(failure)
        self.write_decisions([{"id": failure["id"], "verdict": "false_positive", "snapshot": snap}])
        self.go(self.runner(JUNIT_FAIL.replace("toHaveText(expected)", "expected 201, got 500")))
        self.assertFalse(self.record("fail")["clean"])
        self.it = self.fake_iteration(2)
        (self.root / "e2e" / name).write_text("test('changed')", encoding="utf-8")
        self.go(self.runner(JUNIT_FAIL))
        self.assertFalse(self.rec(2, gates={"e2e": "fail"})["clean"])
        self.it = self.fake_iteration(3)
        self.tests(name)
        self.spec_path.write_text(SPEC.replace("виден «Заголовок»", "видно меню"), encoding="utf-8")
        self.go(self.runner(JUNIT_FAIL))
        self.assertNotEqual(DEC.snapshot_of(self.defects()[0]), snap)

    def test_playwright_config_changes_invalidate_run_and_gate(self):
        from forge_ui.verify import verify_gate
        self.tests("ui-spec-1.e2e.spec.ts", "ui-spec-2.e2e.spec.ts")
        self.playwright()
        config = self.root / "playwright.config.ts"
        self.go(self.runner(JUNIT_PASS, rc=0))
        config.write_text("export default {use:{baseURL:'http://localhost:3000'}}", encoding="utf-8")
        with self.assertRaisesRegex(T.ToolError, "forge_ui_e2e_run"):
            self.record("pass")
        self.go(self.runner(JUNIT_PASS, rc=0))
        self.assertTrue(self.record("pass")["clean"])
        config.write_text("export default {use:{baseURL:'http://localhost:4000'}}", encoding="utf-8")
        self.assertTrue(verify_gate.check(self.root, self.TB.TRACK)["problems"])
        config.unlink()
        self.assertTrue(verify_gate.check(self.root, self.TB.TRACK)["problems"])

    def test_a_timeout_without_defects_keeps_the_gate_failed(self):
        self.tests("ui-spec-1.e2e.spec.ts")
        self.playwright()
        self.go(self.runner(None, timed_out=True))
        res = self.record("pass")
        self.assertEqual((res["gates"]["e2e"], res["clean"]), ("fail", False), "падение без пунктов решением человека не снять")


class Registry(unittest.TestCase):
    def test_the_tools_are_registered_with_required_arguments(self):
        self.assertIn("forge_ui_e2e_plan", T.TOOLS)
        self.assertIn("forge_ui_e2e_run", T.TOOLS)
        self.assertEqual(T.TOOLS["forge_ui_e2e_plan"]["schema"]["required"], ["track"])
        self.assertEqual(T.TOOLS["forge_ui_e2e_run"]["schema"]["required"], ["track", "iterationDir"])


if __name__ == "__main__":
    unittest.main()
