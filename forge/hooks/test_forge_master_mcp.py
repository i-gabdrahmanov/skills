#!/usr/bin/env python3
"""test_forge_master_mcp.py — MCP-канал к требованиям-мастеру вне каталога проекта.

Рантайм GigaCode не даёт агенту Edit/shell за пределами каталога запуска, поэтому мастер в
отдельном репо доступен только через этот сервер. Пины:
  • протокол: initialize / tools/list / tools/call по строкам stdio, уведомления без ответа;
  • сервер — обёртка над spec_cli: merge по умолчанию dry-run и не пишет;
  • узость: пути вне базы и кривые аргументы отклоняются, generic-записи нет;
  • stdin сервера не съедается движком (input() внутри merge видит пустой поток).
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOKS = Path(__file__).resolve().parent
SERVER = HOOKS / "forge_master_mcp.py"

PROSE = "# Сервис\n\n## 1. Общее\nТекст.\n"
SDD = ("# SDD: Метрика\n\n## 1. Назначение\nМодуль service/inboundservice.\n\n"
       "## 3. Функциональные требования (Given-When-Then)\n"
       "- **Given** очередь **When** метрика **Then** число\n")


def rpc(root: Path, *messages: dict) -> list:
    data = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages)
    r = subprocess.run([sys.executable, "-X", "utf8", str(SERVER), "--project-root", str(root)],
                       input=data, capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return [json.loads(l) for l in r.stdout.splitlines() if l.strip()]


def call(i: int, name: str, args: "dict | None" = None) -> dict:
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call",
            "params": {"name": name, "arguments": args or {}}}


INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                   "clientInfo": {"name": "t", "version": "0"}}}


class McpTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name).resolve()
        self.root, self.spec = tmp / "proj", tmp / "spec"
        (self.root / "ground").mkdir(parents=True)
        (self.root / "ground" / "policy.json").write_text(json.dumps({
            "project": {"name": "npf"},
            "docs": {"mode": "in-repo", "docs_path": "docs",
                     "master": {"enabled": True, "mode": "separate-repo",
                                "repo_path": str(self.spec)}}}), encoding="utf-8")
        for cap in ("inbound-adapter", "db-service"):
            (self.spec / cap).mkdir(parents=True)
            (self.spec / cap / f"{cap}.md").write_text(PROSE, encoding="utf-8")
        (self.spec / "PROJECT_MAP.md").write_text("# Map\n### 1. a\n### 2. b\n", encoding="utf-8")
        d = self.root / "docs" / "feature-pipeline" / "NPF-42"
        d.mkdir(parents=True)
        (d / "sdd.md").write_text(SDD, encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def text(self, reply: dict) -> str:
        return reply["result"]["content"][0]["text"]

    def _plan_id(self, reply):
        match = re.search(r"plan_id=([0-9a-f]{64})", self.text(reply))
        self.assertIsNotNone(match, self.text(reply))
        return match.group(1)

    def _approve(self, plan_id, prefix="merge-plan"):
        script = HOOKS.parent / "skills/pipeline-state/scripts/record_approval.py"
        subprocess.run([sys.executable, "-B", str(script), "--project", str(self.root),
                        "--key", f"{prefix}-{plan_id}", "--reason", "test fixture",
                        "--evidence", "Да, применить согласованный план"], check=True, capture_output=True)

    def test_handshake_and_tools(self):
        out = rpc(self.root, INIT, {"jsonrpc": "2.0", "method": "notifications/initialized"},
                  {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(len(out), 2, "уведомление не получает ответа")
        self.assertEqual(out[0]["result"]["serverInfo"]["name"], "forge-master")
        names = {t["name"] for t in out[1]["result"]["tools"]}
        self.assertEqual(names, {"master_research", "master_map_edit", "master_map_confirm",
                                 "master_status", "master_diff", "master_merge", "master_read",
                                 "master_edit"})
        self.assertFalse(any("write" in n or "file" in n for n in names),
                         "generic-записи файлов быть не должно")

    def test_research_confirm_merge_flow(self):
        out = rpc(self.root, INIT, call(2, "master_research"), call(3, "master_map_confirm"),
                  call(4, "master_merge", {"slug": "NPF-42", "capability": "inbound-adapter",
                                           "ensure_sections": True}))
        self.assertIn("inbound-adapter", self.text(out[1]))
        self.assertIn("[exit 0]", self.text(out[2]))
        self.assertIn("dry-run", self.text(out[3]))
        self.assertEqual((self.spec / "inbound-adapter" / "inbound-adapter.md")
                         .read_text(encoding="utf-8"), PROSE, "dry_run по умолчанию не пишет")

        plan_id = self._plan_id(out[3])
        self._approve(plan_id)
        out = rpc(self.root, INIT, call(2, "master_merge", {
            "slug": "NPF-42", "capability": "inbound-adapter", "ensure_sections": True,
            "dry_run": False, "plan_id": plan_id}))
        self.assertIn("[exit 0]", self.text(out[1]))
        self.assertIn("REQ-0001", (self.spec / "inbound-adapter" / "inbound-adapter.md")
                      .read_text(encoding="utf-8"))

    def test_merge_without_map_is_decision_not_error(self):
        out = rpc(self.root, INIT, call(2, "master_merge", {"slug": "NPF-42"}))
        self.assertFalse(out[1]["result"]["isError"])
        self.assertIn("no-map", self.text(out[1]))
        self.assertIn("[exit 3]", self.text(out[1]))

    def test_escape_attempts_refused(self):
        out = rpc(self.root, INIT, call(2, "master_research"),
                  call(3, "master_map_edit", {"set": [{"capability": "db-service",
                                                       "path": "../proj/ground/policy.json"}]}),
                  call(4, "master_map_edit", {"set": [{"capability": "db-service",
                                                       "path": "/etc/passwd"}]}),
                  call(5, "master_merge", {"slug": "../../x"}),
                  call(6, "master_read", {"capability": "../ground"}))
        for reply in out[2:]:
            self.assertTrue(reply["result"]["isError"], reply)

    def test_map_edit_takes_absolute_and_project_relative_paths(self):
        """Слабая модель пишет пути абсолютными или от корня проекта: отказ по форме пути
        уводил её править мастер в обход forge (KIDPPRB-10815)."""
        want = "db-service/db-service.md"
        for form in (str(self.spec / want), f"../{self.spec.name}/{want}"):
            with self.subTest(form=form):
                out = rpc(self.root, INIT, call(2, "master_research"),
                          call(3, "master_map_edit", {"set": [{"capability": "inbound-adapter",
                                                               "path": form}]}))
                self.assertFalse(out[2]["result"]["isError"], self.text(out[2]))
                m = json.loads((self.root / "ground" / "spec-map.json").read_text("utf-8"))
                self.assertEqual(m["capabilities"]["inbound-adapter"]["spec"], want)

    def test_read_returns_master_text(self):
        out = rpc(self.root, INIT, call(2, "master_research"),
                  call(3, "master_read", {"capability": "db-service"}))
        self.assertIn("## 1. Общее", self.text(out[2]))

    def test_edit_prose_in_place_with_exact_approval(self):
        target = self.spec / "db-service/db-service.md"
        original = ("# Сервис\n\n## Сроки\r\nСрок хранения — 30 дней.\r\n"
                    "По договору.\r\n\r\n## Контакты\nДежурный").encode()
        target.write_bytes(original)
        edit = {"capability": "db-service", "before": "30 дней.\nПо договору.",
                "after": "90 дней.\nПо договору."}
        def run(args):
            return self.text(rpc(self.root, call(1, "master_edit", args))[0])

        rpc(self.root, call(1, "master_research"))
        self.assertIn("[exit 3]", run(edit))
        rpc(self.root, call(1, "master_map_confirm"))
        preview = rpc(self.root, call(1, "master_edit", edit))[0]
        plan_id = self._plan_id(preview)
        self.assertIn("-Срок хранения — 30 дней.", self.text(preview))
        self.assertIn("+Срок хранения — 90 дней.", self.text(preview))
        apply = dict(edit, dry_run=False, plan_id=plan_id)
        self._approve(plan_id)  # approval for a merge does not approve an edit
        self.assertIn("approval-required", run(apply))
        self.assertEqual(target.read_bytes(), original)
        self._approve(plan_id, "edit-plan")
        self.assertIn("stale-plan", run(dict(apply, after="60 дней.")))
        target.write_bytes(original + b"!")
        self.assertIn("stale-plan", run(apply))
        self.assertEqual(target.read_bytes(), original + b"!")
        target.write_bytes(original)
        self.assertIn("[exit 0]", run(apply))
        self.assertIn("stale-plan", run(apply))
        self.assertEqual(target.read_bytes(), original.replace(b"30", b"90"))
        self.assertTrue((self.root / "docs/feature-pipeline/NPF-42/sdd.md").is_file())

    def test_edit_refuses_ambiguous_missing_and_out_of_map_targets(self):
        target = self.spec / "db-service/db-service.md"
        target.write_text(PROSE + "aaa", encoding="utf-8")
        rpc(self.root, call(1, "master_research"), call(2, "master_map_confirm"))
        edit = {"capability": "db-service", "after": "замена"}
        for before in ("aa", "нет такого текста", ""):
            reply = rpc(self.root, call(1, "master_edit", dict(edit, before=before)))[0]
            self.assertNotIn("plan_id=", self.text(reply))
        outside = self.root / "other.md"
        target.rename(outside)
        target.symlink_to(outside)
        reply = rpc(self.root, call(1, "master_edit", dict(edit, before="Текст.")))[0]
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(outside.read_text("utf-8"), PROSE + "aaa")

    def test_unknown_tool_and_method(self):
        out = rpc(self.root, INIT, call(2, "write_file", {"path": "x"}),
                  {"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
        self.assertEqual(out[1]["error"]["code"], -32602)
        self.assertEqual(out[2]["error"]["code"], -32601)

    def test_stdin_not_consumed_by_engine(self):
        """Следующий запрос в том же потоке обязан дойти."""
        out = rpc(self.root, INIT, call(2, "master_research"), call(3, "master_map_confirm"),
                  call(4, "master_merge", {"slug": "NPF-42", "capability": "db-service",
                                           "dry_run": False, "ensure_sections": True,
                                           "no_archive": True}),
                  {"jsonrpc": "2.0", "id": 5, "method": "ping"})
        self.assertEqual([r["id"] for r in out], [1, 2, 3, 4, 5])

    def test_apply_requires_approval_and_refuses_changed_inputs(self):
        args = {"slug": "NPF-42", "capability": "inbound-adapter",
                "ensure_sections": True, "no_archive": True}
        preview = rpc(self.root, INIT, call(2, "master_research"), call(3, "master_map_confirm"),
                      call(4, "master_merge", args))[-1]
        plan_id = self._plan_id(preview)
        apply = dict(args, dry_run=False, plan_id=plan_id)
        target = self.spec / "inbound-adapter/inbound-adapter.md"
        self.assertIn("approval-required", self.text(rpc(self.root, INIT, call(2, "master_merge", apply))[-1]))
        self._approve(plan_id)
        sdd = self.root / "docs/feature-pipeline/NPF-42/sdd.md"
        for changed, original in ((sdd, SDD), (target, PROSE)):
            with self.subTest(path=changed.name):
                changed.write_text(original + "\nПравка после предпросмотра.\n", encoding="utf-8")
                before = target.read_bytes()
                out = rpc(self.root, INIT, call(2, "master_merge", apply))[-1]
                self.assertIn("stale-plan", self.text(out))
                self.assertEqual(target.read_bytes(), before)
                changed.write_text(original, encoding="utf-8")
        out = rpc(self.root, INIT, call(2, "master_merge", apply))[-1]
        self.assertIn("[exit 0]", self.text(out))
        merged = target.read_bytes()
        rpc(self.root, INIT, call(2, "master_merge", apply))
        self.assertEqual(target.read_bytes(), merged)


if __name__ == "__main__":
    unittest.main()
