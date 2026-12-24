from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import context_metrics as metrics

HOOKS = Path(__file__).resolve().parent
SECRET = "PRIVATE TEXT MUST STAY IN TRANSCRIPT"


def timestamp(second):
    return f"2026-11-28T12:00:{second:02d}Z"


def request(sec, tokens, *calls):
    return {"uuid": f"req{sec}", "timestamp": timestamp(sec), "type": "assistant",
            "usageMetadata": {"promptTokenCount": tokens}, "contextWindowSize": 1000,
            "model": "glm-test", "message": {"parts": [{"functionCall": call} for call in calls]}}


def call(tool, **args):
    return {"id": tool, "name": tool, "args": args}


def response(sec, name, **data):
    return {"uuid": f"resp{sec}", "timestamp": timestamp(sec), "type": "tool_result",
            "message": {"parts": [{"functionResponse": {"name": name, "id": name, "response": data}}]}}


class ContextMetrics(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / ".git").mkdir()
        self.source = self.root / "chat.jsonl"
        self.source.touch()
        self.manifest = self.root / "ground/statements/forgefix/BUG-1/manifest.json"
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_text(json.dumps({
            "started_at": timestamp(10), "steps": [
                {"id": "fix-intake", "status": "completed", "completed_at": timestamp(20)},
                {"id": "fix-diag", "status": "pending", "depends_on": ["fix-intake"]}]}), encoding="utf-8")
        self.data = {"cwd": str(self.root), "hook_event_name": "Stop", "session_id": "x",
                     "timestamp": timestamp(30), "transcript_path": str(self.source),
                     "input_tokens": 300, "context_limit": 1000}

    def append(self, *records, source=None):
        with (source or self.source).open("a", encoding="utf-8") as f:
            for row in records:
                f.write(json.dumps(row) + "\n")

    def hook(self, data):
        result = subprocess.run([sys.executable, "-B", str(HOOKS / "context_metrics.py")],
                                input=json.dumps(data), capture_output=True, text=True, check=True)
        self.assertEqual((result.stdout, result.stderr), ("", ""))

    def cli(self, action):
        return subprocess.check_output([sys.executable, "-B", str(HOOKS / "context_metrics.py"),
                                        action, "--project", str(self.root)], text=True)

    def test_startup_partial_reads_compression_and_separate_windows(self):
        read = call("read_file", file_path="/proj/.gigacode/skills/forgefix/SKILL.md", offset=0, limit=12)
        self.append(request(1, 150, call("skill", skill="router")), response(2, "skill", output="роутер"),
                    request(3, 200, read), response(4, "read_file", output=SECRET),
                    request(5, 360), request(12, 500, read), response(13, "read_file", output=SECRET),
                    request(21, 880), {"type": "system", "subtype": "chat_compression",
                    "timestamp": timestamp(22), "systemPayload": {"compressedHistory": SECRET,
                    "info": {"originalTokenCount": 880, "newTokenCount": 290, "newTokenCountIsEstimated": True}}})
        self.hook(self.data)
        subpath = self.root / "agent.jsonl"
        sub_request = request(24, 990)
        sub_request["usageMetadata"].update(candidatesTokenCount=17, cachedContentTokenCount=120)
        self.append(sub_request, source=subpath)
        sub = dict(self.data, hook_event_name="SubagentStop", agent_id="worker", agent_transcript_path=str(subpath))
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.hook, [self.data, sub, sub, self.data]))
        report = json.loads(self.cli("report"))
        group = report["branches"]["fix"]
        usage = next(iter(report["token_usage_by_run"].values()))
        sub_usage = usage["fix-diag"]["subagent"]
        self.assertEqual(sub_usage["requests"], 1)
        self.assertEqual(sub_usage["tokens"],
                         {"input_tokens": 990, "candidate_tokens": 17, "cached_input_tokens": 120})
        self.assertEqual(group["first_input_tokens_median"], 150)
        self.assertEqual(group["entry_input_tokens_median"], 360)
        self.assertEqual(group["runs"], 1)
        self.assertEqual(group["peak_context_pct"]["main"]["fix-intake"], 50)
        self.assertEqual(group["peak_context_pct"]["main"]["fix-diag"], 88)
        self.assertEqual(group["peak_context_pct"]["subagent"]["fix-diag"], 99)
        self.assertEqual(group["peak_input_tokens"]["main"]["fix-diag"], 880)
        self.assertEqual(group["main_compression_share"], 1)
        self.assertEqual(group["compression_events_by_phase"], {"main": {"fix-diag": 1}})
        self.assertEqual(group["brief_bytes"]["router/SKILL.md"], len("роутер".encode()))
        self.assertEqual(group["repeated_brief_bytes"]["forgefix/SKILL.md"], len(SECRET))
        log = self.cli("events")
        self.assertNotIn(SECRET, log)
        self.assertNotIn(SECRET.encode(), metrics.database(self.root).read_bytes())
        rows = [json.loads(l) for l in log.splitlines()]
        self.assertEqual(sum(r["role"] == "subagent" for r in rows), 1)
        self.assertEqual(sum(r["kind"] == "stop" for r in rows), 1)
        self.assertTrue(next(r for r in rows if r["kind"] == "compression")["after_estimated"])

    def test_cursor_partial_and_replaced_file_error_and_missing_usage(self):
        self.append(request(11, 100, call("read_file", file_path="skills/forgefix/SKILL.md")))
        incomplete = json.dumps(response(12, "read_file", output=SECRET)).encode()
        with self.source.open("ab") as f:
            f.write(incomplete[:40])
        self.hook(self.data)
        with self.source.open("ab") as f:
            f.write(incomplete[40:] + b"\n")
            f.write(b"bad line\n")
        self.hook(self.data)
        before = list(metrics.events(self.root))
        self.assertEqual(sum(r["kind"] == "read" for r in before), 1)
        self.assertEqual(sum(r["kind"] == "skipped_record" for r in before), 1)
        new = self.root / "replacement"
        self.append(request(11, 100, call("read_file", file_path="skills/forgefix/SKILL.md")),
                    response(12, "read_file", output=SECRET), request(20, None, call("skill", name="forgefix")),
                    response(21, "skill", error=SECRET), source=new)
        os.replace(new, self.source)
        self.hook(self.data)
        rows = list(metrics.events(self.root))
        self.assertEqual(sum(r["kind"] == "read" for r in rows), 1)
        self.assertEqual([100, None], [r["input_tokens"] for r in rows if r["kind"] == "request"])

    def test_stop_fallback_and_ambiguous_run(self):
        self.source.unlink()
        self.hook(self.data)
        group = json.loads(self.cli("report"))["branches"]["fix"]
        self.assertIsNone(group["main_compression_share"])
        self.assertIsNone(group["entry_input_tokens_median"])
        self.assertEqual(group["peak_context_pct"]["main"]["fix-diag"], 30)
        second = self.root / "ground/statements/forgefix/BUG-2/manifest.json"
        second.parent.mkdir()
        second.write_bytes(self.manifest.read_bytes())
        self.hook(dict(self.data, timestamp=timestamp(31)))
        self.assertEqual(json.loads(self.cli("report"))["unattributed_events"]["stop"], 1)

    def test_oversized_partial_does_not_hide_next_record(self):
        self.source.write_bytes(b"x" * 280)
        with patch.object(metrics, "MAX_LINE", 100):
            metrics.collect(self.data)
            self.assertFalse(any(r["kind"] == "skipped_record" for r in metrics.events(self.root)))
            with self.source.open("ab") as f:
                f.write(b'\n{"uuid":"u","type":"user"}\n')
            metrics.collect(self.data)
        kinds = [r["kind"] for r in metrics.events(self.root)]
        self.assertEqual(kinds.count("skipped_record"), 1)
        self.assertIn("turn_start", kinds)

    def test_reads_completed_run_from_archive_and_reports_tokens_without_window(self):
        archived = self.root / "ground/archive/forgefix/BUG-1"
        archived.parent.mkdir(parents=True)
        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        manifest["steps"][1].update(status="completed", completed_at=timestamp(28))
        manifest["last_update"] = timestamp(28)
        self.manifest.write_text(json.dumps(manifest), encoding="utf-8")
        self.manifest.parent.rename(archived)
        record = request(25, 742)
        del record["contextWindowSize"]
        self.append(record)
        sub = dict(self.data, hook_event_name="SubagentStop", agent_id="worker",
                   agent_transcript_path=str(self.source))
        self.hook(sub)
        report = json.loads(self.cli("report"))["branches"]["fix"]
        self.assertEqual(report["peak_input_tokens"], {"subagent": {"fix-diag": 742}})
        self.assertEqual(report["peak_context_pct"], {})

    def test_wired_on_both_stop_events_only(self):
        cfg = json.loads((HOOKS / "settings.hooks.json").read_text(encoding="utf-8"))["hooks"]
        wired = [event for event, groups in cfg.items() for g in groups for h in g["hooks"]
                 if h["name"] == "context-metrics" and h["command"].endswith("/context_metrics.py")]
        self.assertCountEqual(wired, ["Stop", "SubagentStop"])


if __name__ == "__main__":
    unittest.main()
