#!/usr/bin/env python3
"""Forge context metrics. Hook on stdin, or 'report' / 'events' for local analysis."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import sys
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from statistics import median

from _branches import BRANCHES
from _project import find_project_root, ground_dir, iter_runs, skills_dir, state_archive_dir

MODES = {skill: branch["mode"] for skill, branch in BRANCHES.items()}
MODES["feature-pipeline"] = "full"
READ = {"read_file", "Read", "ReadFile"}
MAX_LINE = 16 * 1024 * 1024


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def number(value):
    return value if type(value) in (float, int) and math.isfinite(value) and value >= 0 else None


def instant(value):
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                return dt.timestamp()
        except (ValueError, OverflowError):
            pass
    return None


def database(root):
    return ground_dir(root) / "context-metrics" / "metrics.sqlite3"


def catalog():
    # Only labels from the delivered distribution may enter the metrics.
    base = skills_dir()
    names = set()
    for skill in base.iterdir():
        if (skill / "SKILL.md").is_file():
            names.add(skill.name + "/SKILL.md")
            names.update(p.relative_to(base).as_posix() for p in (skill / "references").rglob("*.md"))
    return names


@lru_cache(maxsize=1)
def cached_encoder():
    # tiktoken's default loader fetches missing vocabularies over HTTP. Only use
    # a verified local copy; cold/offline installs use the corpus estimate.
    cache = os.environ.get("TIKTOKEN_CACHE_DIR", os.environ.get("DATA_GYM_CACHE_DIR",
                           os.path.join(tempfile.gettempdir(), "data-gym-cache")))
    vocab = Path(cache) / "fb374d419588a4632f3f557e76b4b70aebbca790"
    try:
        if not cache or not vocab.is_file():
            return None
        expected = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"
        if hashlib.sha256(vocab.read_bytes()).hexdigest() != expected:
            return None
        import tiktoken
        return tiktoken.get_encoding("o200k_base")
    except (ImportError, OSError, ValueError):
        return None


def brief_call(call, known):
    args = call.get("args") or {}
    if not isinstance(args, dict):
        return None
    name = call.get("name")
    if name in READ:
        path = str(args.get("file_path") or args.get("path") or "").replace("\\", "/")
        _, sep, label = ("/" + path).rpartition("/skills/")
        if not sep:
            return None
    elif name == "skill":
        label = str(args.get("skill") or args.get("name")) + "/SKILL.md"
    else:
        return None
    if label in known:
        return {"brief": label, "offset": number(args.get("offset")) or 0,
                "limit": number(args.get("limit"))}
    return None


def observations(record, pending, known):
    """Extract only allowlisted fields. Pair calls and results across Stop boundaries."""
    kind = record.get("type")
    if kind == "user":
        yield {"kind": "turn_start"}
        return
    if kind == "system" and record.get("subtype") == "chat_compression":
        info = (record.get("systemPayload") or {}).get("info") or {}
        yield {"kind": "compression", "before": number(info.get("originalTokenCount")),
               "after": number(info.get("newTokenCount")),
               "after_estimated": info.get("newTokenCountIsEstimated")
               if isinstance(info.get("newTokenCountIsEstimated"), bool) else None}
        return
    if kind not in ("assistant", "tool_result"):
        return
    if kind == "assistant":
        usage = record.get("usageMetadata") or {}
        model = record.get("model")
        yield {"kind": "request", "input_tokens": number(usage.get("promptTokenCount")),
               "cached_input_tokens": number(usage.get("cachedContentTokenCount")),
               "candidate_tokens": number(usage.get("candidatesTokenCount")),
               "thought_tokens": number(usage.get("thoughtsTokenCount")),
               "reported_total_tokens": number(usage.get("totalTokenCount")),
               "context_limit": number(record.get("contextWindowSize")),
               "model": model if isinstance(model, str) and re.fullmatch(r"[\w./:-]{1,128}", model) else None}
    message = record.get("message") or {}
    for part in message.get("parts") or []:
        if not isinstance(part, dict):
            continue
        call = part.get("functionCall") or {}
        if kind == "assistant" and call.get("id"):
            brief = brief_call(call, known)
            if brief:
                pending[digest(str(call["id"]))] = brief
        response = part.get("functionResponse") or {}
        if kind != "tool_result" or not response.get("id"):
            continue
        brief = pending.pop(digest(str(response["id"])), None)
        payload = response.get("response") or {}
        text = payload.get("output")
        if brief and isinstance(text, str) and "error" not in payload:
            size = len(text.encode("utf-8"))
            encoder = cached_encoder()
            yield {"kind": "read", **brief, "chars": len(text), "utf8_bytes": size,
                   "estimated_tokens": len(encoder.encode_ordinary(text)) if encoder else round(size / 4.6),
                   "estimate_method": "o200k_base" if encoder else "utf8_bytes/4.6"}


def load_runs(root):
    """Manifest intervals for events in this batch. Never assign a whole batch to the last phase."""
    runs = []
    active = [(skill, feature, path, False)
              for _, skill, feature, path in iter_runs(root, include_paused=True)]
    archived = [(path.parent.parent.name, path.parent.name, path, True)
                for path in state_archive_dir(root).glob("*/*/manifest.json")]
    for skill, feature, path, archived_state in [*active, *archived]:
        if skill not in MODES:
            continue
        try:
            man = json.loads(path.read_text(encoding="utf-8"))
            start = instant(man.get("started_at"))
            steps = man["steps"]
            if start is None or not isinstance(steps, list):
                continue
            intervals = []
            finished = {step["id"]: instant(step.get("completed_at")) for step in steps
                        if step.get("status") in ("completed", "skipped")}
            for step in steps:
                end = instant(step.get("completed_at"))
                begin = instant(step.get("started_at"))
                if begin is None:
                    ends = [finished.get(dep) for dep in step.get("depends_on", [])]
                    if all(t is not None for t in ends):
                        begin = max([start, *ends])
                # If independent steps overlap we only know the phase when they agree.
                phase = re.sub(r"^(04-(?:build|test))-.+$", r"\1", step["id"])
                intervals.append((phase, step["id"], begin, end))
            closed = steps and all(s.get("status") in ("completed", "skipped") for s in steps)
            end = instant(man.get("last_update")) if closed or archived_state else None
            if archived_state and end is None:
                end = start
            marker = path.parent / "paused.json"
            if marker.exists():
                paused = json.loads(marker.read_text(encoding="utf-8"))
                end = instant(paused.get("paused_at")) or instant(man.get("last_update")) or start
            key = digest(f"{skill}/{feature}/{man.get('pipeline_id') or start}")
            runs.append((key, MODES[skill], start, end, intervals))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return runs


def location(runs, when):
    if when is None:
        return {}
    matches = [r for r in runs if r[2] <= when and (r[3] is None or when < r[3] + 1)]
    if len(matches) != 1:
        return {}
    key, mode, _, _, intervals = matches[0]
    active = [(phase, step) for phase, step, begin, end in intervals
              if begin is not None and begin <= when and (end is None or when < end)]
    phases = {phase for phase, _ in active}
    return {"run": key, "branch": mode, "phase": phases.pop() if len(phases) == 1 else None,
            "step": active[0][1] if len(active) == 1 else None}


def scan(source, checkpoint, known, emit):
    with open(source, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            return
        identity = [st.st_dev, st.st_ino]
        pos = checkpoint.get("pos", 0)
        if checkpoint.get("file") != identity or st.st_size < pos:
            pos = checkpoint["pos"] = 0
            checkpoint["pending"] = {}
        checkpoint["file"] = identity
        pending = checkpoint.setdefault("pending", {})
        f.seek(pos)
        while f.tell() < st.st_size:
            start = f.tell()
            line = f.readline(MAX_LINE + 1)
            oversized = len(line) > MAX_LINE
            while line and not line.endswith(b"\n") and len(line) == MAX_LINE + 1:
                line = f.readline(MAX_LINE + 1)
            if not line.endswith(b"\n"):
                break  # an in-flight write must be retried
            checkpoint["pos"] = f.tell()
            if oversized:
                emit("oversize-" + str(start), None, {"kind": "skipped_record"})
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError()
                uid = str(row.get("uuid") or f"{start}-{hashlib.sha256(line).hexdigest()}")
                for i, item in enumerate(observations(row, pending, known)):
                    emit(uid + "/" + str(i), instant(row.get("timestamp")), item)
            except (ValueError, AttributeError, TypeError, RecursionError, OverflowError):
                emit("invalid-" + str(start), None, {"kind": "skipped_record"})


def collect(data):
    event = data.get("hook_event_name")
    if event not in ("Stop", "SubagentStop") or not data.get("session_id"):
        return
    main = event == "Stop"
    source = data.get("transcript_path" if main else "agent_transcript_path")
    agent = "main" if main else data.get("agent_id") or source
    if not agent:
        return
    root = find_project_root(Path(data.get("cwd") or "."))
    db = database(root)
    db.parent.mkdir(parents=True, exist_ok=True)
    session = digest(str(data["session_id"]))
    stream = digest(json.dumps([session, event, agent]))
    runs = load_runs(root)
    known = catalog()
    with closing(sqlite3.connect(db, timeout=10)) as con:
        con.execute("CREATE TABLE IF NOT EXISTS cursors (stream TEXT PRIMARY KEY, state TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS events (stream TEXT, id TEXT, data TEXT, PRIMARY KEY(stream,id))")
        lookup = "SELECT state FROM cursors WHERE stream=?"
        while True:
            saved = con.execute(lookup, (stream,)).fetchone()
            state = json.loads(saved[0]) if saved else {}
            batch = []

            def emit(uid, when, item):
                entry = dict(item, ts=when, session=session, stream=stream,
                             role="main" if main else "subagent", **location(runs, when))
                batch.append((stream, digest(uid), json.dumps(entry, ensure_ascii=False)))

            try:
                if source and Path(source).is_file():
                    scan(source, state, known, emit)
                elif source or not main:
                    emit("unavailable-" + str(data.get("timestamp")), instant(data.get("timestamp")),
                         {"kind": "transcript_unavailable"})
            except OSError:
                # The Stop snapshot is still useful if the transcript is inaccessible.
                emit("unavailable-" + str(data.get("timestamp")), instant(data.get("timestamp")),
                     {"kind": "transcript_unavailable"})
            if main:
                snapshot = {"kind": "stop", "input_tokens": number(data.get("input_tokens")),
                            "context_limit": number(data.get("context_limit")),
                            "context_usage": number(data.get("context_usage"))}
                when = instant(data.get("timestamp"))
                key = str(when) if when is not None else json.dumps([state.get("pos"), snapshot])
                emit("stop-" + key, when if when is not None else datetime.now(timezone.utc).timestamp(),
                     snapshot)
            # Parse/tokenize outside the writer lock. A concurrent stop on the same
            # stream may have advanced its cursor in the meantime.
            with con:
                con.execute("BEGIN IMMEDIATE")
                if con.execute(lookup, (stream,)).fetchone() != saved:
                    continue
                con.executemany("INSERT OR IGNORE INTO events VALUES (?,?,?)", batch)
                con.execute("INSERT OR REPLACE INTO cursors VALUES (?,?)", (stream, json.dumps(state)))
                break


def events(root):
    db = database(root)
    if db.is_file():
        con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
        try:
            for (data,) in con.execute("SELECT data FROM events ORDER BY rowid"):
                yield json.loads(data)
        finally:
            con.close()


def entry_points(history):
    """Pair the load with its next request; include a router read before init.py."""
    following = None
    for row in reversed(history):
        if row.get("run"):
            following = (row["run"], row["branch"])
        if row["kind"] == "read":
            skill, _, file = row["brief"].partition("/")
            if file == "SKILL.md" and skill in MODES:
                if following and MODES[skill] == following[1]:
                    row["entry_for"] = following
                else:
                    following = None

    start = 0
    pending = None
    for index, row in enumerate(history):
        if row["kind"] == "turn_start":
            start = index
            pending = None
        if row.get("entry_for"):
            pending = row.pop("entry_for")
            run, branch = pending
            # Startup before init can contain the router, its reads and the entry request.
            startup = history[start:index + 1]
            first = next((r for r in startup if r["kind"] == "request"), {})
            row["first_input"] = first.get("input_tokens")
            for item in startup:
                if not item.get("run"):
                    item.update(run=run, branch=branch, phase="startup")
            start = index + 1
        elif pending and row["kind"] == "request":
            if row.get("run", pending[0]) == pending[0]:
                row.setdefault("run", pending[0])
                row.setdefault("branch", pending[1])
                row.setdefault("phase", "startup")
                row["after_entry"] = True
            pending = None


def summarize(rows):
    streams = defaultdict(list)
    for row in rows:
        streams[row["stream"]].append(row)
    groups = {}
    usage_by_run = defaultdict(lambda: defaultdict(dict))
    unattributed_usage = {}
    usage_fields = ("input_tokens", "cached_input_tokens", "candidate_tokens",
                    "thought_tokens", "reported_total_tokens")
    unknown = Counter()
    seen_ranges = set()
    for stream, history in streams.items():
        if history[0]["role"] == "main":
            entry_points(history)
        for row in history:
            run = row.get("run")
            kind = row["kind"]
            if kind == "request":
                role = row["role"]
                step = row.get("step") or ("startup" if row.get("phase") == "startup" else "unknown")
                by_role = usage_by_run[run][step] if run else unattributed_usage
                totals = by_role.setdefault(role, {"requests": 0, "tokens": {}, "samples": {}})
                totals["requests"] += 1
                for field in usage_fields:
                    value = row.get(field)
                    if value is not None:
                        totals["tokens"][field] = totals["tokens"].get(field, 0) + value
                        totals["samples"][field] = totals["samples"].get(field, 0) + 1
            if not run:
                unknown[kind] += 1
                continue
            group = groups.setdefault(row["branch"], {
                "runs": set(), "main_transcripts": set(), "compressed": set(),
                "entry": {}, "first": {}, "peaks": defaultdict(dict), "peak_tokens": defaultdict(dict),
                "compressions": defaultdict(Counter), "reads": Counter(),
                "repeated": Counter(), "tokens": Counter()})
            group["runs"].add(run)
            phase = row.get("phase") or "unknown"
            if row["role"] == "main" and kind in ("request", "compression"):
                group["main_transcripts"].add(run)
                if kind == "compression":
                    group["compressed"].add(run)
            if kind == "compression":
                group["compressions"][row["role"]][phase] += 1
            if "first_input" in row:
                group["first"].setdefault(run, row["first_input"])
            if row.get("after_entry"):
                group["entry"].setdefault(run, row.get("input_tokens"))
            if kind in ("request", "stop"):
                limit, used = row.get("context_limit"), row.get("input_tokens")
                fraction = used / limit if limit and used is not None else row.get("context_usage")
                if used is not None:
                    peaks = group["peak_tokens"][row["role"]]
                    peaks[phase] = max(peaks.get(phase, 0), used)
                if fraction is not None:
                    peaks = group["peaks"][row["role"]]
                    peaks[phase] = max(peaks.get(phase, 0), round(100 * fraction, 2))
            if kind == "read":
                brief = row["brief"]
                key = (run, stream, brief, row["offset"], row["limit"])
                group["reads"][brief] += row["utf8_bytes"]
                group["tokens"][brief] += row["estimated_tokens"]
                if key in seen_ranges:
                    group["repeated"][brief] += row["utf8_bytes"]
                seen_ranges.add(key)

    branches = {}
    for mode, group in sorted(groups.items()):
        sizes = [n for n in group["entry"].values() if n is not None]
        first = [n for n in group["first"].values() if n is not None]
        measured = len(group["main_transcripts"])
        compressed = len(group["compressed"])
        branches[mode] = {
            "runs": len(group["runs"]), "main_transcript_runs": measured,
            "first_input_tokens_median": median(first) if first else None,
            "entry_input_tokens_median": median(sizes) if sizes else None,
            "entry_samples": len(sizes), "peak_context_pct": group["peaks"],
            "peak_input_tokens": group["peak_tokens"],
            "main_runs_with_compression": compressed,
            "main_compression_share": compressed / measured if measured else None,
            "compression_events_by_phase": group["compressions"],
            "brief_bytes": dict(group["reads"].most_common()),
            "brief_estimated_tokens": dict(group["tokens"].most_common()),
            "repeated_brief_bytes": dict(group["repeated"].most_common())}
    return {"branches": branches, "unattributed_events": dict(unknown),
            "token_usage_by_run": usage_by_run, "unattributed_token_usage": unattributed_usage}


def main():
    if len(sys.argv) == 1:
        try:
            collect(json.load(sys.stdin))
        except Exception as exc:
            print(f"[context-metrics] {type(exc).__name__}", file=sys.stderr)
        return
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=["report", "events"])
    cli.add_argument("--project", type=Path, default=Path.cwd())
    args = cli.parse_args()
    rows = events(find_project_root(args.project).resolve())
    if args.action == "events":
        for row in rows:
            print(json.dumps(row, ensure_ascii=False))
    else:
        print(json.dumps(summarize(rows), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
