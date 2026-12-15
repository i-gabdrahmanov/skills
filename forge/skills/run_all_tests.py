#!/usr/bin/env python3
"""run_all_tests.py — единый прогон всех test_*.py по всем скиллам (CI-вход).

Раньше тесты жили только в feature-pipeline и запускались вручную. Этот раннер
дискаверит test_*.py во всех skills/*/scripts, в hooks/ (hooks/test_*.py +
hooks/tests/test_*.py) И в корне extension'а (обвязка вроде cleanup-legacy.sh),
и гоняет их текущим интерпретатором. Юнит-тесты хуков раньше не гонялись ни одним
раннером — каталог hooks/tests/ молча гнил; тесты корня — та же история.

Usage:
    python3 skills/run_all_tests.py [--skill <name>] [-q]
    python3 skills/run_all_tests.py --skill hooks   # только тесты хуков
    python3 skills/run_all_tests.py --skill root    # только тесты корня extension'а
Требует Python 3.9+ (пол пинится test_python_floor.py).
Exit: 0 — все зелёные, 1 — есть упавшие.
"""
from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent  # …/skills
REPO = ROOT.parent                       # корень репо (родитель skills/ и hooks/)
HOOKS = REPO / "hooks"                    # тесты хуков живут вне skills/


def _hooks_tests() -> list[Path]:
    """Юнит-тесты хуков: hooks/test_*.py + hooks/tests/test_*.py.
    Раньше они не гонялись ни одним раннером — каталог hooks/tests/ молча гнил."""
    if not HOOKS.is_dir():
        return []
    found = list(HOOKS.glob("test_*.py")) + list(HOOKS.glob("tests/test_*.py"))
    return sorted(found)


def _root_tests() -> list[Path]:
    """Тесты обвязки в корне репо (test_cleanup_legacy.py, test_pick_python.sh и т.п.).
    Лежат вне skills/ и hooks/, поэтому в дискавери попадают отдельной веткой.

    Тут же .sh: часть обвязки — сам shell (выбор интерпретатора в _pick_python.sh,
    установщики), и её тесты естественнее писать на bash. Раньше маска была только
    *.py, и такой тест молча не гонялся бы ни одним раннером."""
    return sorted(REPO.glob("test_*.py")) + sorted(REPO.glob("test_*.sh"))


def discover(skill: str | None) -> list[Path]:
    if skill == "hooks":
        return _hooks_tests()
    if skill == "root":
        return _root_tests()
    skills_tests = sorted(ROOT.glob(f"{skill}/**/test_*.py" if skill else "*/**/test_*.py"))
    if skill:
        return skills_tests
    return skills_tests + _hooks_tests() + _root_tests()


def _pollution_snapshot() -> dict[str, str]:
    """Гард изоляции тестов: runtime-каталог репо ground/ не должен меняться прогоном
    тестов. Прецедент: смоук-хук с пустым stdin без tmp-cwd дописывал мусор в боевой
    рантайм-каталог вместо временного."""
    snap: dict[str, str] = {}
    for base in (REPO / "ground",):
        if base.is_dir():
            for p in sorted(base.rglob("*")):
                if p.is_file():
                    snap[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--skill", default=None, help="ограничить одним скиллом")
    ap.add_argument("-q", "--quiet", action="store_true")
    args = ap.parse_args()

    tests = discover(args.skill)
    if not tests:
        print("Тесты не найдены", file=sys.stderr)
        return 1

    pollution_before = _pollution_snapshot()
    passed, failed = [], []
    for t in tests:
        # .sh гоняем bash'ем, а не sys.executable: он же и предмет теста (process
        # substitution, массивы) — sh/dash их не потянет.
        argv = ["bash", str(t)] if t.suffix == ".sh" else [sys.executable, "-X", "utf8", str(t)]
        r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace")
        rel = t.relative_to(REPO)
        if r.returncode == 0:
            passed.append(rel)
            if not args.quiet:
                print(f"  ✅ {rel}")
        else:
            failed.append(rel)
            print(f"  ❌ {rel}")
            tail = (r.stderr or r.stdout).strip().splitlines()[-4:]
            for ln in tail:
                print(f"       {ln}")

    pollution_after = _pollution_snapshot()
    if pollution_after != pollution_before:
        changed = sorted(set(pollution_after.items()) ^ set(pollution_before.items()))
        print("\n❌ ИЗОЛЯЦИЯ НАРУШЕНА: тесты изменили runtime-каталог репо (ground/):")
        for path, digest in changed:
            print(f"   {path} (sha256={digest})")
        print("   Тест обязан писать в tmp (cwd=tmp).")
        failed.append(Path("pollution-guard"))

    print(f"\n=== PASS={len(passed)} FAIL={len(failed)} (всего {len(tests)}) ===")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
