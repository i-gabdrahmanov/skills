#!/usr/bin/env python3
"""test_pixso_pull.py — forge_ui_pixso_pull: slim, сырой рядом, регистрация кадра (задача 1.2; QG U10, N12).

Пинит: экспорт принимается только файлом (dslJson — отказ); формат определяется по структуре;
slim выбрасывает недостижимые определения, служебные поля и null, оставляя нужное; стили, шрифты и
specialNode — только используемые; диагностики (нет определения, пропавшая группа, цикл); кадр
регистрируется в track.yaml с хешем; повторный pull того же экспорта ничего не меняет, изменённый —
сбрасывает канон и называет устаревшее; собранный кадр и второй кадр на том же URL отклоняются с причиной; сбой
записи сырого — предупреждение, а не отказ.
"""
from __future__ import annotations

import copy
import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from forge_ui import tools as T  # noqa: E402
from forge_ui import track as TR  # noqa: E402
from forge_ui.pixso import dsl as D  # noqa: E402
from forge_ui.pixso import slim as S  # noqa: E402

FIXTURE = HERE.parent / "fixtures" / "pixso-modal" / "dsl.json"
URL = "https://pixso.example/app/design/abc?item-id=2:153702"


def synth(n_lib: int = 30, roots: int = 1) -> dict:
    inst = {"guid": "2:11", "type": "INSTANCE", "name": "Card", "mainComponent": "2:21", "mainStateGroup": "2:20",
            "overlayPositionType": "CENTER", "interactions": [], "maxWidth": None, "inheritFillStyleID": "2:900"}
    screen = [{"guid": "2:10", "type": "FRAME", "name": "Screen", "width": 100, "height": 50, "childNode": [inst]}]
    for r in range(1, roots):
        screen.append({"guid": f"2:1{r}0", "type": "FRAME", "name": f"Other{r}", "width": 10, "height": 10})
    defs = [{"guid": "2:20", "type": "SYMBOL", "name": "Card", "layerType": "COMPONENT_SET", "childNode": [
        {"guid": "2:21", "type": "SYMBOL", "name": "Variant=Default", "childNode": [
            {"guid": "2:22", "type": "PARAGRAPH", "name": "Title", "nodeText": "Hi", "fontFamily": "Acme",
             "fontStyle": "Regular"}]}]}]
    for i in range(n_lib):
        defs.append({"guid": f"3:{i}", "type": "SYMBOL", "name": f"Lib{i}", "childNode": [
            {"guid": f"3:{i}:{j}", "type": "RECTANGLE", "name": "r", "width": 5, "overlayPositionType": "CENTER",
             "fillPaints": []} for j in range(30)]})
    return {"dsl": {
        "converterVersion": "x", "dslVersion": "y",
        "localStyleMap": {"2:900": {"name": "used"}, "2:901": {"name": "unused"}},
        "sourceMapByUrl": {"AcmeRegular": {"fontKey": {"family": "Acme", "style": "Regular"}},
                           "OtherBold": {"fontKey": {"family": "Other", "style": "Bold"}}},
        "specialNode": [{"id": "2:22", "type": 6}, {"id": "9:9", "type": 6}],
        "editorJunk": {"a": 1},
        "pixTreeDslNodes": screen, "pixComponentTreeDslNodes": defs}}


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, doc, name="dsl.json") -> str:
        (self.root / name).write_text(doc if isinstance(doc, str) else json.dumps(doc, ensure_ascii=False),
                                      encoding="utf-8")
        return name

    def pull(self, doc=None, track="STOR-100", url=URL, **extra):
        name = self.put(doc if doc is not None else FIXTURE.read_text(encoding="utf-8"))
        args = {"track": track, "dslPath": name, "frameUrl": url}
        args.update(extra)
        return T.call("forge_ui_pixso_pull", self.root, args)

    def req(self, track="STOR-100") -> Path:
        return self.root / ".forge-ui" / "tracks" / track / "visual-requirements.pixso.json"


class OnFixture(Env):
    def test_full_pull_can_attach_goal_without_changing_same_requirement(self):
        import _testkit as K
        path = self.root / "Modal (1).png"
        path.write_bytes(K.png_bytes(48, 24))
        first = self.pull()
        before = self.req().read_bytes()
        second = self.pull(rasterPath=path.name, rasterSource="manual")
        self.assertTrue(second["unchanged"])
        self.assertEqual(second["requirement"]["sha256"], first["requirement"]["sha256"])
        self.assertEqual(self.req().read_bytes(), before)
        self.assertEqual(second["rasterAttached"]["width"], 48)
        self.assertTrue(TR.raster_info(self.root, TR.load(self.root, "STOR-100"))["exists"])

    def test_invalid_raster_does_not_start_full_pull(self):
        with self.assertRaises(T.ToolError):
            self.pull(rasterPath="missing.png")
        self.assertEqual(TR.list_tracks(self.root), [])

    def test_pull_registers_frame_with_hash_and_writes_both_files(self):
        out = self.pull()
        self.assertTrue(out["created"])
        self.assertEqual((out["frame"], out["unchanged"]), ("main", False))
        req = self.req()
        self.assertEqual(hashlib.sha256(req.read_bytes()).hexdigest(), out["requirement"]["sha256"])
        m = TR.load(self.root, "STOR-100")
        f = m["frames"][0]
        self.assertEqual((f["frameUrl"], f["dir"]), (URL, "."))
        self.assertEqual(f["requirement"]["sha256"], out["requirement"]["sha256"])
        self.assertEqual(f["requirement"]["path"], "visual-requirements.pixso.json")
        self.assertEqual(TR.requirement_status(self.root, m), "ok")
        raw = TR.frame_paths(self.root, m)["raw"]
        self.assertEqual(json.loads(raw.read_text(encoding="utf-8")), json.loads(FIXTURE.read_text(encoding="utf-8")),
                         "сырой рядом — тот же документ, минифицированный")
        self.assertTrue(out["raw"]["saved"])

    def test_slim_of_fixture_keeps_structure_drops_service_fields(self):
        out = self.pull()
        stats = out["stats"]
        self.assertEqual((stats["nodesIn"], stats["nodesOut"], stats["definitionsOut"], stats["screenRoots"]),
                         (364, 364, 20, 1))
        self.assertGreater(stats["bytesIn"], stats["bytesOut"])
        self.assertEqual(out["ratio"], stats["ratio"])
        slim = json.loads(self.req().read_text(encoding="utf-8"))
        body, _ = D.unwrap(slim)
        self.assertEqual(sum(1 for _ in D.all_nodes(body)), stats["nodesOut"], "stats согласованы с деревом")
        text = self.req().read_text(encoding="utf-8")
        for gone in ("overlayBackgroundAppearance", "overlayPositionType", "overlayBackgroundInteraction"):
            self.assertNotIn(gone, text)
        self.assertNotIn(":null", text)
        self.assertEqual(stats["stylesOut"], 42)
        self.assertEqual(out["diagnostics"]["MISSING_COMPONENT_DEFINITION"]["count"], 6)
        self.assertNotIn("MISSING_COMPONENT_BASE", out["diagnostics"], "обычный компонент без mainStateGroup — норма")
        self.assertNotIn("MISSING_MAIN_COMPONENT", out["diagnostics"])

    def test_repeat_pull_changes_nothing(self):
        first = self.pull()
        manifest = (self.root / ".forge-ui/tracks/STOR-100/track.yaml").read_text(encoding="utf-8")
        second = self.pull()
        self.assertTrue(second["unchanged"])
        self.assertFalse(second["created"])
        self.assertEqual(second["requirement"]["sha256"], first["requirement"]["sha256"])
        self.assertEqual((self.root / ".forge-ui/tracks/STOR-100/track.yaml").read_text(encoding="utf-8"), manifest,
                         "pulledAt и манифест не переписываются")
        self.assertEqual(len(TR.load(self.root, "STOR-100")["frames"]), 1, "без дублей кадра")


class SlimBehaviour(Env):
    def test_library_dropped_and_only_used_styles_fonts_special_nodes_kept(self):
        out = self.pull(synth(30))
        s = out["stats"]
        self.assertEqual((s["definitionsIn"], s["definitionsOut"], s["definitionsDropped"]), (31, 1, 30))
        self.assertGreater(out["ratio"], 5, "библиотека выброшена — сжатие кратное")
        body, _ = D.unwrap(json.loads(self.req().read_text(encoding="utf-8")))
        self.assertEqual(sorted(body["localStyleMap"]), ["2:900"])
        self.assertEqual(sorted(body["sourceMapByUrl"]), ["AcmeRegular"])
        self.assertEqual([x["id"] for x in body["specialNode"]], ["2:22"])
        self.assertNotIn("editorJunk", body)
        self.assertTrue(any("editorJunk" in w for w in out["warnings"]), "выброшенные ключи названы")
        texts = [n["nodeText"] for n in D.all_nodes(body) if "nodeText" in n]
        self.assertEqual(texts, ["Hi"], "содержимое достижимых определений не потеряно")
        inst = body["pixTreeDslNodes"][0]["childNode"][0]
        self.assertNotIn("maxWidth", inst)
        self.assertNotIn("interactions", inst)
        self.assertEqual(inst["mainComponent"], "2:21")

    def test_not_losing_false_zero_and_empty_values(self):
        doc = synth(0)
        doc["dsl"]["pixTreeDslNodes"][0].update(visible=False, left=0, fillPaints=[], note=None)
        self.pull(doc)
        node = json.loads(self.req().read_text(encoding="utf-8"))["dsl"]["pixTreeDslNodes"][0]
        self.assertIs(node["visible"], False)
        self.assertEqual((node["left"], node["fillPaints"]), (0, []))
        self.assertNotIn("note", node)

    def test_diagnostics_missing_main_base_and_cycle(self):
        doc = synth(0)
        screen_kids = doc["dsl"]["pixTreeDslNodes"][0]["childNode"]
        screen_kids.append({"guid": "2:12", "type": "INSTANCE", "name": "Ghost", "mainComponent": "9:9"})
        screen_kids.append({"guid": "2:13", "type": "INSTANCE", "name": "NoBase", "mainComponent": "2:21",
                            "mainStateGroup": "9:8"})
        defs = doc["dsl"]["pixComponentTreeDslNodes"]
        defs[0]["childNode"][0]["childNode"].append(
            {"guid": "2:40", "type": "INSTANCE", "name": "ToB", "mainComponent": "2:31", "mainStateGroup": "2:30"})
        defs.append({"guid": "2:30", "type": "SYMBOL", "name": "B", "childNode": [
            {"guid": "2:31", "type": "SYMBOL", "name": "v", "childNode": [
                {"guid": "2:41", "type": "INSTANCE", "name": "ToA", "mainComponent": "2:21",
                 "mainStateGroup": "2:20"}]}]})
        diag = self.pull(doc)["diagnostics"]
        self.assertEqual(diag["MISSING_MAIN_COMPONENT"]["count"], 1)
        self.assertEqual(diag["MISSING_MAIN_COMPONENT"]["examples"][0]["name"], "Ghost")
        self.assertEqual(diag["MISSING_COMPONENT_BASE"]["count"], 1)
        self.assertGreaterEqual(diag["COMPONENT_EXPANSION_CYCLE"]["count"], 1)

    def test_several_screen_roots_warn(self):
        out = self.pull(synth(0, roots=3))
        self.assertEqual(out["stats"]["screenRoots"], 3)
        self.assertTrue(any("3 корня экрана" in w for w in out["warnings"]))

    def test_slim_does_not_mutate_input_and_is_deterministic(self):
        doc = synth(5)
        before = copy.deepcopy(doc)
        a, _ = S.slim(doc)
        b, _ = S.slim(copy.deepcopy(doc))
        self.assertEqual(doc, before)
        self.assertEqual(S.dumps(a), S.dumps(b))


class Registration(Env):
    def track_files(self):
        base = self.root / ".forge-ui"
        return {p.relative_to(base): p.read_bytes() for folder in ("tracks", "backups")
                for p in (base / folder).rglob("*") if p.is_file()}

    def test_failed_initial_save_does_not_leave_a_phantom_track(self):
        with mock.patch.object(TR, "save", side_effect=PermissionError("locked")):
            with self.assertRaisesRegex(T.ToolError, "locked"):
                self.pull(synth(1))
        self.assertEqual(self.track_files(), {})
        self.assertEqual(TR.list_tracks(self.root), [])

    def test_failed_update_restores_requirement_raw_canon_raster_and_both_manifests(self):
        import _testkit as K
        track = "STOR-100"
        goal = self.root / "goal.png"
        goal.write_bytes(K.png_bytes(100, 50))
        self.pull(synth(1), rasterPath=goal.name)
        T.call("forge_ui_normalize", self.root, {"track": track})
        T.call("forge_ui_track_manifest", self.root, {"track": track, "frame": "main",
               "set": {"frameBox": {"x": 0, "y": 0, "w": 100, "h": 50}}})
        original = self.track_files()
        changed = synth(1)
        changed["dsl"]["pixTreeDslNodes"][0]["width"] = 500
        goal.write_bytes(K.png_bytes(500, 50))
        (self.root / "new.jpg").write_bytes(K.jpeg_header_bytes(500, 50))
        replace = TR.os.replace
        for blocked in (TR.backup_path(self.root, track), TR.manifest_path(self.root, track)):
            def fail(src, dst):
                if Path(dst) == blocked:
                    raise PermissionError("locked")
                return replace(src, dst)

            for action in (lambda: self.pull(changed),
                           lambda: self.pull(changed, rasterPath=goal.name),
                           lambda: self.pull(synth(1), rasterPath=goal.name),
                           lambda: T.call("forge_ui_pixso_pull", self.root, {"track": track, "rasterPath": goal.name}),
                           lambda: T.call("forge_ui_track_manifest", self.root, {"track": track, "rasterPath": "new.jpg"})):
                with self.subTest(blocked=blocked, action=action), mock.patch.object(TR.os, "replace", fail):
                    with self.assertRaisesRegex(T.ToolError, "locked"):
                        action()
                    self.assertEqual(self.track_files(), original)
                    self.assertEqual(TR.requirement_status(self.root, TR.load(self.root, track)), "ok")
        with mock.patch.object(TR, "save", wraps=TR.save) as save:
            updated = self.pull(changed, rasterPath=goal.name)
            save.assert_called_once()
        self.assertEqual(updated["rasterAttached"]["width"], 500)
        self.assertNotIn("frameBox", TR.get_frame(TR.load(self.root, track)))

    def test_same_input_repairs_stale_slim_instead_of_claiming_unchanged(self):
        self.pull(synth(1))
        before = self.req().read_bytes()
        self.req().write_bytes(b'{"dsl":"incomplete"}')
        self.assertFalse(self.pull(synth(1))["unchanged"])
        self.assertEqual(self.req().read_bytes(), before)
        self.assertTrue(self.pull(synth(1))["unchanged"])

    def test_locked_raw_file_preserves_the_entire_previous_frame(self):
        self.pull(synth(1))
        T.call("forge_ui_normalize", self.root, {"track": "STOR-100"})
        before = self.track_files()
        replace = Path.replace

        def fail(src, dst):
            if Path(dst).name == TR.RAW_FILE:
                raise PermissionError("raw locked")
            return replace(src, dst)

        doc = synth(1)
        doc["dsl"]["pixTreeDslNodes"][0]["width"] = 500
        with mock.patch.object(Path, "replace", fail), self.assertRaisesRegex(T.ToolError, "raw locked"):
            self.pull(doc)
        self.assertEqual(self.track_files(), before)

    def test_reimporting_slim_preserves_raw_declarations_and_reports_actual_bytes(self):
        first = self.pull(synth(1))
        before = self.track_files()
        args = {"track": "STOR-100", "frameUrl": URL}
        for source in (first["requirement"]["path"], self.put(json.loads(self.req().read_bytes()), "copy.json")):
            with self.subTest(source=source):
                result = T.call("forge_ui_pixso_pull", self.root, dict(args, dslPath=source))
                self.assertEqual(result["mode"], "unchanged")
                self.assertEqual(result["raw"], first["raw"])
                self.assertEqual(result["stats"]["bytesRaw"], first["raw"]["bytes"])
                self.assertEqual(self.track_files(), before)
        probe = T.call("forge_ui_source_nodes", self.root, {"track": "STOR-100", "nodeIds": ["2:11"]})
        self.assertEqual(probe["found"]["2:11"]["overlayPositionType"], "CENTER")

    def test_sorted_slim_keeps_the_original_bytes_hash_canon_and_raw(self):
        import _testkit as K
        (self.root / "goal.png").write_bytes(K.png_bytes(100, 50))
        first = self.legacy_pull(synth(1), rasterPath="goal.png")
        T.call("forge_ui_normalize", self.root, {"track": "STOR-100"})
        (self.req().parent / "build-state.json").write_text('{"sections":[{"status":"done"}]}', encoding="utf-8")
        before = self.track_files()
        sorted_copy = self.put(json.dumps(json.loads(self.req().read_bytes()), sort_keys=True), "sorted.json")
        for options in ({"dslKind": "slim"}, {}):
            with self.subTest(options=options):
                out = T.call("forge_ui_pixso_pull", self.root, {"track": "STOR-100", "frameUrl": URL,
                             "dslPath": sorted_copy, **options})
                self.assertEqual(out["mode"], "unchanged")
                self.assertEqual(out["requirement"], first["requirement"])
                self.assertEqual(out["raw"], first["raw"])
                self.assertEqual(self.track_files(), before)

    def legacy_pull(self, doc, **extra):
        """Recreate the source-order requirement and hash written before sorted serialization."""
        first = self.pull(doc, **extra)
        original = S.dumps(S.slim(doc)[0]).encode("utf-8")
        self.req().write_bytes(original)
        manifest = TR.load(self.root, "STOR-100")
        sha = hashlib.sha256(original).hexdigest()
        TR.get_frame(manifest)["requirement"]["sha256"] = sha
        TR.save(self.root, manifest)
        first["requirement"]["sha256"] = sha
        return first

    def test_sorting_slim_in_place_repairs_it_from_the_verified_original(self):
        first = self.legacy_pull(synth(1))
        T.call("forge_ui_normalize", self.root, {"track": "STOR-100"})
        before = self.track_files()
        self.req().write_text(json.dumps(json.loads(self.req().read_bytes()), sort_keys=True), encoding="utf-8")
        out = T.call("forge_ui_pixso_pull", self.root, {"track": "STOR-100", "frameUrl": URL,
                     "dslPath": first["requirement"]["path"], "dslKind": "slim"})
        self.assertEqual(out["requirement"], first["requirement"])
        self.assertEqual(out["raw"], first["raw"])
        self.assertEqual(out["invalidated"], [])
        self.assertEqual(self.req().read_bytes(), before[self.req().relative_to(self.root / ".forge-ui")])
        self.assertTrue((self.req().parent / TR.CANONICAL_FILE).is_file())

    def test_legacy_hash_is_recovered_from_an_intact_requirement_or_the_export_alone(self):
        doc = synth(1)
        first = self.legacy_pull(doc)
        pinned = self.req().read_bytes()
        (self.root / first["raw"]["path"]).unlink()
        sorted_slim = json.dumps(json.loads(pinned), sort_keys=True)
        out = self.pull(sorted_slim, dslKind="slim")
        self.assertEqual(out["mode"], "unchanged")
        self.assertEqual(out["requirement"], first["requirement"])
        self.req().unlink()
        (self.root / first["raw"]["path"]).unlink()
        restored = self.pull(doc)
        self.assertEqual(restored["requirement"], first["requirement"])
        self.assertEqual(self.req().read_bytes(), pinned)

    def test_unverifiable_legacy_order_never_overwrites_full_export_with_slim(self):
        doc = synth(1)
        first = self.legacy_pull(doc)
        T.call("forge_ui_normalize", self.root, {"track": "STOR-100"})
        for path in (self.req(), self.root / first["raw"]["path"]):
            path.write_text(json.dumps(json.loads(path.read_bytes()), sort_keys=True), encoding="utf-8")
        before = self.track_files()
        with self.assertRaisesRegex(T.ToolError, "полный экспорт Pixso"):
            T.call("forge_ui_pixso_pull", self.root, {"track": "STOR-100", "frameUrl": URL,
                   "dslPath": first["requirement"]["path"], "dslKind": "slim"})
        self.assertEqual(self.track_files(), before)
        self.assertEqual(self.pull(doc)["requirement"], first["requirement"])

    def test_reordered_export_then_reordered_or_missing_slim_preserves_raw_and_canon(self):
        doc = synth(1)
        first = self.pull(doc)
        T.call("forge_ui_normalize", self.root, {"track": "STOR-100"})
        req = self.req()
        canon = req.parent / TR.CANONICAL_FILE
        raw = req.parent / TR.RAW_FILE
        pinned, canonical = req.read_bytes(), canon.read_bytes()
        # Refresh editor data while changing the key order used by the full export.
        doc["dsl"]["pixTreeDslNodes"][0]["childNode"][0]["overlayPositionType"] = "MANUAL"
        refresh = self.pull(json.dumps(doc, sort_keys=True))
        self.assertEqual(refresh["mode"], "unchanged")
        full = raw.read_bytes()
        self.assertEqual(json.loads(full), doc)
        for missing in (False, True):
            with self.subTest(missing=missing):
                if missing:
                    req.unlink()
                    reversed_slim = json.loads(pinned, object_pairs_hook=lambda pairs: dict(reversed(pairs)))
                    path = self.put(reversed_slim, "copy.json")
                else:
                    req.write_text(json.dumps(json.loads(pinned), sort_keys=True), encoding="utf-8")
                    path = first["requirement"]["path"]
                out = T.call("forge_ui_pixso_pull", self.root, {"track": "STOR-100", "frameUrl": URL,
                             "dslPath": path, "dslKind": "slim"})
                self.assertEqual(raw.read_bytes(), full)
                self.assertEqual(out["invalidated"], [])
                self.assertEqual(out["requirement"], first["requirement"])
                self.assertEqual(req.read_bytes(), pinned)
                self.assertEqual(canon.read_bytes(), canonical)

    def test_a_real_slim_change_still_invalidates_the_canon(self):
        doc = synth(1, roots=2)
        doc["dsl"]["pixTreeDslNodes"][0]["visible"] = True
        self.pull(doc)
        for change in ("type", "order"):
            with self.subTest(change=change):
                T.call("forge_ui_normalize", self.root, {"track": "STOR-100"})
                slim = json.loads(self.req().read_bytes())
                roots = slim["dsl"]["pixTreeDslNodes"]
                if change == "type":
                    roots[0]["visible"] = 1
                else:
                    roots.reverse()
                out = self.pull(json.dumps(slim, sort_keys=True), dslKind="slim")
                self.assertIn(TR.CANONICAL_FILE, out["invalidated"])
                self.assertEqual(json.loads(self.req().read_bytes()), slim)

    def test_raw_declarations_refresh_without_invalidating_the_slim_or_canon(self):
        args = {"track": "STOR-100"}
        doc = synth(1)
        first = self.pull(doc)
        T.call("forge_ui_normalize", self.root, args)
        before = self.track_files()
        doc["dsl"]["pixTreeDslNodes"][0]["childNode"][0]["overlayPositionType"] = "MANUAL"
        second = self.pull(doc)
        self.assertEqual(second["requirement"], first["requirement"])
        after = self.track_files()
        self.assertEqual([p.name for p in before if before[p] != after[p]], [TR.RAW_FILE])
        probe = T.call("forge_ui_source_nodes", self.root, dict(args, nodeIds=["2:11"]))
        self.assertEqual(probe["found"]["2:11"]["overlayPositionType"], "MANUAL")

    def test_removing_the_last_editor_field_from_the_export_refreshes_raw(self):
        doc, _ = S.slim(synth(0))
        node = doc["dsl"]["pixTreeDslNodes"][0]["childNode"][0]
        node["overlayPositionType"] = "CENTER"
        first = self.pull(doc)
        T.call("forge_ui_normalize", self.root, {"track": "STOR-100"})
        before = self.track_files()
        del node["overlayPositionType"]
        out = self.pull(doc)
        self.assertEqual(out["requirement"], first["requirement"])
        self.assertEqual(json.loads((self.root / out["raw"]["path"]).read_bytes()), doc)
        after = self.track_files()
        self.assertEqual([p.name for p in before if before[p] != after[p]], [TR.RAW_FILE])
        probe = T.call("forge_ui_source_nodes", self.root, {"track": "STOR-100", "nodeIds": ["2:11"]})
        self.assertNotIn("overlayPositionType", probe["found"]["2:11"])

    def test_url_change_from_slim_keeps_full_export_even_after_retirement(self):
        first = self.pull(synth(1))
        raw = self.root / first["raw"]["path"]
        original = raw.read_bytes()
        copy_path = self.put(json.loads(self.req().read_bytes()), "copy.json")
        for i, source in enumerate((first["requirement"]["path"], copy_path)):
            if i:
                (raw.parent / "build-state.json").write_text('{"sections":[{"status":"done"}]}', encoding="utf-8")
            out = T.call("forge_ui_pixso_pull", self.root, {"track": "STOR-100", "dslPath": source,
                         "frameUrl": URL + str(i)})
            self.assertEqual(out["mode"], "revision" if i else "overwrite")
            self.assertEqual(raw.read_bytes(), original)
            self.assertEqual(out["raw"], first["raw"])
            self.assertEqual(out["stats"]["bytesRaw"], len(original))
        self.assertEqual((raw.parent / "versions/1" / TR.RAW_FILE).read_bytes(), original)
        self.assertEqual(TR.get_frame(TR.load(self.root, "STOR-100"))["frameUrl"], URL + "1")

    def test_explicit_export_from_a_new_location_can_clear_the_last_declaration(self):
        self.pull(synth(1))
        slim = json.loads(self.req().read_bytes())
        out = T.call("forge_ui_pixso_pull", self.root, {"track": "STOR-100", "frameUrl": URL,
                     "dslPath": self.put(slim, "new-export.json"), "dslKind": "export"})
        self.assertEqual(json.loads((self.root / out["raw"]["path"]).read_bytes()), slim)

    def test_slim_can_be_identified_even_when_it_replaces_the_input_file(self):
        first = self.pull(synth(1))
        raw = self.root / first["raw"]["path"]
        original = raw.read_bytes()
        self.pull(json.loads(self.req().read_bytes()), url=URL + "1", dslKind="slim")
        self.assertEqual(raw.read_bytes(), original)

    def test_new_requirement_or_url_without_goal_detaches_the_previous_image(self):
        import _testkit as K
        track = "STOR-100"
        (self.root / "goal.png").write_bytes(K.png_bytes(100, 50))
        for width, url in ((100, URL + "2"), (500, URL), (500, URL + "3")):
            with self.subTest(width=width, url=url):
                self.pull(synth(1), rasterPath="goal.png")
                T.call("forge_ui_track_manifest", self.root, {"track": track, "frame": "main",
                       "set": {"frameBox": {"x": 0, "y": 0, "w": 100, "h": 50}}})
                self.assertTrue(self.pull(synth(1))["unchanged"])
                self.assertTrue(TR.raster_info(self.root, TR.load(self.root, track))["exists"])
                changed = synth(1)
                changed["dsl"]["pixTreeDslNodes"][0]["width"] = width
                result = self.pull(changed, url=url)
                manifest = TR.load(self.root, track)
                self.assertIn("visual-requirements.png", result["invalidated"])
                self.assertIsNone(TR.raster_info(self.root, manifest))
                self.assertNotIn("frameBox", TR.get_frame(manifest))
                self.assertFalse(TR.frame_paths(self.root, manifest)["raster"].exists())

    def test_second_frame_keeps_first_raster_and_uses_actual_frame(self):
        import _testkit as K
        goal = self.root / "goal.png"
        first = K.png_bytes(10, 12)
        goal.write_bytes(first)
        self.pull(synth(), frame="detail", rasterPath=goal.name)
        goal.write_bytes(K.png_bytes(24, 26))
        out = self.pull(synth(), url=URL + "1", rasterPath=goal.name)
        self.assertEqual(out["frame"], "main")
        manifest = TR.load(self.root, "STOR-100")
        for name, expected in (("detail", first), ("main", goal.read_bytes())):
            self.assertEqual(TR.frame_paths(self.root, manifest, name)["raster"].read_bytes(), expected)

    def test_overwrite_cannot_take_another_frames_url_or_remove_the_goal(self):
        import _testkit as K
        (self.root / "goal.png").write_bytes(K.png_bytes(100, 50))
        self.pull(synth(1), rasterPath="goal.png")
        self.pull(synth(1), frame="other", url=URL + "1")
        before = self.track_files()
        with self.assertRaisesRegex(T.ToolError, "other.*frameUrl"):
            self.pull(synth(1), url=URL + "1")
        self.assertEqual(self.track_files(), before)

    def swap_inputs(self):
        import _testkit as K
        (self.root / "old.png").write_bytes(K.png_bytes(100, 50))
        (self.root / "new.png").write_bytes(K.png_bytes(200, 50))
        self.pull(synth(1), frame="main", rasterPath="old.png")
        self.pull(synth(1), frame="other", url=URL + "1", rasterPath="old.png")
        changed = synth(1)
        changed["dsl"]["pixTreeDslNodes"][0]["width"] = 200
        return [{"frame": "main", "frameUrl": URL + "1", "dslPath": self.put(changed, "updated.json"),
                 "rasterPath": "new.png"},
                {"frame": "other", "frameUrl": URL, "dslPath": "dsl.json"}]

    def test_raster_only_requires_the_url_of_the_selected_frame(self):
        self.swap_inputs()
        before = self.track_files()
        args = {"track": "STOR-100", "rasterPath": "new.png", "frameUrl": URL + "1"}
        for extra in ({}, {"frame": "main"}):
            with self.assertRaisesRegex(T.ToolError, "frameUrl"):
                T.call("forge_ui_pixso_pull", self.root, dict(args, **extra))
            self.assertEqual(self.track_files(), before)
        T.call("forge_ui_pixso_pull", self.root, dict(args, frame="other"))
        m = TR.load(self.root, "STOR-100")
        self.assertEqual([TR.raster_info(self.root, m, name)["width"] for name in ("main", "other")], [100, 200])

    def test_single_revision_copies_its_goal_before_moving_the_family(self):
        import _testkit as K
        goal = K.png_bytes(100, 50)
        (self.root / "goal.png").write_bytes(goal)
        self.pull(synth(1), rasterPath="goal.png")
        base = self.req().parent
        (base / "build-state.json").write_text('{"sections":[{"status":"done"}]}', encoding="utf-8")
        alias = base.with_name("stor-100") / "visual-requirements.png"
        if not alias.is_file():
            alias = base / "assets" / "old-goal.png"
            alias.parent.mkdir(exist_ok=True)
            alias.write_bytes(goal)
        out = self.pull(synth(1), url=URL + "1", rasterPath=alias.relative_to(self.root).as_posix())
        self.assertEqual(out["mode"], "revision")
        self.assertEqual((base / "visual-requirements.png").read_bytes(), goal)

    def test_layout_preserves_literal_track_paths_in_design_data(self):
        doc = synth(1)
        doc["dsl"]["pixTreeDslNodes"][0]["name"] = ".forge-ui/tracks/STOR-100/assets/logo.svg"
        self.pull(doc)
        T.call("forge_ui_normalize", self.root, {"track": "STOR-100"})
        names = (self.req().name, TR.RAW_FILE, TR.CANONICAL_FILE)
        base = self.req().parent
        before = [(base / name).read_bytes() for name in names]
        self.pull(synth(1), frame="other", url=URL + "1")
        self.assertEqual([(base / "frames/main" / name).read_bytes() for name in names], before)
        self.assertEqual(TR.requirement_status(self.root, TR.load(self.root, "STOR-100")), "ok")

    def test_swapping_frame_urls_is_atomic_in_either_order(self):
        frames = self.swap_inputs()
        for requests in (frames, frames[::-1]):
            with self.subTest(first=requests[0]["frame"]):
                with mock.patch.object(TR, "save", wraps=TR.save) as save:
                    result = T.call("forge_ui_pixso_pull", self.root, {"track": "STOR-100", "revisions": requests})
                    save.assert_called_once()
                self.assertEqual([r["frame"] for r in result["frames"]], [r["frame"] for r in requests])
                m = TR.load(self.root, "STOR-100")
                self.assertEqual([f["frameUrl"] for f in m["frames"]], [r["frameUrl"] for r in frames])
                self.assertEqual(TR.raster_info(self.root, m, "main")["width"], 200)
                self.assertIsNone(TR.raster_info(self.root, m, "other"))
                for f in m["frames"]:
                    self.assertEqual(TR.requirement_status(self.root, m, f["name"]), "ok")
                frames[0]["frameUrl"], frames[1]["frameUrl"] = frames[1]["frameUrl"], frames[0]["frameUrl"]

    def test_failed_swap_restores_both_frames_including_retired_version(self):
        frames = self.swap_inputs()
        m = TR.load(self.root, "STOR-100")
        state = TR.frame_paths(self.root, m, "main")["buildState"]
        state.write_text('{"sections":[{"status":"done"}]}', encoding="utf-8")
        before = self.track_files()
        args = {"track": "STOR-100", "revisions": frames}
        with mock.patch.object(TR, "save", side_effect=PermissionError("locked")):
            with self.assertRaisesRegex(T.ToolError, "locked"):
                T.call("forge_ui_pixso_pull", self.root, args)
        self.assertEqual(self.track_files(), before)
        self.assertFalse((state.parent / "versions").exists())
        frames[1]["dslPath"] = self.put("{}", "bad.json")
        with self.assertRaisesRegex(T.ToolError, "не Pixso"):
            T.call("forge_ui_pixso_pull", self.root, args)
        self.assertEqual(self.track_files(), before)

    def test_swap_reads_both_originals_before_replacing_either_input(self):
        self.pull(synth(1))
        self.pull(synth(2), frame="other", url=URL + "1")
        m = TR.load(self.root, "STOR-100")
        a, b = (TR.frame_paths(self.root, m, name)["raw"] for name in ("main", "other"))
        before = a.read_bytes(), b.read_bytes()
        self.assertNotEqual(*before)
        T.call("forge_ui_pixso_pull", self.root, {"track": "STOR-100", "revisions": [
            {"frame": "main", "frameUrl": URL + "1", "dslPath": str(b)},
            {"frame": "other", "frameUrl": URL, "dslPath": str(a)}]})
        self.assertEqual((b.read_bytes(), a.read_bytes()), before)

    def test_swap_snapshots_dsl_and_png_even_if_the_track_path_has_different_case(self):
        import _testkit as K
        track = "STOR-100"
        for name, width in (("a", 100), ("b", 200)):
            doc = synth(1)
            doc["dsl"]["pixTreeDslNodes"][0]["width"] = width
            (self.root / "goal.png").write_bytes(K.png_bytes(width, 50))
            self.pull(doc, frame=name, url=URL + name, rasterPath="goal.png")
        m = TR.load(self.root, track)
        paths = {name: TR.frame_paths(self.root, m, name) for name in ("a", "b")}
        before = {name: [p[k].read_bytes() for k in ("raw", "requirement", "raster")] for name, p in paths.items()}

        def alias(path):
            rel = path.relative_to(self.root).as_posix()
            alternate = rel.replace(track, track.lower())
            return alternate if (self.root / alternate).is_file() else rel

        revisions = [{"frame": dst, "frameUrl": URL + src, "dslPath": alias(paths[src]["raw"]),
                      "rasterPath": alias(paths[src]["raster"])} for dst, src in (("a", "b"), ("b", "a"))]
        # On case-insensitive APFS, PosixPath can reject containment even when the files are the same.
        base = TR.track_dir(self.root, track).resolve()
        is_relative_to = Path.is_relative_to

        def case_sensitive_prefix(path, parent):
            return False if parent == base else is_relative_to(path, parent)

        with mock.patch.object(Path, "is_relative_to", case_sensitive_prefix):
            T.call("forge_ui_pixso_pull", self.root, {"track": track, "revisions": revisions})
        for dst, src in (("a", "b"), ("b", "a")):
            self.assertEqual([paths[dst][key].read_bytes() for key in ("raw", "requirement", "raster")], before[src])

    def test_batch_rejects_duplicates_and_conflicts_outside_the_batch(self):
        frames = self.swap_inputs()
        self.pull(synth(1), frame="third", url=URL + "2")
        before = self.track_files()
        for bad in ({"frameUrl": URL + "1"}, {"frameUrl": URL + "2"}, {"frame": "main"},
                    {"frame": "unknown"}, {"dslPath": "../outside.json"}, {"unexpected": "extra"}):
            with self.subTest(bad=bad), self.assertRaises(T.ToolError):
                T.call("forge_ui_pixso_pull", self.root, {"track": "STOR-100",
                       "revisions": [frames[0], dict(frames[1], **bad)]})
            self.assertEqual(self.track_files(), before)

    def test_frame_names_differing_only_in_case_are_rejected_before_writing(self):
        self.pull(synth(1), frame="detail")
        for layout in ("flat", "frames"):
            with self.subTest(layout=layout):
                if layout == "frames":
                    self.pull(synth(1), url=URL + "1")
                before = self.track_files()
                with self.assertRaisesRegex(T.ToolError, "регистр"):
                    self.pull(synth(2), frame="DETAIL", url=URL + "2")
                self.assertEqual(self.track_files(), before)

    def test_replacing_goal_on_unchanged_dsl_clears_the_old_crop(self):
        import _testkit as K
        goal = self.root / "goal.png"
        goal.write_bytes(K.png_bytes(100, 50))
        self.pull(synth(1), rasterPath=goal.name)
        T.call("forge_ui_track_manifest", self.root, {"track": "STOR-100", "frame": "main",
               "set": {"frameBox": {"x": 0, "y": 0, "w": 100, "h": 50}}})
        goal.write_bytes(K.png_bytes(20, 10))
        self.assertTrue(self.pull(synth(1), rasterPath=goal.name)["unchanged"])
        self.assertNotIn("frameBox", TR.get_frame(TR.load(self.root, "STOR-100")))

    def test_failed_manifest_or_backup_replace_preserves_flat_layout(self):
        self.pull(synth())
        primary = TR.manifest_path(self.root, "STOR-100")
        backup = TR.backup_path(self.root, "STOR-100")
        previous = {p: p.read_bytes() for p in (primary, backup, self.req())}
        replace = TR.os.replace
        for blocked in (backup, primary):
            def fail(src, dst):
                if Path(dst) == blocked:
                    raise PermissionError("locked")
                return replace(src, dst)
            with self.subTest(blocked=blocked), mock.patch.object(TR.os, "replace", fail):
                with self.assertRaisesRegex(T.ToolError, "locked"):
                    self.pull(synth(), frame="other", url=URL + "1")
                for path, data in previous.items():
                    self.assertEqual(path.read_bytes(), data)

    def test_changed_repull_drops_canonical_and_names_stale_artifacts(self):
        self.pull(synth(2))
        d = self.root / ".forge-ui/tracks/STOR-100"
        (d / "visual-requirements.canonical.json").write_text("{}", encoding="utf-8")
        (d / "plan.json").write_text("{}", encoding="utf-8")
        changed = synth(2)
        changed["dsl"]["pixComponentTreeDslNodes"][0]["childNode"][0]["childNode"][0]["nodeText"] = "Bye"
        out = self.pull(changed)
        self.assertFalse(out["unchanged"])
        self.assertEqual(out["invalidated"], ["visual-requirements.canonical.json"])
        self.assertFalse((d / "visual-requirements.canonical.json").exists())
        self.assertEqual(out["stale"], ["plan.json"])
        self.assertTrue(any("plan.json" in w for w in out["warnings"]))

    def test_same_url_in_other_track_is_named(self):
        self.pull(track="STOR-1")
        out = self.pull(track="STOR-2")
        self.assertTrue(any("STOR-1" in w and "один URL" in w for w in out["warnings"]), out["warnings"])

    def test_a_broken_build_state_refuses_the_pull_with_reason(self):
        """Собран ли кадр, решает build-state (6.3); не читается — не понять, а собранный кадр новый экспорт не перезаписывает: отказ, ничего не изменено."""
        self.pull()
        (self.root / ".forge-ui/tracks/STOR-100/build-state.json").write_text("{}", encoding="utf-8")
        before = (self.root / ".forge-ui/tracks/STOR-100/track.yaml").read_bytes()
        with self.assertRaises(T.ToolError) as cm:
            self.pull(synth(1))
        self.assertIn("build-state.json не читается", str(cm.exception))
        self.assertIn("ничего не изменено", str(cm.exception))
        self.assertEqual((self.root / ".forge-ui/tracks/STOR-100/track.yaml").read_bytes(), before)
        self.assertFalse((self.root / ".forge-ui/tracks/STOR-100/versions").exists())

    def test_second_frame_on_the_same_url_is_a_naming_error_and_changes_nothing(self):
        self.pull()
        before = {p.relative_to(self.root).as_posix(): p.read_bytes() for p in sorted((self.root / ".forge-ui").rglob("*"))
                  if p.is_file() and p.relative_to(self.root).parts[:2] != (".forge-ui", "logs")}
        with self.assertRaises(T.ToolError) as cm:
            self.pull(synth(1), frame="dialog")
        self.assertIn("ошибка именования", str(cm.exception))
        after = {p.relative_to(self.root).as_posix(): p.read_bytes() for p in sorted((self.root / ".forge-ui").rglob("*"))
                 if p.is_file() and p.relative_to(self.root).parts[:2] != (".forge-ui", "logs")}
        self.assertEqual(before, after, "отказ — до любых изменений на диске, семья main не переезжала")

    def test_raw_write_failure_is_a_warning_not_a_refusal(self):
        d = self.root / ".forge-ui/tracks/STOR-100"
        (d / "visual-requirements.pixso.raw.json").mkdir(parents=True)     # на месте файла — каталог
        out = self.pull()
        self.assertFalse(out["raw"]["saved"])
        self.assertTrue(any("сырой экспорт рядом не сохранён" in w for w in out["warnings"]))
        self.assertTrue(self.req().is_file(), "slim и регистрация прошли")


class Refusals(Env):
    def call(self, **args):
        return T.call("forge_ui_pixso_pull", self.root, args)

    def test_inline_json_and_missing_path(self):
        with self.assertRaises(T.ToolError) as cm:
            self.call(track="STOR-100", frameUrl=URL, dslJson="{}")
        self.assertIn("контекст модели", str(cm.exception))
        with self.assertRaises(T.ToolError) as cm:
            self.call(track="STOR-100", frameUrl=URL)
        self.assertIn("dslPath", str(cm.exception))
        with self.assertRaises(T.ToolError):
            self.call(track="STOR-100", dslPath="x.json")                   # нет обязательного frameUrl

    def test_frame_url_is_required_and_not_invented(self):
        self.put(FIXTURE.read_text(encoding="utf-8"))
        for bad in ("", "ftp://x/y", "pixso app", "https://"):
            with self.assertRaises(T.ToolError, msg=repr(bad)) as cm:
                self.call(track="STOR-100", dslPath="dsl.json", frameUrl=bad)
            self.assertIn("frameUrl", str(cm.exception))

    def test_not_pixso_not_json_missing_and_outside(self):
        self.put('{"a": 1}', "other.json")
        with self.assertRaises(T.ToolError) as cm:
            self.call(track="STOR-100", dslPath="other.json", frameUrl=URL)
        self.assertIn("не Pixso", str(cm.exception))
        self.put("{oops", "bad.json")
        with self.assertRaises(T.ToolError) as cm:
            self.call(track="STOR-100", dslPath="bad.json", frameUrl=URL)
        self.assertIn("не JSON", str(cm.exception))
        with self.assertRaises(T.ToolError) as cm:
            self.call(track="STOR-100", dslPath="нет.json", frameUrl=URL)
        self.assertIn("нет", str(cm.exception))
        for outside in ("/etc/passwd", "../x.json"):
            with self.assertRaises(T.ToolError, msg=outside):
                self.call(track="STOR-100", dslPath=outside, frameUrl=URL)
        with self.assertRaises(T.ToolError):
            self.call(track="../evil", dslPath="other.json", frameUrl=URL)
        self.assertEqual(TR.list_tracks(self.root), [], "отказы не создают треки; диагностический журнал разрешён")

    def test_absolute_path_inside_repo_is_accepted(self):
        self.put(FIXTURE.read_text(encoding="utf-8"))
        out = self.call(track="STOR-100", dslPath=str(self.root / "dsl.json"), frameUrl=URL)
        self.assertTrue(out["created"])


if __name__ == "__main__":
    unittest.main()
