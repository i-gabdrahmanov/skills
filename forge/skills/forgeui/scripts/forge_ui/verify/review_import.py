"""Extract human decisions from saved HTML; no scripts are executed."""
from __future__ import annotations

import json
import os
import tempfile
from html.parser import HTMLParser
from pathlib import Path

from . import decisions as DEC


class ReviewImportError(ValueError):
    pass


class _Data(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.blocks = {}
        self.current = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("id") in ("review-state", "report-data"):
            key = attrs["id"]
            if attrs.get("type") != "application/json" or key in self.blocks:
                raise ReviewImportError("повторный или неверный JSON-блок отчёта")
            self.blocks[key] = []
            self.current = key

    def handle_endtag(self, tag):
        if tag == "script":
            self.current = None

    def handle_data(self, data):
        if self.current:
            self.blocks[self.current].append(data)


def read_review(text: str) -> dict:
    parser = _Data()
    parser.feed(text)
    parser.close()
    try:
        state = json.loads("".join(parser.blocks["review-state"]))
        report = json.loads("".join(parser.blocks["report-data"]))
    except (KeyError, ValueError) as e:
        raise ReviewImportError("нет сохранённых решений: нажмите «Сохранить» в отчёте") from e
    if not isinstance(state, dict) or not isinstance(report, dict) or state.get("schema") != 1:
        raise ReviewImportError("неподдерживаемая схема сохранённого отчёта")
    for key in ("track", "frame", "iteration"):
        if not isinstance(state.get(key), str) or not state[key] or state[key] != report.get(key):
            raise ReviewImportError(f"{key}: сохранённые решения относятся к другому отчёту")
    payload = state.get("payload")
    if (not isinstance(payload, dict) or payload.get("schema") != DEC.SCHEMA
            or set(payload) != {"schema", "decisions", "marks"}
            or not isinstance(payload["decisions"], list) or not isinstance(payload["marks"], list)):
        raise ReviewImportError("нужен объект {schema: 1, decisions: [], marks: []}")
    seen = set()
    for decision in payload["decisions"]:
        if (not isinstance(decision, dict) or not isinstance(decision.get("id"), str) or not decision["id"]
                or decision.get("verdict") not in DEC.VERDICTS):
            raise ReviewImportError("неверный id или verdict решения")
        if "note" in decision and not isinstance(decision["note"], str):
            raise ReviewImportError("note решения должен быть строкой")
        frame = decision.get("frame")
        if frame is not None and not isinstance(frame, str):
            raise ReviewImportError("frame решения должен быть строкой")
        key = (frame, decision["id"])
        if key in seen:
            raise ReviewImportError("повторное решение для одного дефекта")
        seen.add(key)
    seen = set()
    for mark in payload["marks"]:
        why = DEC._mark_problem(mark)
        if why:
            raise ReviewImportError(why)
        frame = mark.get("frame")
        if frame is not None and not isinstance(frame, str):
            raise ReviewImportError("frame метки должен быть строкой")
        key = (frame, mark["id"])
        if key in seen:
            raise ReviewImportError("повторная метка")
        seen.add(key)
    # Keep snapshots, coordinates, reviewer, dates, foreign frames and literal notes.
    return payload


def extract(source: Path, output: Path | None = None) -> dict:
    source = Path(source).resolve()
    output = Path(output).resolve() if output else source.with_name(DEC.FILE)
    if output.name != DEC.FILE:
        raise ReviewImportError(f"выходной файл должен называться {DEC.FILE}")
    if source.stat().st_size > 128 * 1024 * 1024:
        raise ReviewImportError("HTML больше 128 МБ")
    payload = read_review(source.read_text(encoding="utf-8-sig"))
    data = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    if not output.parent.is_dir():
        raise ReviewImportError("каталог назначения не существует")
    fd, tmp = tempfile.mkstemp(prefix=".review-", suffix=".tmp", dir=str(output.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(tmp, output)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return {"file": str(output), "decisions": len(payload["decisions"]), "marks": len(payload["marks"])}
