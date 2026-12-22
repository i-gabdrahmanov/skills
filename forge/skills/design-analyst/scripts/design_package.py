#!/usr/bin/env python3
"""Build and verify portable, versioned design evidence. Python 3.9+, stdlib only."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile

HOOKS = Path(__file__).resolve().parents[3] / "hooks"
sys.path.insert(0, str(HOOKS))
import forge_ui_log as LOG


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def inside(base, relative):
    if (not isinstance(relative, str) or not relative.strip() or Path(relative).is_absolute()
            or ".." in Path(relative).parts or "\\" in relative or ":" in relative):
        raise ValueError("Нужен относительный путь файла")
    path = (base / relative).resolve()
    path.relative_to(base.resolve())
    return path


def validate_frames(frames):
    if not isinstance(frames, list) or not frames:
        raise ValueError("Нужен непустой список frames")
    ids = []
    for frame in frames:
        if (not isinstance(frame, dict) or not isinstance(frame.get("id"), str)
                or not re.fullmatch(r"UI-[0-9]{2,61}", frame["id"])):
            raise ValueError("Кадру нужен стабильный ID UI-01")
        ids.append(frame["id"])
        if not isinstance(frame.get("name"), str) or not frame["name"].strip():
            raise ValueError("Нужно имя кадра")
        if frame.get("kind") not in ("screen", "state", "modal", "responsive"):
            raise ValueError("Неизвестный kind")
        if frame.get("format") not in ("pixso-dsl", "figma-export", "image-only"):
            raise ValueError("Неизвестный format")
        if not isinstance(frame.get("limitations", []), list) or any(
                not isinstance(x, str) for x in frame.get("limitations", [])):
            raise ValueError("limitations должен быть списком строк")
        url = frame.get("url")
        if url is not None and (not isinstance(url, str) or not url.startswith("https://")):
            raise ValueError("url должен быть исходной HTTPS-ссылкой или null")
    if len(set(ids)) != len(ids):
        raise ValueError("Повторяющийся ID кадра")
    parents = {f["id"]: f.get("parent") for f in frames}
    for frame_id in ids:
        seen = set()
        current = frame_id
        while current is not None:
            if current not in parents or current in seen:
                raise ValueError("Неизвестный parent или цикл связей кадров")
            seen.add(current)
            current = parents[current]


def pixso_import_problems(frames):
    """Check the whole batch before a first pull can create a partial track."""
    owners = {}
    problems = []
    for frame in frames:
        if frame["format"] != "pixso-dsl":
            continue
        url = frame.get("url")
        if not url or not re.fullmatch(r"https://\S+", url):
            problems.append(f"{frame['id']}: для импорта Pixso нужна ссылка на кадр")
        elif url in owners:
            problems.append(f"{frame['id']} и {owners[url]}: одинаковый URL кадра Pixso")
        else:
            owners[url] = frame["id"]
    return problems


def validate_content(path, role):
    data = path.read_bytes()
    if not data:
        raise ValueError("Пустой файл: " + path.name)
    if role == "source":
        value = read_json(path)
        if not isinstance(value, (dict, list)) or not value:
            raise ValueError("Структурный экспорт должен содержать JSON объект или список")
    if role == "image" and not (data.startswith(b"\x89PNG\r\n\x1a\n") or data.startswith(b"\xff\xd8\xff")):
        raise ValueError("Изображение должно быть PNG/JPEG: " + path.name)
    return data


def build(story_dir, descriptor):
    descriptor = Path(descriptor).resolve()
    spec = read_json(descriptor)
    if not isinstance(spec.get("task"), str) or not spec["task"].strip():
        raise ValueError("Нужен task")
    validate_frames(spec.get("frames"))
    design = Path(story_dir).resolve() / "design"
    if (design / "manifest.json").exists():
        active = read_json(design / "manifest.json")
        if active.get("schemaVersion") != 1 or active.get("task") != spec["task"]:
            raise ValueError("Существующий пакет относится к другой задаче или версии схемы")
    revisions = design / "revisions"
    revisions.mkdir(parents=True, exist_ok=True)
    numbers = [int(p.name) for p in revisions.iterdir() if p.name.isdigit()]
    revision = max(numbers, default=0) + 1
    relative_revision = "revisions/" + str(revision).zfill(4)
    destination = design / relative_revision
    frames = []
    # Staging is on the same filesystem; failed builds never replace the active manifest.
    with tempfile.TemporaryDirectory(prefix=".package-", dir=str(design)) as tmp:
        staging = Path(tmp)
        for original in spec["frames"]:
            frame = {key: original.get(key) for key in ("id", "name", "kind", "parent", "url", "nodeId", "format")}
            frame["limitations"] = original.get("limitations", [])
            frame["assets"] = []
            if not isinstance(original.get("assets", []), list):
                raise ValueError("assets должен быть списком путей")
            entries = [("source", original.get("source")), ("image", original.get("image"))]
            entries += [("asset", x) for x in original.get("assets", [])]
            for index, (role, raw_path) in enumerate(entries):
                if raw_path is None and role != "asset":
                    frame[role] = None
                    continue
                source = inside(descriptor.parent, raw_path)
                data = validate_content(source, role)
                suffix = ".json" if role == "source" else source.suffix.lower()
                local = Path("frames") / frame["id"] / (role + "-" + str(index) + suffix)
                target = staging / local
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                record = {"path": relative_revision + "/" + local.as_posix(),
                          "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
                if role == "asset":
                    frame["assets"].append(record)
                else:
                    frame[role] = record
            frames.append(frame)
        manifest = {"schemaVersion": 1, "task": spec["task"], "revision": revision,
                    "packagedAt": datetime.now(timezone.utc).isoformat(), "frames": frames}
        write_json(staging / "manifest.json", manifest)
        staging.rename(destination)
    active_tmp = design / ".manifest.tmp"
    try:
        shutil.copyfile(destination / "manifest.json", active_tmp)
        active_tmp.replace(design / "manifest.json")
    finally:
        active_tmp.unlink(missing_ok=True)
    return check(story_dir)


def check(story_dir):
    design = Path(story_dir).resolve() / "design"
    active = inside(design, "manifest.json").read_bytes()
    manifest = json.loads(active)
    if manifest.get("schemaVersion") != 1:
        raise ValueError("Неподдерживаемая версия пакета")
    revision = manifest.get("revision")
    if not isinstance(revision, int) or revision < 1:
        raise ValueError("Неверная ревизия")
    validate_frames(manifest.get("frames"))
    archived = read_json(inside(design, f"revisions/{revision:04d}/manifest.json"))
    if archived != manifest:
        raise ValueError("Текущий manifest не совпадает с сохранённой ревизией")
    problems = []
    for frame in manifest["frames"]:
        for limitation in frame.get("limitations", []):
            problems.append(frame["id"] + ": " + limitation)
        for role in ("source", "image", "assets"):
            records = frame[role] if role == "assets" else [frame.get(role)]
            if not isinstance(records, list):
                raise ValueError("assets должен быть списком файлов")
            for record in records:
                if record is None:
                    problems.append(frame["id"] + ": отсутствует " + role)
                    continue
                if not isinstance(record, dict) or not isinstance(record.get("path"), str):
                    raise ValueError(f"{frame['id']}: недопустимый путь {role}")
                path = inside(design, record["path"])
                data = validate_content(path, role)
                if hashlib.sha256(data).hexdigest() != record["sha256"] or len(data) != record["bytes"]:
                    problems.append(frame["id"] + ": файл изменён: " + record["path"])
        if frame["format"] == "image-only":
            problems.append(frame["id"] + ": только изображение, точный импорт не подтверждён")
    return {"task": manifest["task"], "revision": revision, "frames": len(manifest["frames"]),
            "filesComplete": not problems, "problems": problems,
            "pixsoImportProblems": pixso_import_problems(manifest["frames"]),
            "manifestSha256": hashlib.sha256(active).hexdigest()}


def stage(story_dir, project, expected_sha):
    """Copy only the verified active revision into a content-addressed inbox."""
    project = Path(project).resolve(strict=True)
    design = Path(story_dir).resolve() / "design"
    verified = check(story_dir)
    if not verified["filesComplete"] or verified["manifestSha256"] != expected_sha:
        raise ValueError("Неполный пакет или изменился SHA-256 проверенного manifest")
    if verified["pixsoImportProblems"]:
        raise ValueError("; ".join(verified["pixsoImportProblems"]))
    inbox = inside(project, ".forge-ui/inbox")
    inbox.mkdir(parents=True, exist_ok=True)
    target = inbox / expected_sha
    if target.is_symlink() or (target / "design").is_symlink():
        raise ValueError("Недопустимая ссылка в inbox")
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=inbox) as tmp:
            staged = Path(tmp) / "package"
            manifest = read_json(inside(design, "manifest.json"))
            revision = Path("revisions") / f"{verified['revision']:04d}"
            files = {Path("manifest.json"), revision / "manifest.json"}
            for frame in manifest["frames"]:
                for record in [frame["source"], frame["image"], *frame["assets"]]:
                    relative = Path(record["path"])
                    if ".." in relative.parts or revision not in relative.parents:
                        raise ValueError("Файл вне проверенной ревизии")
                    files.add(relative)
            for relative in files:
                destination = staged / "design" / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(inside(design, relative.as_posix()), destination)
            if check(staged) != verified:
                raise ValueError("Пакет изменился при переносе")
            staged.rename(target)
    if check(target) != verified:
        raise ValueError("Копия пакета в inbox не совпадает с проверенной ревизией")
    return dict(verified, designPath=(target / "design").relative_to(project).as_posix())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("build", "check", "stage"))
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--story-dir", required=True, type=Path)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--project", type=Path, help="корень фронт-проекта для диагностических логов")
    args = parser.parse_args(argv)
    if args.command == "build" and args.input is None:
        parser.error("build требует --input")
    if args.command == "stage" and not (args.project and args.manifest_sha256):
        parser.error("stage требует --project и --manifest-sha256 из check")
    try:
        log_root = args.project.resolve() if args.project else LOG.project_for(args.story_dir)
        def operation():
            if args.command == "stage":
                return stage(args.story_dir, args.project, args.manifest_sha256)
            return build(args.story_dir, args.input) if args.command == "build" else check(args.story_dir)
        result = LOG.invoke(log_root, "analysis", "design_package." + args.command,
                            {"task": args.story_dir.name}, operation)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["filesComplete"] else 2
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
        print("Ошибка пакета: " + str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
