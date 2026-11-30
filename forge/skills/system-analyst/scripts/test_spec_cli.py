#!/usr/bin/env python3
"""test_spec_cli.py — тесты пользовательского входа в требования-мастер (/forge-spec)."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import merge_delta_to_master as engine   # noqa: E402
import spec_cli                          # noqa: E402

PIPELINE = {"project": {"name": "claims"},
            "docs": {"mode": "in-repo", "docs_path": "docs", "master": {"enabled": True}},
            "spec": {"id_prefix": "REQ", "scenario_floor": True}}

SDD_A = """# SDD: Экспорт отчёта по заявкам

## 1. Назначение и результат (Purpose & Outcomes)
Оператор получает отчёт по заявкам за период.

## 3. Функциональные требования (Given-When-Then)
- **Given** есть заявки **When** оператор запросил отчёт **Then** отчёт сформирован
"""

SDD_B = """# SDD: Журнал действий оператора

## 1. Назначение и результат (Purpose & Outcomes)
Действия оператора попадают в неизменяемый журнал.

## 3. Функциональные требования (Given-When-Then)
- **Given** действие привилегированное **When** транзакция закрыта **Then** запись создана
"""

LEGACY_MASTER = """# Master Spec: claims

## 1. Назначение и результат (Purpose & Outcomes)
Капабилити закрывает потребность оператора.

## 2. Архитектурный контекст (Architectural context)
Внутренний сектор сети, бэковый компонент.

## 3. Границы охвата (Scope boundaries)
В рамках A; не в рамках B.

## 4. Ограничения и допущения (Constraints & assumptions)
Стек Java 21 + Spring Boot 3.3.

## 5. Требования (Requirements)
- Экспорт отчёта по заявкам  [from: report-export 2026-01-01]
- Журнал действий оператора  [from: audit-log 2026-02-01]

## 6. Сценарии (Given-When-Then)
- **Given** есть заявки **When** оператор запросил отчёт **Then** отчёт сформирован  [from: report-export 2026-01-01]
- **Given** действие привилегированное **When** транзакция закрыта **Then** запись создана  [from: audit-log 2026-02-01]

## 7. Критерии приёмки и верификация (Acceptance & verification)
Покрыто интеграционными тестами.

## 8. Модель угроз и безопасность (Security & threat model)
Не применимо: внутренний сервис.

## 9. Регуляторные требования (Regulatory & compliance)
Не применимо.

## 10. Журнал изменений (Audit trail)
- 2026-01-01 — report-export: слито
"""


def run(*argv) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = spec_cli.main(list(argv))
    return rc, buf.getvalue()


class SpecCliTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "ground").mkdir()
        (self.root / "ground" / "pipeline.json").write_text(
            json.dumps(PIPELINE, ensure_ascii=False), encoding="utf-8")
        for slug, body in (("report-export", SDD_A), ("audit-log", SDD_B)):
            d = self.root / "docs" / "feature-pipeline" / slug
            d.mkdir(parents=True)
            (d / "sdd.md").write_text(body, encoding="utf-8")
        self.spec = self.root / "docs" / "specs" / "claims" / "spec.md"

    def tearDown(self):
        spec_cli._GRAMMAR_CACHE.clear()   # профиль кэшируется по корню
        self._tmp.cleanup()

    def _r(self, *argv):
        spec_cli._GRAMMAR_CACHE.pop(str(self.root), None)
        return run("--project-root", str(self.root), *argv)

    def _set_grammar(self, **grammar):
        """Подтверждённый профиль формы мастера в policy (как это делает config.py set)."""
        cfg = json.loads((self.root / "ground" / "pipeline.json").read_text(encoding="utf-8"))
        cfg.setdefault("spec", {})["grammar"] = grammar
        (self.root / "ground" / "pipeline.json").write_text(json.dumps(cfg, ensure_ascii=False),
                                                            encoding="utf-8")
        spec_cli._GRAMMAR_CACHE.clear()

    # ── status ─────────────────────────────────────────────────────────
    def test_status_reports_pending_before_merge(self):
        rc, out = self._r("status", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertFalse(data["exists"])
        self.assertEqual(sorted(data["new"]), ["audit-log", "report-export"])
        self.assertEqual(data["drifted"], [])

    def test_status_detects_drift_after_delta_edit(self):
        self._r("merge", "--all", "-y")
        sdd = self.root / "docs" / "feature-pipeline" / "report-export" / "sdd.md"
        sdd.write_text(SDD_A.replace("отчёт сформирован", "отчёт сформирован и подписан"),
                       encoding="utf-8")
        rc, out = self._r("status", "--json")
        data = json.loads(out)
        # провенанс в мастере есть, но дельта разошлась — это НЕ «слито»
        self.assertEqual(data["drifted"], ["report-export"])
        self.assertEqual(data["merged"], ["audit-log"])

    def test_global_flag_accepted_after_subcommand(self):
        rc, out = run("status", "--project-root", str(self.root), "--json")
        self.assertEqual(rc, 0)
        self.assertIn("capability", json.loads(out))

    # ── diff / merge ───────────────────────────────────────────────────
    def test_diff_writes_nothing(self):
        rc, out = self._r("diff", "--all")
        self.assertEqual(rc, 0)
        self.assertIn("+ <new>", out)
        self.assertFalse(self.spec.exists())

    def test_merge_all_creates_master_and_numbers_ids(self):
        rc, out = self._r("merge", "--all", "-y")
        self.assertEqual(rc, 0)
        reqs = engine.parse_master(self.spec.read_text(encoding="utf-8"))
        self.assertEqual([r["id"] for r in reqs], ["REQ-0001", "REQ-0002"])

    def test_merge_all_skips_conflict_but_applies_the_rest(self):
        """Одна конфликтная дельта не должна блокировать слияние остальных."""
        first = self.root / "docs" / "feature-pipeline" / "report-export"
        rc, _ = self._r("merge", "report-export", "-y")
        self.assertEqual(rc, 0)
        (first / "sdd.md").write_text(SDD_A.replace("отчёт сформирован", "отчёт подписан"),
                                      encoding="utf-8")
        rc, out = self._r("merge", "--all", "-y")
        self.assertEqual(rc, 3)                       # нужно решение пользователя
        self.assertIn("нужно решение — blocked-modify", out)
        self.assertIn("--allow-modify", out)
        reqs = engine.parse_master(self.spec.read_text(encoding="utf-8"))
        self.assertIn("Журнал действий оператора", [r["title"] for r in reqs])  # вторая прошла
        self.assertIn("отчёт сформирован", self.spec.read_text(encoding="utf-8"))  # первая цела

    def test_merge_skips_already_actual_delta(self):
        self._r("merge", "--all", "-y")
        rc, out = self._r("merge", "--all", "-y")
        self.assertEqual(rc, 0)
        self.assertIn("мастер актуален", out)

    def test_unknown_slug_is_error(self):
        rc, _ = self._r("merge", "нет-такой", "-y")
        self.assertEqual(rc, 2)

    # ── check / remove ─────────────────────────────────────────────────
    def test_check_passes_after_merge(self):
        self._r("merge", "--all", "-y")
        rc, out = self._r("check")
        self.assertEqual(rc, 0)
        self.assertIn("PASS", out)

    def test_remove_requires_reason_and_logs_it(self):
        self._r("merge", "--all", "-y")
        rc, _ = self._r("remove", "REQ-0001", "--reason", "передано в другой КЭ", "-y")
        self.assertEqual(rc, 0)
        text = self.spec.read_text(encoding="utf-8")
        self.assertNotIn("### REQ-0001:", text)
        self.assertIn("передано в другой КЭ", text)

    # ── migrate ────────────────────────────────────────────────────────
    def test_migrate_flat_master_to_ids(self):
        self.spec.parent.mkdir(parents=True)
        self.spec.write_text(LEGACY_MASTER, encoding="utf-8")
        rc, out = self._r("migrate")
        self.assertEqual(rc, 0)
        reqs = engine.parse_master(self.spec.read_text(encoding="utf-8"))
        self.assertEqual([r["id"] for r in reqs], ["REQ-0001", "REQ-0002"])
        # сценарии разошлись по требованиям по провенансу, а не свалились в кучу
        self.assertEqual([len(r["scenarios"]) for r in reqs], [1, 1])
        self.assertIn("отчёт сформирован", reqs[0]["scenarios"][0])

    def test_migrate_is_noop_on_already_migrated(self):
        self._r("merge", "--all", "-y")
        rc, out = self._r("migrate")
        self.assertEqual(rc, 0)
        self.assertIn("миграция не нужна", out)


# Дельта ФИКСА лежит внутри папки своей стори (<стори>/fixes/<баг>/sdd.md): фикс не заводит
# отдельную «фичу». Пины ниже держат три свойства этой раскладки: дельта видна CLI, слаг бага
# сам по себе достаточен для merge/diff, а в мастер правка уходит с провенансом СТОРИ —
# иначе find_spec_anchor следующего бага потеряет связь «это требование стори STOR-100».
    # ── чужой формат мастера ───────────────────────────────────────────
    def test_unsupported_grammar_blocks_merge_without_writing(self):
        """Форма не описана профилем → exit 3 и НИ ОДНОЙ записи в мастер."""
        self._set_grammar(requirement_kind="table-like")
        rc, _ = self._r("merge", "--all", "-y")
        self.assertEqual(rc, 3)
        self.assertFalse(self.spec.exists(), "в мастер писать было нельзя")

    def test_unsupported_grammar_blocks_diff(self):
        self._set_grammar(scenario_style="table")
        self.assertEqual(self._r("diff", "report-export")[0], 3)

    def test_unsupported_grammar_gives_unknown_format_state(self):
        self._set_grammar(requirement_kind="table-like")
        self.assertEqual(spec_cli.delta_state(self.root, "report-export"), "unknown-format")

    def test_project_grammar_merges_in_project_shape(self):
        """Профиль проекта — merge пишет ЕГО формой, а не форже-блоками."""
        self.spec.parent.mkdir(parents=True)
        self.spec.write_text(
            "# Claims\n\n## Requirements\n\n"
            "## Requirement: Журнал действий оператора\nДействия попадают в журнал.\n\n"
            "#### Scenario: приват\n- **Given** действие привилегированное **When** транзакция "
            "закрыта **Then** запись создана\n\n## Changelog\n- 2026-01-01\n",
            encoding="utf-8")
        self._set_grammar(requirement_kind="title-only", requirement_level=2,
                          requirement_lead="Requirement", scenario_style="gwt-block",
                          requirements_section="requirements", audit_section="changelog",
                          provenance="none")
        rc, out = self._r("merge", "report-export", "-y", "--no-archive")
        self.assertEqual(rc, 0, out)
        text = self.spec.read_text(encoding="utf-8")
        self.assertIn("## Requirement: Экспорт отчёта по заявкам", text)
        self.assertNotIn("### REQ-", text)
        self.assertIn("#### Scenario: ", text)
        self.assertEqual(text.count("## Requirement: Журнал действий оператора"), 1)

    def test_presence_is_undecidable_without_provenance(self):
        """У мастера без провенанса присутствие НЕ определяется — и это не повод отказывать.

        Гейт архивации стоит на состоянии дельты; блокируй мы по провенансу, такой проект
        не смог бы заархивировать ничего и никогда."""
        self.spec.parent.mkdir(parents=True)
        self.spec.write_text("# Claims\n\n## Requirements\n\n## Changelog\n- 2026-01-01\n",
                             encoding="utf-8")
        self._set_grammar(requirement_kind="title-only", requirement_level=2,
                          requirement_lead="Requirement", scenario_style="gwt-block",
                          requirements_section="requirements", audit_section="changelog",
                          provenance="none")
        rc, out = self._r("merge", "report-export", "-y", "--no-archive")
        self.assertEqual(rc, 0, out)
        self.assertIn("не определяется", out)
        self.assertIn("new → merged", out)
        self.assertEqual(spec_cli.delta_state(self.root, "report-export"), "merged")

    def test_project_grammar_merge_is_idempotent(self):
        self.test_project_grammar_merges_in_project_shape()
        rc, out = self._r("merge", "report-export", "-y", "--no-archive")
        self.assertEqual(rc, 0, out)
        self.assertIn("актуален", out)

    def test_research_writes_profile(self):
        self.spec.parent.mkdir(parents=True)
        self.spec.write_text(
            "# Claims\n\n## Requirements\n\n"
            "## Requirement: Раз\nТекст.\n\n#### Scenario: a\n- **WHEN** x **THEN** y\n\n"
            "## Requirement: Два\nТекст.\n\n#### Scenario: b\n- **WHEN** x **THEN** y\n",
            encoding="utf-8")
        rc, _ = self._r("research")
        self.assertIn(rc, (0, 3))
        prof = json.loads((self.root / "ground" / "inventory" / "spec-conventions.json")
                          .read_text(encoding="utf-8"))
        self.assertEqual(prof["grammar"]["requirement"]["kind"], "title-only")
        self.assertFalse(prof["matches_native"])

    def test_migrate_refuses_foreign_format(self):
        """migrate — про легаси форже-формат; чужой мастер он не переписывает."""
        self.spec.parent.mkdir(parents=True)
        self.spec.write_text(LEGACY_MASTER, encoding="utf-8")
        self._set_grammar(requirement_kind="title-only", requirement_level=2,
                          requirement_lead="Requirement")
        rc, _ = self._r("migrate")
        self.assertEqual(rc, 3)
        self.assertIn("## 5. Требования (Requirements)",
                      self.spec.read_text(encoding="utf-8"), "мастер не тронут")

FIX_DELTA = """# SDD: Экспорт отчёта по заявкам

## 1. Назначение и результат (Purpose & Outcomes)
Оператор получает отчёт по заявкам за период.

## 3. Функциональные требования (Given-When-Then)
- **Given** есть заявки **When** оператор запросил отчёт **Then** отчёт сформирован
- **Given** заявок за период нет **When** оператор запросил отчёт **Then** отчёт пуст, ошибки нет
"""

class FixDeltaInsideStoryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "ground").mkdir()
        (self.root / "ground" / "pipeline.json").write_text(
            json.dumps(PIPELINE, ensure_ascii=False), encoding="utf-8")
        story = self.root / "docs" / "feature-pipeline" / "report-export"
        story.mkdir(parents=True)
        (story / "sdd.md").write_text(SDD_A, encoding="utf-8")
        d = story / "fixes" / "BUG-512"
        d.mkdir(parents=True)
        (d / "sdd.md").write_text(FIX_DELTA, encoding="utf-8")
        self.spec = self.root / "docs" / "specs" / "claims" / "spec.md"

    def tearDown(self):
        self._tmp.cleanup()

    def _r(self, *argv):
        spec_cli._GRAMMAR_CACHE.pop(str(self.root), None)
        return run("--project-root", str(self.root), *argv)

    def test_nested_fix_delta_is_discovered(self):
        rc, out = self._r("status", "--json")
        self.assertEqual(rc, 0)
        self.assertIn("report-export/fixes/BUG-512", json.loads(out)["new"])

    def test_merge_by_short_bug_key(self):
        rc, out = self._r("diff", "BUG-512")
        self.assertEqual(rc, 0)
        self.assertIn("report-export/fixes/BUG-512", out)

    def test_master_provenance_keeps_story_first(self):
        self._r("merge", "report-export", "-y")
        rc, _ = self._r("merge", "BUG-512", "--allow-modify", "-y")
        self.assertEqual(rc, 0)
        text = self.spec.read_text(encoding="utf-8")
        # первый токен провенанса — стори (его и парсит find_spec_anchor), баг рядом
        self.assertIn("[from: report-export fix/BUG-512", text)
        self.assertIn("отчёт пуст, ошибки нет", text)

    def test_ambiguous_short_key_is_refused(self):
        d = self.root / "docs" / "feature-pipeline" / "audit-log" / "fixes" / "BUG-512"
        d.mkdir(parents=True)
        (d / "sdd.md").write_text(FIX_DELTA, encoding="utf-8")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = spec_cli.main(["--project-root", str(self.root), "diff", "BUG-512"])
        self.assertEqual(rc, 2)


# ── режим (--master-first) + отчёт + архивация доков на merge ──────────────

FULL_STEPS = ["02-sdd", "02-design", "05-tests", "06-spec"]


def _manifest(skill: str, ids, **status):
    return {"version": 2, "skill": skill, "pipeline_id": "2026-09-22-100000",
            "started_at": "2026-09-22T10:00:00Z",
            "steps": [{"id": i, "title": i, "status": status.get(i, "completed"),
                       "depends_on": []} for i in ids]}


class MergeArchiveBase(unittest.TestCase):
    """Проект с ЗАВЕРШЁННЫМ прогоном: только у такого merge вправе убрать доки."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "ground").mkdir()
        (self.root / "ground" / "pipeline.json").write_text(
            json.dumps(PIPELINE, ensure_ascii=False), encoding="utf-8")
        d = self.root / "docs" / "feature-pipeline" / "report-export"
        d.mkdir(parents=True)
        (d / "sdd.md").write_text(SDD_A, encoding="utf-8")
        st = self.root / "ground" / "statements" / "feature-pipeline" / "report-export"
        st.mkdir(parents=True)
        (st / "manifest.json").write_text(
            json.dumps(_manifest("feature-pipeline", FULL_STEPS), ensure_ascii=False),
            encoding="utf-8")
        self.docs = d
        self.archived = self.root / "docs" / "archive" / "report-export"
        self.spec = self.root / "docs" / "specs" / "claims" / "spec.md"

    def tearDown(self):
        self._tmp.cleanup()

    def _r(self, *argv):
        spec_cli._GRAMMAR_CACHE.pop(str(self.root), None)
        return run("--project-root", str(self.root), *argv)

    def _second_delta(self, slug="audit-log", body=SDD_B):
        """Вторая дельта с собственным завершённым прогоном — для --all."""
        d = self.root / "docs" / "feature-pipeline" / slug
        d.mkdir(parents=True)
        (d / "sdd.md").write_text(body, encoding="utf-8")
        st = self.root / "ground" / "statements" / "feature-pipeline" / slug
        st.mkdir(parents=True)
        (st / "manifest.json").write_text(
            json.dumps(_manifest("feature-pipeline", FULL_STEPS), ensure_ascii=False),
            encoding="utf-8")
        return d


class ArchiveOnMergeTest(MergeArchiveBase):
    """Дефолт (без флага): слили — и доки уехали с рабочего стола."""

    def test_merge_archives_docs(self):
        rc, out = self._r("merge", "report-export", "-y")
        self.assertEqual(rc, 0)
        self.assertTrue(self.spec.exists())
        self.assertFalse(self.docs.exists())
        self.assertTrue((self.archived / "sdd.md").is_file())
        self.assertIn("docs/archive/report-export", out.replace("\\", "/"))

    def test_no_archive_keeps_docs(self):
        rc, out = self._r("merge", "report-export", "-y", "--no-archive")
        self.assertEqual(rc, 0)
        self.assertTrue((self.docs / "sdd.md").is_file())
        self.assertFalse(self.archived.exists())
        self.assertIn("--no-archive", out)

    def test_dry_run_touches_nothing(self):
        rc, out = self._r("merge", "report-export", "-y", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertFalse(self.spec.exists())
        self.assertTrue((self.docs / "sdd.md").is_file())
        self.assertIn("dry-run", out)

    def test_preview_conflict_matches_apply_without_touching_master(self):
        self._r("merge", "report-export", "-y", "--no-archive")
        before = self.spec.read_bytes()
        sdd = self.docs / "sdd.md"
        sdd.write_text(SDD_A.replace("отчёт сформирован", "отчёт подписан"), encoding="utf-8")
        for flag in ("--dry-run", "-y"):
            rc, out = self._r("merge", "report-export", flag, "--json")
            self.assertEqual(rc, 3, out)
            row = json.loads(out)["features"][0]
            self.assertEqual(row["blocked"], ["REQ-0001"])
            self.assertFalse(row["archive_planned"] or row["archived"] or row["master_written"])
            self.assertEqual(self.spec.read_bytes(), before)
        self.assertTrue(sdd.is_file())

    def test_nested_scenarios_and_unmapped_acceptance_survive_archive(self):
        (self.docs / "sdd.md").write_text(
            "# SDD: Экспорт\n## 3. Функциональные требования\n"
            "Гость не может экспортировать.\n### Экспорт отчёта\nСистема экспортирует отчёт.\n"
            "#### Сценарий CSV\n- Given оператор When сохраняет Then получает CSV\n"
            "## 7. Критерии приёмки\n- Given аудитор When сохраняет Then журнал содержит запись\n",
            encoding="utf-8")
        rc, out = self._r("merge", "report-export", "-y", "--json")
        self.assertEqual(rc, 0, out)
        reqs = engine.parse_master(self.spec.read_text(encoding="utf-8"))
        self.assertEqual([r["title"] for r in reqs],
                         ["Экспорт — общие требования", "Экспорт отчёта", "Экспорт — критерии приёмки"])
        self.assertIn("Гость не может экспортировать", reqs[0]["statement"])
        self.assertIn("получает CSV", reqs[1]["scenarios"][0])
        self.assertIn("журнал содержит запись", reqs[2]["scenarios"][0])
        self.assertTrue(self.archived.exists())

    def test_disabled_master_leaves_docs_and_master_unchanged(self):
        policy = self.root / "ground/pipeline.json"
        cfg = json.loads(policy.read_text(encoding="utf-8"))
        cfg["docs"]["master"]["enabled"] = False
        policy.write_text(json.dumps(cfg), encoding="utf-8")
        rc, out = self._r("merge", "report-export", "-y", "--json")
        self.assertEqual(rc, 3, out)
        self.assertEqual(json.loads(out)["problem"], "master-disabled")
        self.assertFalse(self.spec.exists() or self.archived.exists())
        self.assertTrue((self.docs / "sdd.md").is_file())

    def test_preview_and_apply_report_different_archive_fields(self):
        rc, out = self._r("merge", "report-export", "--dry-run", "--json")
        self.assertEqual(rc, 0, out)
        row = json.loads(out)["features"][0]
        self.assertTrue(row["archive_planned"])
        self.assertFalse(row["archived"] or row["master_written"] or self.spec.exists())
        self.assertTrue(row["patch"])
        rc, out = self._r("merge", "report-export", "-y", "--json")
        self.assertEqual(rc, 0, out)
        applied = json.loads(out)["features"][0]
        self.assertTrue(applied["archived"] and applied["master_written"])
        self.assertFalse(applied["archive_planned"])
        self.assertEqual(applied["archive_target"], row["archive_target"])

    def test_unfinished_run_keeps_docs_but_merge_succeeds(self):
        """Архивация — best-effort: её отказ не делает слияние неуспешным."""
        st = self.root / "ground/statements/feature-pipeline/report-export/manifest.json"
        st.write_text(json.dumps(_manifest("feature-pipeline", FULL_STEPS,
                                           **{"05-tests": "pending"}), ensure_ascii=False),
                      encoding="utf-8")
        rc, out = self._r("merge", "report-export", "-y")
        self.assertEqual(rc, 0)
        self.assertTrue(self.spec.exists())
        self.assertTrue((self.docs / "sdd.md").is_file())
        self.assertIn("остались на месте", out)
        self.assertIn("/forge-archive put report-export", out)


class MergeReportTest(MergeArchiveBase):
    """Отчёт печатается ВСЕГДА и в обоих режимах — это и есть ответ «доехало ли до мастера»."""

    def test_report_shows_presence_before_and_after(self):
        rc, out = self._r("merge", "report-export", "-y", "--no-archive")
        self.assertEqual(rc, 0)
        self.assertIn("Отчёт /forge-merge — слияние", out)
        self.assertIn("в мастере:   нет → да", out)
        self.assertIn("new → merged", out)
        self.assertIn("Итог:", out)

    def test_report_is_printed_in_verify_mode_too(self):
        self._r("merge", "report-export", "-y", "--no-archive")
        rc, out = self._r("merge", "report-export", "--master-first", "--no-archive")
        self.assertEqual(rc, 0)
        self.assertIn("Отчёт /forge-merge — сверка (--master-first)", out)
        self.assertIn("в мастере:   да", out)
        self.assertIn("сверено 1", out)

    def test_json_carries_report_and_choices(self):
        rc, out = self._r("merge", "report-export", "--master-first", "--json")
        self.assertEqual(rc, 3)
        data = json.loads(out)
        self.assertEqual(data["mode"], "master-first")
        self.assertEqual(data["exit"], 3)
        f = data["features"][0]
        self.assertEqual(f["slug"], "report-export")
        self.assertIs(f["in_master_before"], False)
        self.assertEqual(f["problem"], "divergence")
        self.assertFalse(f["master_written"])
        self.assertEqual([c["id"] for c in data["choices"]],
                         ["align-delta", "merge-anyway", "archive-force"])

    def test_all_reports_every_slug_on_mixed_outcome(self):
        """Одна дельта сверена, другая разошлась: цикл не прерывается, в отчёте обе."""
        self._second_delta()
        self._r("merge", "report-export", "-y", "--no-archive")
        rc, out = self._r("merge", "--all", "--master-first", "--no-archive")
        self.assertEqual(rc, 3)
        self.assertIn("report-export", out)
        self.assertIn("audit-log", out)
        self.assertIn("сверено 1", out)
        self.assertIn("требует решения 1", out)


class MasterFirstFlagTest(MergeArchiveBase):
    """Режим задаёт ФЛАГ КОМАНДЫ, а не ключ конфига: сверка и архивация, без записи в мастер."""

    def test_divergence_exits_3_and_leaves_master_untouched(self):
        rc, out = self._r("merge", "report-export", "--master-first")
        self.assertEqual(rc, 3)
        self.assertFalse(self.spec.exists(), "--master-first не имеет права писать мастер")
        self.assertTrue((self.docs / "sdd.md").is_file())
        self.assertIn("нужно решение — divergence", out)
        self.assertIn("/forge-merge report-export", out)   # вариант «всё-таки слить»

    def test_without_flag_the_same_delta_is_merged(self):
        """Эскейпа не нужно: запуск без флага И ЕСТЬ разрешение слить."""
        rc, _ = self._r("merge", "report-export", "-y", "--no-archive")
        self.assertEqual(rc, 0)
        self.assertTrue(self.spec.exists())

    def test_matching_delta_is_verified_and_archived(self):
        self._r("merge", "report-export", "-y", "--no-archive")
        rc, out = self._r("merge", "report-export", "--master-first", "-y")
        self.assertEqual(rc, 0)
        self.assertIn("сверка прошла", out)
        self.assertFalse(self.docs.exists())
        self.assertTrue((self.archived / "sdd.md").is_file())

    def test_config_key_no_longer_switches_the_mode(self):
        """Осевший в policy.json spec.master_source ничего не решает — режим только флагом."""
        cfg = json.loads((self.root / "ground" / "pipeline.json").read_text(encoding="utf-8"))
        cfg["spec"]["master_source"] = "master-first"
        (self.root / "ground" / "pipeline.json").write_text(json.dumps(cfg), encoding="utf-8")
        rc, _ = self._r("merge", "report-export", "-y", "--no-archive")
        self.assertEqual(rc, 0)
        self.assertTrue(self.spec.exists(), "ключ конфига больше не переключает режим")

    def test_diff_flags_divergence_too(self):
        rc, out = self._r("diff", "report-export", "--master-first")
        self.assertEqual(rc, 3)
        self.assertIn("расхождение с мастером", out)


class PostCheckGateTest(MergeArchiveBase):
    """Доки уезжают только на ПОДТВЕРЖДЁННОМ merged — слову вызывающего архивация не верит."""

    def test_unconfirmed_master_holds_the_docs(self):
        real = spec_cli._plan_state
        # пост-проверка не подтвердила
        spec_cli._plan_state = lambda *a, **kw: (
            "drifted", {"ops": ["= REQ-0002: другое (1 сценар.)",
                                "~ REQ-0001: Экспорт отчёта по заявкам (1 сценар.)"]})
        try:
            rc, out = self._r("merge", "report-export", "-y")
        finally:
            spec_cli._plan_state = real
        self.assertEqual(rc, 3)
        self.assertTrue(self.spec.exists(), "мастер записан")
        self.assertTrue((self.docs / "sdd.md").is_file(), "а доки обязаны остаться на месте")
        self.assertFalse(self.archived.exists())
        self.assertIn("нужно решение — not-confirmed", out)
        # Отчёт обязан сказать, что запись УЖЕ в мастере и откатывать её нельзя, и показать,
        # что именно разошлось, — иначе модель удаляет записанное и сливает заново.
        self.assertIn("мастер ЗАПИСАН", out)
        self.assertIn("не удаляй", out)
        tail = out.split("после записи разбор видит:", 1)[1]
        self.assertIn("~ REQ-0001", tail)
        self.assertNotIn("= REQ-0002", tail)

    def test_column_gwt_into_symlinked_master_is_confirmed(self):
        """Боевой прогон KIDPPRB-10815: мастер из соседнего репо подключён симлинком, шаги
        Given/When/Then в дельте столбиком. Было: запись подменяла симлинк копией spec.md в
        репо кода, а пост-проверка видела `~` по только что записанному → not-confirmed."""
        self._r("merge", "report-export", "-y", "--no-archive")
        real = self.root / "spec-repo" / "claims.md"
        real.parent.mkdir()
        self.spec.rename(real)
        self.spec.symlink_to(real)
        d = self._second_delta(body="""# SDD: Поиск по всем статусам

## 3. Функциональные требования (Given-When-Then)
### Сценарий 1. Флаг не передан
- **Given** клиент вызывает поиск без флага
- **When** система фильтрует по статусам
- **Then** возвращаются документы из статусов 2, 10, 12
""")
        rc, out = self._r("merge", "audit-log", "-y")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("not-confirmed", out)
        self.assertIn("(1 сценар.)", out)
        self.assertTrue(self.spec.is_symlink(), "симлинк на мастер обязан остаться симлинком")
        self.assertIn("Сценарий 1. Флаг не передан", real.read_text(encoding="utf-8"))
        self.assertFalse(d.exists(), "подтверждённое слияние увозит доки в архив")

    def test_blocked_modify_holds_the_docs(self):
        self._r("merge", "report-export", "-y", "--no-archive")
        (self.docs / "sdd.md").write_text(SDD_A.replace("отчёт сформирован", "отчёт подписан"),
                                          encoding="utf-8")
        rc, out = self._r("merge", "report-export", "-y")
        self.assertEqual(rc, 3)
        self.assertIn("нужно решение — blocked-modify", out)
        self.assertTrue((self.docs / "sdd.md").is_file())
        self.assertFalse(self.archived.exists())


class DeltaStateTest(MergeArchiveBase):
    """Публичный вход, которым архивация проверяет, видел ли мастер эту дельту."""

    def test_new_then_merged(self):
        self.assertEqual(spec_cli.delta_state(self.root, "report-export"), "new")
        self._r("merge", "report-export", "-y", "--no-archive")
        self.assertEqual(spec_cli.delta_state(self.root, "report-export"), "merged")

    def test_unknown_slug_is_no_delta(self):
        self.assertEqual(spec_cli.delta_state(self.root, "нет-такой"), "no-delta")

    def test_master_disabled_is_no_master(self):
        cfg = json.loads((self.root / "ground" / "pipeline.json").read_text(encoding="utf-8"))
        cfg["docs"]["master"]["enabled"] = False
        (self.root / "ground" / "pipeline.json").write_text(json.dumps(cfg), encoding="utf-8")
        self.assertEqual(spec_cli.delta_state(self.root, "report-export"), "no-master")



PLAN = {"feature_slug": "report-export", "tasks": [
    {"id": "T1", "title": "Сервис отчёта", "layers": ["service"],
     "artifacts": ["service/ReportService.java"], "acceptance": ["отчёт сформирован"],
     "sdd_ref": "sdd.md#x", "reuses": [], "depends_on": []},
    {"id": "T2", "title": "REST-эндпойнт отчёта", "layers": ["controller"],
     "artifacts": ["controller/ReportController.java"], "acceptance": ["200"],
     "sdd_ref": "sdd.md#y", "reuses": [], "depends_on": ["T1"]}]}


class ImplCheckOnMergeTest(MergeArchiveBase):
    """Дельта — намерение. Merge сверяет task-plan с кодом — файлы задач, тест на каждый
    критерий приёмки и прошедший гейт приёмки в журнале прогона — и пишет итог в журнал
    мастера; несделанное как факт в мастер молча не уходит."""

    TEST = """package com.x;

class ReportTest {
    // @acceptance report-export:T1.1
    @Test
    void shouldBuildReport() {}

    // @acceptance report-export:T2.1
    @Test
    void shouldReturn200() {}
}
"""

    def setUp(self):
        super().setUp()
        (self.docs / "task-plan.json").write_text(json.dumps(PLAN, ensure_ascii=False),
                                                  encoding="utf-8")
        self.build_steps = FULL_STEPS + ["04-build-T1", "04-build-T2"]
        self.manifest = self.root / "ground/statements/feature-pipeline/report-export/manifest.json"
        self.manifest.write_text(json.dumps(_manifest("feature-pipeline", self.build_steps)), encoding="utf-8")
        self.code = self.root / "app" / "src" / "main" / "java" / "com" / "x"

    def _write(self, rel):
        f = self.code / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("class X {}\n", encoding="utf-8")

    def _all_code(self):
        self._write("service/ReportService.java")
        self._write("controller/ReportController.java")

    def _tests(self):
        t = self.root / "app" / "src" / "test" / "java" / "com" / "x" / "ReportTest.java"
        t.parent.mkdir(parents=True, exist_ok=True)
        t.write_text(self.TEST, encoding="utf-8")

    def _gate(self, step, passed=True, cmd="python3 check_acceptance.py p --expect green"):
        sys.path.insert(0, str(SCRIPT_DIR.parents[2] / "hooks"))
        import forge_events as FE
        FE.append_event(self.root, "feature-pipeline", "report-export", "gate",
                        step_id=step, passed=passed, cmd=cmd, expect="success")

    def test_implemented_plan_is_recorded_in_journal(self):
        self._all_code()
        self._tests()
        self._gate("04-build-T1")
        self._gate("04-build-T2")
        rc, out = self._r("merge", "report-export", "-y")
        self.assertEqual(rc, 0, out)
        text = self.spec.read_text(encoding="utf-8")
        self.assertIn("код сверен с task-plan: реализовано 2/2 задач", text)
        self.assertIn("  - T2 «REST-эндпойнт отчёта» — реализована; критерии приёмки 1/1 "
                      "подтверждены тестами (гейт 04-build-T2", text)
        self.assertIn("    - report-export:T1.1 «отчёт сформирован» — "
                      "com.x.ReportTest.shouldBuildReport ✓", text)
        self.assertTrue((self.archived / "task-plan.json").is_file())

    def test_missing_code_blocks_merge(self):
        self._write("service/ReportService.java")
        self._tests()
        rc, out = self._r("merge", "report-export", "-y")
        self.assertEqual(rc, 3)
        self.assertFalse(self.spec.exists(), "мастер не тронут")
        self.assertTrue((self.docs / "sdd.md").is_file(), "доки на месте")
        self.assertIn("not-implemented", out)
        self.assertIn("✗ T2 «REST-эндпойнт отчёта» — НЕ реализована: нет в коде "
                      "controller/ReportController.java", out)
        self.assertIn("--allow-unimplemented", out)

    def test_criterion_without_test_blocks_merge(self):
        self._all_code()
        rc, out = self._r("merge", "report-export", "-y", "--dry-run")
        self.assertEqual(rc, 3)
        self.assertIn("у 1 из 1 критериев приёмки нет теста", out)

    def test_tests_without_passed_gate_are_unverified(self):
        """Маркер в коде — ещё не доказательство: нужен прошедший гейт приёмки в журнале."""
        self._all_code()
        self._tests()
        self._gate("04-build-T1")
        self._gate("04-build-T2", cmd="python3 check_build.py p --task T2")
        rc, out = self._r("merge", "report-export", "-y", "--dry-run")
        self.assertEqual(rc, 3)
        self.assertIn("T2 «REST-эндпойнт отчёта» — НЕ подтверждена: тесты критериев есть, "
                      "но гейт приёмки", out)

    def test_allow_unimplemented_records_what_is_missing(self):
        self._write("service/ReportService.java")
        rc, out = self._r("merge", "report-export", "-y", "--allow-unimplemented")
        self.assertEqual(rc, 0, out)
        text = self.spec.read_text(encoding="utf-8")
        self.assertIn("реализовано 0/2 задач", text)
        self.assertIn("T2 «REST-эндпойнт отчёта» — НЕ реализована: нет в коде "
                      "controller/ReportController.java", text)
        self.assertIn("    - report-export:T1.1 «отчёт сформирован» — НЕТ теста", text)

    def test_open_build_step_is_not_done(self):
        self._all_code()
        self._tests()
        st = self.root / "ground/statements/feature-pipeline/report-export/manifest.json"
        st.write_text(json.dumps(_manifest("feature-pipeline", self.build_steps,
                                           **{"04-build-T2": "pending"})), encoding="utf-8")
        rc, out = self._r("merge", "report-export", "-y", "--dry-run")
        self.assertEqual(rc, 3)
        self.assertIn("шаг 04-build-T2 не закрыт (pending)", out)

    def test_missing_build_step_blocks_even_with_acceptance_gate(self):
        self._all_code()
        self._tests()
        self._gate("04-build-T1")
        self._gate("04-build-T2")
        self.manifest.write_text(json.dumps(_manifest("feature-pipeline", FULL_STEPS)), encoding="utf-8")
        rc, out = self._r("merge", "report-export", "-y", "--json")
        self.assertEqual(rc, 3, out)
        self.assertEqual(json.loads(out)["features"][0]["impl"]["tasks"][0]["status"], "not-built")
        self.assertFalse(self.spec.exists())

    def test_unchanged_required_file_blocks_baseline_but_legacy_reuse_passes(self):
        import subprocess
        from checkpoint import create_checkpoint

        def git(*args):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)

        git("init", "-q")
        self._write("service/Existing.java")
        path = (self.code / "service/Existing.java").relative_to(self.root).as_posix()
        self.assertIsNotNone(create_checkpoint(self.root, "report-export", "00-baseline"))
        self._all_code()
        self._tests()
        self._gate("04-build-T1")
        self._gate("04-build-T2")
        plan = json.loads(json.dumps(PLAN))
        plan["tasks"][0]["reuses"] = [path]
        task_file = self.docs / "task-plan.json"
        task_file.write_text(json.dumps(plan), encoding="utf-8")
        rc, out = self._r("merge", "report-export", "--dry-run", "--json")
        self.assertEqual(rc, 0, out)
        plan["tasks"][0]["changes"] = [path]
        task_file.write_text(json.dumps(plan), encoding="utf-8")
        rc, out = self._r("merge", "report-export", "-y", "--json")
        self.assertEqual(rc, 3, out)
        self.assertEqual(json.loads(out)["features"][0]["impl"]["tasks"][0]["untouched"], [path])
        self.assertFalse(self.spec.exists())
        (self.root / path).write_text("class Existing { int revised; }\n", encoding="utf-8")
        rc, out = self._r("merge", "report-export", "-y", "--json")
        self.assertEqual(rc, 0, out)

    def test_unreadable_plan_cannot_be_overridden_as_unimplemented(self):
        (self.docs / "task-plan.json").write_text("{", encoding="utf-8")
        rc, out = self._r("merge", "report-export", "-y", "--json", "--allow-unimplemented")
        self.assertEqual(rc, 3)
        self.assertEqual(json.loads(out)["features"][0]["problem"], "invalid-plan")
        self.assertFalse(self.spec.exists())

    def test_manual_criterion_needs_human_and_lands_in_master(self):
        plan = json.loads(json.dumps(PLAN))
        plan["tasks"][1]["acceptance"].append(
            {"text": "ответ виден в UI оператора", "verify": "manual",
             "reason": "UI e2e нет, проверяет аналитик на стенде"})
        (self.docs / "task-plan.json").write_text(json.dumps(plan, ensure_ascii=False),
                                                  encoding="utf-8")
        self._all_code()
        self._tests()
        self._gate("04-build-T1")
        self._gate("04-build-T2")
        rc, out = self._r("merge", "report-export", "-y", "--dry-run")
        self.assertEqual(rc, 3)
        self.assertIn("ручной проверки человек не подтвердил", out)
        import subprocess
        rp = SCRIPT_DIR.parents[1] / "pipeline-state" / "scripts" / "record_approval.py"
        subprocess.run([sys.executable, str(rp), "--project", str(self.root), "--key",
                        "acceptance-report-export-T2.2", "--kind", "acceptance",
                        "--approver", "analyst", "--evidence", "проверено на стенде, скрин в задаче",
                        "--reason", "виден"], check=True, capture_output=True)
        rc, out = self._r("merge", "report-export", "-y")
        self.assertEqual(rc, 0, out)
        text = self.spec.read_text(encoding="utf-8")
        self.assertIn("    - report-export:T2.2 «ответ виден в UI оператора» — проверено "
                      "вручную: analyst, проверено на стенде, скрин в задаче", text)

    def test_no_plan_merges_with_note(self):
        (self.docs / "task-plan.json").unlink()
        rc, out = self._r("merge", "report-export", "-y")
        self.assertEqual(rc, 0, out)
        self.assertIn("с кодом не сверено", self.spec.read_text(encoding="utf-8"))


class StoryWithFixMergeTest(MergeArchiveBase):
    """`merge --all` стори с фиксом внутри. Раньше стори архивировалась сразу после своего
    слияния и уносила fixes/ неслитыми: merge фикса падал на «нет дельты», стейт фикса
    оставался в ground/statements/ сиротой."""

    def setUp(self):
        super().setUp()
        fx = self.docs / "fixes" / "BUG-512"
        fx.mkdir(parents=True)
        (fx / "sdd.md").write_text(FIX_DELTA, encoding="utf-8")
        st = self.root / "ground" / "statements" / "forgefix" / "BUG-512"
        st.mkdir(parents=True)
        man = _manifest("forgefix", ["fix-intake", "fix-green", "fix-spec"])
        man["inputs"] = {"story": "report-export"}
        (st / "manifest.json").write_text(json.dumps(man), encoding="utf-8")

    def test_all_merges_fix_and_archives_both(self):
        rc, out = self._r("merge", "--all", "-y", "--allow-modify")
        self.assertEqual(rc, 0, out)
        self.assertIn("отчёт пуст, ошибки нет", self.spec.read_text(encoding="utf-8"))
        self.assertTrue((self.archived / "fixes" / "BUG-512" / "sdd.md").is_file())
        self.assertTrue((self.root / "ground/archive/forgefix/BUG-512/manifest.json").is_file())
        self.assertFalse((self.root / "ground/statements/forgefix/BUG-512").exists())
        self.assertIn("уехали вместе со стори report-export", out)

    def test_story_alone_waits_for_its_fix(self):
        rc, out = self._r("merge", "report-export", "-y")
        self.assertEqual(rc, 0, out)
        self.assertTrue((self.docs / "fixes" / "BUG-512" / "sdd.md").is_file(),
                        "неслитый фикс не уезжает вместе со стори")
        self.assertIn("не сведённые с мастером", out)

    def test_story_counts_as_merged_after_its_fix(self):
        """Фикс переписал требование стори — стори не «drifted», и её «~» не откатывает фикс."""
        self._r("merge", "report-export", "-y", "--no-archive")
        self._r("merge", "BUG-512", "-y", "--allow-modify", "--no-archive")
        self.assertEqual(spec_cli.delta_state(self.root, "report-export"), "merged")
        rc, out = self._r("merge", "report-export", "-y", "--allow-modify", "--no-archive")
        self.assertEqual(rc, 0)
        self.assertIn("отчёт пуст, ошибки нет", self.spec.read_text(encoding="utf-8"))

if __name__ == "__main__":
    unittest.main(verbosity=2)
