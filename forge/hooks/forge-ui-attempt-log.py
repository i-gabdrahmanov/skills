#!/usr/bin/env python3
"""PostToolUse: retain explicit failed agent tool responses in installed forge-ui only."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import uuid

import forge_ui_log as LOG
from _project import feature_docs_dir
import risk_ladder as R
import _shell_targets as ST


def _scope(root, args, cwd=None):
    explicit = {args[key] for key in ("track", "feature", "task") if isinstance(args.get(key), str)}
    if explicit:
        return (next(iter(explicit)), "developer") if len(explicit) == 1 else (None, "system")
    scopes = set()
    for tokens in ST._segments(str(args.get("command") or "")):
        for index, token in enumerate(tokens[:-1]):
            if token == "--feature":
                scopes.add((tokens[index + 1], "developer"))
            if token == "--story-dir":
                scopes.add((Path(tokens[index + 1]).name, "analyst"))
    if scopes:
        return next(iter(scopes)) if len(scopes) == 1 else (None, "system")
    # A document path is explicit; never infer the newest task from shared workspace state.
    for key in ("file_path", "path", "absolute_path", "filePath"):
        raw = args.get(key)
        if not isinstance(raw, str):
            continue
        path = Path(raw)
        path = path if path.is_absolute() else Path(cwd or root) / path
        try:
            parts = path.resolve().relative_to(feature_docs_dir(root).resolve()).parts
        except ValueError:
            continue
        if len(parts) > 1:
            return parts[0], "developer" if parts[1] == "ui-spec.md" else "analyst"
    return None, "system"


def handle(root, data):
    if not (root / ".gigacode/extensions/forge-ui").is_dir():
        return
    tool = str(data.get("tool_name") or "")
    # The engine has a richer, paired lifecycle log already.
    if "forge_ui_" in tool:
        return
    args = data.get("tool_input")
    args = args if isinstance(args, dict) else {}
    response = data.get("tool_response", data.get("tool_result"))
    if isinstance(response, str) and len(response) <= 65536:
        try:
            response = json.loads(response)
        except ValueError:
            pass
    response = response if isinstance(response, dict) else {}
    normalized = dict(response)
    for key in ("exit_code", "exitCode", "returncode"):
        if isinstance(response.get(key), int):
            normalized["exitCode"] = response[key]
    if data.get("error"):
        normalized["error"] = data["error"] if isinstance(data["error"], str) else "tool execution error"
    if response.get("is_error") is True or response.get("error") is True or isinstance(response.get("error"), dict):
        normalized["isError"] = True
    outcome, counts, diagnostics = LOG._result_info(normalized)
    if outcome not in LOG._FAILURES:
        return
    if isinstance(response.get("error"), dict):
        detail = response["error"].get("message")
        if isinstance(detail, str):
            diagnostics.append(detail)
    if not diagnostics and isinstance(response.get("stderr"), str) and response["stderr"].strip():
        diagnostics.append(response["stderr"].strip().split("\n", 1)[0][:400])
    task, role = _scope(root, args, data.get("cwd"))
    attempt = json.dumps([tool, args], sort_keys=True, default=lambda _: "[non-json]")
    LOG.record(root, "agent-tool", "finished", operation=tool, task=task, role=role,
               call_id=str(data.get("tool_use_id") or uuid.uuid4().hex),
               attempt_key=hashlib.sha256(attempt.encode("utf-8")).hexdigest(), outcome=outcome,
               argument_keys=args.keys(), counts=counts, diagnostics=diagnostics)


def main():
    try:
        data = json.loads(sys.stdin.read() or "{}")
        if isinstance(data, dict):
            handle(Path(R.project_root(str(data.get("cwd") or ""))), data)
    except Exception:
        pass  # diagnostic hook cannot block or modify an agent operation
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
