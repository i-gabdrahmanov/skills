"""pull.py — forge_ui_pixso_pull: экспорт кадра из файла → slim + сырой рядом + регистрация в треке.

Pixso MCP принадлежит пользователю (токен в его клиенте), сервер forge_ui другие MCP вызывать не
может — поэтому экспорт приходит ФАЙЛОМ: агент просит Pixso MCP сохранить DSL кадра в репо (или
человек экспортирует сам) и передаёт путь. Сырой DSL в контекст модели не попадает ни на каком шаге
(INV-B3): инструмент читает файл сам и отвечает числами и предупреждениями.

Что делает вызов: проверяет, что это Pixso DSL (по структуре — сжатие тут не критерий: кадр,
выгруженный с одним компонентом, и так без библиотеки); худеет (slim.py); пишет
`visual-requirements.pixso.json` (slim) и `visual-requirements.pixso.raw.json` (минифицированный
сырой — источник для source_nodes). Отсутствие сырого экспорта допускается с предупреждением,
но если его устаревшую копию заменить не удаётся, откатывается весь импорт. До сохранения track.yaml
прежние файлы доступны для отката. При смене требования или URL растр нужно передать заново.
Путь исходного экспорта хранится в rawSource относительно корня репо. Если исходник после правки
совпадает со slim, определяем его по пути. Явный dslKind (export или slim) имеет приоритет.

Второй кадр трека (`frame=<имя>`) заводится тем же вызовом и переносит семью первого в `frames/<имя>/` (`layout.migrate`, спека §4.2): в ответе `layout` и строка «LAYOUT — …»;
два кадра трека на одном frameUrl — ошибка именования, до любых изменений на диске.
Для обмена ссылками revisions задаёт новые данные нескольких кадров в одной транзакции.

Ревизия (задача 6.3, INV-B15, G3). СОБРАННЫЙ кадр (все секции build-state `done` — `status.frame_built`, то же правило, что у лестницы) новый экспорт
НЕ перезаписывает: семья кадра целиком уходит в `versions/<n>/` (`baseline.retire`), манифест получает запись версии и `baseline`, растр уходит с
версией, подпись плана снимается сама (в lock входит хеш требования, а плана кадра больше нет). Ответ — `mode: "revision"`, `version` и
схожесть с собранной версией с числом регионов (канон новой версии считается в памяти; не вышло — предупреждение, регионы покажет
`forge_ui_frame_baseline` после `forge_ui_normalize`) и строка «REVISION — …». Недостроенный кадр (есть секции не `done`) перезаписывается как раньше:
у ревизии база остаётся прежней, у первой сборки сверка build-state пометит stale секции, чей хеш сдвинулся. Кадр-состояние (`stateOf`) не
версионируется никогда: его сборка — дельта экрана. Тот же экспорт поверх собранного (тот же хеш) ничего не меняет — ревизии без изменения
нет (отклонение от буквы INV-G3, см. README). Повреждённый build-state — отказ: собран ли кадр, не понять.
`mode` в ответе: new | unchanged | overwrite | revision.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from .. import baseline as BL
from .. import canon as C
from .. import config as CFG
from .. import layout as LAY
from .. import states as STS
from .. import status as ST
from .. import track as TR
from ..ingest import pixso as PX
from . import dsl as D
from . import slim as S

URL_RE = re.compile(r"^https?://\S+$")
MAX_SOURCE_BYTES = 256 * 1024 * 1024
ALREADY_SLIM_RATIO = 1.2
STALE_ARTIFACTS = ("plan.json", "plan.md", "resolutions.json", "plan.lock.json")


class PullError(ValueError):
    """Вход не годится или кадр нельзя перезаписать — с причиной и тем, что делать."""


def _rel(root: Path, p: Path) -> str:
    return p.resolve().relative_to(Path(root).resolve()).as_posix()


def _check_source_file(path: Path) -> None:
    if not path.is_file():
        raise PullError(f"файла {path.name} нет: сохраните DSL кадра в репо (Pixso MCP или экспорт "
                        f"пользователя) и передайте путь в dslPath")
    size = path.stat().st_size
    if size > MAX_SOURCE_BYTES:
        raise PullError(f"{path.name}: {size // (1 << 20)} МБ — больше {MAX_SOURCE_BYTES // (1 << 20)} МБ, "
                        f"это не экспорт одного кадра")


def _read_source(path: Path) -> Any:
    _check_source_file(path)
    try:
        return json.loads(path.read_bytes().decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise PullError(f"{path.name}: не JSON ({e}); ожидается DSL-экспорт Pixso (файл целиком)")


def _drop_new_frame(directory: Path) -> None:
    """Only remove empty directories after reverting the new frame's files."""
    try:
        directory.rmdir()
        if directory.parent.name == "frames":
            directory.parent.rmdir()
    except OSError:
        pass


def _save_raw(edit: TR.FrameEdit, path: Path, doc: Any, warnings: List[str]) -> tuple[bool, int]:
    raw = S.dumps(doc).encode("utf-8")
    had_raw = path.is_file()
    try:
        if not had_raw or TR.sha256_file(path) != hashlib.sha256(raw).hexdigest():
            edit.write(path, raw)
    except OSError as e:
        if had_raw:
            # Never publish a new requirement alongside a stale raw declaration.
            raise
        warnings.append(f"сырой экспорт рядом не сохранён ({e}) — pull продолжен; если понадобится "
                        f"исправлять slim, экспорт придётся выгрузить заново")
        return False, 0
    return True, len(raw)


@dataclass(frozen=True)
class FrameInput:
    frame: str
    frame_url: str
    dsl_path: Path
    raster_path: Optional[Path] = None
    dsl_kind: Optional[str] = None


def pull(root: Path, track: str, dsl_path: Path, frame_url: Any, frame: Optional[str] = None,
         now: Optional[str] = None, *, raster_path: Optional[Path] = None, dsl_kind: Optional[str] = None) -> Dict[str, Any]:
    source = FrameInput(frame or "main", frame_url, Path(dsl_path), raster_path, dsl_kind)
    return pull_frames(root, track, [source], now)[0]


def _check_targets(manifest: dict, sources: List[FrameInput]) -> None:
    """Check final ownership before writing. A single pull cannot take a neighbour's URL."""
    if not sources:
        raise PullError("список кадров пуст")
    existing = {f["name"] for f in manifest["frames"]}
    names = set()
    for source in sources:
        name = TR.check_frame_name(source.frame)
        if name in names:
            raise PullError(f"revisions: кадр «{name}» повторяется")
        if len(sources) > 1 and name not in existing:
            raise PullError(f"revisions: кадра «{name}» в треке нет. Добавьте его отдельным pull")
        if not isinstance(source.frame_url, str) or not URL_RE.match(source.frame_url):
            raise PullError("frameUrl обязателен — ссылка на кадр в Pixso (https://…); от неё строятся ссылки "
                            "на узлы в отчётах. URL не выдумывается: его даёт пользователь")
        if source.dsl_kind not in (None, "export", "slim"):
            raise PullError("dslKind: ожидается export или slim")
        names.add(name)
    owners = {f["frameUrl"]: f["name"] for f in manifest["frames"] if f["name"] not in names and f.get("frameUrl")}
    for source in sources:
        owner = owners.get(source.frame_url)
        if owner is not None:
            raise PullError(f"кадры «{owner}» и «{source.frame}» этого трека смотрят на один frameUrl — ошибка именования. "
                            "Для обмена ссылками передайте оба кадра в revisions одного pull. Ничего не изменено")
        owners[source.frame_url] = source.frame


def _snapshot_inputs(edit: TR.FrameEdit, sources: List[FrameInput]) -> Dict[Path, Path]:
    """Snapshot every batch input before the first write. On case-insensitive volumes
    a different spelling of the track path can still refer to a file we replace."""
    if len(sources) == 1:
        return {}
    copies: Dict[Path, Path] = {}
    for source in sources:
        _check_source_file(source.dsl_path)
        for path in (source.dsl_path, source.raster_path):
            if path is not None and path not in copies:
                copies[path] = edit.temporary()
                shutil.copyfile(path, copies[path])
    return copies


def _verified_slim(paths: Dict[str, Path], expected: str, incoming_slim: Optional[bytes]) -> Optional[bytes]:
    """Recover the exact bytes pinned by track.yaml, even if slim was reformatted in place."""
    path = paths["requirement"]
    if path.is_file() and path.stat().st_size <= MAX_SOURCE_BYTES:
        stored = path.read_bytes()
        if hashlib.sha256(stored).hexdigest() == expected:
            return stored
    if paths["raw"].is_file():
        try:
            previous, _ = S.slim(_read_source(paths["raw"]))
        except (PullError, D.DslError, RecursionError):
            return None
        stored = S.dumps(previous).encode("utf-8")
        if hashlib.sha256(stored).hexdigest() == expected:
            return stored
        # Both legacy copies lost their original key order. Equality alone cannot recover
        # the bytes referenced by the canon, and treating this as a revision would erase raw.
        if incoming_slim is not None and C.dumps(previous).encode("utf-8") == incoming_slim:
            raise PullError("Нельзя подтвердить прежний хеш требования по slim или raw. "
                            "Восстановите исходный файл требования из git или передайте полный экспорт Pixso. "
                            "Сырой экспорт и канон сохранены.")
    return None


def requirement_data(root: Path, manifest: dict, frame: Optional[dict], slim_doc: dict, *,
                     protect_raw: bool = False) -> tuple[bytes, str]:
    """Sort object keys for new requirements, retaining the pinned bytes of older tracks."""
    data = C.dumps(slim_doc).encode("utf-8")
    sha = hashlib.sha256(data).hexdigest()
    previous = (frame or {}).get("requirement") or {}
    expected = previous.get("sha256")
    if previous.get("kind") == "pixso" and expected and expected != sha:
        # Legacy pulls used source order. The incoming export itself may be the only intact copy.
        legacy = S.dumps(slim_doc).encode("utf-8")
        if hashlib.sha256(legacy).hexdigest() == expected:
            return legacy, expected
        stored = _verified_slim(TR.frame_paths(root, manifest, frame["name"]), expected, data if protect_raw else None)
        if stored is not None and len(stored) == len(data):
            if C.dumps(json.loads(stored)).encode("utf-8") == data:
                return stored, expected
    return data, sha


def pull_frames(root: Path, track: str, sources: List[FrameInput], now: Optional[str] = None) -> List[Dict[str, Any]]:
    """One new or existing frame, or a set of existing frames committed together."""
    root = Path(root)
    migration = None
    try:
        manifest = TR.load(root, track)
        created = manifest is None
        if created:
            manifest = TR.new_manifest(track, created=now)
        _check_targets(manifest, sources)
        first = TR.primary_frame(manifest)
        migrate = first is not None and first["dir"] == "." and first["name"] != sources[0].frame
        if migrate:
            LAY.check_target(root, track, first)
        results = []
        dirty = False
        with TR.FrameEdit(root, track) as edit:
            inputs = _snapshot_inputs(edit, sources)
            for source in sources:
                result, changed = _pull_frame(root, manifest, source, edit, inputs, now, created)
                results.append(result)
                dirty |= changed
            if migrate:
                migration = LAY.migrate(root, track, first)
                edit.undo.callback(migration.rollback)
            if dirty:
                TR.save(root, manifest)
    except (BL.BaselineError, LAY.LayoutError, TR.TrackError, OSError) as e:
        raise PullError(str(e)) from e

    if migration is not None:
        LAY.rewrite_paths(root, track, migration)
        LAY.rebuild_report(root, manifest, migration)
        out = results[0]
        message = migration.message(track, out["frame"])
        out["notes"].append(message)
        out["warnings"].extend(migration.warnings)
        out["layout"] = {"message": message, "movedFrame": migration.frame, "moved": migration.moved, "rewritten": migration.rewritten}
    return results


def _pull_frame(root: Path, manifest: dict, source: FrameInput, edit: TR.FrameEdit,
                inputs: Dict[Path, Path], now: Optional[str], created: bool) -> tuple[Dict[str, Any], bool]:
    track = manifest["track"]
    frame_name, frame_url = source.frame, source.frame_url
    dsl_path = inputs.get(source.dsl_path, source.dsl_path)
    raster_path = source.raster_path
    if raster_path is not None:
        raster_path = inputs.get(raster_path, raster_path)
    source_path = _rel(root, source.dsl_path)
    doc = _read_source(dsl_path)
    bytes_in = dsl_path.stat().st_size
    try:
        slim_doc, report = S.slim(doc)
    except D.DslError as e:
        raise PullError(f"{e}. Это не Pixso-экспорт (или не тот формат: плоский список узлов без "
                        f"pixTreeDslNodes пока не поддержан; Figma-экспорты — отдельная задача)")

    if source.dsl_kind == "slim" and doc != slim_doc:
        raise PullError(f"кадр «{frame_name}»: файл содержит данные полного экспорта. Проверьте dslKind")
    existing = next((f for f in manifest["frames"] if f["name"] == frame_name), None)
    if existing is not None:
        TR.check_frame_storage(root, manifest, frame_name)
    # An original export can become identical to slim when its last editor field is removed.
    original = (existing or {}).get("rawSource")
    is_slim = source.dsl_kind == "slim" or (source.dsl_kind is None and source_path != original and doc == slim_doc)
    slim_bytes, sha = requirement_data(root, manifest, existing, slim_doc, protect_raw=is_slim)
    prev_req = (existing or {}).get("requirement") or {}
    same_source = existing is not None and prev_req.get("sha256") == sha and existing.get("frameUrl") == frame_url
    unchanged = same_source and TR.requirement_status(root, manifest, frame_name) == "ok"
    revision = False
    if existing is not None and not same_source and not existing.get("stateOf"):
        bs_path = TR.frame_paths(root, manifest, frame_name)["buildState"]
        built, why = ST.frame_built(bs_path)
        if why:
            raise PullError(f"кадр «{frame_name}»: {bs_path.name} не читается ({why}) — собран ли кадр, не понять, а собранный новый экспорт "
                            f"не перезаписывает. Верни файл из git или удали его (сборка начнётся с первой секции) и повтори pull; ничего не изменено")
        revision = built and bool(prev_req)

    warnings: List[str] = list(report["warnings"])
    notes: List[str] = []
    invalidated: List[str] = []
    stale: List[str] = []
    retired: Optional[BL.Retirement] = None
    raster_res = None
    if revision:
        # A single input may be inside the retiring family under another spelling of its path.
        if raster_path is not None and not inputs:
            staged = edit.temporary()
            shutil.copyfile(raster_path, staged)
            raster_path = staged
        retired = BL.retire(root, manifest, existing, now or TR.now_iso())
        edit.undo.callback(retired.rollback)
        BL.record(existing, retired)
        notes.append(retired.message(frame_name))

    # Register before computing paths: the second frame changes the track layout.
    current = existing or TR.upsert_frame(manifest, frame_name, frameUrl=frame_url)
    paths = TR.frame_paths(root, manifest, frame_name)
    req_path, raw_path = paths["requirement"], paths["raw"]
    if not paths["dir"].exists():
        paths["dir"].mkdir(parents=True)
        edit.undo.callback(_drop_new_frame, paths["dir"])

    if not unchanged:
        edit.write(req_path, slim_bytes)
        if prev_req and prev_req.get("sha256") != sha and retired is None:
            canon = paths["canonical"]
            if canon.is_file():
                edit.remove(canon)
                invalidated.append(canon.name)
            stale = [n for n in STALE_ARTIFACTS if (paths["dir"] / n).is_file()]
            if stale:
                warnings.append("требование изменилось, а артефакты поверх него остались: " + ", ".join(stale)
                                + " — они устарели (план придётся пересмотреть и подписать заново)")
        if existing is not None and not same_source and retired is None:
            current.pop("frameBox", None)
            previous_goal = current.pop("raster", None)
            if previous_goal and raster_path is None:
                if previous_goal in ("visual-requirements.png", "visual-requirements.jpg"):
                    edit.remove(paths["raster"])
                invalidated.append(previous_goal)
                warnings.append("Макет изменился. Прежний растр отвязан, прикрепите новое изображение через rasterPath.")
        current.update(frameUrl=frame_url, requirement={
            "kind": "pixso", "path": req_path.relative_to(paths["dir"]).as_posix(), "sha256": sha,
            "pulledAt": now or TR.now_iso()})

    previous_raw = retired.target / TR.RAW_FILE if retired else raw_path
    if is_slim and prev_req.get("sha256") == sha and previous_raw.is_file():
        if retired:
            staged = edit.temporary()
            shutil.copyfile(previous_raw, staged)
            edit.replace(raw_path, staged)
        raw_saved, raw_bytes = True, raw_path.stat().st_size
        if source.dsl_kind is None and source.dsl_path != req_path and raw_bytes != len(slim_bytes):
            warnings.append("Файл совпадает со slim, сохранён прежний полный экспорт. "
                            "Если это новый исходный DSL, повторите pull с dslKind: export.")
    else:
        raw_saved, raw_bytes = _save_raw(edit, raw_path, doc, warnings)
        if raw_saved and source.dsl_kind != "slim":
            current["rawSource"] = source_path
        else:
            current.pop("rawSource", None)
    if raster_path is not None:
        raster_res = TR.attach_raster(root, manifest, frame_name, raster_path, edit=edit)

    for other in TR.list_tracks(root):
        if other == track:
            continue
        om, _ = TR.load_safe(root, other)
        for f in (om or {}).get("frames") or []:
            if f.get("frameUrl") == frame_url:
                warnings.append(f"этот кадр уже тянут в треке «{other}» (кадр «{f['name']}»): два трека на "
                                f"один URL — ошибка наименования, одна фича должна жить в одном треке")

    bytes_out = len(slim_bytes)
    ratio = round(bytes_in / bytes_out, 2) if bytes_out else None
    if ratio is not None and ratio < ALREADY_SLIM_RATIO and not report["diagnostics"]:
        notes.append(f"сжатие ×{ratio}: экспорт уже без лишней библиотеки (кадр выгружен вместе с нужными "
                     f"компонентами) — для маленького кадра это нормально")
    stats = dict(report["stats"], bytesIn=bytes_in, bytesRaw=raw_bytes, bytesOut=bytes_out, ratio=ratio)
    out: Dict[str, Any] = {
        "track": track, "frame": frame_name, "created": created, "unchanged": unchanged,
        "dir": _rel(root, paths["dir"]),
        "requirement": {"path": _rel(root, req_path), "kind": "pixso", "sha256": sha, "bytes": bytes_out},
        "raw": {"path": _rel(root, raw_path), "saved": raw_saved, "bytes": raw_bytes},
        "ratio": ratio, "stats": stats, "diagnostics": report["diagnostics"],
        "warnings": warnings, "notes": notes, "invalidated": invalidated, "stale": stale,
    }
    if raster_res is not None:
        out["rasterAttached"] = raster_res
    out["mode"] = "new" if existing is None else ("unchanged" if unchanged else ("revision" if retired is not None else "overwrite"))
    if retired is not None:
        out["version"] = retired.n
        out["revision"] = _revision_view(root, retired, slim_doc, sha, warnings)
    return out, not unchanged or raster_res is not None or current.get("rawSource") != original


def _revision_view(root: Path, retired: BL.Retirement, slim_doc: Any, sha: str, warnings: List[str]) -> Dict[str, Any]:
    """Схожесть новой версии с собранной и число регионов — по канону новой версии, построенному в памяти (на диск его пишет forge_ui_normalize)."""
    view: Dict[str, Any] = {"version": retired.n, "moved": list(retired.moved)}
    base = retired.target / TR.CANONICAL_FILE
    try:
        base_env = C.read_canonical(base)
        infer = bool(CFG.load(root)["config"]["layout"]["infer"])
        new_env = PX.normalize_doc(slim_doc, source_sha256=sha, infer_layout=infer)
        res = STS.compare(base_env, new_env, f"v{retired.n}", "new", gate=False)
    except (OSError, ValueError, RecursionError, D.DslError) as e:
        warnings.append(f"схожесть с собранной версией не посчитана ({str(e)[:160]}): регионы изменения покажет forge_ui_frame_baseline после "
                        f"forge_ui_normalize")
        return view
    view["similarity"] = res["similarity"]
    view["regions"] = {k: v for k, v in res["counts"].items() if k != "shared"}
    if res.get("_mismatch"):
        warnings.append("новая версия почти целиком другая (" + "; ".join(res["_mismatch"]) + "): это всё ещё ревизия собранного экрана; если на "
                        "самом деле это другой экран — заведи его отдельным кадром")
    return view
