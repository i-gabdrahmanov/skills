"""ingest/normalize.py — forge_ui_normalize: требование кадра → каноническая модель в папке кадра.

Единственная точка входа нормализации (INV-B2): формат определяет код по содержимому файла, агент
адаптер не выбирает и `outPath` не передаёт — канон всегда ложится в папку своего кадра. Файл
требования сверяется с хешем из манифеста: изменённый мимо pull файл (stale) нормализовать нельзя —
канон строился бы по одному, а манифест и подпись плана ссылались бы на другое.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from .. import canon as C
from .. import config as CFG
from .. import svg_assets as SA
from .. import track as TR
from .. import data_quality as DQ
from ..pixso import dsl as D
from . import art as AR
from . import detect
from . import layout as LY
from . import pixso as PX

FIGMA_PENDING = ("формат {fmt} распознан, но адаптера пока нет (задача X.2: нужны обезличенные образцы "
                 "экспорта Figma). Pixso-экспорт кадра берёт forge_ui_pixso_pull")


class NormalizeError(ValueError):
    pass


def normalize_frame(root: Path, track: str, frame: Optional[str] = None) -> Dict[str, Any]:
    root = Path(root)
    try:
        manifest = TR.load(root, track)
    except TR.TrackError as e:
        raise NormalizeError(str(e))
    if manifest is None:
        raise NormalizeError(f"трека «{track}» нет — сначала forge_ui_pixso_pull")
    try:
        f = TR.get_frame(manifest, frame)
        TR.check_frame_storage(root, manifest, f["name"])
    except (TR.TrackError, OSError) as e:
        raise NormalizeError(str(e))
    if not f.get("requirement"):
        raise NormalizeError(f"у кадра «{f['name']}» нет требования — сначала forge_ui_pixso_pull")
    status = TR.requirement_status(root, manifest, f["name"])
    paths = TR.frame_paths(root, manifest, f["name"])
    if status == "missing":
        raise NormalizeError(f"файла требования {paths['requirement'].name} нет — тяните кадр заново (forge_ui_pixso_pull)")
    if status == "stale":
        raise NormalizeError(f"{paths['requirement'].name} изменён мимо pull: хеш не совпал с манифестом. "
                             f"Канон строился бы по одному файлу, а подпись плана ссылалась бы на другой — "
                             f"тяните кадр заново (forge_ui_pixso_pull)")
    fmt, why, doc = detect.detect_file(paths["requirement"])
    if fmt is None:
        raise NormalizeError(f"формат требования не распознан ({why}): угадывать макет нельзя")
    if fmt != "pixso":
        raise NormalizeError(FIGMA_PENDING.format(fmt=fmt))
    infer = bool(CFG.load(root)["config"]["layout"]["infer"])      # off/false — модуль раскладки не вызывается
    try:
        env = PX.normalize_doc(doc, source_sha256=f["requirement"]["sha256"], infer_layout=infer)
        written = C.write_canonical(paths["canonical"], env)
    except (D.DslError, ValueError) as e:
        raise NormalizeError(str(e))
    stats = written["stats"]
    quality = DQ.describe(stats)
    out = {
        "track": track, "frame": f["name"], "format": fmt,
        "canonical": paths["canonical"].resolve().relative_to(root.resolve()).as_posix(),
        "bytes": paths["canonical"].stat().st_size,
        "rootId": written["root"]["id"], "rootHash": C.subtree_hash(written["root"]),
        "weight": C.weight(written["root"]),
        "stats": {k: v for k, v in stats.items() if k not in ("warnings", "layout")},
        "warnings": list(stats.get("warnings", [])) + ([quality["summary"]] if quality["incomplete"] else []),
        "dataQuality": quality,
    }
    art = SA.summary(AR.collect_vector_art(written["root"]), paths["assets"])   # иллюстрации без .svg видны сразу
    if art:
        out["art"] = art
    lay = LY.summary(stats.get("layout") or {})        # подробности (список unproven) — в каноне, не в контексте модели
    if lay:
        out["layout"] = lay
    return out

