#!/usr/bin/env python3
"""test_forge_ui_mcp.py — MCP-сервер forge-ui (hooks/forge_ui_mcp.py) поверх stdio.

Пинит: рукопожатие и ТОЧНЫЙ инвентарь инструментов (аналог QG-S1 спеки — лишний или
пропавший инструмент виден сразу); вызов инструментов по JSON-RPC; неверные аргументы —
isError, а не падение; выход за корень репо — отказ; коды -32602/-32601; stdin сервера не
съедается движком (несколько запросов подряд получают ответы).
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOKS = Path(__file__).resolve().parent
SERVER = HOOKS / "forge_ui_mcp.py"

EXPECTED_TOOLS = ["forge_ui_build_state", "forge_ui_build_state_set", "forge_ui_capabilities", "forge_ui_code_compare", "forge_ui_color_tokens", "forge_ui_directive", "forge_ui_ds_details",
                  "forge_ui_ds_inventory", "forge_ui_ds_lookup", "forge_ui_ds_requirements", "forge_ui_e2e_plan", "forge_ui_e2e_run", "forge_ui_frame_baseline", "forge_ui_frame_states",
                  "forge_ui_init", "forge_ui_map_append", "forge_ui_map_lookup", "forge_ui_normalize", "forge_ui_outline",
                  "forge_ui_pixso_pull", "forge_ui_plan_contract", "forge_ui_plan_write", "forge_ui_propose_sources", "forge_ui_render_reference", "forge_ui_resolve_candidates",
                  "forge_ui_resolve_finalize", "forge_ui_resolve_query", "forge_ui_resolve_report", "forge_ui_run", "forge_ui_screenshot", "forge_ui_section",
                  "forge_ui_source_nodes", "forge_ui_spec", "forge_ui_status", "forge_ui_svg_assets", "forge_ui_track_manifest", "forge_ui_verify_compare", "forge_ui_verify_decide", "forge_ui_verify_report",
                  "forge_ui_verify_state", "forge_ui_verify_state_record", "forge_ui_visual_diff", "forge_ui_visual_review"]


def _session(root: Path, messages: list) -> list:
    data = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages)
    r = subprocess.run([sys.executable, "-X", "utf8", str(SERVER), "--project-root", str(root)],
                       input=data, capture_output=True, text=True, encoding="utf-8", timeout=60)
    return [json.loads(line) for line in r.stdout.splitlines() if line.strip()]


def _call(i: int, name: str, args: dict) -> dict:
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call",
            "params": {"name": name, "arguments": args}}


class ForgeUIMcp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_handshake_and_inventory(self):
        out = _session(self.root, [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ])
        self.assertEqual(len(out), 2, "на уведомление ответа нет")
        self.assertEqual(out[0]["result"]["serverInfo"]["name"], "forge-ui")
        names = sorted(t["name"] for t in out[1]["result"]["tools"])
        self.assertEqual(names, EXPECTED_TOOLS)
        self.assertNotIn("forge_ui_plan_sign", names, "подпись плана — согласие человека, не инструмент")

    def test_status_and_init_flow(self):
        (self.root / "package.json").write_text(json.dumps({"dependencies": {"react": "18"}}),
                                                encoding="utf-8")
        out = _session(self.root, [
            _call(1, "forge_ui_status", {}),
            _call(2, "forge_ui_init", {}),
            _call(3, "forge_ui_init", {"answers": {
                "framework": "react", "language": "ts", "styling": "less",
                "outputDir": "src/modules", "buildCommand": "npm run build",
                "librarySource": "storybook-mcp", "storybookMcp": "sb"}}),
            _call(4, "forge_ui_status", {}),
        ])
        self.assertEqual(len(out), 4, "все запросы получили ответ — stdin не съеден")
        st1 = json.loads(out[0]["result"]["content"][0]["text"])
        self.assertFalse(st1["initialized"])
        detect = json.loads(out[1]["result"]["content"][0]["text"])
        self.assertEqual(detect["suggestions"]["framework"][0]["value"], "react")
        written = json.loads(out[2]["result"]["content"][0]["text"])
        self.assertTrue(written["ok"], written)
        st2 = json.loads(out[3]["result"]["content"][0]["text"])
        self.assertTrue(st2["initialized"], st2)

    def test_bad_args_and_escape_are_errors_not_crashes(self):
        out = _session(self.root, [
            _call(1, "forge_ui_status", {"bogus": True}),
            _call(2, "forge_ui_spec", {"paths": ["../../etc/passwd"]}),
            _call(3, "forge_ui_spec", {"paths": ["/etc/passwd"]}),
            _call(4, "forge_ui_nope", {}),
            {"jsonrpc": "2.0", "id": 5, "method": "resources/list"},
            _call(6, "forge_ui_status", {}),
        ])
        self.assertTrue(out[0]["result"]["isError"])
        self.assertTrue(out[1]["result"]["isError"])
        self.assertTrue(out[2]["result"]["isError"])
        self.assertEqual(out[3]["error"]["code"], -32602)
        self.assertEqual(out[4]["error"]["code"], -32601)
        self.assertFalse(out[5]["result"]["isError"], "сервер жив после ошибок")


class RequestDiagnostics(unittest.TestCase):
    def test_response_identifies_server_root_and_received_optional_arguments(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('forge_ui_server_test', SERVER)
        server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(server)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            response = server.handle(root, _call(1, 'forge_ui_track_manifest', {'track': 'test-task'}))
            self.assertFalse(response['result']['isError'])
            content = json.loads(response['result']['content'][0]['text'])
            self.assertEqual(content['requestDiagnostics'], {'server': 'forge-ui', 'projectRoot': str(root.resolve()),
                                                           'manifestSchema': 1, 'receivedArguments': ['track']})
            failed = server.handle(root, _call(2, 'forge_ui_pixso_pull', {'track': 'test-task'}))
            self.assertTrue(failed['result']['isError'])
            self.assertIn('receivedArguments', failed['result']['content'][1]['text'])
            self.assertNotIn('rasterPath', failed['result']['content'][1]['text'])


if __name__ == "__main__":
    unittest.main()
