# Skills Registry — Context Supply Chain (PDLC v3.5)

Концепция (стр. 180, 294): AGENTS.md / skills / evals — это **supply chain**. У каждого артефакта
должен быть **owner**, **validity** (срок переоценки), **scope** (где применим) и **eval coverage**.
Иначе они тихо устаревают и начинают вредить. Этот реестр — лёгкая реализация: один источник правды
по жизненному циклу скиллов forge (без правки frontmatter).

- **Owner**: `@team` — заменить на реального владельца на целевой машине.
- **Validity**: дата следующей ревизии (пересмотреть актуальность к этой дате).
- **Scope**: к каким проектам/контексту применим.
- **Evals**: чем покрыт (есть ли детерминированная проверка/гейт/eval).

| Skill | Owner | Validity | Scope | Evals |
|---|---|---|---|---|
| router | @team | 2026-12 | точка входа: выбор режима fix/full/tech, делегация на общий control-plane | — (вход не форсится рантаймом; смягчения — preflight, check_fix_scope, check_tech_scope) |
| feature-pipeline | @team | 2026-12 | Java/Spring фичи end-to-end до верифицированного артефакта (режим full; доставка — на пользователе) | gate-скрипты + hooks/evals |
| forgefix | @team | 2026-12 | минорный дефект (режим fix: диагностика→**гейт фикс-плана**→RED воспроизводит баг→минимальный фикс→verify→точечная дельта спеки внутри папки стори; доставка — на пользователе) | check_fix_scope.py + find_spec_anchor.py + record_approval (fix-plan) + record_gate (RED/GREEN/verify) + check_fix_delta.py |
| forgetech | @team | 2026-12 | техзадача без изменения поведения (режим tech: апгрейд библиотек/конфиг; tech-sdd.md+change-plan.json→**утверждение плана (sha256)**→снимок «до»→правка в targets→точный diff+регресс→report.md; доставка — на пользователе) | check_tech_scope.py + check_tech_sdd.py + check_invariants.py (snapshot/expect/compare) + tech_report.py + test_forgetech.py |
| forgeui | @team | 2026-12 | forge-ui — фронт-часть стори во ФРОНТ-репо (профиль поставки `ui`): `ui-spec.md` → дизайн по макету → сборка → проверка против макета; движок по спеке forge-ui (Python stdlib, MCP `forge-ui`). Исполняются `ui-spec`, `ui-design` и `ui-build` (гейты design / build); `ui-verify` — exit 3 «не реализовано» | check_ui_spec.py + ui_gate.py + test_forge-ui_specs.py, test_check_ui_spec.py, test_forge-ui_config.py, hooks/test_forge-ui_mcp.py, test_install_kinds.py |
| pipeline-state | @team | 2026-12 | оркестраторы >3 субагентов | test_archive.py + косвенно через evals |
| project-grounder | @team | 2026-12 | фаза 1: инвентарь для гейтов дизайна (своих скриптов нет — зовёт system-analyst) | ensure_inventory.py, verify_coverage.py |
| system-analyst | @team | 2026-12 | скан Java/Spring сервиса; требования-мастер (spec_cli/merge/check) и ресерч ФОРМЫ спеки проекта (analyze_spec → spec-conventions.json, spec_grammar) | verify_coverage.py, test_spec_grammar.py, test_analyze_spec.py |
| sdd | @team | 2026-12 | BRD → спецификация (sdd.md) | check_sdd_doc.py |
| tech-design | @team | 2026-12 | SDD → план + слои | check_taskplan.py, check_sdd.py |
| java-spring-dev | @team | 2026-12 | генерация Java-кода | check_build.py |
| test-writer | @team | 2026-12 | тестописатель RED/GREEN (feature-pipeline §4.1/§4.4, forgefix fix-red); кэш конвенций тестовой базы scan/test-conventions.json | test_analyze_tests.py + check_tests_red.py / check_tautological_tests.py |
| jira-task-writer | @team | 2026-12 | создание задач Jira | check_jira.py |
| minor-defect-fix | @team | 2026-12 | LEGACY-путь дефекта (со своей доставкой commit/PR/отчёт); в forge-пайплайне заменён `forgefix`. Живой артефакт — общий `scripts/check_coverage.py`, его зовут все ветки | check_coverage.py |
| defect-analyzer | @team | 2026-12 | анализ дефекта | — |
| bugfix-developer | @team | 2026-12 | минимальный фикс | — |
| brd-interview | @team | 2026-12 | сбор требований интервью | — |
| brd-grounder | @team | 2026-12 | grounding для BRD | — |
| business-requirements | @team | 2026-12 | BRD из идеи | — |
| config-helper | @team | 2026-12 | CLI и `forge-config` для настроек проекта, гейтов, риска и фичи | test_config.py, test_forge_config.py, test_install_kinds.py |
| specgraph | @team | 2026-12 | граф Markdown-спецификации в Obsidian, `/forge-graph` и MCP `spec-graph` | test_specgraph_mcp.py, test_graph_config.py, test_install_kinds.py |
| harness-verifier | @team | 2026-12 | семантическая верификация харнеса (скиллы+хуки) перед релизом | методический (бриф+чек-лист) |
| pdf / pptx | @team | 2026-12 | работа с PDF/PPTX — внешние скиллы рантайма, каталогов в `skills/` этого репо НЕТ (не деплоятся Forge) | — |

## Control-plane хуки (тоже часть supply chain)

| Hook | Owner | Validity | Назначение | Evals |
|---|---|---|---|---|
| gate-guard + risk_ladder + risk-policy.json | @team | 2026-12 | risk ladder R0–R5, deny-first | hooks/evals/run-evals.py |
| destructive-blocker | @team | 2026-12 | блок деструктивных команд | run-evals.py |
| tdd-guard / eval-guard | @team | 2026-12 | блок src/main без RED-теста / без пройденных eval'ов задачи | run-evals.py |
| tech-guard | @team | 2026-12 | скоуп записи tech-ветки: только tech-apply, согласие на текущий план (sha256), снимок «до», targets | test_tech-guard.py |
| ui-guard | @team | 2026-12 | запреты forge-ui (слой F) кодом во фронт-ветке forgeui: канон и сырые экспорты макета не читаются, код модуля (outputDir) — только на ui-build при действительной подписи плана (signature_state), инлайн-svg запрещён | test_ui-guard.py, run-evals.py (N1, N3, N6, N9, N12) |
| graph-guard | @team | 2026-12 | рёбра графа спеки не правятся руками (spec-graph): frontmatter и маркеры graph:* заметок vault, новые заметки, _graph/ и .spec-graph/ пишут только инструменты graph_* | test_graph-guard.py |
| sod-enforcer / inline-phase-guard | @team | 2026-12 | separation of duties (сборка фронта npm/tsc/vite/playwright — как gradle/mvn) / блок inline-работы в subagent-фазах, включая продуктивные MCP-инструменты шага (`phase_tools`) | run-evals.py, test_sod-enforcer.py, test_inline-phase-guard.py |
| pii-boundary | @team | 2026-12 | граница PII при записи; мок-данные макета в `mocks.ts` модуля forge-ui — только дословно из канона трека | run-evals.py, test_pii-boundary.py |
| prompt-guard | @team | 2026-12 | детект prompt-injection | run-evals.py |
| state-write-guard | @team | 2026-12 | единственный легальный писатель control-plane: блок прямой записи И удаления (`rm`/`mv`/`touch`) манифеста, approvals, evals, inventory, task-plan, а во фронт-репо — состояния движка `.forge-ui/` (конфиг, карта, трек, канон, план, прогресс сборки) | run-evals.py, test_state-write-guard.py |
| fork-syntax-guard | @team | 2026-12 | читаемый отказ вместо молчаливого deny нативного сейфти форка (`$(...)`, backticks, `find -exec`) | run-evals.py |
| grounding-evidence | @team | 2026-12 | пишет evidence чтения grounding-excerpt — по нему gate-guard снимает блок фазы `01-grounding` | test_grounding-evidence.py |
| forge-ui-attempt-log | @team | 2026-12 | локальная диагностика неудачных вызовов инструментов в установленном forge-ui | test_forge_ui_log.py |
| file-journal | @team | 2026-12 | журнал изменённых файлов фичи — скоуп восстановления кода для `rollback.py` | test_file-journal.py |
| state-recorder / context-injector / phase-gate | @team | 2026-12 | state/context/stop | run-evals.py |
| context_metrics | @team | 2026-12 | Stop/SubagentStop, метрики контекста и локальный отчёт | test_context_metrics.py |

> При изменении любого скилла/хука — обнови строку (validity, evals). Реестр ревьюится на каждой
> validity-дате; протухшие артефакты деактивируются, а не оставляются «как есть».
