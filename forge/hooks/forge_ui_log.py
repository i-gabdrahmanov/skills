"""Local operational diagnostics for forge-ui; never pipeline evidence or telemetry."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import traceback
import uuid

from _project import exclusive_lock

MAX_BYTES = 5 * 1024 * 1024
BACKUPS = 3
_warned = False
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")
_STATUSES = {"ok", "error", "blocked", "failed", "needs_input", "completed", "clean",
             "skipped", "new", "unchanged", "overwrite", "revision", "incomplete",
             "malformed", "not_found", "warning", "defects-remaining", "never-run"}
_FAILURES = {"error", "failed", "blocked", "needs_input", "incomplete", "malformed",
             "not_found", "warning", "defects-remaining", "skipped"}
_TASK_DIR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
_STATUS_ALIASES = {"fail": "failed", "hard-gate-fail": "failed", "defects": "defects-remaining",
                   "degraded": "warning", "not-found": "not_found", "needs-input": "needs_input"}


def log_path(root: Path, task=None, role="developer", failures=False) -> Path:
    if task is None:
        folder = "_project"
    elif isinstance(task, str) and _TASK_DIR.fullmatch(task):
        folder = task
    else:
        folder = "_unresolved-" + hashlib.sha256(str(task).encode("utf-8")).hexdigest()[:16]
    if role not in ("analyst", "developer", "system"):
        role = "system"
    return Path(root) / ".forge-ui/logs" / folder / role / ("failures.jsonl" if failures else "events.jsonl")


def _role(component, role):
    return role if role in ("analyst", "developer", "system") else {
        "analysis": "analyst", "engine": "developer", "mcp": "system"}.get(component, "system")


_SENSITIVE = re.compile(r"(?i)(?:password|passwd|token|secret|api[_-]?key|authorization|cookie)")


def _clean_fields(value):
    if isinstance(value, dict):
        return {k: _clean_fields(v) for k, v in value.items() if not _SENSITIVE.search(str(k))}
    if isinstance(value, list):
        return [_clean_fields(v) for v in value]
    return value


def _message(value):
    """Bounded diagnostic excerpt, not a dump of tool results, code or source exports."""
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    text = str(_clean_fields(value))
    if re.search(r"pixTreeDslNodes|pixComponentTreeDslNodes|converterVersion|dslVersion|<svg", text):
        return "[structured source content omitted]"
    # Only structured fields have a reliable end. An unquoted secret may include
    # whitespace, an authentication scheme, a URL or even a line break.
    if _SENSITIVE.search(text) or re.search(r"(?i)\b(?:basic|bearer)\s", text):
        return "[REDACTED]"
    text = re.sub(r"(?i)\b(?:https?|wss?)://\S+", "[URL]", text)
    text = re.sub(r"[A-Za-z0-9_+/=-]{24,}", "[REDACTED]", text)
    text = re.sub(r"\{[^\n]{80,}\}", "[payload omitted]", text)
    return text[:1200]


def _append(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(path.with_suffix(".lock")):
        if path.exists() and path.stat().st_size + len(payload.encode("utf-8")) > MAX_BYTES:
            path.with_name(path.name + "." + str(BACKUPS)).unlink(missing_ok=True)
            for index in range(BACKUPS - 1, 0, -1):
                source = path.with_name(path.name + "." + str(index))
                if source.exists():
                    source.replace(path.with_name(path.name + "." + str(index + 1)))
            path.replace(path.with_name(path.name + ".1"))
        with path.open("a", encoding="utf-8") as stream:
            stream.write(payload)


def _identifier(value):
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else None


def record(root: Path, component: str, event: str, *, operation=None, task=None, frame=None,
           call_id=None, outcome=None, duration_ms=None, argument_keys=None, counts=None,
           error=None, reason=None, role=None, attempt_key=None, diagnostics=None):
    """Allowlisted metadata only. Logging failure must not alter tool/guard behavior."""
    global _warned
    try:
        role = _role(component, role)
        row = {"schemaVersion": 2, "ts": datetime.now(timezone.utc).isoformat(), "eventId": uuid.uuid4().hex,
               "pid": os.getpid(), "component": component, "event": event, "role": role}
        for key, value in (("operation", operation), ("task", task), ("frame", frame),
                           ("callId", call_id), ("outcome", outcome), ("attemptKey", attempt_key)):
            safe = _identifier(value)
            if safe is not None:
                row[key] = safe
        if isinstance(duration_ms, (int, float)):
            row["durationMs"] = round(max(0, duration_ms), 2)
        if argument_keys is not None:
            row["argumentKeys"] = sorted(k for k in argument_keys if _identifier(k))[:80]
        if isinstance(counts, dict):
            row["counts"] = {k: v for k, v in counts.items() if _identifier(k) and isinstance(v, int)}
        if error is not None:
            row["errorType"] = type(error).__name__
            row["errorSha256"] = hashlib.sha256(str(error).encode("utf-8")).hexdigest()
            row["message"] = _message(error)
            # No source lines or locals.
            row["stack"] = [{"file": Path(f.filename).name, "line": f.lineno, "function": f.name}
                            for f in traceback.extract_tb(error.__traceback__)[-8:]]
        if reason is not None:
            row["reasonSha256"] = hashlib.sha256(str(reason).encode("utf-8")).hexdigest()
            row["message"] = _message(reason)
        if diagnostics:
            row["diagnostics"] = [_message(item) for item in diagnostics[:5]]
        unsuccessful = outcome in _FAILURES or error is not None or event in ("denied", "rejected", "interrupted")
        row["severity"] = "error" if outcome in ("error", "failed", "malformed") or error else (
            "warning" if unsuccessful else "info")
        row["unsuccessful"] = unsuccessful
        base = Path(root) / ".forge-ui/logs"
        base.mkdir(parents=True, exist_ok=True)
        ignore = base / ".gitignore"
        if not ignore.exists():
            ignore.write_text("*\n!.gitignore\n", encoding="utf-8")
        payload = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        # Failure retention is independent: successes cannot evict failure history.
        if unsuccessful:
            _append(log_path(root, task, role, failures=True), payload)
        _append(log_path(root, task, role), payload)
    except Exception:  # diagnostics are best effort; never turn DENY into allow or corrupt MCP stdout
        if not _warned:
            _warned = True
            print("[forge-ui] Не удалось записать локальный диагностический журнал .forge-ui/logs/.",
                  file=sys.stderr)


def _result_info(result):
    counts, diagnostics, outcomes = {}, [], []
    if not isinstance(result, dict):
        return "ok", counts, diagnostics
    for key in ("status", "outcome", "mode"):
        value = result.get(key)
        if isinstance(value, str):
            status = value.split(":", 1)[0]
            status = _STATUS_ALIASES.get(status, status)
            if status in _STATUSES:
                outcomes.append(status)
                if ":" in value or status != value:
                    diagnostics.append(value)
    if result.get("blocked"):
        outcomes.append("blocked")
        if isinstance(result["blocked"], str):
            diagnostics.append(result["blocked"])
    if result.get("ok") is False or result.get("success") is False or result.get("isError") is True:
        outcomes.append("failed")
    if result.get("pass") is False or result.get("passed") is False:
        outcomes.append("failed")
    for key in ("exitCode", "returncode"):
        if isinstance(result.get(key), int) and not isinstance(result[key], bool) and result[key] != 0:
            outcomes.append("failed")
            counts["exitCode"] = result[key]
    if result.get("filesComplete") is False:
        outcomes.append("incomplete")
    if result.get("initialized") is False or result.get("ready") is False or result.get("needsInput"):
        outcomes.append("needs_input")
    if result.get("clean") is False:
        outcomes.append("defects-remaining")
    if result.get("hit") is False or result.get("match") is False:
        outcomes.append("not_found")
    for key in ("warnings", "problems", "defects", "missing", "frames", "errors", "faults"):
        value = result.get(key)
        if isinstance(value, (list, dict)):
            counts[key] = len(value)
        elif isinstance(value, int) and not isinstance(value, bool):
            counts[key] = value
        if key == "missing" and counts.get(key, 0) > 0:
            outcomes.append("incomplete")
        if counts.get(key, 0) > 0 and key in ("errors", "faults", "problems", "warnings"):
            outcomes.append("failed" if key in ("errors", "faults", "problems") else "warning")
            if isinstance(value, list):
                for item in value[:3]:
                    if isinstance(item, str):
                        diagnostics.append(item)
                    elif isinstance(item, dict):
                        for field in ("code", "message", "reason"):
                            if isinstance(item.get(field), str):
                                diagnostics.append(item[field])
    frames = result.get("frames")
    for frame in frames if isinstance(frames, list) else ():
        if not isinstance(frame, dict) or not isinstance(frame.get("warnings"), list) or not frame["warnings"]:
            continue
        counts["warnings"] = counts.get("warnings", 0) + len(frame["warnings"])
        outcomes.append("warning")
        name = frame.get("frame") or frame.get("name") or "frame"
        diagnostics.append(f"{name}: {frame['warnings'][0]}")
    for key in ("error", "reason"):
        if isinstance(result.get(key), str):
            diagnostics.append(result[key])
            if key == "error" and result[key]:
                outcomes.append("failed")
    # A parent success cannot hide an explicit failed gate/run/result.
    for key in ("result", "gate", "run", "hardGate"):
        nested = result.get(key)
        if isinstance(nested, dict) and nested is not result:
            if nested.get("pass") is False or nested.get("ok") is False or nested.get("passed") is False:
                outcomes.append("failed")
                if isinstance(nested.get("reason"), str):
                    diagnostics.append(nested["reason"])
            for field in ("status", "outcome"):
                value = nested.get(field)
                if isinstance(value, str):
                    status = value.split(":", 1)[0]
                    status = _STATUS_ALIASES.get(status, status)
                    if status in _FAILURES:
                        outcomes.append(status)
                        if ":" in value:
                            diagnostics.append(value)
    for key in ("counts", "summary"):
        nested = result.get(key)
        if isinstance(nested, dict) and isinstance(nested.get("blocking"), int) and nested["blocking"] > 0:
            counts["blocking"] = nested["blocking"]
            outcomes.append("defects-remaining")
    priority = ("error", "malformed", "failed", "blocked", "incomplete", "needs_input",
                "defects-remaining", "not_found", "warning", "skipped")
    outcome = next((status for status in priority if status in outcomes), outcomes[0] if outcomes else "ok")
    return outcome, counts, diagnostics


def invoke(root: Path, component: str, operation: str, args, function, *, role=None):
    args = args if isinstance(args, dict) else {}
    task = args.get("track") or args.get("feature") or args.get("task")
    if task is None and isinstance(args.get("directive"), str):
        match = re.search(r"(?:^|\s)track=([A-Za-z0-9_.-]+)(?:\s|$)", args["directive"])
        task = match.group(1) if match else None
    try:
        attempt = json.dumps([component, operation, args], sort_keys=True, default=lambda _: "[non-json]")
    except (TypeError, ValueError):
        attempt = component + ":" + operation
    context = {"operation": operation, "task": task, "role": _role(component, role),
               "frame": args.get("frame"), "call_id": uuid.uuid4().hex,
               "attempt_key": hashlib.sha256(attempt.encode("utf-8")).hexdigest()}
    record(root, component, "started", argument_keys=args.keys(), **context)
    started = time.perf_counter()
    try:
        result = function()
    except BaseException as error:
        record(root, component, "interrupted" if isinstance(error, (KeyboardInterrupt, SystemExit)) else "finished",
               outcome="error", error=error,
               duration_ms=(time.perf_counter() - started) * 1000, **context)
        raise
    outcome, counts, diagnostics = _result_info(result)
    record(root, component, "finished", outcome=outcome, counts=counts, diagnostics=diagnostics,
           duration_ms=(time.perf_counter() - started) * 1000, **context)
    return result


def project_for(path: Path) -> Path:
    """Resolve a standalone analytics invocation; callers may pass --project explicitly."""
    path = Path(path).resolve()
    for parent in (path, *path.parents):
        if (parent / ".git").exists() or (parent / ".gigacode").is_dir():
            return parent
    return path
