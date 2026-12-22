"""Extract human decisions from saved HTML; no scripts are executed."""
from __future__ import annotations

import json
import errno
import os
import tempfile
from contextlib import contextmanager, ExitStack
from html.parser import HTMLParser
from pathlib import Path

from . import decisions as DEC


class ReviewImportError(ValueError):
    pass


@contextmanager
def _import_lock(path: Path):
    # Keep the inode: the OS releases the lock even if the process is killed.
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        try:
            if os.name == "nt":
                import msvcrt
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise ReviewImportError("Импорт уже выполняется; повторите после его завершения") from e
            raise
        locked = True
        yield
    finally:
        try:
            if locked:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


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


def _parse_review(text: str) -> tuple[dict, dict]:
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
            or not {"schema", "decisions", "marks"}.issubset(payload)
            or set(payload) - {"schema", "decisions", "marks", "reviewedFrames", "reviewRevisions"}
            or not isinstance(payload["decisions"], list) or not isinstance(payload["marks"], list)):
        raise ReviewImportError("нужен объект {schema: 1, decisions: [], marks: []}")
    known_frames = report.get("reviewedFrames", [])
    known_revisions = report.get("reviewRevisions", {})
    if not isinstance(known_frames, list) or any(not isinstance(f, str) for f in known_frames) or not isinstance(known_revisions, dict):
        raise ReviewImportError("Некорректные метаданные ревизий исходного отчёта")
    allowed = set(known_frames) | {report["frame"]}
    reviewed = payload.get("reviewedFrames", [report["frame"]])
    if (not isinstance(reviewed, list) or any(not isinstance(f, str) for f in reviewed)
            or report["frame"] not in reviewed or not set(reviewed).issubset(allowed) or len(set(reviewed)) != len(reviewed)):
        raise ReviewImportError("reviewedFrames: область снимка не совпадает с исходным отчётом")
    revisions = payload.get("reviewRevisions")
    if "reviewRevisions" in payload and (not isinstance(revisions, dict) or report["frame"] not in revisions
                                 or not set(revisions).issubset(reviewed)
                                 or any(not isinstance(v, int) or isinstance(v, bool) or not 1 <= v < 2**53 for v in revisions.values())
                                 or any(f != report["frame"] and v != known_revisions.get(f) for f, v in revisions.items())):
        raise ReviewImportError("reviewRevisions: неверная ревизия кадра исходного отчёта")
    for decision in payload["decisions"]:
        if (not isinstance(decision, dict) or not isinstance(decision.get("id"), str) or not decision["id"]
                or decision.get("verdict") not in DEC.VERDICTS):
            raise ReviewImportError("неверный id или verdict решения")
        if "note" in decision and not isinstance(decision["note"], str):
            raise ReviewImportError("note решения должен быть строкой")
        frame = decision.get("frame")
        if frame is not None and not isinstance(frame, str):
            raise ReviewImportError("frame решения должен быть строкой")
    for mark in payload["marks"]:
        why = DEC._mark_problem(mark)
        if why:
            raise ReviewImportError(why)
        frame = mark.get("frame")
        if frame is not None and not isinstance(frame, str):
            raise ReviewImportError("frame метки должен быть строкой")
    return report, payload


def _scope_entries(report: dict, payload: dict, track: dict | None = None) -> dict:
    # Legacy HTML mixed frame-local and shared entries without recording origin.
    # Only an unchanged track entry can safely retain its implicit global scope.
    shared = report.get("trackEntries")
    if shared is None:
        shared = {}
        for kind in ("decisions", "marks"):
            entries = (track or {}).get(kind, [])
            if not isinstance(entries, list):
                raise ReviewImportError(f"Некорректный список {kind} в файле трека")
            shared[kind] = {e["id"]: e for e in entries if isinstance(e, dict)
                            and isinstance(e.get("id"), str) and e.get("frame") is None}
    for kind, duplicate in (("decisions", "повторное решение для одного дефекта"), ("marks", "повторная метка")):
        if not isinstance(shared, dict) or not isinstance(shared.get(kind), dict):
            raise ReviewImportError("Некорректные общие записи трека")
        seen = set()
        for entry in payload[kind]:
            if entry.get("frame") is None and shared[kind].get(entry["id"]) != entry:
                entry["frame"] = report["frame"]
            key = (entry.get("frame"), entry["id"])
            if key in seen:
                raise ReviewImportError(duplicate)
            seen.add(key)
    return payload


def read_review(text: str) -> dict:
    return _scope_entries(*_parse_review(text))


def extract(source: Path, output: Path | None = None) -> dict:
    explicit_output = output is not None
    source = Path(source).resolve()
    output = Path(output).resolve() if output else source.with_name(DEC.FILE)
    if output.name != DEC.FILE:
        raise ReviewImportError(f"выходной файл должен называться {DEC.FILE}")
    if source.stat().st_size > 128 * 1024 * 1024:
        raise ReviewImportError("HTML больше 128 МБ")
    text = source.read_text(encoding="utf-8-sig")
    report, payload = _parse_review(text)
    bases = report.get("decisionBases")
    if bases is not None and not isinstance(bases, dict):
        raise ReviewImportError("Некорректная привязка отчёта к файлу решений")
    if explicit_output and (not bases or str(output) not in bases):
        raise ReviewImportError("Назначение не совпадает с файлом решений исходного отчёта")
    if not output.parent.is_dir():
        raise ReviewImportError("каталог назначения не существует")
    # A copied report may contain paths in a different operating system's syntax.
    if not explicit_output and str(output) not in (bases or {}):
        bases = None
    related = {output}
    for path in bases or {}:
        if not isinstance(path, str) or Path(path).name != DEC.FILE or not Path(path).is_absolute():
            raise ReviewImportError("Некорректная привязка отчёта к файлу решений")
        related.add(Path(path).resolve())
    # A track import and a frame import share the same locks and revision counter.
    with ExitStack() as locks:
        for path in sorted(related):
            locks.enter_context(_import_lock(path.with_name(path.name + ".import-lock")))
        return _write_locked(output, payload, bases, report)


def _same_choices(left: dict, right: dict) -> bool:
    def choices(value):
        return {"schema": value.get("schema"), **{
            key: sorted(value[key], key=lambda item: (item.get("frame") or "", item["id"]))
            for key in ("decisions", "marks")}}
    try:
        return choices(left) == choices(right)
    except (KeyError, TypeError, AttributeError):
        return False


def _check_other_frames(report: dict, current: dict, stored: dict, directory: Path) -> None:
    # Older exporters could replace a newer shared fix with an explicit but
    # stale false_positive, even when both source file hashes still match.
    others = report.get("otherFrames", [])
    if not isinstance(others, list) or any(not isinstance(f, str) for f in others):
        raise ReviewImportError("Некорректный список кадров исходного отчёта")
    frames = set(others)
    # Older reports can omit the list. Include frames that depend on shared defaults
    # even when neither decision file contains an explicit entry for them.
    siblings = directory / "frames"
    if siblings.is_dir():
        frames.update(p.name for p in siblings.iterdir() if p.is_dir())
    inherited = report.get("inherited", {})
    if not isinstance(inherited, dict):
        raise ReviewImportError("Некорректный список унаследованных решений")
    for entries in inherited.values():
        if not isinstance(entries, dict):
            raise ReviewImportError("Некорректный список унаследованных решений")
        for owners in entries.values():
            if not isinstance(owners, list) or not all(isinstance(f, str) for f in owners):
                raise ReviewImportError("Некорректные имена кадров унаследованных решений")
            frames.update(owners)
    defaults = []
    for data in (current, stored):
        frames.update(data.get("reviewedFrames", []))
        shared = {}
        for kind in ("decisions", "marks"):
            entries = data.get(kind, [])
            if not isinstance(entries, list):
                raise ReviewImportError(f"Некорректный список {kind} в файле трека")
            frames.update(e["frame"] for e in entries if isinstance(e, dict) and isinstance(e.get("frame"), str))
            shared[kind] = [e for e in entries if isinstance(e, dict) and e.get("frame") is None]
        defaults.append(shared)
    for frame in sorted(frames - {report["frame"]}):
        if DEC.track_choices(current, frame) != DEC.track_choices(stored, frame):
            raise ReviewImportError(f"Импорт HTML изменил бы решения кадра «{frame}». "
                                    "Сформируйте новый отчёт и перенесите замечания. Файл не изменён.")
    # Before otherFrames, a frame using only shared defaults could be invisible.
    known = len(frames - {report["frame"]})
    if len(report["decisionBases"]) > 1 and not known and not _same_choices(*defaults):
        raise ReviewImportError("Старый HTML изменил бы общие решения трека. "
                                "Сформируйте новый отчёт и перенесите замечания. Файл не изменён.")


def _write_locked(output: Path, payload: dict, bases, report: dict) -> dict:
    frame = report["frame"]
    tmp = None
    try:
        current = None
        if output.exists():
            try:
                current = json.loads(output.read_text(encoding="utf-8"))
            except (ValueError, UnicodeError):
                pass
        changed = {path for path, expected in (bases or {}).items() if DEC.file_version(Path(path)) != expected}
        # Only the track directory contains all the paths in decisionBases.
        # On repeat imports we also need its defaults for the no-op comparison.
        is_track = bases and all(output.parent in Path(path).parents for path in bases)
        track = current if is_track and isinstance(current, dict) else None
        repeat = isinstance(current, dict) and (not bases or changed == {str(output)})
        # Older importers stored the original entries without an implicit frame.
        # Compare that form only for a no-op. All writes still use scoped entries.
        legacy_match = repeat and "trackEntries" not in report and _same_choices(current, payload)
        _scope_entries(report, payload, track)
        if repeat and (legacy_match or _same_choices(current, payload)):
            return {"file": str(output), "decisions": len(payload["decisions"]), "marks": len(payload["marks"]), "unchanged": True}
        if bases:
            if not isinstance(bases, dict) or (str(output) not in bases and output.exists()):
                raise ReviewImportError("Назначение не совпадает с файлом решений исходного отчёта")
            if changed:
                raise ReviewImportError("Конфликт ревью: решения изменились после формирования отчёта. "
                                        "Сформируйте свежий отчёт и перенесите замечания; файл не изменён.")
        elif output.exists():
            raise ReviewImportError("У старого HTML нет версии исходных решений: перезапись запрещена. "
                                    "Сформируйте свежий отчёт; текущие решения сохранены.")
        metadata = current if isinstance(current, dict) else {}
        revisions = dict(metadata.get("reviewRevisions", {}))
        for f, revision in payload.get("reviewRevisions", {}).items():
            if f != frame:
                revisions[f] = max(revisions.get(f, 0), revision)
        latest = revisions.get(frame, 0)
        for path in bases or {}:
            source = DEC._read(Path(path), "ревизия исходного ревью")
            if source:
                latest = max(latest, source.get("reviewRevisions", {}).get(frame, 0))
        if latest >= 2**53 - 1:
            raise ReviewImportError("Номер ревизии ревью превышает поддерживаемый диапазон")
        revisions[frame] = latest + 1
        reviewed = sorted(set(metadata.get("reviewedFrames", [])) | set(payload.get("reviewedFrames", [])) | {frame})
        stored = dict(payload, reviewedFrames=reviewed, reviewRevisions=revisions)
        if is_track and (track is not None or len(bases) > 1):
            _check_other_frames(report, metadata, stored, output.parent)
        data = (json.dumps(stored, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
        fd, tmp = tempfile.mkstemp(prefix=".review-", suffix=".tmp", dir=str(output.parent))
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(tmp, output)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
    return {"file": str(output), "decisions": len(payload["decisions"]), "marks": len(payload["marks"])}
