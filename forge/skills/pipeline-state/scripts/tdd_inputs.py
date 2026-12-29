"""Привязка результата проверки к плану и файлам конкретной задачи."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys

from _util import task_docs_dir
import forge_events as FE

_FP = str(Path(__file__).resolve().parents[2] / "feature-pipeline" / "scripts")
if _FP not in sys.path:
    sys.path.insert(0, _FP)
import check_acceptance as acceptance
import check_build
import pipeline_phases as phases


def validate_command(project: Path, feature: str, step: str, argv: list[str]) -> None:
    """Разобрать параметры тем же парсером, которым воспользуется сам гейт."""
    import check_tests_red
    red = phases.test_task_id(step)
    parser = (check_tests_red if red else acceptance).argument_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        raise ValueError(f"{step}: неверные параметры гейта") from exc
    if (project / args.root).resolve() != project:
        raise ValueError(f"{step}: --root должен указывать на {project}")
    plan = task_docs_dir(project, "feature-pipeline", feature) / "task-plan.json"
    if (project / args.plan).resolve() != plan.resolve():
        raise ValueError(f"{step}: требуется план фичи {feature} — {plan}")
    if args.task != (red or phases.build_task_id(step)):
        raise ValueError(f"{step}: неверная задача --task")
    if not red and (args.list or args.expect != "green"):
        raise ValueError(f"{step}: требуется проверка --expect green")


def _digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def snapshot(project: Path, skill: str, feature: str, step: str) -> dict:
    task_id = phases.test_task_id(step) or phases.build_task_id(step)
    plan_path = task_docs_dir(project, skill, feature) / "task-plan.json"
    plan = json.loads(plan_path.read_bytes())
    if not isinstance(plan, dict) or plan.get("feature_slug") not in (None, feature):
        raise ValueError(f"План не соответствует фиче {feature}")
    tasks = [t for t in plan.get("tasks", []) if isinstance(t, dict) and t.get("id") == task_id]
    if len(tasks) != 1:
        raise ValueError(f"В плане {feature} нужна одна задача {task_id}")
    task = tasks[0]
    origin = FE.origin(project, skill, feature, f"04-test-{task_id}") or {}
    paths = {project / p for p in origin.get("test_files", []) if isinstance(p, str)}
    for ac, entries in acceptance.scan(project, feature).items():
        if ac.startswith(f"{feature}:{task_id}."):
            paths.update(project / entry["file"] for entry in entries)
    for artifact in task.get("artifacts") or []:
        if not isinstance(artifact, str) or not artifact:
            continue
        path = check_build.find_artifact(project, artifact)
        if path is not None:
            paths.add(path)
    sources, tests = {}, {}
    for path in paths:
        relative = path.resolve().relative_to(project).as_posix()
        if path.is_file():
            group = tests if "/src/test/" in "/" + relative else sources
            group[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"plan": _digest([skill, feature, task]), "tests": _digest(tests),
            "sources": _digest(sources)}
