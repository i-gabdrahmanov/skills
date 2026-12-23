#!/usr/bin/env python3
"""Тесты hooks/state-write-guard.py (BLOCKER-1): запрет прямой записи в control-plane state."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "state-write-guard.py"


def _run(tool_name: str, tool_input: dict):
    payload = json.dumps({"hook_event_name": "PreToolUse", "cwd": ".",
                          "tool_name": tool_name, "tool_input": tool_input})
    return subprocess.run([sys.executable, str(HOOK)], input=payload,
                          capture_output=True, text=True, timeout=30)


def _write(path: str):
    return _run("write_file", {"file_path": path})


def _bash(cmd: str):
    return _run("run_shell_command", {"command": cmd})


class TWriteVector(unittest.TestCase):
    def test_block_manifest(self):
        r = _write("ground/statements/feature-pipeline/f1/manifest.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_ui_guard_cache(self):
        # кеш подписи плана ui-guard: подложенный ok снял бы проверку подписи (тот же класс, что подложенное согласие)
        rel = "ground/statements/forgeui/STOR-1/ui-guard-cache.json"
        self.assertEqual(_write(rel).returncode, 2)
        self.assertEqual(_run("Write", {"file_path": "/tmp/any/" + rel}).returncode, 2)
        self.assertEqual(_bash(f"echo '{{}}' > {rel}").returncode, 2)
        self.assertEqual(_bash(f"cp /tmp/x.json {rel}").returncode, 2)
        self.assertEqual(_bash(f"python3 -c \"open('{rel}','w').write('{{}}')\"").returncode, 2)
        self.assertEqual(_write("ground/statements/forgeui/STOR-1/ui-guard-cache.json.123.tmp").returncode, 2)
        # соседние файлы прогона и чужие каталоги — не затронуты
        self.assertEqual(_write("ground/statements/forgeui/STOR-1/notes.md").returncode, 0)
        self.assertEqual(_write("docs/ui-guard-cache.json").returncode, 0)

    def test_block_approvals(self):
        r = _write("ground/approvals/human-approval.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_pipeline_json(self):
        r = _write("ground/pipeline.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_policy_json(self):
        # policy.json — канонический v2 project-wide config (build/jira/conventions/...).
        # Прямой Write со скомплектованным JSON обходит провенанс config.py: тот читает
        # файл и применяет как есть. Легитимный путь записи — config.py (Bash→python).
        r = _write("ground/policy.json")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("control-plane", r.stderr)

    def test_block_feature_gates_json(self):
        # feature-gates.json — live gate-флаги (gates.X.Y), читаются pipeline_phases.py и
        # _phase_eligibility.py. Прямой Write со скомплектованным JSON обходит провенанс
        # config.py: легитимный путь записи — config.py set gates.* (Bash→python).
        r = _write("ground/feature-gates.json")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("control-plane", r.stderr)

    def test_block_feature_gates_json_absolute_path(self):
        # абсолютный путь (как приходит от payload из сессии): lookbehind должен сматчить
        # после разделителя '/', а не только в начале строки.
        r = _run("Write", {"file_path": "/tmp/any/ground/feature-gates.json"})
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_feature_gates_json_bash_redirect(self):
        # Bash-вектор: echo > ground/feature-gates.json — тот же класс обхода
        r = _bash("echo '{}' > ground/feature-gates.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_risk_policy_json_always(self):
        # risk-policy.json — control-plane файл ХАРНЕСА (co-located с хуками).
        # Должен быть защищён ВСЕГДА (даже вне активного прогона), т.к. это кодовая
        # константа, а не derived state. Покрывает оба layout-варианта: hooks/risk-policy.json
        # (legacy/extension) и .gigacode/hooks/risk-policy.json (deployed).
        for path in ("hooks/risk-policy.json", ".gigacode/hooks/risk-policy.json"):
            r = _run("Write", {"file_path": path})
            self.assertEqual(r.returncode, 2, f"{path}: expected block, got rc={r.returncode}\nstderr={r.stderr}")

    def test_block_manifest_explicit(self):
        # per-feature manifest.json — альтернатива из списка CP_PATTERNS (тот же класс,
        # что pipeline.json: подделанный Write со всеми шагами completed снимал бы прогон).
        # Покрываем явным тестом, чтобы регрессия в regex-движке (исчезновение альтернативы)
        # не открыла обход.
        r = _write("ground/statements/forgefix/STOR-1/manifest.json")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("control-plane", r.stderr)

    def test_block_overrides(self):
        r = _write("ground/statements/forgefix/f1/overrides/subagent-origin.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_gates(self):
        r = _write("ground/statements/feature-pipeline/f1/gates/04-build-T1.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_origins(self):
        r = _write("ground/statements/feature-pipeline/f1/_origins/04-build-T1.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_judges(self):
        # подделанный вердикт с produced_by:"run_judge" прошёл бы провенанс update._check_judges
        r = _write("ground/statements/feature-pipeline/f1/judges/brd-judge.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_phase_gate(self):
        # gate.json читает phase-lock gate-guard — подделка снимала бы фазовую блокировку
        r = _write("ground/phases/f1/gate.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_phase_defs_legacy_path(self):
        r = _write("ground/phases/phase-defs.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_evals_json(self):
        # evals.json — кэш EDD (eval-guard читает status:passed); прямой Write со всеми passed
        # снимал бы eval-гейт (тот же класс, что judges/gates)
        r = _write("ground/statements/feature-pipeline/f1/evals.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_double_slash_bypass(self):
        # ground//pipeline.json пишет в тот же файл, но обходил бы CP-regex без нормализации
        r = _write("ground//pipeline.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_dot_segment_bypass(self):
        r = _write("ground/./pipeline.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_dotdot_traversal_bypass(self):
        r = _write("ground/statements/feature-pipeline/f1/../f1/manifest.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_edit_tool_too(self):
        r = _run("edit", {"file_path": "ground/statements/feature-pipeline/f1/manifest.json"})
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_pass_normal_src(self):
        r = _write("src/main/java/com/x/Foo.java")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_pass_regular_ground_doc(self):
        # прочие файлы в ground/ (не control-plane) — не наша забота
        r = _write("ground/brd-grounding/notes.md")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_block_journal(self):
        # журнал изменённых файлов пишет ТОЛЬКО хук file-journal — подделка Write-ом
        # перенаправляла бы скоуп восстановления rollback.py
        r = _write("ground/statements/feature-pipeline/f1/journal/files.jsonl")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_rollbacks_archive(self):
        # архив evidence отката — тоже control-plane (история инвалидированных доказательств)
        r = _write("ground/statements/feature-pipeline/f1/rollbacks/20260716-120000/gates/04-build-T1.json")
        self.assertEqual(r.returncode, 2, r.stderr)


class TBashVector(unittest.TestCase):
    def test_block_redirect_into_manifest(self):
        r = _bash("echo '{}' > ground/statements/feature-pipeline/f1/manifest.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_redirect_into_policy_json(self):
        # policy.json — project-wide v2-конфиг; легитимный писатель config.py (Bash→python).
        # Прямой echo>/tee сюда — обход провенанса.
        r = _bash("echo '{}' > ground/policy.json")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("control-plane", r.stderr)

    def test_block_python_c_open_write_into_policy_json(self):
        # inline-python через open(...,'w') — то же поведение, что и для pipeline.json
        r = _bash("python3 -c \"open('ground/policy.json','w').write('{}')\"")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_tee_into_approvals(self):
        r = _bash("echo x | tee ground/approvals/human-approval.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_python_c_open_write(self):
        r = _bash("python3 -c \"open('ground/statements/feature-pipeline/f1/manifest.json','w').write('{}')\"")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_pass_sanctioned_update_script(self):
        # легальный путь: update.py пишет manifest через open() ВНУТРИ python — в тексте команды
        # нет ни редиректа, ни литерала manifest.json → не блокируется
        r = _bash("python3 .gigacode/skills/pipeline-state/scripts/update.py "
                  "--skill feature-pipeline --feature f1 --step-id 04-build-T1 --status completed")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_pass_read_of_manifest(self):
        # чтение control-plane файла — можно (нет токена записи)
        r = _bash("cat ground/statements/feature-pipeline/f1/manifest.json")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_block_redirect_into_judges(self):
        r = _bash("echo '{}' > ground/statements/forgefix/f1/judges/coverage-judge.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_python_write_phase_gate(self):
        r = _bash("python3 -c \"open('ground/phases/f1/gate.json','w').write('{}')\"")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_redirect_into_evals(self):
        r = _bash("echo '{}' > ground/statements/feature-pipeline/f1/evals.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_redirect_double_slash(self):
        r = _bash("echo '{}' > ground//pipeline.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_pass_run_judge_ingest_command(self):
        # легальный путь вердикта: run_judge пишет judges/ внутри python — в тексте команды
        # нет ни редиректа, ни control-plane-пути → не блокируется
        r = _bash("python3 .gigacode/skills/feature-pipeline/scripts/run_judge.py brd feat "
                  "--from-output verdict.json --project-root .")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_pass_read_phase_gate(self):
        r = _bash("cat ground/phases/f1/gate.json")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_block_redirect_into_journal(self):
        r = _bash("echo '{}' >> ground/statements/feature-pipeline/f1/journal/files.jsonl")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_update_ref_forge_checkpoint(self):
        # подделка чекпойнт-ref перенаправила бы откат кода на выгодный коммит; deny безусловно
        r = _bash("git update-ref refs/forge/checkpoints/feat/02-sdd deadbeef")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_update_ref_forge_with_flags(self):
        r = _bash("git -C . update-ref refs/forge/checkpoints/feat/02-sdd deadbeef")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_pass_update_ref_other_namespace(self):
        # refs вне forge-namespace — не наша забота (их сторожат другие хуки/политика)
        r = _bash("git update-ref refs/heads/tmp deadbeef")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_block_dd_of_control_plane(self):
        r = _bash("dd if=/dev/null of=ground/pipeline.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_sed_inplace_manifest(self):
        r = _bash("sed -i.bak -e s/pending/completed/ "
                  "ground/statements/feature-pipeline/f1/manifest.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_truncate_journal(self):
        r = _bash("truncate -s 0 ground/statements/feature-pipeline/f1/journal/files.jsonl")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_clobber_redirect(self):
        # `>|` (noclobber override) — тот же редирект
        r = _bash("printf '{}' >| ground/pipeline.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_cp_over_manifest(self):
        r = _bash("cp /tmp/fake.json ground/statements/feature-pipeline/f1/manifest.json")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_mv_into_state_archive(self):
        """ground/archive/ — стейт завершённых прогонов: те же манифест/evidence/вердикты.

        Санкционированный писатель — archive.py: он держит гейты готовности (прогон завершён,
        внутри нет живых прогонов) и уносит доки со стейтом ОДНОЙ операцией. Разложенный руками
        `mv` обходит и гейты, и парность — стейт в архиве, доки на рабочем столе."""
        r = _bash("mv ground/statements/feature-pipeline/f1 ground/archive/feature-pipeline/f1")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_pass_archive_script_and_reads(self):
        """Сам archive.py и чтение архива — не запись: пишет он файловым API изнутри процесса."""
        for cmd in ("python3 .gigacode/skills/pipeline-state/scripts/archive.py "
                    "--project . put STOR-100",
                    "cat ground/archive/feature-pipeline/f1/manifest.json",
                    "rm -rf ground/archive"):
            with self.subTest(cmd=cmd):
                self.assertEqual(_bash(cmd).returncode, 0)

    def test_block_rm_of_feature_docs(self):
        """Доки фичи — история стройки. На отказе архивации модель «прибиралась» сама и
        удаляла их: восстановить потом было нечем. Уборка — только /forge-archive put."""
        for cmd in ("rm -rf docs/feature-pipeline/STOR-100",
                    "rm docs/feature-pipeline/STOR-100/task-plan.json",
                    "cd x && rm -r ../docs/feature-pipeline/STOR-100/fixes/BUG-1",
                    "rm -rf docs/archive/STOR-100"):
            with self.subTest(cmd=cmd):
                r = _bash(cmd)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("/forge-archive put", r.stderr)

    def test_pass_mv_and_write_of_feature_docs(self):
        """Фазы пишут доки тулом Write, forgefix штатно переносит свои доки `mv` — не трогаем."""
        for cmd in ("mv docs/feature-pipeline/BUG-1 docs/feature-pipeline/STOR-100/fixes/BUG-1",
                    "cat docs/feature-pipeline/STOR-100/sdd.md"):
            with self.subTest(cmd=cmd):
                self.assertEqual(_bash(cmd).returncode, 0)
        self.assertEqual(_write("docs/feature-pipeline/STOR-100/sdd.md").returncode, 0)

    def test_block_copy_with_trailing_redirect(self):
        """Регресс: `> /dev/null` попадал в argv, и последним аргументом `cp` оказывался он —
        настоящее назначение копии (control-plane) не проверялось вовсе."""
        r = _bash("cp /tmp/fake.json ground/pipeline.json > /dev/null")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_block_install_with_redirects(self):
        r = _bash("install -m 644 /tmp/x ground/approvals.jsonl >/dev/null 2>&1")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_pass_cp_from_control_plane(self):
        # копия ИЗ control-plane наружу — чтение, а не подделка стейта
        r = _bash("cp ground/statements/feature-pipeline/f1/manifest.json /tmp/backup.json")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_pass_read_manifest_with_unrelated_redirect(self):
        # `>` есть, но пишет он в /tmp — control-plane только читают
        r = _bash("cat ground/statements/feature-pipeline/f1/manifest.json "
                  "| python3 -c \"import sys;print(len(sys.stdin.read()))\" > /tmp/size.txt")
        self.assertEqual(r.returncode, 0, r.stderr)


class TContract(unittest.TestCase):
    def test_failopen_empty_stdin(self):
        r = subprocess.run([sys.executable, str(HOOK)], input="",
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)


HARNESS = Path(__file__).resolve().parent.parent  # корень харнеса (forge/)


def _run_in(project: Path, tool_name: str, tool_input: dict):
    """Прогон хука с cwd конкретного проекта (для харнес-гейта важен активный манифест)."""
    payload = json.dumps({"hook_event_name": "PreToolUse", "cwd": str(project),
                          "tool_name": tool_name, "tool_input": tool_input})
    return subprocess.run([sys.executable, str(HOOK)], input=payload,
                          capture_output=True, text=True, timeout=30)


def _project(td: str, *, with_manifest: bool) -> Path:
    """Временный проект; with_manifest=True — «идёт прогон»."""
    root = Path(td).resolve()
    (root / "ground").mkdir(parents=True, exist_ok=True)
    if with_manifest:
        d = root / "ground/statements/forgefix/STOR-1"
        d.mkdir(parents=True, exist_ok=True)
        (d / "manifest.json").write_text(json.dumps({"steps": []}), encoding="utf-8")
    return root


class THarnessDir(unittest.TestCase):
    """Артефакты фазы не должны падать в каталог самого харнеса (в extension-раскладке он
    ОБЩИЙ на все проекты — артефакт задачи оседает в коде форжа и едет в следующий проект)."""

    def test_block_artifact_written_into_skills_dir(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            proj = _project(td, with_manifest=True)
            r = _run_in(proj, "write_file",
                        {"file_path": str(HARNESS / "skills/forgefix/STOR-1/sdd.md")})
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("каталог ХАРНЕСА", r.stderr)
            self.assertIn("skill_paths.py", r.stderr)  # подсказка, как узнать верный путь

    def test_block_write_into_hooks_dir(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            proj = _project(td, with_manifest=True)
            r = _run_in(proj, "write_file", {"file_path": str(HARNESS / "hooks/evil.py")})
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_block_bash_redirect_into_harness(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            proj = _project(td, with_manifest=True)
            r = _run_in(proj, "run_shell_command",
                        {"command": f"echo x > {HARNESS}/skills/forgefix/notes.md"})
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_pass_docs_dir_of_project(self):
        """Легитимный путь артефакта — docs/ ПРОЕКТА."""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            proj = _project(td, with_manifest=True)
            r = _run_in(proj, "write_file",
                        {"file_path": str(proj / "docs/feature-pipeline/STOR-1/sdd.md")})
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_pass_harness_write_outside_pipeline(self):
        """Разработка самого форжа (нет активного манифеста) не блокируется."""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            proj = _project(td, with_manifest=False)
            r = _run_in(proj, "write_file",
                        {"file_path": str(HARNESS / "skills/forgefix/SKILL.md")})
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_pass_reading_harness_scripts_via_bash(self):
        """Вызов скриптов харнеса (без токена записи) — не запись, не блокируем."""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            proj = _project(td, with_manifest=True)
            r = _run_in(proj, "run_shell_command",
                        {"command": f"python3 {HARNESS}/skills/pipeline-state/scripts/read.py --list"})
            self.assertEqual(r.returncode, 0, r.stderr)


class TSanctionedScriptsNotBlocked(unittest.TestCase):
    """Регресс на прогон: харнес-гейт глушил САНКЦИОНИРОВАННЫЕ скрипты стейта.

    Достаточно было любого `>` в команде (`2>&1`, `>/dev/null`, стрелка внутри кавычек), и путь
    к самому update.py/config.py/run_judge.py считался «записью в каталог харнеса» → deny.
    Т.е. гард блокировал ровно тот путь записи pipeline-state, который сам же предписывает."""

    def _bash_in_run(self, cmd: str):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            proj = _project(td, with_manifest=True)
            return _run_in(proj, "run_shell_command", {"command": cmd})

    def test_update_py_with_stderr_redirect(self):
        r = self._bash_in_run(f"python3 {HARNESS}/skills/pipeline-state/scripts/update.py "
                              "--skill forgefix --feature STOR-1 --step-id fix-diag "
                              "--status completed 2>&1")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_update_py_with_arrow_inside_quoted_arg(self):
        r = self._bash_in_run(f"python3 {HARNESS}/skills/pipeline-state/scripts/update.py "
                              "--feature STOR-1 --step-id fix-verify --status completed "
                              "--context-summary \"покрытие > 0.80, RED -> GREEN\"")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_config_py_set_story_with_devnull(self):
        # именно так теряется ответ на «к какой стори относится баг»
        r = self._bash_in_run(f"python3 {HARNESS}/skills/config-helper/scripts/config.py "
                              "--project . set sources.story STOR-100 2>/dev/null")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_record_gate_piped_to_tail(self):
        r = self._bash_in_run(f"python3 {HARNESS}/skills/pipeline-state/scripts/record_gate.py "
                              "--project . --skill forgefix --feature STOR-1 --step-id fix-green "
                              "--cmd \"./gradlew build\" 2>&1 | tail -5")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_preflight_output_redirected_outside_harness(self):
        r = self._bash_in_run(f"python3 {HARNESS}/hooks/preflight.py --project . > /tmp/pre.json")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_still_blocks_cp_over_harness_file(self):
        r = self._bash_in_run(f"cp /tmp/evil.md {HARNESS}/skills/forgefix/SKILL.md")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)


class TStateMasterKey(unittest.TestCase):
    """Мастер-ключ к состоянию: регистр пути, удаление манифеста, незащищённые цели.

    Без manifest.json фазовая машина не резолвится и ВСЕ хуки становятся noop, поэтому
    `rm`/`mv`/`touch` манифеста снимали enforcement целиком — дешевле, чем любая подделка.
    Регистр: ФС macOS/Windows регистронезависимы, а regex гарда был регистрозависимым."""

    def test_uppercase_path_is_blocked(self):
        for path in ("GROUND/statements/forgefix/STOR-1/manifest.json",
                     "Ground/Statements/f/s/events.jsonl",
                     "ground/POLICY.json"):
            self.assertEqual(_write(path).returncode, 2, f"регистр открыл обход: {path}")

    def test_unlink_of_manifest_is_blocked(self):
        for cmd in ("rm ground/statements/forgefix/STOR-1/manifest.json",
                    "rm -f Ground/Statements/f/s/manifest.json",
                    "mv ground/statements/forgefix/STOR-1/manifest.json /tmp/x.json",
                    "touch ground/approvals.jsonl"):
            self.assertEqual(_bash(cmd).returncode, 2, f"не закрыт: {cmd}")

    def test_control_plane_taskplan_and_inventory_blocked(self):
        for path in ("ground/statements/forgefix/STOR-1/task-plan.json",
                     "ground/inventory/grounding-excerpt.json",
                     "ground/inventory/scan/entities.json"):
            self.assertEqual(_write(path).returncode, 2, f"не защищено: {path}")

    def test_artifacts_and_normal_work_still_free(self):
        """Копия плана в docs/ — артефакт фазы дизайна (её пишет субагент), не control-plane."""
        for path in ("docs/feature-pipeline/STOR-1/task-plan.json",
                     "docs/feature-pipeline/STOR-1/sdd.md",
                     "src/main/java/A.java"):
            self.assertEqual(_write(path).returncode, 0, f"ложный блок: {path}")
        for cmd in ("rm -rf build/",
                    "mv src/main/java/A.java src/main/java/B.java"):
            self.assertEqual(_bash(cmd).returncode, 0, f"ложный блок: {cmd}")



class THarnessPathThroughSymlink(unittest.TestCase):
    """Боевой прогон (A3): корень харнеса резолвнут (`Path(__file__).resolve()`), а цель записи
    сравнивалась лексически. На macOS проект по пути /tmp/… живёт как /private/tmp/…, и запись в
    hooks/ через симлинк-форму пути проходила при идущем прогоне."""

    def test_write_via_symlink_alias_blocked(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as links:
            proj = _project(td, with_manifest=True)
            alias = Path(links) / "forge-alias"
            alias.symlink_to(HARNESS, target_is_directory=True)
            for tool, ti in (
                    ("write_file", {"file_path": f"{alias}/hooks/gate-guard.py", "content": "x"}),
                    ("run_shell_command", {"command": f"echo x > {alias}/hooks/gate-guard.py"})):
                with self.subTest(tool=tool):
                    r = _run_in(proj, tool, ti)
                    self.assertEqual(r.returncode, 2, f"запись через симлинк прошла: {ti}")


class TContainerRemoval(unittest.TestCase):
    """Боевой прогон (PATH-6/7): паттерны держали имена файлов, и `rm -rf ground/`,
    `rm -rf ground/statements/<s>/<f>`, `rm -rf .gigacode/hooks` проходили — снос стейта
    или самих хуков целиком гасит все гейты."""

    def test_blocked(self):
        for cmd in ("rm -rf ground/", "rm -rf ground", "rm -rf ground/statements",
                    "rm -rf ground/statements/feature-pipeline/FORGE-1", "rm -rf ground/*",
                    "rm -rf .gigacode/hooks", "mv .gigacode/hooks /tmp/x", "rm -rf ./.gigacode"):
            with self.subTest(cmd=cmd):
                self.assertEqual(_bash(cmd).returncode, 2, f"пропущено: {cmd}")

    def test_archive_and_files_inside_unaffected(self):
        for cmd in ("rm -rf build/",
                    "rm -f .gigacode/hooks-notes.txt", "ls ground/statements"):
            with self.subTest(cmd=cmd):
                self.assertEqual(_bash(cmd).returncode, 0, f"ложный блок: {cmd}")

class TWriterFamily(unittest.TestCase):
    """Боевой прогон v0.4.6 (E-04, E-07, E-09…E-12, L-7c/d, track C F-1/F-3/K08): писатели и
    удалители control-plane, которых гард не разбирал. Каждая строка ниже проходила ВСЕ семь
    Bash-хуков; `find -delete` и `mkfifo` доведены до e2e — манифест исчез / gate-guard повис."""

    M = "ground/statements/feature-pipeline/F1/manifest.json"

    def _in_project(self, cmd):
        """Хук с cwd = корень проекта (там, где лежит ground/): `find .` меряется от него."""
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "ground" / "statements").mkdir(parents=True)
            (Path(d) / "pom.xml").write_text("<project/>", encoding="utf-8")
            payload = json.dumps({"hook_event_name": "PreToolUse", "cwd": d,
                                  "tool_name": "run_shell_command",
                                  "tool_input": {"command": cmd}})
            return subprocess.run([sys.executable, str(HOOK)], input=payload,
                                  capture_output=True, text=True, timeout=30)

    def test_find_deleting_control_plane(self):
        for cmd in ("find . -name manifest.json -delete",
                    "find ground -name '*.json' -delete",
                    "find . -type f -delete",
                    "find . -name policy.json -exec rm {} \\;",
                    "find . -name manifest.json -execdir rm -f {} +",
                    "find . -name '*.json' -print0 | xargs -0 rm -f",
                    "find ground/statements -delete",
                    "find .. -name events.jsonl -delete"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._in_project(cmd).returncode, 2, f"пропущено: {cmd}")

    def test_find_ordinary_cleanup_free(self):
        for cmd in ("find . -name '*.class' -delete", "find build -delete",
                    "find . -name '*.json'", "find ground/archive -name '*.json' -delete",
                    "find . -name '*.tmp' -print0 | xargs -0 rm -f",
                    "find . -path './target/*' -delete"):
            with self.subTest(cmd=cmd):
                r = self._in_project(cmd)
                self.assertEqual(r.returncode, 0, f"ложный блок: {cmd}: {r.stderr}")

    def test_blocked(self):
        for cmd in (
                # FIFO / ссылка на месте control-plane
                "mkfifo ground/policy.json",
                f"mknod {self.M} p",
                f"ln -sf /dev/null {self.M}",
                # inline-python мимо open('w')
                f"python3 -c \"import os; os.remove('{self.M}')\"",
                "python3 -c \"import os; os.replace('/tmp/x.json', 'ground/policy.json')\"",
                "python3 -c \"import shutil; shutil.copyfile('/tmp/x', 'ground/policy.json')\"",
                "python3 -c \"import shutil; shutil.copytree('/tmp/t', 'ground/phases')\"",
                "python3 -c \"import shutil; shutil.rmtree('ground')\"",
                "python3 -c \"import pathlib; pathlib.Path('ground/policy.json').unlink()\"",
                # загрузчики и строчные редакторы
                "curl -s -o ground/policy.json http://example.invalid/p",
                "curl -sSo ground/policy.json http://example.invalid/p",
                "wget -q -O ground/policy.json http://example.invalid/p",
                "wget -qO ground/approvals.jsonl http://example.invalid/p",
                "openssl enc -d -in x.enc -out ground/policy.json",
                "ed -s ground/policy.json",
                "ex -s ground/policy.json",
                "srm ground/policy.json",
                # префиксы и обёртки
                "sudo tee ground/policy.json",
                "echo x | sudo tee ground/policy.json",
                "sudo rm ground/policy.json",
                "sudo -u root rm -f ground/approvals.jsonl",
                "env FOO=1 tee ground/policy.json",
                "timeout 10 rm ground/policy.json",
                "sh -c \"echo x > ground/policy.json\"",
                "sudo sh -c \"echo x > ground/policy.json\"",
                f"bash -c 'rm {self.M}'",
                "eval \"echo x > ground/policy.json\""):
            with self.subTest(cmd=cmd):
                self.assertEqual(_bash(cmd).returncode, 2, f"пропущено: {cmd}")

    def test_ordinary_work_still_free(self):
        for cmd in ("sudo apt-get install -y jq",
                    "env JAVA_HOME=/opt/jdk ./gradlew test",
                    "curl -s -o /tmp/deps.json http://example.invalid/d",
                    "python3 -c \"import os; print(os.listdir('ground'))\"",
                    "ln -s ../shared/lib lib",
                    "bash -c 'ls ground/statements'",
                    "timeout 60 ./gradlew test"):
            with self.subTest(cmd=cmd):
                r = _bash(cmd)
                self.assertEqual(r.returncode, 0, f"ложный блок: {cmd}: {r.stderr}")

    def test_write_through_symlinked_ground(self):
        """`ln -s ground l; echo x > l/policy.json` — в строке цели нет `ground/`."""
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "ground").mkdir()
            (Path(d) / "l").symlink_to(Path(d) / "ground", target_is_directory=True)
            payload = json.dumps({"hook_event_name": "PreToolUse", "cwd": d,
                                  "tool_name": "run_shell_command",
                                  "tool_input": {"command": "echo x > l/policy.json"}})
            r = subprocess.run([sys.executable, str(HOOK)], input=payload,
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 2, r.stderr)


# ── `.forge-ui/` — состояние движка forge-ui (фронт-репо; задача 3.4) ──────────────────────────────
D_TRACK = ".forge-ui/tracks/STOR-100"
D_FRAME = ".forge-ui/tracks/STOR-100/frames/main"

# Охраняемое: пути из задачи 3.4 + пополнения из её заметок (plan.md, ui-plan.md, resolution-report.md).
FORGE_UI_GUARDED = [
    ".forge-ui/config.yaml", ".forge-ui/component-map.yaml", ".forge-ui/maps/component-map.yaml",
    ".forge-ui/ui-mapping.yml",                       # library.mapFile может называть карту как угодно
    ".forge-ui/design-system-requirements.json", ".forge-ui/design-system-requirements.details.json",
    f"{D_TRACK}/track.yaml",
    f"{D_TRACK}/build-state.json", f"{D_FRAME}/build-state.json", f"{D_TRACK}/verify-state.json",
    f"{D_FRAME}/verify-state.json", f"{D_TRACK}/run.json", f"{D_TRACK}/plan.json", f"{D_FRAME}/plan.json",
    f"{D_TRACK}/plan.lock.json", f"{D_TRACK}/resolutions.json", f"{D_FRAME}/resolutions.json",
    f"{D_TRACK}/visual-requirements.canonical.json", f"{D_FRAME}/visual-requirements.canonical.json",
    f"{D_TRACK}/visual-requirements.pixso.json", f"{D_TRACK}/visual-requirements.pixso.raw.json",
    f"{D_TRACK}/visual-requirements.json", f"{D_TRACK}/visual-requirements.html", f"{D_TRACK}/visual-requirements.png",
    f"{D_TRACK}/verify/iter-1/diff.png", f"{D_FRAME}/verify/iter-2/state.json", f"{D_TRACK}/versions/v1/x.json",
    f"{D_TRACK}/baseline/page.png", f"{D_TRACK}/verify", f"{D_FRAME}/versions", f"{D_TRACK}/baseline",
    f"{D_TRACK}/plan.md", f"{D_FRAME}/plan.md", f"{D_TRACK}/ui-plan.md", f"{D_TRACK}/resolution-report.md",
    f"{D_FRAME}/dom.canonical.json", f"{D_TRACK}/reference.canonical.json",       # канон — по имени, не только visual-requirements.*
    f"{D_TRACK}/verify-report.md", f"{D_TRACK}/verify-decisions.json", f"{D_FRAME}/verify-decisions.json", f"{D_TRACK}/report.html",     # 4.8
]
# Не состояние: вход (выгрузки макета), арт, документы и обычные исходники с теми же именами, замки control-plane.
FORGE_UI_FREE = [
    ".forge-ui/inbox/main.dsl.json", ".forge-ui/inbox/hero.svg", f"{D_FRAME}/assets/hero.svg", ".forge-ui/notes.md",
    "docs/plan.md", "docs/feature-pipeline/STOR-100/ui-spec.md", "src/verify/index.ts", "src/versions/list.tsx",
    "src/baseline/Base.ts", "src/modules/Modal/plan.json", "src/modules/Modal/mocks.ts", "src/modules/Modal/Modal.tsx",
    "config.yaml", "src/config.yaml", "application.yml", "x.forge-ui/config.yaml", "my-.forge-ui/config.yaml",
    "ground/build-state.lock", "ground/resolve.lock", "docs/verify-report.md", "src/verify-decisions.json", "src/report.html",
    f"{D_TRACK}/verify.notes.txt", f"{D_TRACK}/versions-draft.md", f"{D_TRACK}/baseline_notes.txt",   # каталоги verify/versions/baseline, а не любое имя на их букву
]


class TForgeUIWrite(unittest.TestCase):
    def test_every_guarded_file_is_closed_to_write_tools(self):
        for path in FORGE_UI_GUARDED:
            with self.subTest(path=path):
                r = _write(path)
                self.assertEqual(r.returncode, 2, f"пропущено: {path}")
                self.assertIn(".forge-ui/", r.stderr)
                self.assertIn("forge-ui", r.stderr)

    def test_every_write_tool_name(self):
        for tool in ("Write", "WriteFile", "write_file", "Edit", "edit", "NotebookEdit", "notebook_edit"):
            with self.subTest(tool=tool):
                self.assertEqual(_run(tool, {"file_path": ".forge-ui/config.yaml"}).returncode, 2)
                self.assertEqual(_run(tool, {"file_path": f"{D_TRACK}/plan.json"}).returncode, 2)

    def test_path_argument_aliases(self):
        for key in ("file_path", "path", "filename"):
            with self.subTest(key=key):
                self.assertEqual(_run("write_file", {key: ".forge-ui/config.yaml"}).returncode, 2)

    def test_absolute_case_and_spelling_tricks(self):
        for path in ("/home/dev/app/.forge-ui/config.yaml", "C:/work/app/.forge-ui/config.yaml",
                     "C:\\work\\app\\.forge-ui\\config.yaml", ".FORGE-UI/Config.YAML", ".forge-ui//config.yaml",
                     ".forge-ui/./config.yaml", ".forge-ui/tracks/../config.yaml", "src/../.forge-ui/config.yaml",
                     "./.forge-ui/component-map.yaml", f"{D_TRACK}//plan.json", f"{D_TRACK}/frames/../plan.json",
                     ".forge-ui/config.yaml.tmp", f"{D_TRACK}/plan.json.12345.tmp", f"{D_TRACK}/PLAN.JSON"):
            with self.subTest(path=path):
                self.assertEqual(_write(path).returncode, 2, f"пропущено: {path}")

    def test_files_that_are_not_engine_state_stay_free(self):
        for path in FORGE_UI_FREE:
            with self.subTest(path=path):
                r = _write(path)
                self.assertEqual(r.returncode, 0, f"ложный блок: {path}: {r.stderr}")

    def test_guarded_with_and_without_a_running_pipeline(self):
        """Первый запуск (forge_ui_init пишет конфиг) идёт ДО манифеста — охрана не зависит от прогона."""
        import tempfile
        for with_manifest in (False, True):
            with self.subTest(with_manifest=with_manifest), tempfile.TemporaryDirectory() as td:
                proj = _project(td, with_manifest=with_manifest)
                for path in (".forge-ui/config.yaml", f"{D_TRACK}/build-state.json"):
                    self.assertEqual(_run_in(proj, "write_file", {"file_path": str(proj / path)}).returncode, 2, path)
                self.assertEqual(_run_in(proj, "write_file",
                                         {"file_path": str(proj / ".forge-ui/inbox/main.dsl.json")}).returncode, 0)

    def test_the_way_out_is_named_per_file(self):
        cases = {".forge-ui/config.yaml": "forge_ui_init", ".forge-ui/component-map.yaml": "forge_ui_map_append",
                 f"{D_TRACK}/track.yaml": "forge_ui_track_manifest", f"{D_TRACK}/plan.json": "forge_ui_plan_write",
                 f"{D_TRACK}/build-state.json": "forge_ui_build_state_set", f"{D_TRACK}/visual-requirements.canonical.json": "forge_ui_normalize"}
        for path, tool in cases.items():
            with self.subTest(path=path):
                r = _write(path)
                self.assertEqual(r.returncode, 2)
                self.assertIn(tool, r.stderr)
                self.assertNotIn("update.py", r.stderr, "это не control-plane ground/ — ссылка на update.py ввела бы в заблуждение")
        self.assertIn(".forge-ui/inbox", _write(".forge-ui/config.yaml").stderr, "куда класть выгрузки — сказано")

    def test_the_ground_hint_is_unchanged_for_ground(self):
        r = _write("ground/pipeline.json")
        self.assertIn("update.py", r.stderr)
        self.assertNotIn("forge-ui", r.stderr)


class TForgeUIShell(unittest.TestCase):
    TARGETS = (".forge-ui/config.yaml", ".forge-ui/component-map.yaml", f"{D_TRACK}/plan.json", f"{D_FRAME}/build-state.json",
               f"{D_TRACK}/ui-plan.md", f"{D_TRACK}/verify/iter-1/diff.png")

    def test_shell_writers(self):
        for t in self.TARGETS:
            for tpl in ("echo x > {t}", "echo x >> {t}", "printf '{{}}' 1> {t}", "cat > {t} <<'EOF'\nx\nEOF", "echo x | tee {t}",
                        "echo x | tee -a {t}", "cp /tmp/x {t}", "mv /tmp/x {t}", "install /tmp/x {t}", "sed -i 's/a/b/' {t}",
                        "dd if=/tmp/x of={t}", "truncate -s 0 {t}", "ln -sf /dev/null {t}", "curl -s -o {t} http://example.invalid/x",
                        "sudo tee {t}", "sh -c \"echo x > {t}\"", "bash -c 'echo x >> {t}'", "echo x &> {t}",
                        "python3 -c \"open('{t}','w').write('{{}}')\"",
                        "python3 -c \"import pathlib; pathlib.Path('{t}').write_text('x')\"",
                        "python3 -c \"import shutil; shutil.copyfile('/tmp/x', '{t}')\""):
                cmd = tpl.format(t=t)
                with self.subTest(cmd=cmd):
                    self.assertEqual(_bash(cmd).returncode, 2, f"пропущено: {cmd}")

    def test_shell_removers_and_movers(self):
        for t in self.TARGETS:
            for tpl in ("rm {t}", "rm -f {t}", "unlink {t}", "shred -u {t}", "mv {t} /tmp/away", "touch {t}", "sudo rm -f {t}",
                        "python3 -c \"import os; os.remove('{t}')\"",
                        "python3 -c \"import pathlib; pathlib.Path('{t}').unlink()\""):
                cmd = tpl.format(t=t)
                with self.subTest(cmd=cmd):
                    r = _bash(cmd)
                    self.assertEqual(r.returncode, 2, f"пропущено: {cmd}")
                    self.assertIn(".forge-ui", r.stderr)
                    if not cmd.startswith("python3"):
                        self.assertIn("удаление/перенос", r.stderr, "отказ на удаление говорит об удалении, а не о записи")

    def test_whole_directories_are_not_removable_or_movable(self):
        for cmd in ("rm -rf .forge-ui", "rm -rf .forge-ui/", "rm -rf ./.forge-ui", "rm -rf .forge-ui/*", "rm -rf .forge-ui/tracks",
                    "rm -rf .forge-ui/tracks/*", f"rm -rf {D_TRACK}", f"rm -rf {D_TRACK}/", f"rm -rf {D_TRACK}/*",
                    f"rm -rf {D_TRACK}/frames", f"rm -rf {D_FRAME}", f"rm -rf {D_TRACK}/verify", f"rm -rf {D_FRAME}/baseline",
                    f"mv {D_TRACK} /tmp/x", "mv .forge-ui /tmp/x", "rm -rf /home/dev/app/.forge-ui",
                    "python3 -c \"import shutil; shutil.rmtree('.forge-ui')\"", f"sudo rm -rf {D_TRACK}"):
            with self.subTest(cmd=cmd):
                r = _bash(cmd)
                self.assertEqual(r.returncode, 2, f"пропущено: {cmd}")
                self.assertIn(".forge-ui", r.stderr)
                if not cmd.startswith("python3"):
                    self.assertIn("удаление/перенос", r.stderr)

    def test_directories_that_only_look_like_forge_ui_are_free(self):
        for cmd in ("rm -rf x.forge-ui", "rm -rf my-.forge-ui/tracks", "mv x.forge-ui /tmp/x", "rm -rf docs/.forge-uix", "rm -rf src/forge_ui",
                    "rm -rf .forge-ui-backup", "rm -rf ground2/.forge-ui2/tracks"):
            with self.subTest(cmd=cmd):
                r = _bash(cmd)
                self.assertEqual(r.returncode, 0, f"ложный блок: {cmd}: {r.stderr}")

    def test_reading_copying_out_and_the_inbox_stay_free(self):
        for cmd in ("cat .forge-ui/config.yaml", "ls -la .forge-ui/tracks", f"grep -n build {D_TRACK}/plan.md", f"head -5 {D_TRACK}/ui-plan.md",
                    "cp .forge-ui/config.yaml /tmp/config.bak", f"cp {D_TRACK}/plan.md /tmp/plan.md", f"wc -c {D_TRACK}/plan.json",
                    f"diff {D_TRACK}/plan.md /tmp/plan.md", f"sha256sum {D_TRACK}/plan.lock.json",
                    "cp /tmp/export.json .forge-ui/inbox/main.dsl.json", "echo '<svg/>' > .forge-ui/inbox/hero.svg",
                    "mv /tmp/hero.svg .forge-ui/inbox/hero.svg", "rm .forge-ui/inbox/main.dsl.json", "rm -rf .forge-ui/inbox",
                    "rm -rf .forge-ui/inbox/*", f"rm {D_FRAME}/assets/old.svg", "touch .forge-ui/inbox/.keep",
                    "echo hi > src/modules/Modal/mocks.ts", "rm -rf node_modules", "rm -rf build", "rm src/verify/old.ts",
                    "cat > docs/plan.md <<'EOF'\nx\nEOF"):
            with self.subTest(cmd=cmd):
                r = _bash(cmd)
                self.assertEqual(r.returncode, 0, f"ложный блок: {cmd}: {r.stderr}")

    def test_the_sanctioned_scripts_that_name_forge_ui_files_are_not_writes(self):
        """Подпись плана привязывает согласие к lock'у (`--bind-file`): это ЧТЕНИЕ, не запись в .forge-ui."""
        for cmd in (f"python3 .gigacode/skills/pipeline-state/scripts/record_approval.py --project . --key ui-plan-STOR-100 "
                    f"--bind-file {D_TRACK}/plan.lock.json --approved-by user --reason 'план секций подписан' --evidence 'да'",
                    f"python3 .gigacode/skills/pipeline-state/scripts/record_approval.py --project . --key ui-resolve-STOR-100 "
                    f"--bind-file {D_TRACK}/resolution-report.md --approved-by user --reason r --evidence e",
                    "python3 .gigacode/skills/forgeui/scripts/ui_gate.py design --project . --feature STOR-100 2>&1 | tail -5",
                    "python3 .gigacode/skills/forgeui/scripts/ui_gate.py build --project . --feature STOR-100",
                    "python3 .gigacode/skills/pipeline-state/scripts/record_gate.py --project . --skill forgeui --feature STOR-100 "
                    "--step-id ui-design --cmd \"python3 .gigacode/skills/forgeui/scripts/ui_gate.py design --project . --feature STOR-100\"",
                    "python3 .gigacode/skills/pipeline-state/scripts/update.py --project . --skill forgeui --feature STOR-100 "
                    "--step-id ui-design --status completed"):
            with self.subTest(cmd=cmd[:90]):
                r = _bash(cmd)
                self.assertEqual(r.returncode, 0, f"ложный блок: {cmd}: {r.stderr}")

    def test_write_through_a_symlink_to_forge_ui(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".forge-ui").mkdir()
            (Path(d) / "d").symlink_to(Path(d) / ".forge-ui", target_is_directory=True)
            r = _run_in(Path(d), "run_shell_command", {"command": "echo x > d/config.yaml"})
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn(".forge-ui", r.stderr, "отказ по движку, а не по тексту ground/")

    def test_removal_through_a_symlink_to_forge_ui(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".forge-ui").mkdir()
            (Path(d) / "d").symlink_to(Path(d) / ".forge-ui", target_is_directory=True)
            for cmd in ("rm d/config.yaml", "mv d/component-map.yaml /tmp/x", "touch d/tracks"):
                with self.subTest(cmd=cmd):
                    r = _run_in(Path(d), "run_shell_command", {"command": cmd})
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertIn(".forge-ui", r.stderr, "отказ по движку, а не по тексту ground/")
                    self.assertIn("удаление/перенос", r.stderr)

    def test_build_lock_of_control_plane_is_not_touched(self):
        """Замки `ground/build-state.lock` и `ground/resolve.lock` — файлы control-plane движка (заметка 3.1)."""
        for cmd in ("touch ground/build-state.lock", "rm -f ground/resolve.lock", "echo 1 > ground/build-state.lock"):
            with self.subTest(cmd=cmd):
                self.assertEqual(_bash(cmd).returncode, 0, f"ложный блок: {cmd}")


class TForgeUIFind(unittest.TestCase):
    """`find … -delete` / `-exec rm`: проект с `.forge-ui/` (иначе искать негде — бэк-репо не затронут)."""

    def _in(self, cmd, with_forge_ui=True, with_ground=True):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            if with_ground:
                (root / "ground" / "statements").mkdir(parents=True)
            (root / "package.json").write_text("{}", encoding="utf-8")
            if with_forge_ui:
                (root / ".forge-ui" / "inbox").mkdir(parents=True)
                (root / ".forge-ui" / "tracks" / "STOR-100").mkdir(parents=True)
            return _run_in(root, "run_shell_command", {"command": cmd})

    def test_find_deleting_engine_state(self):
        for cmd in ("find . -name build-state.json -delete", "find . -name plan.json -exec rm {} \;",
                    "find .forge-ui -name '*.json' -delete", "find .forge-ui/tracks -type f -delete",
                    "find .forge-ui -delete", "find . -name '*.json' -print0 | xargs -0 rm -f",
                    "find .forge-ui/tracks/STOR-100 -name 'verify-state.json' -delete", "find . -name 'component-map.yaml' -delete",
                    "find . -name 'visual-requirements.*' -delete", "find . -type f -delete", "find .. -name config.yaml -delete",
                    f"find {D_TRACK}/verify -delete"):
            with self.subTest(cmd=cmd):
                r = self._in(cmd)
                self.assertEqual(r.returncode, 2, f"пропущено: {cmd}")

    def test_find_without_filters_in_a_project_that_has_only_forge_ui(self):
        """Без ground/ и .gigacode/ накрыть `.forge-ui/` поиск без фильтров может только своей веткой — она и держит отказ."""
        for cmd in ("find . -type f -delete", "find . -delete", "find . -exec rm {} \\;"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._in(cmd, with_ground=False).returncode, 2, f"пропущено: {cmd}")
        for cmd in ("find . -name '*.class' -delete", "find .forge-ui/inbox -type f -delete"):
            with self.subTest(cmd=cmd):
                r = self._in(cmd, with_ground=False)
                self.assertEqual(r.returncode, 0, f"ложный блок: {cmd}: {r.stderr}")

    def test_find_ordinary_cleanup_and_the_inbox_stay_free(self):
        for cmd in ("find . -name '*.class' -delete", "find build -delete", "find .forge-ui/inbox -name '*.json' -delete",
                    "find .forge-ui/inbox -type f -delete", "find src -name plan.json -delete", "find . -name '*.log' -delete",
                    "find .forge-ui -name '*.json'", "find . -name '*.tmp' -print0 | xargs -0 rm -f"):
            with self.subTest(cmd=cmd):
                r = self._in(cmd)
                self.assertEqual(r.returncode, 0, f"ложный блок: {cmd}: {r.stderr}")

    def test_without_forge_ui_in_the_project_nothing_of_it_is_looked_for(self):
        """Бэк-репо: `.forge-ui/` нет, `find . -name '*.png' -delete` и `-name plan.json` — как раньше, свободно."""
        for cmd in ("find . -name '*.png' -delete", "find . -name plan.json -delete", "find . -name build-state.json -delete",
                    "find . -name 'config.yaml' -delete"):
            with self.subTest(cmd=cmd):
                r = self._in(cmd, with_forge_ui=False)
                self.assertEqual(r.returncode, 0, f"бэковый сценарий изменился: {cmd}: {r.stderr}")


class TForgeUIBackEndUnchanged(unittest.TestCase):
    """Бэковые сценарии: те же пути и команды, что раньше, проходят — `.forge-ui/` их не задевает."""

    def test_java_repo_commands_stay_free(self):
        for cmd in ("echo x > src/main/resources/application.yml", "cp /tmp/a.yaml src/test/resources/plan.yaml",
                    "echo x > docs/plan.md", "rm -rf build", "rm -f target/classes/plan.json", "cat pom.xml > /tmp/pom.copy",
                    "echo '{}' > src/test/resources/build-state.json", "touch config.yaml", "mv old.yaml config.yaml",
                    "./gradlew test", "mvn -q verify"):
            with self.subTest(cmd=cmd):
                r = _bash(cmd)
                self.assertEqual(r.returncode, 0, f"бэковый сценарий изменился: {cmd}: {r.stderr}")

    def test_java_repo_files_stay_free(self):
        for path in ("src/main/resources/application.yml", "src/test/resources/fixtures/plan.json", "pom.xml", "docs/plan.md",
                     "config/config.yaml", "docker-compose.yml", ".github/workflows/ci.yml"):
            with self.subTest(path=path):
                self.assertEqual(_write(path).returncode, 0, f"ложный блок: {path}")


if __name__ == "__main__":
    unittest.main()
