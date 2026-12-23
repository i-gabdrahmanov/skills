#!/usr/bin/env python3
"""test_forge_ui_config.py — конфиг forge-ui: YAML-подмножество, строгое чтение (спека §5.1,
QG-S3), первый запуск (forge_ui_init) и проверка аргументов инструментов (QG-S10).

Пинит: дефолты спеки; битый YAML → дефолты без исключения; опечатка не становится значением;
списанный ключ не работает; layout.infer выключают ровно off/false; источник библиотеки и
buildCommand не угадываются (без них проект не инициализирован); init без ответов ничего не
пишет, с ответами — пишет, а в существующем конфиге меняет только подтверждённый путь моков. Неизвестный аргумент
инструмента — отказ.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from forge_ui import config as C  # noqa: E402
from forge_ui import init as I  # noqa: E402
from forge_ui import status as ST  # noqa: E402
from forge_ui import tools as T  # noqa: E402
from forge_ui import yamlite as Y  # noqa: E402

ANSWERS = {"framework": "react", "language": "ts", "styling": "less", "outputDir": "src/modules",
           "buildCommand": "npm run build", "librarySource": "storybook-mcp",
           "storybookMcp": "storybook-ui", "libraryImport": "@corp/ui", "conventions": ["AGENTS.md"],
           "vision": "on"}


class Yaml(unittest.TestCase):
    def test_spec_examples_shape(self):
        doc = Y.loads("verify:\n  viewport: { width: 1280, height: 900 }  # коммент\n"
                      "rules:\n  - match: [Label, LabelCell]\n    outcome: component\n"
                      "  - match: \"/^Basic(.+)$/\"\n    component: \"$1\"\n")
        self.assertEqual(doc["verify"]["viewport"], {"width": 1280, "height": 900})
        self.assertEqual(doc["rules"][0], {"match": ["Label", "LabelCell"], "outcome": "component"})
        self.assertEqual(doc["rules"][1]["match"], "/^Basic(.+)$/")

    def test_yaml12_scalars(self):
        doc = Y.loads("a: on\nb: off\nc: true\nd: 0.5\ne: ~\nf: 'it''s'\ng: 24000\n")
        self.assertEqual(doc, {"a": "on", "b": "off", "c": True, "d": 0.5, "e": None,
                               "f": "it's", "g": 24000})

    def test_errors_carry_line(self):
        with self.assertRaises(Y.YamlError) as cm:
            Y.loads("a: 1\n  b: 2\n")
        self.assertIn("строка", str(cm.exception))
        with self.assertRaises(Y.YamlError):
            Y.loads("a: {x: 1\n")
        with self.assertRaises(Y.YamlError):
            Y.loads("a: 1\na: 2\n")


class Config(unittest.TestCase):
    def test_defaults_match_spec(self):
        cfg, warnings, problems = C.normalize({})
        wf, vf = cfg["workflow"], cfg["verify"]
        self.assertEqual(wf["weightBudget"], 24000)
        self.assertEqual((wf["mode"], wf["embeddedMode"], wf["autoRoute"]),
                         ("interactive", "autonomous", "signal"))
        self.assertEqual((wf["confirmPlan"], wf["confirmResolutions"]), (True, "medium"))
        self.assertEqual((wf["warnAfterVerifyIterations"], wf["autonomous"]["maxVerifyIterations"]), (3, 3))
        self.assertEqual(vf["tolerances"], {"px": 2, "color": 2, "fontSize": 0.5, "lineHeight": 1,
                                            "sizeRatio": 0.01, "sizeRatioMaxPx": 8})
        self.assertEqual(vf["viewport"], {"width": 1280, "height": 900})
        self.assertEqual(vf["visualDiffThreshold"], 0.05)
        self.assertTrue(cfg["layout"]["infer"])
        self.assertTrue(vf["vision"])
        self.assertTrue(any("library.source" in p for p in problems), "источник не угадывается")
        self.assertTrue(any("buildCommand" in p for p in problems))

    def test_strict_values(self):
        raw = {"workflow": {"weightBudget": "много", "mode": "auto", "maxVerifyIterations": 9,
                            "autonomous": {"maxVerifyIterations": 5}},
               "layout": {"infer": "of"},
               "verify": {"viewport": {"width": 1280.5, "height": 900},
                          "tolerances": {"px": 3, "color": "x"}}}
        cfg, warnings, _ = C.normalize(raw)
        self.assertEqual(cfg["workflow"]["weightBudget"], 24000, "опечатка не даёт плохой бюджет")
        self.assertEqual(cfg["workflow"]["mode"], "interactive")
        self.assertEqual(cfg["workflow"]["autonomous"]["maxVerifyIterations"], 5)
        self.assertTrue(any("списанный ключ" in w for w in warnings))
        self.assertTrue(cfg["layout"]["infer"], "опечатка «of» не выключает вывод раскладки")
        self.assertEqual(cfg["verify"]["viewport"], {"width": 1280, "height": 900})
        self.assertEqual(cfg["verify"]["tolerances"]["px"], 3)
        self.assertEqual(cfg["verify"]["tolerances"]["color"], 2, "каждый допуск падает в свой дефолт")

    def test_infer_off_spellings(self):
        for v in ("off", "false", False):
            self.assertFalse(C.normalize({"layout": {"infer": v}})[0]["layout"]["infer"], v)

    def test_library_source_requirements(self):
        _, _, p = C.normalize({"library": {"source": "storybook-mcp"}})
        self.assertTrue(any("storybookMcp" in x for x in p))
        _, _, p = C.normalize({"library": {"source": "stories"}})
        self.assertTrue(any("scanPaths" in x for x in p))
        _, _, p = C.normalize({"library": {"source": "guess"}})
        self.assertTrue(any("library.source" in x for x in p))

    def test_broken_file_falls_back_without_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".forge-ui").mkdir()
            (root / ".forge-ui" / "config.yaml").write_text("project: {oops\n", encoding="utf-8")
            res = C.load(root)
            self.assertFalse(res["initialized"])
            self.assertTrue(any("не разобран" in w for w in res["warnings"]))
            self.assertEqual(res["config"]["workflow"]["weightBudget"], 24000)


class BrowserKeys(unittest.TestCase):
    """`verify.browserPath` / `verify.browserChannel` (спека §5.1, задача 4.1): читаются строго, ищет по ним `browser/find.py`."""

    def test_unset_by_default(self):
        vf = C.normalize({})[0]["verify"]
        self.assertEqual((vf["browserPath"], vf["browserChannel"]), (None, None))

    def test_valid_values_are_kept_trimmed_and_both_may_be_set(self):
        raw = {"verify": {"browserPath": "  /opt/my chrome/chrome  ", "browserChannel": "msedge"}}
        cfg, warnings, _ = C.normalize(raw)
        self.assertEqual((cfg["verify"]["browserPath"], cfg["verify"]["browserChannel"]), ("/opt/my chrome/chrome", "msedge"))
        self.assertEqual(warnings, [])
        for channel in C.BROWSER_CHANNELS:
            self.assertEqual(C.normalize({"verify": {"browserChannel": channel}})[0]["verify"]["browserChannel"], channel)

    def test_a_typo_is_a_warning_and_the_default_not_a_guess(self):
        for bad in (5, "", "   ", ["x"], True, {"a": 1}):
            with self.subTest(browserPath=bad):
                cfg, warnings, _ = C.normalize({"verify": {"browserPath": bad}})
                self.assertIsNone(cfg["verify"]["browserPath"])
                self.assertTrue(any(w.startswith("verify.browserPath") for w in warnings), warnings)
        for bad in ("Chrome", "firefox", "chrome ", 5, ["chrome"], "", True):
            with self.subTest(browserChannel=bad):
                cfg, warnings, _ = C.normalize({"verify": {"browserChannel": bad}})
                self.assertIsNone(cfg["verify"]["browserChannel"])
                self.assertTrue(any(w.startswith("verify.browserChannel") and "ожидается одно из" in w for w in warnings), warnings)

    def test_paths_with_spaces_and_windows_slashes_survive_the_yaml_reader(self):
        doc = Y.loads("verify:\n  browserPath: /Applications/Google Chrome.app/Contents/MacOS/Google Chrome\n  browserChannel: chrome-beta\n")
        vf = C.normalize(doc)[0]["verify"]
        self.assertEqual((vf["browserPath"], vf["browserChannel"]), ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "chrome-beta"))
        win = Y.loads('verify:\n  browserPath: "C:\\\\Program Files\\\\Google\\\\Chrome\\\\Application\\\\chrome.exe"\n')
        self.assertEqual(C.normalize(win)[0]["verify"]["browserPath"], "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe")

    def test_the_first_run_template_mentions_the_keys_in_comments_only(self):
        text = I.render_config(ANSWERS)
        self.assertIn("browserPath / browserChannel", text)
        vf = C.normalize(Y.loads(text))[0]["verify"]
        self.assertEqual((vf["browserPath"], vf["browserChannel"]), (None, None), "комментарий ключей не включает")

    def test_load_hands_the_block_to_the_browser_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".forge-ui").mkdir()
            (root / ".forge-ui" / "config.yaml").write_text("verify:\n  browserChannel: chrome-dev\n", encoding="utf-8")
            self.assertEqual(C.load(root)["config"]["verify"]["browserChannel"], "chrome-dev")


class Init(unittest.TestCase):
    def test_context_search_precedes_directory_choice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            screen = root / "src/modules/payments/Screen.tsx"
            screen.parent.mkdir()
            screen.write_text('export const Screen = () => <div>Платежи</div>;', encoding="utf-8")
            out = T.call("forge_ui_init", root, {"context": {
                "system": "rm-oc", "analytics": "Блок Платежи на странице клиента"}})
            placement = out["placement"]
            self.assertEqual(placement["candidates"][0]["source"], "src/modules/payments/Screen.tsx")
            self.assertEqual(out["suggestions"]["outputDir"][0]["value"], "src/modules/payments")
            self.assertEqual(placement["candidates"][0]["evidence"][0]["line"], 1)
            self.assertFalse(placement["needsTask"])
            self.assertEqual(placement["librarySource"], "storybook-mcp")
            self.assertEqual(placement["branches"], ["change", "new"])
            self.assertFalse((root / ".forge-ui/config.yaml").exists(), "diagnostic logs are not initialization")

    def test_missing_analytics_and_unclear_new_screen_offer_task_and_manual_choice(self):
        with tempfile.TemporaryDirectory() as tmp:
            for context in ({"system": "rm-oc"}, {"system": "rm-oc", "analytics": "Новый экран"}):
                out = I.detect(Path(tmp), context)["placement"]
                self.assertTrue(out["needsTask"])
                self.assertEqual(out["manual"], {"root": "src", "allowed": True})
                self.assertEqual(len(out["systems"]), 3)
            self.assertEqual(I.detect(Path(tmp), {"system": "sbol-pro"})["placement"]["librarySource"],
                             "storybook-mcp")
            self.assertIsNone(I.detect(Path(tmp), {"system": "other"})["placement"]["librarySource"])

    def test_output_must_stay_in_root_src_but_can_be_a_new_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for value in ("pages", "../src/pages", "src/../pages", "/src/pages", "src\\pages"):
                out = I.init(root, dict(ANSWERS, outputDir=value))
                self.assertFalse(out["ok"], value)
                self.assertFalse((root / ".forge-ui").exists())
            self.assertTrue(I.init(root, dict(ANSWERS, outputDir="src/new-screen"))["ok"])

    def test_output_rejects_file_and_file_parent_before_writing_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src/App.tsx").write_text("export default null", encoding="utf-8")
            for value in ("src/App.tsx", "src/App.tsx/child"):
                out = I.init(root, dict(ANSWERS, outputDir=value))
                self.assertFalse(out["ok"], out)
                self.assertFalse((root / ".forge-ui/config.yaml").exists())
            self.assertTrue(I.init(root, dict(ANSWERS, outputDir="src/new-screen"))["ok"])

    def _repo(self, tmp: str) -> Path:
        root = Path(tmp)
        (root / "package.json").write_text(json.dumps({
            "dependencies": {"react": "^18.2.0", "@corp/ui": "1.2.3"},
            "devDependencies": {"typescript": "5.4.0", "less": "4.2.0"},
            "scripts": {"build": "vite build", "typecheck": "tsc --noEmit"}}), encoding="utf-8")
        (root / "package-lock.json").write_text("{}", encoding="utf-8")
        (root / "src" / "modules").mkdir(parents=True)
        (root / "AGENTS.md").write_text("conventions", encoding="utf-8")
        return root

    def test_detect_gives_evidence_not_decisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            d = I.detect(root)
            s = d["suggestions"]
            self.assertEqual(s["framework"][0]["value"], "react")
            self.assertIn("package.json", s["framework"][0]["evidence"])
            self.assertEqual([x["value"] for x in s["buildCommand"]],
                             ["npm run typecheck", "npm run build"])
            self.assertEqual(s["outputDir"][0]["value"], "src/modules")
            self.assertEqual(s["libraryImport"][0]["value"], "@corp/ui")
            self.assertNotIn("librarySource", s, "источник библиотеки не выводится из зависимостей")
            self.assertFalse((root / ".forge-ui").exists(), "детект ничего не пишет")

    def test_init_offers_global_mock_directories_and_stores_the_confirmed_choice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            for rel in ("mocks", "src/mocks", "src/modules/orders/mocks"):
                (root / rel).mkdir(parents=True)
            init = T.call("forge_ui_init", root, {})
            self.assertIn("requestMocksDir", [q["id"] for q in init["questions"]])
            choices = init["suggestions"]["requestMocksDir"]
            self.assertEqual({c["value"] for c in choices}, {"mocks", "src/mocks"})
            self.assertTrue(all(c["evidence"] for c in choices))
            self.assertFalse((root / C.CONFIG_REL).exists())
            answers = dict(ANSWERS, requestMocksDir="src/mocks/")
            result = T.call("forge_ui_init", root, {"answers": answers})
            self.assertTrue(result["ok"], result)
            self.assertEqual(C.load(root)["config"]["project"]["requestMocksDir"], "src/mocks")
            again = T.call("forge_ui_init", root, {})
            self.assertEqual(again["status"]["config"]["requestMocksDir"], "src/mocks")
            self.assertEqual([c["value"] for c in again["suggestions"]["requestMocksDir"]], ["src/mocks", "mocks"])
            self.assertIn("только answers.requestMocksDir", again["next"])

    def test_init_can_add_and_change_only_the_mock_directory_in_a_legacy_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            self.assertTrue(I.init(root, ANSWERS)["ok"])
            path = root / C.CONFIG_REL
            original_map = (root / C.MAP_REL).read_bytes()
            lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
            legacy = "".join(line for line in lines if "requestMocksDir:" not in line)
            legacy = legacy.replace("project:\n", "project:  # мои настройки\n").replace("\n", "\r\n")
            path.write_bytes(legacy.encode())
            directory = "test data/#общие"
            args = {"answers": {"requestMocksDir": directory}}
            result = T.call("forge_ui_init", root, args)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["written"], [str(C.CONFIG_REL)])
            self.assertFalse((root / directory).exists())
            self.assertEqual(ST.status(root)["config"]["requestMocksDir"], directory)
            added = f'  requestMocksDir: "{directory}"\r\n'
            self.assertEqual(path.read_bytes().replace(added.encode(), b""), legacy.encode())
            self.assertEqual(T.call("forge_ui_init", root, args)["written"], [])
            annotated = path.read_bytes().replace(added.encode(), added.replace("\r", "  # оставить\r").encode())
            path.write_bytes(annotated)
            changed = I.init(root, {"requestMocksDir": "shared/handlers"})
            self.assertTrue(changed["ok"], changed)
            expected = annotated.replace(directory.encode(), b"shared/handlers")
            self.assertEqual(path.read_bytes(), expected)
            self.assertFalse(I.init(root, dict(ANSWERS, requestMocksDir="mocks"))["ok"])
            self.assertEqual(path.read_bytes(), expected)
            self.assertEqual((root / C.MAP_REL).read_bytes(), original_map)

    @unittest.skipIf(sys.platform == "win32", "POSIX file modes")
    def test_mock_directory_update_preserves_private_config_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            self.assertTrue(I.init(root, ANSWERS)["ok"])
            path = root / C.CONFIG_REL
            path.chmod(0o600)
            self.assertTrue(I.init(root, {"requestMocksDir": "src/mocks"})["ok"])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_invalid_mock_paths_leave_new_and_existing_projects_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            path = root / C.CONFIG_REL
            invalid = (None, [], "", ".", "/tmp/mocks", "../mocks", "src/../mocks", "C:/mocks",
                       "src\\mocks", "mocks\nother", "package.json", "package.json/mocks")
            for directory in invalid:
                res = I.init(root, dict(ANSWERS, requestMocksDir=directory))
                self.assertFalse(res["ok"], directory)
                self.assertFalse(path.exists())
            self.assertTrue(I.init(root, dict(ANSWERS, requestMocksDir="shared/handlers"))["ok"])
            original = path.read_bytes()
            for directory in invalid:
                self.assertFalse(I.init(root, {"requestMocksDir": directory})["ok"], directory)
                self.assertEqual(path.read_bytes(), original)

    def test_init_does_not_replace_a_damaged_config_while_updating_mock_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            path = root / C.CONFIG_REL
            path.parent.mkdir()
            for raw in (b"project: {oops\n", b"project:\n  framework: react\n  framework: vue\n"):
                path.write_bytes(raw)
                self.assertFalse(I.init(root, {"requestMocksDir": "src/mocks"})["ok"])
                self.assertEqual(path.read_bytes(), raw)

    def test_init_writes_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            res = I.init(root, ANSWERS)
            self.assertTrue(res["ok"], res)
            loaded = C.load(root)
            self.assertTrue(loaded["initialized"], loaded["problems"])
            self.assertEqual(loaded["config"]["project"]["buildCommand"], "npm run build")
            self.assertEqual(loaded["config"]["library"]["storybookMcp"], "storybook-ui")
            self.assertEqual(loaded["config"]["project"]["conventions"], ["AGENTS.md"])
            self.assertTrue((root / ".forge-ui" / "component-map.yaml").is_file())
            again = I.init(root, ANSWERS)
            self.assertFalse(again["ok"])
            self.assertIn("не перезаписывает", again["problems"][0])

    def test_init_refuses_incomplete_answers_in_one_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            bad = dict(ANSWERS, styling="scss")
            bad.pop("buildCommand")
            res = I.init(root, bad)
            self.assertFalse(res["ok"])
            self.assertTrue(any("buildCommand" in p for p in res["problems"]))
            self.assertTrue(any("styling" in p for p in res["problems"]))
            self.assertFalse((root / ".forge-ui" / "config.yaml").exists())

    def test_status_next_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            self.assertFalse(ST.status(root)["initialized"])
            self.assertIn("init", ST.status(root)["nextStep"])
            I.init(root, ANSWERS)
            st = ST.status(root)
            self.assertTrue(st["initialized"], st["problems"])
            self.assertIn("ui-spec", st["nextStep"])


class Tools(unittest.TestCase):
    def test_unknown_and_wrong_args_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(T.ToolError) as cm:
                T.call("forge_ui_status", Path(tmp), {"x": 1})
            self.assertIn("неизвестный аргумент", str(cm.exception))
            with self.assertRaises(T.ToolError):
                T.call("forge_ui_init", Path(tmp), {"answers": "react"})
            with self.assertRaises(T.ToolError):
                T.call("forge_ui_spec", Path(tmp), {"paths": ["../etc/passwd"]})
            with self.assertRaises(T.ToolError):
                T.call("forge_ui_spec", Path(tmp), {})

    def test_spec_by_feature_reads_story_ui_spec(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            story = root / "docs" / "feature-pipeline" / "STOR-1"
            story.mkdir(parents=True)
            (story / "ui-spec.md").write_text("## Сценарии\nGiven a x, When b y, Then c z\n",
                                              encoding="utf-8")
            res = T.call("forge_ui_spec", root, {"feature": "STOR-1"})
            self.assertEqual([s["id"] for s in res["e2e"]], ["ui-spec#1"])
            res = T.call("forge_ui_spec", root, {"feature": "STOR-2"})
            self.assertFalse(res["hasSpecs"])
            self.assertEqual(len(res["warnings"]), 1, "нет ui-spec.md стори — сказано, не молча")


if __name__ == "__main__":
    unittest.main()
