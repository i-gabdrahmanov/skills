from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_materialize as TM
import test_match as MM
import test_plan_contract as TP
from forge_ui import assembly_contract as AC
from forge_ui import build_gate as BG
from forge_ui import canon as C
from forge_ui import plan as PL
from forge_ui import resolve as RS
from forge_ui import source_nodes as SN
from forge_ui.verify import match as MT


def input_example():
    field = TM.comp("Field", "Text Field", [
        TM.text("Label", "Штрихкод документа", visible=False),
        TM.text("Placeholder", "Введите номер или отсканируйте штрихкод", name="Placeholder")], w=256, h=60)
    instance = TM.inst("input", "Field", w=256, h=60,
                       props=[TM.po("Field", width=368, height=36)],
                       autoLayout={"autoLayoutWidthResize": 0, "autoLayoutHeightResize": 1})
    button = TM.inst("add", "Button", left=384, w=127, h=36)
    row = TM.n("input-row", w=511, h=36, kids=[instance, button],
               autoLayout={"stackMode": "HORIZONTAL", "autoLayoutItemSpacing": 16})
    hidden = TM.n("hidden-parent", w=600, h=200, visible=False,
                  kids=[TM.n("hidden-panel", visible=True, kids=[TM.text("hidden-text", "Получите упаковки")])])
    return TM.screen(row, hidden, defs=[field, TM.comp("Button", "Button", [TM.text("Btxt", "Добавить пачку")])], w=1020, h=917)


class VisualEvidence(unittest.TestCase):
    def test_occluded_parent_excludes_all_table_input_and_header_evidence(self):
        hidden = {"id": "panel", "occluded": True, "children": [
            {"id": "table", "name": "Table", "children": [
                {"id": "header", "component": {"variants": {"Type": "Sort"}}},
                {"id": "field", "component": {"figmaName": "Input", "content": []}}]}]}
        self.assertEqual(AC.facts(hidden), {})
        self.assertEqual(AC.tables(hidden), [])
        visible = {"id": "outer", "name": "Table", "children": [hidden]}
        self.assertEqual(AC.facts(visible)["tables"][0]["sortableHeaders"], [])

    def test_effective_width_row_placeholder_and_hidden_panel(self):
        env = TM.PX.normalize_doc(input_example())
        nodes = C.index_nodes(env["root"])
        self.assertNotIn("hidden-panel", nodes)
        self.assertEqual(nodes["input"]["size"]["w"], 368)
        self.assertEqual(nodes["input-row"]["layout"]["direction"], "row")
        self.assertEqual(nodes["input-row"]["layout"]["gap"], 16)
        contract = AC.facts(env["root"])
        self.assertEqual([s["name"] for s in contract["inputs"][0]["visibleTextSlots"]], ["Placeholder"])
        self.assertEqual(contract["inputRows"][0]["children"][0]["size"]["w"], 368)

    def test_stock_source_probe_distinguishes_raw_from_effective(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.json"
            source.write_text(json.dumps(input_example(), ensure_ascii=False), encoding="utf-8")
            facts = SN.probe(source, ["input", "hidden-panel", "hidden-text"])["found"]
        self.assertEqual(facts["input"]["geometry"]["width"], 256)
        self.assertEqual(facts["input"]["effective"]["size"]["w"], 368)
        self.assertEqual(facts["input"]["effective"]["visibleTextSlots"][0]["name"], "Placeholder")
        self.assertTrue(facts["hidden-panel"]["declaredVisible"], "own flag cannot override a hidden parent")
        self.assertFalse(facts["hidden-panel"]["effective"]["inCanonical"])
        self.assertEqual(facts["hidden-text"]["visibility"]["hiddenBy"], ["hidden-parent"])

    def test_hidden_text_cannot_return_as_a_text_property(self):
        env = TM.conv(TM.inst("field", "Field", propAssignMap={
            "label": {"type": "text", "name": "Label", "value": "Invented label"}}),
            defs=[TM.comp("Field", "Text Field", [TM.text("hidden", "Default label", visible=False)])])
        component = C.index_nodes(env["root"])["field"]["component"]
        self.assertEqual(component["content"], [])
        self.assertNotIn("textProps", component)
        self.assertEqual(C.collect_texts(env["root"]), [])

    def test_empty_authoritative_slots_override_legacy_text_properties(self):
        node = {"id": "field", "kind": "instance", "component": {
            "figmaName": "Text Field", "content": [], "textProps": {"Label": "must stay hidden"}}}
        self.assertEqual(C.collect_texts(node), [])
        self.assertEqual(RS.slot_keys(node), ([], 0))

    def test_renderer_cannot_hide_an_extra_label_under_opaque_component(self):
        design = MM.screen([MM.inst("input", "Text Field", comp={"content": []})])
        actual = MM.page([MM.comp("actual", ["Text Field"], [MM.P("label", "Unexpected label")])])
        result = MT.match(design, actual)
        self.assertIn("label", [item["id"] for item in result["extra"]])


class ReuseEvidence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.file = self.root / "src/shared/Table.tsx"
        self.file.parent.mkdir(parents=True)
        self.file.write_text("export const ProjectTable = () => null;", encoding="utf-8")
        self.table = {"id": "table", "kind": "frame", "name": "Table"}
        self.choice = {"id": "table", "decision": "reuse", "files": ["src/shared/Table.tsx"],
                       "reason": "Existing table supports columns and sorting", "component": "ProjectTable",
                       "importPath": "src/shared/Table"}

    def test_table_requires_inspection(self):
        _, problems = AC.reuse(self.root, self.table, None)
        self.assertTrue(problems)
        self.assertIn("projectReuse", problems[0])

    def test_source_hash_changes_with_existing_api(self):
        first, bad = AC.reuse(self.root, self.table, [self.choice])
        self.assertEqual(bad, [])
        self.file.write_text("export const ProjectTable = ({sort}) => null;", encoding="utf-8")
        second, _ = AC.reuse(self.root, self.table, [self.choice])
        self.assertNotEqual(first[0]["sourceSha256"], second[0]["sourceSha256"])
        self.assertEqual(AC.input_from_plan({"projectReuse": first}), [self.choice])

    def test_made_up_evidence_and_missing_reuse_import_are_refused(self):
        for changes in ({"files": []}, {"files": ["src/missing.tsx"]}, {"files": ["../other.tsx"]},
                        {"component": ""}, {"importPath": ""}, {"reason": ""}, {"decision": "maybe"}):
            with self.subTest(changes=changes):
                self.assertTrue(AC.reuse(self.root, self.table, [dict(self.choice, **changes)])[1])

    def test_new_table_still_requires_sources_and_reason(self):
        choice = {"id": "table", "decision": "new", "files": ["src/shared/Table.tsx"],
                  "reason": "Existing component lacks the required virtual scrolling API"}
        self.assertEqual(AC.reuse(self.root, self.table, [choice])[1], [])
        self.assertTrue(AC.reuse(self.root, self.table, [dict(choice, files=[])])[1])


class SignedPlanReuse(TP.Base):
    def test_plan_refuses_unchecked_table_and_becomes_stale_when_api_changes(self):
        self.repo(TP.frame("Page", [TP.frame("table", [TP.leaf("title", text="Items")], name="Table")]))
        ctx = RS.Ctx(self.root, TP.TRACK, None)
        for candidate in ctx.sc.cands:
            self.fin(TP.verdict(candidate.id, "local"))
        self.report()
        problem = self.refusal("forge_ui_plan_write", track=TP.TRACK)
        self.assertIn("projectReuse", problem)
        source = self.root / "src/shared/Table.tsx"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("export const ProjectTable = () => null;", encoding="utf-8")
        choice = {"id": "table", "decision": "reuse", "files": ["src/shared/Table.tsx"],
                  "reason": "supports required sorting", "component": "ProjectTable", "importPath": "src/shared/Table"}
        self.write_plan({"projectReuse": [choice]})
        self.set_url()
        self.assertTrue(self.contract()["ready"])
        self.assertEqual(self.sign().returncode, 0)
        self.assertTrue(self.contract()["signed"])
        bs = self.call("forge_ui_build_state", track=TP.TRACK)
        output = "src/Screen.tsx"
        (self.root / output).write_text("export default () => null;", encoding="utf-8")
        while bs["next"]:
            sid = bs["next"]["sectionId"]
            self.call("forge_ui_build_state_set", track=TP.TRACK, sectionId=sid, status="in_progress")
            section = self.call("forge_ui_section", track=TP.TRACK, sectionId=sid, weightBudget=bs["weightBudget"])
            bs = self.call("forge_ui_build_state_set", track=TP.TRACK, sectionId=sid, status="done",
                           outputs=[output], hash=section["section"]["hash"])
        self.assertFalse(BG.section_problems(self.root, TP.TRACK))
        ctx = RS.Ctx(self.root, TP.TRACK, None)
        state = ctx.state(RS.read_store(ctx.root, ctx.spath))
        self.assertEqual(PL.check_frame(self.root, ctx, state, TP.T._story_specs(self.root))["state"], "ok")
        from forge_ui import track as TR
        from forge_ui.verify import evidence
        manifest = TR.load(self.root, TP.TRACK)
        paths = TR.frame_paths(self.root, manifest, None)
        name = TR.get_frame(manifest, None)["name"]
        last = {"iteration": 1, "clean": True, "inputs": evidence.stamp(self.root, manifest, name, paths)}
        paths["verifyState"].write_text(json.dumps({"schema": 1, "history": [last]}), encoding="utf-8")
        original = paths["plan"].read_bytes()
        incomplete = json.loads(original)
        del incomplete["projectReuse"]
        paths["plan"].write_text(json.dumps(incomplete), encoding="utf-8")
        self.assertIn("projectReuse", " ".join(BG.section_problems(self.root, TP.TRACK)))
        paths["plan"].write_bytes(original)
        self.assertEqual(self.call("forge_ui_run", track=TP.TRACK)["startsAt"], "done")
        source.write_text("export const ProjectTable = ({columns}) => null;", encoding="utf-8")
        self.assertFalse(self.call("forge_ui_run", track=TP.TRACK, finish=True)["checked"])
        result = PL.check_frame(self.root, ctx, state, TP.T._story_specs(self.root))
        self.assertEqual(result["state"], "stale")
        self.assertIn("переиспользования", result["detail"])
        self.assertIn("projectReuse", " ".join(BG.section_problems(self.root, TP.TRACK)))
        resumed = self.call("forge_ui_run", directive=f"forge-ui: track={TP.TRACK}")
        self.assertIn("plan", resumed["blocked"])
        self.write_plan({"projectReuse": [choice]})
        self.assertEqual(self.sign().returncode, 0)
        self.assertEqual(self.call("forge_ui_run", track=TP.TRACK)["startsAt"], "verify")


if __name__ == "__main__":
    unittest.main()
