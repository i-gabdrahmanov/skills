"""decisions.py — файл решений человека `verify-decisions.json` (спека §14.11 «Решения-файл инварианты»; задача 4.8; INV-C33, C34, QG-P6).

Человек отвечает на дефекты в отчёте (5.3–5.4) и кладёт файл в папку трека (богаче: заметка на дефект, один файл отвечает сразу всем кадрам)
или в папку кадра. Файл кладёт ЧЕЛОВЕК: модель его не пишет (хук `state-write-guard` закрывает путь) — иначе она отвечала бы сама себе.

Формат (schema 1): `{"schema": 1, "decisions": [{"id", "verdict": fix | skip | false_positive, "note"?, "reviewer"?, "decidedAt"?, "frame"?,
"snapshot"?: {"rows": [{МАКЕТ, РЕАЛИЗАЦИЯ}]}}], "marks": [{"id": "user-<итерация>-<n>", "note", "side": impl | design, "box": {x, y, w, h}, "frame"?, "iteration"?,
"nodeId"?, "reviewer"?, "decidedAt"?}]}`. Инварианты:
  • чужая версия схемы — отказ (`DecisionsError`), а не «прочитаю как смогу»;
  • решение ЗАМОРАЖИВАЕТ снимок дефекта (`snapshot.rows`): значения, уехавшие из-под него, — REOPENED с заметкой; переформулировка
    сообщения сама дефект не переоткрывает (сравниваются значения, не текст);
  • ответов три: fix (заметка дословно идёт в чинимое), skip → declined (не переспрашивать; дефект остаётся открытым), false_positive → noise
    с именем решившего (не блокирует);
  • неизвестные id названы (`unknown`), а не молча проигнорированы; негодная запись названа в `problems`;
  • reviewer переносится; пустая заметка не переносится;
  • файл одного кадра лежит в его папке; запись с `frame` другого кадра — «отвечено в другом месте» (`elsewhere`), здесь не применяется;
  • без reviewedFrames на один id позже `decidedAt` выигрывает (равные — файл кадра сильнее файла трека);
  • reviewedFrames: [имя кадра] — полный снимок ревью: он заменяет унаследованные решения и метки этого кадра,
    поэтому снятые записи не возвращаются из общего файла. Остальные кадры сохраняются, записи уникальны по (frame, id).
  • reviewRevisions: {имя кадра: номер} — более новая ревизия снимка имеет приоритет независимо от папки файла;
    импорт увеличивает максимальный номер из обоих файлов под общей блокировкой. Старые снимки имеют ревизию 0.
Ручные метки (`marks`, режим «Пометить проблему» в отчёте 5.4) — НАБЛЮДЕНИЯ человека о том, чего гейты не увидели: `reported`. Каждая метка становится пунктом итерации
`source: review`, `zone: vision`, `severity: major`, `problem` = заметка ДОСЛОВНО (вся постановка), `pin` = её рамка при `side: impl`; запись остаётся в файле, пока человек не
удалит её в позднем отчёте, поэтому метка едет по итерациям со старым id. Метка, указывающая на несуществующую картинку (нет `actual.png` / картинки макета той итерации),
отклоняется поимённо. Решение с `frame` другого кадра — `answeredElsewhere`: чинится в этом проходе, а записывается следующей итерацией своего кадра.
"""
from __future__ import annotations

import json
import hashlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import track as TR

SCHEMA = 1
FILE = "verify-decisions.json"
VERDICTS = ("fix", "skip", "false_positive")
SIDES = ("impl", "design")


def file_version(path: Path) -> Optional[str]:
    if not path.exists():
        return None
    data = path.read_bytes()
    try:
        data = json.dumps(json.loads(data), ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (ValueError, UnicodeError):
        pass
    return hashlib.sha256(data).hexdigest()


class DecisionsError(ValueError):
    """Файл решений читать нельзя: чужая версия схемы, не JSON, не объект."""


def _read(path: Path, label: str) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as e:
        raise DecisionsError(f"{label}: не читается как JSON ({e})")
    if not isinstance(data, dict):
        raise DecisionsError(f"{label}: ожидается JSON-объект {{schema, decisions}}")
    if data.get("schema") != SCHEMA:
        raise DecisionsError(f"{label}: версия схемы {data.get('schema')!r}, а умею {SCHEMA} — файл чужой, решения не применены")
    reviewed = data.get("reviewedFrames", [])
    if (not isinstance(reviewed, list) or any(not isinstance(f, str) or not f for f in reviewed)
            or len(set(reviewed)) != len(reviewed)):
        raise DecisionsError(f"{label}: reviewedFrames — список имён кадров без повторов")
    revisions = data.get("reviewRevisions", {})
    if (not isinstance(revisions, dict) or any(f not in reviewed or not isinstance(v, int) or isinstance(v, bool)
                                             or not 1 <= v < 2**53 for f, v in revisions.items())):
        raise DecisionsError(f"{label}: reviewRevisions — номера ревизий кадров из reviewedFrames")
    return data


def paths(root: Path, manifest: dict, frame: Optional[str]) -> List[Tuple[str, Path]]:
    """[(метка, путь)]: трек и кадр; приоритет определяется ревизией, затем decidedAt и расположением."""
    fp = TR.frame_paths(root, manifest, frame)
    track_file = TR.track_dir(root, manifest["track"]) / FILE
    frame_file = fp["dir"] / FILE
    out = [("трека", track_file)]
    if frame_file != track_file:
        out.append(("кадра", frame_file))
    return out


def _mark_problem(m: Any) -> Optional[str]:
    if not isinstance(m, dict) or not isinstance(m.get("id"), str) or not m["id"].startswith("user-"):
        return "id метки должен быть user-<итерация>-<n>"
    if not isinstance(m.get("note"), str) or not m["note"].strip():
        return f"{m['id']}: пустая заметка — метка без постановки не принимается"
    if m.get("side") not in SIDES:
        return f"{m['id']}: side — {' | '.join(SIDES)}"
    b = m.get("box")
    if not (isinstance(b, dict) and all(isinstance(b.get(k), (int, float)) and not isinstance(b.get(k), bool) for k in ("x", "y", "w", "h")) and b["w"] > 0 and b["h"] > 0
            and b["x"] >= 0 and b["y"] >= 0):
        return f"{m['id']}: box — числа {{x, y, w, h}}, w и h > 0, x и y ≥ 0"
    return None


def load(root: Path, manifest: dict, frame: Optional[str], *, for_export: bool = False) -> Dict[str, Any]:
    """{decisions, marks, problems, elsewhere, foreign: {decisions, marks}, sources} — файлы трека и кадра, слитые по правилу «позже выигрывает»; `foreign` — записи
    других кадров целиком. reviewedFrames отмечает полный снимок кадра: отсутствие записи
    в таком снимке отменяет унаследованное решение, включая false_positive."""
    fname = TR.get_frame(manifest, frame)["name"]
    other_frames = [f["name"] for f in manifest["frames"] if f["name"] != fname] if for_export else []
    inputs = []
    for rank, (label, path) in enumerate(paths(root, manifest, frame)):
        data = _read(path, f"{FILE} {label}")
        if data is not None:
            inputs.append((rank, label, data))
    return _merge(inputs, fname, other_frames)


def track_choices(data: dict, frame: str) -> dict:
    """Effective track contribution to a frame, independent of implicit vs explicit scope."""
    loaded = _merge([(0, "трека", data)], frame, [])
    return {"reviewed": loaded["reviewed"], "revision": loaded["reviewRevisions"].get(frame, 0),
            **{kind: {key: dict(entry, frame=frame) for key, entry in loaded[kind].items()}
               for kind in ("decisions", "marks")}}


def _merge(inputs: List[Tuple[int, str, dict]], fname: str, other_frames: List[str]) -> Dict[str, Any]:
    merged: Dict[str, tuple] = {}
    marks: Dict[str, tuple] = {}
    shared: Dict[str, Dict[str, tuple]] = {"decisions": {}, "marks": {}}
    problems: List[str] = []
    foreign: Dict[str, Dict[Tuple[str, str], tuple]] = {"decisions": {}, "marks": {}}
    sources: List[str] = []
    revisions: Dict[str, int] = {}
    snapshots: Dict[str, Tuple[int, int]] = {}

    def consider(kind: str, entry: dict, rank: int, data: dict, owner: str) -> None:
        revision = data.get("reviewRevisions", {}).get(owner, 0)
        target = merged if kind == "decisions" else marks
        key = entry["id"]
        if owner != fname:
            target = foreign[kind]
            key = (owner, key)
        if owner != fname and owner in snapshots:
            if owner not in data.get("reviewedFrames", []) or (revision, rank) != snapshots[owner]:
                return  # An old foreign copy cannot reintroduce entries absent from the winning snapshot.
        stamp = entry.get("decidedAt") if isinstance(entry.get("decidedAt"), str) else ""
        priority = (revision, stamp, rank)
        if owner == fname and entry.get("frame") is None:
            defaults = shared[kind]
            if key not in defaults or priority >= defaults[key][0]:
                defaults[key] = (priority, entry)
        prev = target.get(key)
        if prev is None or priority >= prev[0]:
            target[key] = (priority, entry)

    def merge(kind: str, entry: dict, rank: int, data: dict) -> None:
        if entry.get("frame") is not None:
            consider(kind, entry, rank, data, entry["frame"])
            return
        if rank == 0:
            # Evaluate each default in input order against the receiving frame's
            # revision, snapshot and dated entries, before the browser edits it.
            for owner in other_frames:
                consider(kind, entry, rank, data, owner)
        else:
            entry = dict(entry, frame=fname)
        consider(kind, entry, rank, data, fname)

    for rank, label, data in inputs:
        sources.append(label)
        for f, revision in data.get("reviewRevisions", {}).items():
            revisions[f] = max(revisions.get(f, 0), revision)
        for f in data.get("reviewedFrames", []):
            snapshots[f] = max(snapshots.get(f, (-1, -1)), (data.get("reviewRevisions", {}).get(f, 0), rank))
    for rank, label, data in sorted(inputs, key=lambda item: (item[2].get("reviewRevisions", {}).get(fname, 0), item[0])):
        if fname in data.get("reviewedFrames", []):
            merged.clear()
            marks.clear()
        items = data.get("decisions")
        if not isinstance(items, list):
            problems.append(f"{FILE} {label}: нет списка decisions[]")
            items = []
        for k, e in enumerate(items):
            if not isinstance(e, dict) or not isinstance(e.get("id"), str) or not e["id"]:
                problems.append(f"{FILE} {label}: запись {k + 1} без id")
                continue
            if e.get("verdict") not in VERDICTS:
                problems.append(f"{FILE} {label}: {e['id']} — verdict {e.get('verdict')!r}, допустимо {'|'.join(VERDICTS)}")
                continue
            if e.get("frame") is not None and not isinstance(e["frame"], str):
                problems.append(f"{FILE} {label}: {e['id']} — frame должен быть строкой")
                continue
            merge("decisions", e, rank, data)
        raw_marks = data.get("marks")
        for k, m in enumerate(raw_marks if isinstance(raw_marks, list) else []):
            why = _mark_problem(m)
            if why:
                problems.append(f"{FILE} {label}: метка {k + 1}: {why}")
                continue
            if m.get("frame") is not None and not isinstance(m["frame"], str):
                problems.append(f"{FILE} {label}: {m['id']} — frame должен быть строкой")
                continue
            merge("marks", m, rank, data)
    # Keep inherited winners separate: they only need explicit copies if the
    # default cannot be exported unchanged for the entire track.
    inherited = {kind: {key: [] for key in defaults} for kind, defaults in shared.items()}
    for kind, entries in foreign.items():
        for key, (_, entry) in list(entries.items()):
            if entry.get("frame") is None:
                owner, did = key
                inherited[kind][did].append(owner)
                del entries[key]
    return {"decisions": {k: v[1] for k, v in sorted(merged.items())}, "marks": {k: v[1] for k, v in sorted(marks.items())}, "problems": problems,
            "elsewhere": sorted({key[1] for key in foreign["decisions"]}),
            "foreign": {kind: [v[1] for _, v in sorted(entries.items())] for kind, entries in foreign.items()}, "sources": sources,
            "shared": {kind: {k: v[1] for k, v in entries.items()} for kind, entries in shared.items()},
            "inherited": inherited,
            "reviewed": fname in snapshots, "reviewedFrames": sorted(snapshots), "reviewRevisions": revisions}


def reported(loaded: Dict[str, Any], verify_dir: Path, iteration_dir: Path, design_image: Optional[Path], existing: Optional[set] = None) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Ручные метки → пункты итерации (`source: review`, `zone: vision`, `severity: major`, `problem` = заметка дословно, `pin` = рамка при `side: impl`) и поимённые отказы.
    Метка на несуществующую картинку отклоняется; id, уже занятый другим пунктом, — отказ (метка не затирает дефект)."""
    out: List[Dict[str, Any]] = []
    rejected: List[str] = []
    taken = set(existing or ())
    for mid, m in loaded["marks"].items():
        folder = verify_dir / m["iteration"] if isinstance(m.get("iteration"), str) and m["iteration"] else iteration_dir
        if m["side"] == "impl" and not (folder / "actual.png").is_file():
            rejected.append(f"метка {mid} указывает на картинку, которой нет: {folder.name}/actual.png")
            continue
        if m["side"] == "design" and not (design_image is not None and design_image.is_file()) and not (folder / "reference.png").is_file():
            rejected.append(f"метка {mid} указывает на картинку макета, которой нет у кадра")
            continue
        if mid in taken:
            rejected.append(f"метка {mid}: id занят другим пунктом итерации")
            continue
        taken.add(mid)
        note = m["note"]
        d: Dict[str, Any] = {"id": mid, "code": "VISION", "layer": "pixel", "severity": "major", "zone": "vision", "source": "review", "reported": True,
                             "element": " ".join(note.split())[:60], "message": note, "problem": note, "side": m["side"]}
        if m["side"] == "impl":
            d["pin"] = dict(m["box"])
            if isinstance(m.get("nodeId"), str):
                d["impl"] = m["nodeId"]
        else:
            d["designPin"] = dict(m["box"])
        if isinstance(m.get("reviewer"), str) and m["reviewer"].strip():
            d["reviewer"] = m["reviewer"].strip()
        out.append(d)
    return out, rejected


def rows_of(defect: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Значения дефекта в канонической форме для снимка: [{МАКЕТ, РЕАЛИЗАЦИЯ}] без счётчиков."""
    return [{"МАКЕТ": r.get("МАКЕТ"), "РЕАЛИЗАЦИЯ": r.get("РЕАЛИЗАЦИЯ")} for r in defect.get("rows") or [] if isinstance(r, dict)]


def snapshot_of(defect: Dict[str, Any]) -> Dict[str, Any]:
    """Снимок дефекта, который отчёт (5.3) кладёт в решение: по нему видно, что человек решал именно про ЭТИ значения."""
    snapshot = {"rows": rows_of(defect)}
    if "e2eFailure" in defect:
        snapshot["e2eFailure"] = defect["e2eFailure"]
    return snapshot


def apply(defects: List[Dict[str, Any]], loaded: Dict[str, Any]) -> Dict[str, Any]:
    """Накладывает решения на дефекты на месте; возвращает {unknown, reopened, declined, noise, fix, notes}."""
    by_id = {d["id"]: d for d in defects}
    for d in defects:
        if d.get("decision") or loaded.get("reviewed"):
            d["noise"] = False
            d.pop("declined", None)
            d.pop("decision", None)
    res: Dict[str, List[str]] = {"unknown": [], "reopened": [], "declined": [], "noise": [], "fix": []}
    for did, e in loaded["decisions"].items():
        d = by_id.get(did)
        if d is None:
            res["unknown"].append(did)
            continue
        d["noise"] = False
        d.pop("declined", None)
        info: Dict[str, Any] = {"verdict": e["verdict"]}
        if isinstance(e.get("reviewer"), str) and e["reviewer"].strip():
            info["reviewer"] = e["reviewer"].strip()
        if isinstance(e.get("note"), str) and e["note"].strip():
            info["note"] = e["note"]
        snap = e.get("snapshot")
        changed_failure = "e2eFailure" in d and (not isinstance(snap, dict) or snap.get("e2eFailure") != d["e2eFailure"])
        if changed_failure or (isinstance(snap, dict) and snap.get("rows") != rows_of(d)):
            info["status"] = "reopened"
            info["reopenedNote"] = "значения уехали из-под решения: макет и реализация теперь расходятся иначе, чем когда человек отвечал"
            if changed_failure:
                info["reopenedNote"] = "сценарий, проверка или ошибка E2E не подтверждены прежним решением"
            d["decision"] = info
            res["reopened"].append(did)
            continue
        d["decision"] = info
        if e["verdict"] == "skip":
            d["declined"] = True
            res["declined"].append(did)
        elif e["verdict"] == "false_positive":
            d["noise"] = True
            res["noise"].append(did)
        else:
            res["fix"].append(did)
    return res
