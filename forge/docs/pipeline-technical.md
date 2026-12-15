# Feature Pipeline — документ для технических специалистов

> **Кому:** инженеры, кто будет запускать, дорабатывать или дебажить конвейер.
> **О чём:** что именно вызывается на каждой фазе — субагенты, скиллы, судьи (`run_judge.py`),
> execution-gate-скрипты (`check_*.py`), хуки control-plane и шаги манифеста `pipeline-state`.
> Бизнес-обзор — в [pipeline-business.md](pipeline-business.md). Источник правды — `FORGE.md`
> и `skills/feature-pipeline/SKILL.md`.

---

## 0. Архитектурный принцип

**PDLC v3.5: `Pipeline > model; hooks = enforcement; skills = guidance`.**

- **SKILL.md** — guidance: модель может проигнорировать.
- **Хуки (control-plane)** — enforcement: рантайм форсит правила (risk ladder, TDD, grounding-
  evidence, inline-phase, phase-gate). Блокировка = `exit 2` + причина в `stderr`.
- **Судьи + execution-gates** — детерминированные проверки, которые закрывают шаг только при PASS.

> Хуки рантайм берёт из extension'а forge проекта (`<project>/.gigacode/extensions/forge/hooks/hooks.json`,
> ставит `install.sh forge`; gigacode 26.9 — без флагов;
> `--experimental-hooks` и `-y` из CLI убраны). `[HOOK_REGISTRY] 0 hook entries` на старте —
> control-plane молчит. Перед прогоном — `preflight.py` (exit 0 = харнес активен).
> Запуск — **интерактивный** (`gigacode`, дальше `/forge <задача>`): в headless рантайм не даёт
> выполнить `agent`, пока он не разрешён в `--allowed-tools`, а фаза без субагента упирается в
> `inline-phase-guard` (INSTALL.md §4).

---

## 1. Полный поток вызовов

```mermaid
flowchart TD
    PRE[preflight.py<br/>харнес активен?] --> RES[resolve_phases.py<br/>динамический реестр фаз]
    RES --> CFG[init_pipeline_config.py<br/>+ jira_discover.py]
    CFG --> ST[pipeline-state init.py<br/>--feature slug]

    ST --> P0[Фаза 0: BRD]
    P0 --> P1[Фаза 1: Grounding]
    P1 --> P2[Фаза 2: Design]
    P2 --> P25[Фаза 2.5: Jira]
    P25 --> P3[Фаза 3: Build TDD]
    P3 --> P4[Фаза 4: Verify]
    P4 --> P5[Фаза 5: Document]
    P5 --> END([Верифицированный артефакт<br/>доставка — на пользователе])

    classDef phase fill:#e6f0ff,stroke:#6ea8fe,color:#0b3a7a;
    class P0,P1,P2,P25,P3,P4,P5 phase;
```

**Главное правило исполнения:** фазы Design / Build / Verify / Document выполняются
**ТОЛЬКО через явный вызов `agent(subagent_type="general-purpose", ...)`**, не inline.
Оркестратор лишь: ведёт `pipeline-state`, показывает гейты человеку, вызывает субагентов,
гоняет execution-gates. Inline-исполнение субагентной фазы — баг (теряется изоляция контекста
и устойчивость к обрыву стрима).

---

## 2. Кто что исполняет (механизм)

| Фаза | Исполнитель | Механизм | Гейт человека |
|---|---|---|---|
| Конфиг, чтение Jira-входа, скоуп-чек | главный агент | — | — |
| 0 Discovery (BRD) | интервью inline + BRD-писатель | вложенный скилл + субагент | **Гейт 1** |
| 1 Grounding | `system-analyst` | оркестратор субагентов | Гейт grounding |
| 2 SDD | `sdd` | субагент (контракт §4.0a) | **Гейт SDD** |
| 2 Design (вход — `sdd.md`) | `tech-design` | субагент (читает SKILL сам) | **Гейт 2** |
| 2.5 Jira | `jira-task-writer` | субагент (контракт §4.5) | **Гейт 3** |
| 3 Build (per task) | `java-spring-dev` | субагент, TDD RED→GREEN | — |
| 4 Verify | тестописатель + тестраннер | субагенты | — |
| 5 Document | спецадаптер | субагент general-purpose | — |

> **Вложенный скилл vs субагент:** скилл грузится в контекст оркестратора (может задать вопрос);
> субагент изолирован и возвращает JSON с полем `step_id` (его подхватывает хук `state-recorder`).

> **Таксономия гейтов (во избежание путаницы):** нумерованные **Гейт 1–3** НЕ совпадают с номерами
> фаз `P0–P5`. Именованные гейты (**критичности**, **Grounding**, **SDD**) идут без номера. Полный
> список — Гейт 1 → критичности → Grounding → SDD → Гейт 2 → Гейт 3. Прежних Гейтов 4–6 (commit /
> push+PR / отчёт) больше нет: доставки в пайплайне нет, и гейтить нечего.

---

## 3. Манифест шагов (`pipeline-state`)

State намеспейсится по фиче: `<project>/ground/statements/feature-pipeline/<feature>/`.
Завершённый прогон оттуда уезжает в `<project>/ground/archive/<skill>/<feature>/` (`archive.py`,
сам по успеху `/forge-merge` либо вручную `/forge-archive`) — сиблинг `statements/`, а не папка
внутри неё: резолверы активной фичи обходят именно `ground/statements/*`, и из сиблинга
заархивированный прогон выпадает у всех сразу. Не путать с `ground/statements/<skill>/archived/`:
туда `init.py --force` ВЫТЕСНЯЕТ прогон при переиспользовании слага, в любом статусе.

**Какой прогон активен.** Предикат один на всех — `_project.resolve_active_run`: свежайший
ЖИВОЙ манифест (живой = есть шаг в статусе `pending`/`in_progress`/`failed`), а если живых нет —
свежайший вообще. `risk_ladder.active_manifest` и `active_feature_with_skill` — обёртки над ним;
раньше это были три независимые копии обхода, и каждая брала просто свежайший по mtime.

Фильтр живости выбивает ЗАВЕРШЁННЫЙ прогон, но не БРОШЕННЫЙ: у брошенного шаги остались
`pending`, и по статусу он живой. Поэтому резолвер отдаёт ещё и `ambiguous` — признак того, что
выбор сделан тай-брейком по mtime. Кто на него смотрит:

| Читатель | Поведение при `ambiguous` |
|---|---|
| хуки (`gate-guard`, `tdd-guard`, `risk_ladder`, …) | берут выбор по mtime — ответить они обязаны, блокировать прогон из-за неубранного стейта нельзя |
| `config.py set inputs.*/decisions.*`, `config.py repin` | **отказ, exit 3** с перечнем кандидатов: значение per-feature, и промах виден не сразу, а на гейте следующей фазы |
| `config.py get` / `validate` | резолв мягкий: отказ читать сломал бы диагностику на пустом месте |

Убрать лишний прогон: `archive.py abandon <feature> --skill <S> --reason '<почему>'` (стейт без
доков) либо `put <slug> --force --reason` (стейт с доками). Оба — R4: какой прогон брошен,
решает пользователь, нужен маркер `abandon-<feature>` / `archive-force-<slug>` с его цитатой
(вернуть брошенный — `archive.py restore <feature>`). Руками из `ground/statements/` — нельзя,
`state-write-guard` режет unlink.

> **`ground/` — рантайм-каталог данных в ЦЕЛЕВОМ проекте, не в source-репо Forge.** Его создаёт
> `init.py` (`mkdir(parents=True)`), а `init_pipeline_config.py` кладёт туда `policy.json`.
> Отсутствие `ground/` в репозитории Forge — норма, а не дефект: там лежат только `hooks/`+`skills/`,
> а `ground/` появляется в проекте при первом прогоне. Все пути `ground/...` ниже подразумевают
> `<project>/ground/...`.

| step-id | title | depends_on | required_judges |
|---|---|---|---|
| `00-brd` | Discovery / BRD | — | `brd-judge` |
| `01-grounding` | System overview ensured | — | — |
| `02-sdd` | SDD specification (sdd.md) | `00-brd`, `01-grounding` | `sdd-judge` |
| `02-design` | Tech design + task plan | `02-sdd` | `design-judge` |
| `02-eval-plan` | Eval-plan сгенерирован | `02-design` | `eval-judge` |
| `03-jira` | Jira issues created | `02-design` | — |
| `04-test-<taskId>` | TDD RED: тесты падают | `02-design` | `red-judge` |
| `04-build-<taskId>` | TDD GREEN: код зеленит | `04-test-<taskId>`, `02-eval-plan` | `build-judge`, `reuse-judge` |
| `05-tests` | Полный прогон + coverage | все `04-build-*` | `coverage-judge` |
| `06-spec` | Spec updated | `05-tests` | `spec-judge` |

`06-spec` — последний шаг: доставки в пайплайне нет (см. «Доставки в пайплайне НЕТ» ниже).

`04-test-*` и `04-build-*` добавляются после фазы 2 через
`feature-pipeline/scripts/add_steps.py` (он же проставляет `required_judges` и пересобирает gate.json —
версию из `pipeline-state/scripts/` здесь НЕ применять). **Регистр task-id сохраняется**: `T1` → `04-test-T1`.

---

## 4. Детальный sequence: что вызывается по фазам

```mermaid
sequenceDiagram
    participant O as Оркестратор
    participant A as Субагент (agent)
    participant J as run_judge.py
    participant G as check_*.py (gate)
    participant U as Человек

    Note over O: Фаза 0 — BRD
    O->>O: интервью inline (brd-interview / business-requirements)
    O->>A: draft BRD (§4.0)
    A-->>O: brd.md + summary
    O->>A: brd-judge (§7.6)
    A-->>J: verdict
    O->>J: run_judge brd --from-output / --recheck
    O->>U: Гейт 1 + выбор критичности
    Note over O: Фаза 2 — SDD
    O->>G: preflight-validate.py
    O->>A: sdd writer (§4.0a)
    A-->>O: sdd.md + summary
    O->>J: run_judge sdd
    O->>U: Гейт SDD
    Note over O: Фаза 2 — Design (вход sdd.md)
    O->>A: tech-design (читает SKILL сам)
    A-->>O: tech-design.md + task-plan.json
    O->>J: run_judge design
    O->>U: Гейт 2
    Note over O: Фаза 3 — Build (per task)
    O->>A: тестописатель RED (§4.1)
    O->>J: run_judge red --recheck
    O->>A: стабы (§4.2)
    O->>A: java-spring-dev GREEN (§4.3)
    O->>A: build-judge + reuse-judge
    O->>G: check_build.py --task
    Note over O: Фазы 4–5 — Verify, Document
    O->>J: run_judge coverage / spec
    Note over O,U: Конец пайплайна: артефакт верифицирован.<br/>Коммит, PR и отчёт делает пользователь сам.
```

---

## 5. Фаза за фазой — точные вызовы

### Фаза 0 — Discovery (BRD)
- **Стадия 1 (inline):** интервью по `brd-interview/SKILL.md` или `business-requirements/SKILL.md`
  (3–7 вопросов, БЕЗ полного BRD inline).
- **Стадия 2 (субагент):** BRD-писатель (контракт §4.0 `subagent-prompts.md`) → `docs/feature-pipeline/<slug>/brd.md`.
  Jira-ключ протягивается в шапку `brd.md` → `tech-design.md` → `sdd.md`.
- **Judge:** `brd-judge` (LLM-субагент §7.6 + детерминированная проверка код-токенов):
  ```bash
  run_judge.py brd <slug> --from-output <verdict.json> --project-root <project>
  run_judge.py brd <slug> --recheck --project-root <project>
  ```
- **Гейт 1** + **выбор критичности** → пишет `decisions.criticality` и `decisions.auto_max_risk` в манифест фичи
  (low→R2 / medium→R1 / high→R0). До выбора `gate-guard` блокирует любое R2+.

### Фаза 1 — Инвентарь (`01-grounding`)
- **Сборщик:** `system-analyst/scripts/ensure_inventory.py --root . --json` — не LLM-работа.
  - exit 0 — инвентарь в `ground/inventory/` (эфемерный, самоигнорирующийся, в git не едет).
  - exit 2 — пусто (0 модулей и 0 entities): не тот корень репо кода. СТОП.
- Идемпотентен: рескан решается по отпечатку исходников (число файлов + время самого свежего),
  поэтому ловит и добавление, и удаление, и правку на месте. «Поддерживать свежесть» между
  фичами нечего — инвентарь производен от кода.
- **Хард-гейт закрытия** `_check_grounding_substance` в `update.py`: пустой инвентарь не закроет шаг.
- **Форма спеки проекта** (при `docs.master.enabled`): `analyze_spec.py --root . --if-missing` →
  `ground/inventory/spec-conventions.json`. exit 0 — профиль снят (идемпотентно по отпечатку
  мастера); exit 2 — форма не распознана, нужен субагент-ресерчер (§4.0b `subagent-prompts.md`),
  его JSON применяет `analyze_spec.py --apply-research`. Гейт фазы этим не блокируется.
- Человеческий обзор (`docs/system-analysis/`, MD + Mermaid) делает `system-analyst` по запросу
  пользователя — пайплайн его не требует и не обновляет.

### Фаза 2 — SDD (`02-sdd`)
- `preflight-validate.py` (exit 1 = предыдущий шаг сделан inline → СТОП).
- Субагент `sdd` (контракт §4.0a `subagent-prompts.md`) → строгая спецификация `sdd.md`
  (вход: `brd.md` + `ground/inventory/grounding-excerpt.json`). НЕ читать `sdd/SKILL.md` в
  контекст оркестратора.
- **Judge:** `run_judge.py sdd <slug>` (`sdd-judge`).
- **Гейт SDD** — утверждение спецификации (правки → возврат `sdd`; новое бизнес-требование → откат к BRD
  через `pipeline-state/scripts/rollback.py --skill feature-pipeline --feature <слаг> --to-step 00-brd`:
  R4-гейт `--dry-run` → «да» → `record_approval` (с `--evidence`)
  → откат; см. `feature-pipeline/references/rollback.md`).

### Фаза 2 — Design (вход — утверждённый `sdd.md`)
- `preflight-validate.py` (exit 1 = предыдущий шаг сделан inline → СТОП).
- `prepare_design_context.py` → `design-context.json` (выжимка grounding под фичу, ~50–200 строк).
- Субагент `tech-design` проектирует ПО `sdd.md` → `tech-design.md`, `task-plan.json`
  (`sdd.md` уже создан на `02-sdd` — НЕ трогает).
- **Judge:** `run_judge.py design <slug>` (`design-judge`).
- **Гейт 2**, затем `add_steps.py` добавляет `02-eval-plan` и `04-test/build-<taskId>`.

### Фаза 2 (доп.) — Eval-plan
- `build_evals_from_design.py task-plan.json` → `eval-plan.json` (compile / coverage / test_pass на задачу).
- **Judge:** `eval-judge` (§7.1) + `run_judge.py eval <slug>`. Хук `eval-guard` блокирует запись в `src/main`,
  пока eval'ы задачи не пройдены.

### Фаза 2.5 — Jira
- Субагент `jira-task-writer` (контракт §4.5). **Субагент НЕ вызывает `ask_user_question`** — возвращает
  `pending_questions` (Epic, спринт), вопросы задаёт оркестратор и перезапускает субагента с `answers`.
- Цикл показа черновика → правки (`revision`) → «Да». Создание строго по **подтверждённому** черновику.
- **Гейт 3** + `check_jira.py` (паритет: 1 Story + задача на каждую запись task-plan).

### Фаза 3 — Build (per task, TDD RED→GREEN)
1. **Тесты** — тестописатель (§4.1) пишет тесты текущей задачи. Для нового Java-класса создай минимальную сигнатуру (§4.2).
2. **RED** — передай вердикт `red-judge` (§7.2) в `run_judge.py red <slug> --step-id 04-test-<taskId> --from-output verdict.json`.
   `check_tests_red.py` подтверждает успешную компиляцию и падение тестов задачи.
3. **GREEN** — `java-spring-dev` (§4.3).
4. `build-judge` (гибрид, §7.3): сохранить verdict.json → `run_judge.py build --from-output` → `--recheck`.
   Ингест сам применяет детерминированный пол stubs (`INGEST_FLOOR_PHASES`) — LLM-PASS на стабах
   не сохранится. `check_build.py --task <taskId>`.
5. `reuse-judge` (§7.7, LLM + regex по git diff): `run_judge.py reuse --from-output ... --diff-base <base>` → `--recheck`.
6. Закрыть `04-build-<taskId>` только когда **оба** судьи PASS.

### Фаза 4 — Verify
- Тестописатель добора покрытия (§4.4), тестраннер (§4.1a).
- **Judge:** `run_judge.py coverage <slug> --recheck` (`coverage-judge` → `check_coverage.py`, JaCoCo
  + floor целостности тестов + floor тавтологичных тестов, дефолт ВКЛ). Закрыть `05-tests`.

### Фаза 5 — Document
- Спецадаптер (§5) правит спеку в `docs_path`.
- `spec-judge` (§7.4) + `run_judge.py spec <slug> --recheck`. Закрыть `06-spec`.
- След дельты в мастере судья ищет формой из профиля (`spec_grammar.provenance_query`), а не
  литералом `from: <slug>`: у мастера без провенанс-тега такой подстроки не будет никогда.
  Форма вне профиля — warning и «состояние неизвестно», не блок фазы.

### Доставки в пайплайне НЕТ

Пайплайн кончается на `06-document` верифицированным артефактом. Коммиты, push, PR и отчёт в
Jira делает пользователь сам (forge-no-delivery). Соответственно нет ни фазы `07-deliver`, ни
судьи `delivery`, ни `check_delivery.py`, ни хука `evidence-enforcer` — раздел про них снят,
чтобы дока не обещала enforcement, которого не существует. Актуальный список шагов —
`resolve_phases.py`, список судей — `PHASE_MAP` в `run_judge.py`.

---

## 6. Control-plane: хуки

| Хук | Событие | Назначение | Блок |
|---|---|---|---|
| `gate-guard` (+`risk_ladder`, `risk-policy.json`) | PreToolUse Bash/Write/Edit/Read | risk ladder R0–R5, deny-first, форсит выбор критичности; на read-инструментах — только фазовый гейт (блок чтения `src/` до grounding), ladder к чтению неприменим | exit 2 |
| `tdd-guard` | PreToolUse Write/Edit/Bash | блок `src/main` пока RED-тест задачи (`04-test-<id>`) не completed; блок `@DataJpaTest`/`@SpringBootTest` при `test_layer=service-unit` | exit 2 |
| `tech-guard` | PreToolUse Write/Edit/Bash | tech-ветка: запись в файл проекта только на `tech-apply`, по согласию `tech-plan-<F>` на ТЕКУЩИЙ `change-plan.json` (sha256), после снимка «до», только в `targets` | exit 2 |
| `ui-guard` | PreToolUse Write/Edit/Bash/Read/Grep | ui-ветка (forge-ui): канон и сырые экспорты макета не читаются (`forge-ui_outline`/`forge-ui_section`/`forge-ui_source_nodes` вместо чтения); запись в `project.outputDir` только на `ui-build` и только при действительной подписи плана (`signature_state`, вердикт кешируется), инлайн-`<svg` в модуле запрещён; вне forgeui — noop | exit 2 |
| `graph-guard` | PreToolUse Write/Edit/Bash | защищает заметки и служебные данные spec-graph | exit 2 |
| `eval-guard` | PreToolUse Write/Edit/Bash | блок `src/main` пока **pre-write** eval'ы задачи (`compile`) не passed в кэше `evals.json` (read-only; прогон — `run_pending_evals.py`). `coverage`/`test_pass` требуют уже написанного кода и форсятся при закрытии шага | exit 2 |
| `sod-enforcer` | PreToolUse Write/Edit/Bash | separation of duties: роль из активного шага манифеста (test не пишет src/main, design не запускает сборку — gradle, mvn, линтеры, npm/pnpm/yarn/npx, tsc, vite, playwright) | exit 2 |
| `inline-phase-guard` | PreToolUse Write/Edit/Bash/MCP | actor-guard: ГЛАВНЫЙ агент (пустой `agent_type`) не производит артефакты/код subagent-фазы inline и не вызывает продуктивные MCP-инструменты шага (`phase_tools` реестра веток); снимается override `subagent-origin` | exit 2 |
| `destructive-blocker` | PreToolUse Bash | чёрный список (`rm -rf /`, force-push, DROP) | exit 2 |
| `pii-boundary` | PreToolUse Write/Edit/Bash | блок записи PII/scope вне секретов; мок-данные макета (`mocks.ts` модуля forge-ui) — только дословно из канона трека | exit 2 |
| `grounding-evidence` | PreToolUse Read | пишет evidence `kind:"grounding"` в журнал прогона при чтении grounding-excerpt (по нему `gate-guard` снимает блок `01-grounding`) | — |
| `fork-syntax-guard` | PreToolUse Bash | ловит `$(...)`/backticks, которые рантайм молча срезает | exit 2 |
| `state-write-guard` | PreToolUse Write/Edit/Bash | запрет прямой правки состояния прогона в обход `update.py`; во фронт-репо — и состояния движка `.forge-ui/` | exit 2 |
| `file-journal` | PostToolUse Write/Edit/Bash | журнал изменённых файлов прогона | — |
| `prompt-guard` | UserPromptSubmit + PostToolUse | детект prompt-injection → additionalContext | — |
| `state-recorder` | SubagentStop | авто-запись шага по `step_id` | — |
| `context-injector` | SubagentStart | инъекция grounding-excerpt/conventions | — |
| `phase-gate` | Stop | блок завершения с висящим шагом (`in_progress` либо `pending` с уже записанным gate-result/origin); одноразово на сессию | block |
| `context_metrics.py` | Stop, SubagentStop | локальные измерения контекста прогона | — |

Группы PreToolUse выполняются последовательно в порядке из [эталона проводки](../hooks/settings.hooks.json).
Полный ростер и правила подключения описаны в [документации хуков](../hooks/DEPLOY.md).

> Гарантию «фаза выполнена ЧЕРЕЗ субагента» держит не PreToolUse-хук (он срабатывает и внутри
> субагента → заблокировал бы его), а `update._check_subagent_origin` на закрытии шага: фазы из
> SUBAGENT_PHASE_PREFIXES закрываются completed только записью от SubagentStop (state-recorder).

> `_run_hook.py --blocking` завершает блокирующий хук с кодом 2 при исключении или
> неожиданном коде выхода. Таймаут с принудительной остановкой процесса обрабатывает
> рантайм. Тяжёлые проверки (`check_taskplan`, `check_coverage`, `check_build`)
> оркестратор запускает отдельными гейтами.

---

## 7. Ре-итерация при FAIL и override

```mermaid
flowchart TD
    JF{Judge<br/>verdict} -->|PASS| OK[errors.json удаляется<br/>шаг закрывается]
    JF -->|FAIL| E[run_judge сохраняет<br/>blocking_issues в errors.json]
    E --> C{iterations<br/>< 3?}
    C -->|да| RE[перезапуск субагента той же фазы<br/>с accumulated_errors в промпте]
    RE --> JF
    C -->|нет, 3| ASK[спросить человека:<br/>сброс / отмена / override]
    ASK -->|override §0.6.1| OV[override_judge.py --reason ...<br/>FAIL остаётся, блок снимается]
```

- **Error store:** `<project>/ground/statements/feature-pipeline/<slug>/judges/errors.json` — perpetual,
  накапливает ошибки между попытками. Лимит — 3 итерации.
- **Override (§0.6.1)** — последнее средство, только при внешней причине FAIL (нет тестовой БД, внешний
  сервис недоступен) и только с явного согласия. Override НЕ подделывает вердикт — фиксирует, кто и почему снял блок.
- **Никогда** `git push --force` / `git reset --hard` / правка манифеста руками для обхода.

---

## 8. Диагностика и наблюдаемость

```bash
# харнес активен ДО прогона:
python3 .gigacode/extensions/forge/hooks/preflight.py --project .

# какие фичи в работе:
python3 .gigacode/extensions/forge/skills/pipeline-state/scripts/read.py --skill feature-pipeline --list
```

---

## 9. Синхронизация и устойчивость (частые грабли)

- **`agent()` и `ask_user_question` не активны одновременно** — иначе race condition, ответ теряется,
  оркестратор зацикливается (дефект #7 KIDPPRB-8639). Вопросы — строго до запуска субагента или после результата.
- **Делегированные вопросы** субагента — через `pending_questions`, не через `ask_user_question` внутри субагента.
- **Пустой ответ `ask_user_question`** — повтор не более 1 раза, потом текстовое сообщение + fallback.
- **Гигиена контекста:** тяжёлый вывод (gradle/JaCoCo/сканы) — в субагентах; между фазами — `read.py --excerpt-of`,
  не таскать полные выводы.
- **Probe субагентов:** если `agent` недоступен — inline как ДЕГРАДАЦИЯ с явной пометкой и чекпойнтами в state.
