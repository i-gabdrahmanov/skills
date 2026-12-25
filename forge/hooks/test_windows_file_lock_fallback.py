#!/usr/bin/env python3
"""test_windows_file_lock_fallback.py — регресс: fcntl (Unix-only) падал ImportError на Windows.

Находка Windows-аудита: безусловный `import fcntl` — модуля физически нет на Windows,
значит ImportError уже на загрузке модуля. Замок вынесен в ЕДИНЫЙ источник
`_project.append_locked` с platform-fallback'ом на msvcrt.locking, поэтому тест бьёт
именно по `_project`.

Тест эмулирует Windows in-process: sys.modules["fcntl"] = None форсит ImportError
при `import fcntl` (документированное поведение CPython), поддельный sys.modules
["msvcrt"] ловит вызовы вместо реального (которого на macOS/Linux физически нет).
Модуль грузится через importlib СВЕЖИМ — иначе моки в sys.modules теста не видны.
"""
from __future__ import annotations

import errno
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HOOKS = Path(__file__).resolve().parent


class _FakeMsvcrt(types.ModuleType):
    LK_NBLCK = 2
    LK_UNLCK = 0

    def __init__(self):
        super().__init__("msvcrt")
        self.calls: list[tuple[int, int, int]] = []

    def locking(self, fd, mode, nbytes):
        self.calls.append((fd, mode, nbytes))


def _load_module_without_fcntl(name: str, path: Path, fake_msvcrt: _FakeMsvcrt):
    spec = importlib.util.spec_from_file_location(f"{name}_win", path)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"fcntl": None, "msvcrt": fake_msvcrt}):
        spec.loader.exec_module(module)
    return module


class TestProjectLockFallback(unittest.TestCase):
    def test_replace_retries_windows_sharing_errors_only_and_stops_on_persistent_error(self):
        mod = _load_module_without_fcntl("project", HOOKS / "_project.py", _FakeMsvcrt())
        busy = PermissionError("open reader")
        busy.winerror = 5
        with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.os, "replace") as replace:
            replace.side_effect = [busy, None]
            mod.replace_file("tmp", "manifest")
            self.assertEqual(replace.call_count, 2)
            replace.reset_mock()
            replace.side_effect = PermissionError("no write access")
            with self.assertRaises(PermissionError):
                mod.replace_file("tmp", "manifest")
            replace.assert_called_once()
            replace.side_effect = busy
            with self.assertRaises(PermissionError):
                mod.replace_file("tmp", "manifest")

    def test_loads_without_fcntl_and_uses_msvcrt(self):
        fake = _FakeMsvcrt()
        mod = _load_module_without_fcntl("project", HOOKS / "_project.py", fake)
        self.assertIsNone(mod.fcntl, "должен деградировать в None, не пробросить ImportError")

    def test_append_locked_locks_and_unlocks_via_msvcrt(self):
        fake = _FakeMsvcrt()
        mod = _load_module_without_fcntl("project", HOOKS / "_project.py", fake)
        with tempfile.TemporaryDirectory() as td:
            p = str(Path(td) / "sub" / "agents.log")  # dirname создаётся append_locked
            mod.append_locked(p, "line1\n")
            self.assertEqual(Path(p).read_text(encoding="utf-8"), "line1\n")
        self.assertIn((mock.ANY, fake.LK_NBLCK, 1), fake.calls)
        self.assertIn((mock.ANY, fake.LK_UNLCK, 1), fake.calls)

    def test_contention_retries_but_does_not_write_after_timeout(self):
        fake = _FakeMsvcrt()
        mod = _load_module_without_fcntl("project", HOOKS / "_project.py", fake)
        busy = OSError(errno.EACCES, "locked")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "events.jsonl"
            with mock.patch.object(fake, "locking", side_effect=[busy, None, None]) as lock:
                mod.append_locked(path, "first\n")
                self.assertEqual([c.args[1] for c in lock.call_args_list], [fake.LK_NBLCK, fake.LK_NBLCK, fake.LK_UNLCK])
            with mock.patch.object(fake, "locking", side_effect=busy) as lock, \
                    mock.patch.object(mod.time, "monotonic", side_effect=[0, 11]), self.assertRaises(OSError):
                mod.append_locked(path, "late\n")
            lock.assert_called_once()
            self.assertEqual(path.read_text(encoding="utf-8"), "first\n")


if __name__ == "__main__":
    unittest.main()
