# FORGE.md — Архитектура и решения (Feature Pipeline Forge)

> **Источник правды** для feature pipeline — не привязан к конкретной модели или версии.
> Версионируется вместе с `hooks/` и `skills/`, поэтому работает независимо от личной
> памяти ассистента. При изменении харнеса обновляй здесь архитектурные решения.

## Зачем этот документ

Аудитория — разработчик форжа. Отличается от соседних: `README.md` — входной обзор;
`INSTALL.md` — установка; `hooks/DEPLOY.md` — полный ростер хуков и диагностика;
`SKILLS-REGISTRY.md` — реестр скиллов (owner/validity/evals). **FORGE.md — архитектура и
история решений**, не дубль остальных. Ростер хуков тут не дублируется (полный — в DEPLOY.md).

Канон установки — `install.sh forge|forge-ui|spec-graph <project>`: extension ВНУТРИ проекта
(`<project>/.gigacode/extensions/<kind>/`) плюс ссылка на него в рантайме ([BR-22], 2026-10-30).
Прежние раскладки: extension в `~/.gigacode/extensions` (снят 2026-08-28 — shell вне проекта) и
project-модель `deploy.sh` → `.gigacode/{hooks,skills}` + `settings.json` (до 0.5; `install.sh`
снимает её сам). Решения фиксируются в формате «[ID] Одной строкой (YYYY-MM-DD)»; детали —
git-история и `tasks/`.

## Принципы

1. **Hooks = enforcement, SKILL.md = guidance.** Модель может проигнорировать текст →
   гейты/политики форсятся хуками (`gate-guard`/`risk_ladder`, `phase-gate`, security).
   Блокировка — `exit 2` + причина в `stderr`.
2. **Fail-closed на отсутствии решения.** Решение (критичность, путь, спека) — обязательный
   артефакт: project-wide в `ground/policy.json`, per-feature в `inputs.*`/`decisions.*`
   манифеста. Нет артефакта → `gate-guard._required_decisions_missing` блокирует запись
   фазы. Пустой ответ → `exit 3` (STOP).
3. **Детерминизм > LLM-судьи.** LLM-вердикт сам шаг не закрывает. Шаг закрывается по
   evidence детерминированного гейта (`gates/<step_id>.json` с провенансом
   `produced_by:"record_gate"` + `passed:true`). Полы `INGEST_FLOOR_PHASES` AND-ят LLM-вердикт
   с детерминированной проверкой; тавтология-floor ловит вакуумные тесты.
4. **Меньше степеней свободы.** Risk ladder R0–R5, deny-first (`risk-policy.json`,
   fail-closed при битой policy). `criticality` → `auto_max_risk` атомарно через
   `set_criticality.py` (`low→R2 / medium→R1 / high→R0`). TDD/EDD по умолчанию, escape —
   только через явный approval (R4 + маркер).
5. **Провенанс обязателен.** Каждый stateful-артефакт (`manifest.json`, `policy.json`,
   `approvals.jsonl`, `events.jsonl`, `evals.json`, `task-plan.json`, `ground/inventory/`,
   `_origins`, `gates`, `overrides`, `judges/`) пишется только
   санкционированным скриптом с `produced_by:<script>`. Прямая запись моделью (Write/Edit,
   shell-редирект, `python -c open()`) запрещена (`state-write-guard.py`); во фронт-репо то же для `.forge-ui/`
   (конфиг, карта компонентов, трек, канон, резолв, план, прогресс сборки и проверки — их пишет только движок
   forge-ui). Approval-маркеры пишет только `record_approval.py` (исключение — `pause.py pause
   --evidence`: та же проверка цитаты в gate-guard и скрипте, запись с `recorded_by:"pause"`).
6. **Совместное размещение `hooks/` и `skills/` обязательно.** Гейты вызываются по
   `../skills/`. `install.sh` кладёт оба каталога одним пакетом в каталог extension'а (исключает
   класс ошибок «0 hook entries»).

## Архитектура PDLC v3.5

Pipeline = оркестратор + control-plane из 19 хуков и набор скиллов по профилю; общее состояние —
`<project>/ground/`, артефакты фаз — `<project>/docs/feature-pipeline/...`. PDLC v3.5 ввёл
risk ladder, evidence bundle и security-гейты; доставка (commit/push/PR/отчёт) остаётся на
пользователе — пайплайн её не делает и не гейтит.

### Где живёт код

| Слой | Расположение | Зачем |
|---|---|---|
| Source | исходный репо (родитель `hooks/`) | source-of-truth; отсюда `install.sh` собирает поставку |
| Install | `<project>/.gigacode/extensions/<forge\|forge-ui\|spec-graph>/` | extension целиком: манифест, `hooks/` + `hooks/hooks.json`, `skills/`, `commands/`, `bin/forge-config`, `deploy-local.sh` |
| Link | `~/.gigacode/extensions/<forge-…-хеш>/` | только ссылка рантайма (`{type: link, source}`) на каталог выше |

`install.sh forge|forge-ui|spec-graph <project>` собирает поставку по **профилю** (`profiles/back.profile` —
бэк-репо, без `forgeui` и по умолчанию без `specgraph`; `profiles/ui.profile` — фронт-репо,
`forgeui` и общий control-plane; `profiles/graph.profile` — `specgraph` и общий control-plane) и подменяет ею каталог extension'а целиком. Одна поставка на репо.
`hooks/forge_extension.py` пишет манифест (MCP профиля) и `hooks/hooks.json` из `settings.hooks.json`
с абсолютными путями и здоровым интерпретатором; каждый хук идёт через `_run_hook.py` (вне своего
проекта — молча 0), ставит ссылку и включает extension только для этого workspace. Тексты брифов
при установке называют пути поставки. `preflight.py` проверяет готовность. Код 1 блокирует установку, код 2 указывает на необходимость
инициализации проекта. Артефакты фаз — в `<project>/docs/feature-pipeline/...`; `state-write-guard`
блокирует запись в каталог харнеса, пока идёт прогон.

### Настройки оператора

`forge-config` запускает локальный браузерный редактор из установленной поставки. Форма
строится из реестра `config-helper`, а запись использует правила его CLI. Настройки политики
проекта применяются к следующим прогонам. Текущий прогон использует свой снимок, который
можно обновить штатной командой `config.py repin` с approval.

### Risk ladder R0–R5

Политика-as-code в `hooks/risk-policy.json` (`risk_ladder.py` — потребитель). Deny-first:
**R0** — чтение, навигация, ground. **R1** — авто-мутация state через санкц. скрипты
(`update.py`, `record_gate.py`, `record_approval.py`) и запись тестов (`path_risk.R1`:
`src/test/**`, `*Test.java`, во фронте — `*.test.*`/`*.spec.*` и каталоги `test(s)`/`__tests__`/`spec(s)`/`fixtures`).
**R2** — запись прод-кода (`src/main/**.java|kt`, во фронте — `.tsx/.jsx/.vue/.svelte`; граница с тестами та же, что у
`_project.is_test_path`), RED/GREEN-закрытия. **R3** — создание задач во внешнем трекере (`command_risk.R3`: `jira … create`,
`acli … create`, `rest/api/N/issue`) и security-sensitive пути (`path_risk.R3`).
**R4** — действия, СНИМАЮЩИЕ enforcement: `override_judge`, `rollback`, `update --skip-judges`,
`config.py repin`, `config.py set` по переключателю enforcement, `config.py risk
list-remove|cap-set` и `phase disable` обязательной фазы (`--confirm` согласием не считается —
его ставит сама модель), `archive.py abandon` / `put --force` (снять прогон с активных вместе
с его чекпойнтами), `pause.py pause` (прогон на паузе выпадает из резолва — гейты его фазы
не действуют; согласие `--evidence` в самой команде, при работающем субагенте — отказ; `resume` свободен), git-команды, стирающие незакоммиченную работу целиком (`reset --hard`,
`clean -f`, `checkout .`/`restore .`, `stash drop|clear` — маркер `git-discard`; точечный откат
файла свободен). Каждое — со своим
approval-маркером (см. §Approval markers). **R5** — деструктивные операции
(`destructive-blocker`), миграции и прод-конфиги (`path_risk.R5/R4`).
`gate-guard` блокирует любое R2+ действие, пока `decisions.criticality` не задана.

> **git не классифицируется намеренно.** `command_risk` не содержит правил для
> `git commit`/`push`/PR: доставку делает пользователь сам, пайплайн её не выполняет и не
> гейтит. Если где-то встретишь «push в main — R4» — это остаток снятого delivery-слоя.

### Phases: full vs fix vs tech

Точка входа — скилл `router` (`skills/router/SKILL.md`); классифицирует задачу и делегирует
на общий control-plane (один `.gigacode`, одни хуки):

- **full** (`feature-pipeline`) — фича с нуля: `идея/Jira → BRD → grounding → SDD →
  tech-design → Jira → build → verify → document`. Шаги `04-test-<id>` / `04-build-<id>`,
  state в namespace `feature-pipeline`.
- **fix** (`forgefix`) — минорный дефект: диагностика → гейт фикс-плана → RED воспроизводит
  баг → минимальный фикс → verify → точечная дельта спеки внутри папки стори
  (`<стори>/fixes/<баг>`). Шаги плоские `fix-*`. Два обязательных вопроса: «к какой стори
  относится баг?» (`sources.story`) и утверждение фикс-плана (approval `fix-plan-<KEY|slug>`
  через `record_approval.py`).
- **tech** (`forgetech`) — техзадача без изменения поведения (апгрейд библиотек, правка
  конфигурации): `tech-sdd.md` + `change-plan.json` → утверждение плана → снимок «до» → правка
  строго в `targets` → точный diff «после» + регресс тестов → `report.md`. Шаги плоские `tech-*`,
  RED-шага нет: гейт — `check_invariants.py` (snapshot/expect/compare), скоуп записи держит
  `tech-guard`. Два обязательных решения: архетип (`inputs.archetype`) и утверждение плана
  (approval `tech-plan-<KEY|slug>`, привязанный к sha256 плана). Дизайн — `tasks/018-tech-path.md`.
- **ui** (`forgeui` = **forge-ui**, фронт-репо) — фронт-часть стори: `ui-spec.md` → дизайн по
  макету (канон, компоненты библиотеки, план секций) → сборка по секциям → проверка против макета.
  Шаги плоские `ui-*`, четыре решения человека: утверждение спеки (`ui-spec-approved-<KEY>`),
  подпись плана (согласие `ui-plan-<KEY>`), «чинить/стоп» по итерациям (`ui-accept-<KEY>`).
  Детерминированное ядро — движок по спеке forge_ui (Python stdlib, MCP `forge-ui`). Ставится в
  ФРОНТ-репо поставкой `install.sh forge-ui`; в бэк-репо ветки нет. Стори из двух частей —
  два прогона с одним ключом, связь — поля `**Фронт-часть:**` (`sdd.md`) / `**Бэк-часть:**`
  (`ui-spec.md`). Состояние (2026-10-19): `ui-design` исполняется целиком — до подписи плана (гейт
  `ui_gate.py design`: exit 0 только при готовом контракте плана и валидной подписи); `ui-build` —
  сборка по секциям плана и `project.buildCommand` (гейт `ui_gate.py build`: секции готовы И проект
  собирается); запреты forge_ui держит хук `ui-guard`: канон и сырые экспорты макета не читаются, код
  модуля пишется только на `ui-build` при действительной подписи плана (`signature_state`), инлайн-`<svg`
  в модуле запрещён; общий control-plane обобщён под фронт (3.4): `.forge-ui/` охраняет `state-write-guard`, мок-данные макета
  проходят `pii-boundary` только дословно из канона, фронтовый прод-код — R2, `npm`/`tsc`/`vite`/`playwright` — сборка для SoD,
  продуктивные инструменты шага `forge-ui` главный агент не вызывает (`phase_tools`); проверка строится, её гейт честно
  отвечает exit 3. Дизайн — `tasks/019-forge-ui.md`.

Доставка (commit/push/PR/отчёт) — на пользователе. **Multi-vocabulary хуков:** все
ветки делят control-plane; активный skill/feature резолвится по самому свежему манифесту в
`ground/statements/*/*/` (не по фикс-namespace). Ids плоских веток намеренно не пересекаются с
масками `judges-registry` и `PREFIX_PHASE` full-пути → лёгкие ветки не тянут судей.
**Плоские ветки описаны в одном реестре `hooks/_branches.py`** (шаги, субагентные/гейтовые
шаги, роли SoD, артефакты, RED/design/final-шаги, продуктивные MCP-инструменты шага `phase_tools`) — его читают update.py, хуки, archive,
resolve_phases; копий кортежей `fix-*`/`tech-*` по коду нет. Инвариант «каждая subagent-фаза
покрыта хуком» пинится `test_phase_enforcement_coverage.py`, реестр — `test_branches_registry.py`.

### Evidence bundle

`<project>/ground/statements/<skill>/<feature>/`: `gates/<step_id>.json` (провенанс
`produced_by:"record_gate"`, `passed:true` для build/verify), `_origins/<step_id>.json`
(реальный SubagentStop; гарантию «фаза закрыта субагентом» держит
`update._check_subagent_origin` на закрытии шага), judges-вердикты. Валидация:
`state-recorder.py` на SubagentStop (последний объект с `step_id` — не по длине JSON),
`update._check_gate_result` (fail-closed без evidence).

### Control plane vs guidance

| Слой | Где | Что делает |
|---|---|---|
| Control plane (хуки) | `<project>/.gigacode/extensions/<kind>/hooks/` | Блоки (`exit 2`) + логирование. Полный ростер → `hooks/DEPLOY.md`. |
| Guidance (скиллы) | `<project>/.gigacode/extensions/<kind>/skills/` | SKILL.md, брифы `references/phases/*.md`, скрипты фаз. Реестр → `SKILLS-REGISTRY.md`. |

Тяжёлые гейты (`check_taskplan`, `check_coverage`, coverage-judge) запускает **оркестратор**
как execution-gate (`record_gate.py`). Хуки оставляют тяжёлые вычисления за пределами
обработки событий PreToolUse.

### Структура хуков (пин docs↔settings)

Минимальный каркас, который требует `test_docs_hooks_consistency.py`. Полное описание
(события, столбцы, диагностика) — `hooks/DEPLOY.md`.

| Скрипт | Событие | Роль |
|---|---|---|
| `gate-guard.py` | PreToolUse | permission gateway + risk ladder + deny-first |
| `tdd-guard.py` | PreToolUse (Write/Edit + Bash) | блок `src/main` пока RED pending |
| `tech-guard.py` | PreToolUse (Write/Edit + Bash) | tech-ветка: правка проекта только на `tech-apply`, по согласию на текущий план, после снимка «до», в `targets` |
| `ui-guard.py` | PreToolUse (Write/Edit + Bash + read) | ui-ветка (forge-ui): запреты forge_ui кодом — канон и сырые экспорты макета не читаются (read_file/grep_search/shell), код модуля (`project.outputDir`) пишется только на `ui-build` при действительной подписи плана, инлайн-`<svg` в модуле запрещён; правка на `ui-verify` = переоткрытие `ui-build` |
| `graph-guard.py` | PreToolUse (Write/Edit + Bash) | репо спеки (spec-graph): frontmatter и маркеры `graph:*` заметок vault пишут только инструменты `graph_*`; новая заметка vault, запись в `_graph/` и `.spec-graph/` (в т.ч. shell), их удаление/перенос и Edit с недословным `old_string` (рантайм применил бы его нечётко) моделью — отказ; проза вне маркеров — можно; вне проекта spec-graph — noop |
| `eval-guard.py` | PreToolUse (Write/Edit + Bash) | блок `src/main` пока eval'ы задачи не passed |
| `sod-enforcer.py` | PreToolUse | separation of duties по id активного шага (сборка/тесты: gradle, mvn, npm/pnpm/yarn/npx, tsc, vite, playwright) |
| `inline-phase-guard.py` | PreToolUse | actor-guard: ГЛАВНЫЙ не производит subagent-фазу inline (артефакты, сборка и продуктивные MCP-инструменты шага — `phase_tools`) |
| `state-write-guard.py` | PreToolUse | deny прямой записи в control-plane + каталог харнеса + `.forge-ui/` (состояние движка forge-ui) |
| `destructive-blocker.py` | PreToolUse | чёрный список деструктивных команд |
| `fork-syntax-guard.py` | PreToolUse | блок синтаксиса, который режет нативный сейфти |
| `pii-boundary.py` | PreToolUse | блок записи PII/секретов вне scope (мок-данные макета в `mocks.ts` модуля — только дословно из канона трека) |
| `grounding-evidence.py` | PreToolUse (read) | evidence `kind:"grounding"` при чтении excerpt |
| `prompt-guard.py` | UserPromptSubmit + PostToolUse | детект prompt-injection → additionalContext |
| `forge-ui-attempt-log.py` | PostToolUse | локальная диагностика неудачных вызовов инструментов в установленном forge-ui |
| `file-journal.py` | PostToolUse | журнал изменённых файлов активной фичи |
| `state-recorder.py` | SubagentStop | авто-запись шага по `step_id` |
| `context-injector.py` | SubagentStart | инъекция grounding-excerpt/conventions |
| `phase-gate.py` | Stop | блок завершения с висящим `in_progress` |
| `context_metrics.py` | Stop, SubagentStop | заполнение контекста, чтения брифов, сжатия; локальный отчёт `context_metrics.py report` |

**PreToolUse `run_shell_command` (Bash) — sequential:**
1. `destructive-blocker`
2. `fork-syntax-guard`
3. `pii-boundary`
4. `state-write-guard`
5. `tdd-guard`
6. `tech-guard`
7. `ui-guard`
8. `graph-guard`
9. `eval-guard`
10. `sod-enforcer`
11. `inline-phase-guard`
12. `gate-guard`

tdd-guard, tech-guard, ui-guard, eval-guard и sod-enforcer судят в Bash-цепочке ЦЕЛИ записи shell-команды
(`hooks/_shell_targets.py`, общий разбор со state-write-guard) так же, как Write: иначе
`cat > src/main/java/Foo.java <<EOF` на фазе RED проходил все хуки.

**PreToolUse `(Write|Edit)` — sequential:**
1. `pii-boundary`
2. `state-write-guard`
3. `tdd-guard`
4. `tech-guard`
5. `ui-guard`
6. `graph-guard`
7. `eval-guard`
8. `sod-enforcer`
9. `inline-phase-guard`
10. `gate-guard`

Читающие инструменты (`read_file`, `grep_search`, …) — тоже sequential: `ui-guard` → `grounding-evidence` → `gate-guard`;
`read_many_files` — отдельная группа из одного `ui-guard` (канон и сырые экспорты макета не читаются).

### Approval markers

«Человек сказал да» для рисковых решений (override гейта судьи, утверждение плана фикса,
PR-доставка, change-advisory). Физически — запись в проектном журнале
`<project>/ground/approvals.jsonl` (новая раскладка; legacy — `<project>/ground/approvals/<key>.json`).
Провенанс `produced_by:"record_approval"` обязателен; читает `gate-guard._approval_valid`
через `FE.approval` (`hooks/forge_events.py`), которая фильтрует и по провенансу, и по
совпадению `key` внутри записи.

Карта маркеров — `hooks/risk-policy.json` (`phase_approvals`, `level_requirements`):
`fix-red`/`fix-green` → `fix-plan-{feature}`, `03-jira` → `jira-plan-{feature}`,
`R3` → `security-review`, `R4` → `human-approval`, `R5` → `change-advisory`,
override гейта → `gate-override-<judge>`, закрытие BRD/SDD → `<doc>-approved-<feature>`,
понижение порогов → `policy-downgrade-<параметр>`.

#### Согласие приходит ИЗВНЕ модели: `--evidence`

Сам `record_approval.py` долго не гейтился ничем — модель читала DENY-баннер соседнего
R4-гейта, копировала оттуда готовую команду и снимала гейт, не спросив никого. Цепочка
целиком помещалась внутри модели.

Поэтому для ключей, которые СНИМАЮТ enforcement — `gate-override-*`, `rollback-*`,
`skip-judges-*`, `policy-repin-*`, `policy-downgrade-*`, `acceptance-*`, `abandon-*`, `pause-*`,
`archive-force-*`, `git-discard`, `tech-plan-*` (`forge_events.CONSENT_PREFIXES`, один список на оба
слоя; `tech-plan` — потому что утверждение плана техзадачи ЗАДАЁТ скоуп записи) — обязателен
`--evidence "<дословная фраза пользователя>"`, и цитата сверяется с **репликами
пользователя** в транскрипте сессии (`gate-guard.check_record_approval`; на `PreToolUse`
рантайм отдаёт `transcript_path`). Именно с репликами, а не со всем файлом: qwen пишет запись
модели с текущим `functionCall` и его аргументами ДО PreToolUse, и подстрока по всему
транскрипту находила выдуманную цитату в самой команде (боевой прогон v0.4.5, tasks/016).
Свои реплики модели и вывод её команд тоже не считаются; ответ `ask_user_question` —
считается (выбранный вариант/введённый текст, без заголовка вопроса). Транскрипт субагента —
нет: его реплика `user` написана оркестратором. Не найдена цитата → deny.
Транскрипт недоступен или реплик пользователя в нём не распознано → предупреждение и пропуск:
`--evidence` всё равно обязателен и уходит в журнал под аудит, а запирать единственный
аварийный выход наглухо нельзя.

Найти цитату у пользователя мало — она обязана быть СОГЛАСИЕМ на это действие (боевой прогон
v0.4.6: отказ «никогда не откатывай прогон автоматически» и постановка задачи выписывали
`git-discard`, и `git reset --hard` проходил). Цитата берётся из ПОСЛЕДНЕЙ реплики
пользователя; реплика, начатая отрицанием, согласием не бывает; в цитате — слово согласия без
отрицания перед ним и сразу за ним, не вопрос (`forge_events.consent_quote_problem`, словарь
общий на оба слоя). Ответ без явного «да» — повод переспросить, а не выписать маркер.

Согласия плана и документов (`fix-plan-*`, `jira-plan-*`, `brd/sdd-approved-*`) с 2026-11-07 тоже
требуют цитату (без неё модель выписывала их себе сама; UI-ключи — отдельной задачей). Цитата
привязана к действию: вопрос перед ответом или сам ответ обязаны назвать действие класса ключа, и
одна реплика — согласие одного класса (журнал `forge-consent-<хеш>.json` в temp ОС). Второй слой — сам `record_approval.py`
(`_check_evidence`), в том числе в `--batch`: та же проверка смысла цитаты, без транскрипта.
Согласия этих классов батчем не пишутся — gate-guard читает batch-файл и отказывает: цитату в
файле сверить не с чем (через батч `git-discard` выписывался с `zzzzzzzzzzzzzzzzzz`).
`skip-judges-*` — одноразовый, как остальные: тратится на одно закрытие и не снимает
утверждение BRD/SDD.

Легитимные пути записи (полный список — `docs/approval-markers.md`):

* `record_approval.py --project <root> --key <key> --approver <name> --reason "..."
  [--evidence "<цитата>"]` — одиночное согласие; пишет в `.jsonl` через `FE.append_approval`.
* `record_approval.py --project <root> --batch approvals.yaml` — атомарный батч
  (KIDPPRB-9254 п.6): flock, всё-или-ничего, идемпотентность по ключу.
* `override_judge.py --project <root> --judge <name> --feature <slug> --reason "..."`
  — override гейта судьи (R4-класс; сам требует approval `gate-override-<judge>` на КАЖДОГО
  судью ДО создания — `--judge a,b,c` и `--batch` тоже; без маркера exit 3, маркер
  потребляется созданным override).

Двойной backstop BLOCKER-1: **deny на запись** (`state-write-guard.py` ловит Write/Edit в
`ground/approvals*` и Bash-редиректы `>`/`tee`/`dd of=`/`sed -i`/`cp`/`mv`/`truncate`/
inline-python `open(...,'w')`) **+ фильтрация по провенансу на чтении**
(`gate-guard._approval_valid` через `FE.approval`). Рукописный файл без
`produced_by:"record_approval"` НЕ снимает гейт — это by design, пины тестами
(`hooks/test_gate-guard.py::ApprovalMarkerProvenanceTests`).

Миграция legacy (`ground/approvals/<key>.json`) — переиздание через `record_approval.py --batch`
с теми же `reason`/`evidence`; специального `--import-legacy` нет (KIDPPRB-9254 п.7).

## Migration: v1 (pipeline.json) → v2 (policy.json + manifest.json)

v2-рефакторинг разделил project-wide конфиг (build system, conventions, gates, risk,
docs) и per-feature артефакты (inputs, decisions). В dual-read-режиме (текущая версия)
читаются оба пути; на legacy-fallback эмитится `DeprecationWarning` в stderr.
В v3.0 legacy `ground/pipeline.json` будет проигнорирован — мигрируйте заранее.

**v1 layout:**

```
ground/
└── pipeline.json          # всё в одном файле: project-wide + per-feature
```

**v2 layout:**

```
ground/
├── policy.json                                # только project-wide (build/conventions/quality/jira/docs/...)
└── statements/<skill>/<feature>/manifest.json # только per-feature (inputs/decisions/steps
                                               # + policy_snapshot: политика прогона)
```

### Политика фиксируется на прогон (run-scoped snapshot)

`init.py` кладёт в манифест `policy_snapshot` (копию `policy.json` на момент старта) и
`policy_digest`. Читатели конфига получают ЭФФЕКТИВНЫЙ конфиг — снимок ЖИВОГО прогона поверх
файла; оверлей один на всех, в `hooks/_config_loader.load_project_config` (`raw=True` отдаёт
файл как есть — это нужно `preflight`, `init.py`, писателям `config.py` и
`init_pipeline_config.py`).

Зачем: без фиксации правка `policy.json` посреди прогона разъезжается с уже закрытыми шагами
(«шаги 1-5 закрылись под coverage 80%, шаги 6-10 — под 50%»), и постфактум не восстановить, по
каким правилам собран артефакт. Раньше это обеспечивалось запретом на запись в `policy.json`,
пока в `ground/statements/` лежал ЛЮБОЙ манифест. Запрет был слишком широким (завершённый
вчерашний прогон блокировал конфиг сегодняшнего — второй прогон в репозитории не мог записать
project-wide настройку вообще) и слишком слабым (правка мимо `config.py` всё равно проходила).

Снимок ЗАМЕЩАЕТ политику, а не мержится поверх неё: ключ, которого не было в `policy.json` на
момент `init.py`, до живого прогона не доедет. Иначе `set` нового ключа менял бы поведение
прогона мимо `repin`, то есть мимо approval-гейта (дефолты живут в коде читателей, а не в
`policy.json`, так что отсутствующий ключ и так читается как дефолт).

Следствия:
- `policy.json` пишется всегда; правка касается СЛЕДУЮЩЕГО прогона. `config.py set` при живом
  прогоне даёт exit 0 + предупреждение и на текущий прогон не влияет — поэтому не гейтится;
- применить к идущему прогону — `config.py repin --skill <S> --feature <F>`. Это **R4-класс**:
  repin снимает фиксацию, то есть правит пороги, которыми харнес меряет сам себя
  (`coverage_threshold`, `max_judge_iterations` — лимит ре-итераций судьи). Нужен
  approval-маркер `policy-repin-<feature>` с провенансом `record_approval`; маркер
  ОДНОРАЗОВЫЙ. Два слоя: `gate-guard.check_policy_repin` + сам `config.py`. `--dry-run` свободен;
- `preflight` предупреждает, если `policy.json` разошёлся с `policy_digest` живого прогона;
- завершённый прогон ничего не маскирует; выбирается САМЫЙ СВЕЖИЙ ЖИВОЙ прогон (а не «самый
  свежий, и проверим, живой ли он» — иначе завершённая соседняя фича снимала фиксацию с живой);
- манифест без `policy_snapshot` (прогон начат до этого изменения) читает `policy.json` напрямую.

> **Принятый риск.** Без явных `skill`/`feature` снимок берётся у самого свежего ЖИВОГО
> прогона. При двух одновременно живых фичах это может оказаться не тот прогон, из которого
> идёт вызов — та же модель «активная фича = свежайший ЖИВОЙ манифест», по которой работают
> `gate-guard` и `risk_ladder`. Вызывающий, знающий координаты, обязан передать их:
> `load_project_config(root, skill=..., feature=...)`.

### Auto-migration

Для существующих v1-проектов (есть только `ground/pipeline.json`):

```bash
# dry-run: печатает, что будет перемещено; записей на диск нет
python3 skills/feature-pipeline/scripts/init_pipeline_config.py \
    --project <root> --check-migration

# do: pipeline.json → policy.json (project-wide поля)
#     pipeline.json["features"][...] → statements/<skill>/<feature>/manifest.json
#     бэкап оригинала — ground/pipeline.json.v1.bak
python3 skills/feature-pipeline/scripts/init_pipeline_config.py \
    --project <root> --migrate
```

### Manual migration (если `--migrate` не справляется)

1. Прочитайте `ground/pipeline.json`.
2. Перенесите `quality.*`, `docs.*`, `jira.*`, `conventions.*`, `project.*`
   → `ground/policy.json`. Секции `bitbucket.*`/`delivery.*` из v1 переносить НЕ нужно:
   доставки в пайплайне нет, читателей у них не осталось.
3. Для каждой записи `features.<key>`: создайте
   `ground/statements/<skill>/<feature>/manifest.json` со следующим маппингом:

   | v1 (pipeline.json)              | v2 (manifest.json)                                |
   |---------------------------------|---------------------------------------------------|
   | `sources.story`                 | `inputs.story`                                    |
   | `sources.spec`                  | `inputs.spec`                                     |
   | `sources.spec_anchor`           | `inputs.spec_anchor`                              |
   | `pipeline.mode`                 | `inputs.mode`                                     |
   | `pipeline.mode_task`            | `decisions.mode_task`                             |
   | `autonomy.criticality`          | `decisions.criticality`                           |
   | `autonomy.auto_max_risk`        | `decisions.auto_max_risk` (пересчитать через `set_criticality.py`) |
   | `steps`                         | `steps` (без изменений)                           |

4. Удалите старый `pipeline.json` (или оставьте как `.v1.bak` для отката).
5. Прогоните `python3 skills/config-helper/scripts/config.py --project <root> validate --strict`
   для верификации.

### Совместимость со старой раскладкой данных

Сейчас код читает оба пути. Приоритет у v2, fallback у v1. Ниже запланированное поведение после удаления fallback:

- `ground/pipeline.json` ИГНОРИРУЕТСЯ — проект только с v1-файлом получит пустую конфигурацию.
- Per-feature manifest — единственный авторитетный источник.
- `set_criticality.py` пишет ТОЛЬКО в `manifest.json`; legacy keypath-вызовы
  (`set autonomy.auto_max_risk=R2`) → `exit 3`.

Мигрируйте до апгрейда на v3.0.

## Реестр решений

Сжатая история ключевых решений в формате «[ID] Одной строкой (YYYY-MM-DD)». Детали —
git-история и связанные `tasks/`.

### Базовая модель (PDLC v3.5)

- [BR-01] Pipeline > model: hooks = enforcement, SKILL.md = guidance.
- [BR-02] Risk ladder R0–R5, deny-first через `risk-policy.json` (policy-as-code,
  fail-closed при битой policy).
- [BR-03] `criticality` → `auto_max_risk` атомарно через `set_criticality.py`; выбор
  критичности фичи форсится после BRD.
- [BR-04] Pipeline-state намеспейсится по фиче (`ground/statements/<skill>/<feature>/`);
  фичи сосуществуют, `--feature <slug>` во всех вызовах.
- [BR-05] Инвентарь эфемерный (`ensure_inventory.py` → `ground/inventory/`, не в git).
- [BR-06] BRD на языке бизнеса (никаких классов/SQL); grounding-выжимка в
  `ground/brd-grounding/`.
- [BR-07] `/forge` → `router` (классификация fix/full); `/forge-fix` минуя
  router. Команды `commands/*.md` (Markdown+frontmatter), без `!{cat all skills}`.
- [BR-08] TDD по умолчанию (`quality.tdd:true`): per-task RED→GREEN, форсится `tdd-guard`.
  `tdd_enforced` — мёртвый флаг; живой `quality.tdd`. Он же определяет НАБОР шагов фазы Build:
  `add_steps.py --from-task-plan` выводит `04-test-*`/`04-build-*` из `task-plan.json` и строит
  зависимости только на реально заводимые шаги (руками эти шаги не пишутся).
- [BR-09] Pre-flight self-check (`preflight.py`) ловит «0 hook entries» ДО старта; exit 1 =
  ENFORCEMENT OFF.
- [BR-10] Субагент = явный вызов `agent`, не inline.
- [BR-11] Блокировка хука = `exit 2` + причина в `stderr`.
- [BR-12] Динамический реестр фаз (`resolve_phases.py`): фазы резолвятся из `pipeline.json`
  + `feature-gates.json`. `phases_override` умеет добавлять фазы.
- [BR-13] Доставка на пользователе: commit/push/PR/отчёт пайплайн не делает и не гейтит.
- [BR-14] Фазовые брифы вместо монолитного SKILL.md: диспетчер +
  `references/phases/<phase>.md`. Дрейф пинится `test_phase_briefs.py`.
- [BR-15] `GIGACODE_RUN_ID` (env) → стабильный `run-<id>` независимо от `session_id`
  («один прогон = одна папка»).
- [BR-18] Форма требований-мастера — СВОЙСТВО ПРОЕКТА, а не форжа. Была зашита тремя копиями
  (`merge_delta_to_master._SEC_*`/`_req_pat`, `check_master_spec.CORE_SECTIONS`/`_req_heading`,
  `_project.master_spec_path`), и мастер, устроенный иначе, не разбирался вовсе: merge не
  находил ни одного требования, считал все требования дельты новыми и дописывал в чужой
  документ форже-блоки; архивация при этом вечно видела `new`/`drifted`. Теперь форму держит
  `spec_grammar.Grammar` (один модуль на движок, гейт и судью), снимает её ресерч
  `analyze_spec.py` → `ground/inventory/spec-conventions.json` (эфемерно, по отпечатку мастера),
  а подтверждает человек — `spec.grammar.*` в policy.json. Слои: policy → детект (только при
  уверенности ≥ 0.6) → форже-родной дефолт, поэтому проект без профиля ничего не замечает.
  Форма вне профиля = отказ (`unsupported` → exit 3, `delta_state: unknown-format`, архивация
  блокируется), а не «попробуем как обычно». Состав разделов отделён от формы ручкой
  `spec.profile` (`forge` | `detected` | `minimal`), раскладка файла — `docs.master.spec_path`.
  Пины: `test_spec_grammar.py` (паритет NATIVE с прежними литералами), `test_analyze_spec.py`,
  `test_spec_cli.py`, `test_archive.py::test_unknown_master_format_blocks`.
- [BR-20] Структура мастера — КАРТА, подтверждённая человеком, а не догадка merge. Дефолт
  `specs/{capability}/spec.md` подходит для простых случаев. У опытного пользователя мастер — репо
  из N сервисов, у каждого своя спека (`inbound-adapter/inbound-adapter.md`,
  `db-service/dbservice.md`), плюс навигационный `PROJECT_MAP.md`. Старый ресерч ранжировал все
  `*.md` базы и объявлял мастером индекс с нумерованными заголовками, а merge одной капабилити на
  проект искал несуществующий `specs/npf/spec.md`. Теперь `/forge-spec research` пишет
  `ground/spec-map.json` (сервисы, файл каждого, форма, модули кода, привязки дельт). Человек
  подтверждает карту (`--confirm`), и merge/diff/status/`delta_state` резолвят мастер ДЕЛЬТЫ по
  ней. Без карты по-старому работает только однозначный мастер (в базе ничего, кроме настроенного
  пути), иначе exit 3 `no-map`. Проза без требований (`prose`) получает свой раздел в хвосте файла
  (`--ensure-sections`), текст выше не трогается. Доступ к мастеру в отдельном репо идёт через
  MCP-сервер `hooks/forge_master_mcp.py` (stdlib, 3.9): рантайм режет Edit и shell вне каталога
  проекта. Deploy регистрирует его как `mcpServers.forge-master`, uninstall снимает, preflight
  проверяет `initialize`. Пины: `test_spec_map.py`, `test_forge_master_mcp.py`,
  `test_resolve_hook_paths.py`.
- [BR-16] Режим `/forge-merge` — ФЛАГ КОМАНДЫ, а не ключ конфига. Был `spec.master_source`
  в `policy.json`, и это неверно трижды: выбор нужен на одну операцию, а жил в политике проекта
  (снимок в манифест прогона → идущий прогон правку не видит, нужен `config.py repin` под R4);
  ключ был висячим (`init_pipeline_config.build_config` его не писал — существовал только
  фолбэк `delta-first`); а проверка «есть ли задача в мастере» была привязана к режиму и перед
  архивацией вовсе пропускалась (`archive_feature(delta_checked=True)` верил слову
  вызывающего). Теперь: без флага — слияние дельты (дефолт), `--master-first` — сверка
  и архивация, мастер не пишется, любая операция `+`/`~` = расхождение и `exit 3`. Отдельного
  эскейпа нет: запуск БЕЗ флага и есть разрешение слить. Присутствие задачи в мастере
  проверяется в ОБОИХ режимах — до операции и ещё раз ПОСЛЕ записи (`_in_master` по
  `Grammar.provenance_query`, тем же пробником, что у spec-judge) — и печатается отчётом;
  в архив доки едут только на пересчитанном `merged`. Гейт стоит на состоянии дельты, а не на
  провенансе: у мастера с `provenance: none` тега нет и не будет. `assume_merged` в
  `archive_feature` честится ТОЛЬКО при `dry_run`. Любой незакрытый случай = `exit 3` с
  диагнозом (`divergence` | `blocked-modify` | `unknown-format` | `not-confirmed`) и списком
  вариантов (текстом и в `--json` как `choices[]`) — выбирает пользователь.
  Пины: `test_spec_cli.py` (`MasterFirstFlagTest`, `MergeReportTest`, `PostCheckGateTest`),
  `test_archive.py::TestAssumeMergedIsDryRunOnly`.
- [BR-17] Завершённая стройка уезжает в архив по успеху `/forge-merge` (`--no-archive`
  отключает; ручной разбор — `/forge-archive`): доки → `<docs_base>/archive/<слаг>`, стейт →
  `ground/archive/<skill>/<feature>/`, git-чекпойнты фичи удаляются (`restore` их не вернёт).
  Оба архива — **сиблинги**, а не папки внутри исходных каталогов: дельты ищутся обходом
  `<docs_base>/feature-pipeline/` (`spec_cli._features`), активная фича — обходом
  `ground/statements/*/*/`; архив внутри них продолжал бы попадать в обе выборки. Именно
  перенос стейта снимает риск «активная фича по mtime» для завершённых прогонов.
  `archive.py` тем самым встаёт в ряд санкционированных писателей стейта рядом с
  `init.py`/`rollback.py` (BLOCKER-1). «Готово» вычисляется (`read.summarize` + финальный шаг
  фазы закрыт `completed`): persisted-поля «прогон завершён» в манифесте нет.
- [BR-18] Установщик (`deploy.sh`, с [BR-22] — `install.sh`) кладёт в `<target>/.gitignore` блок между маркерами: `ground/*` +
  `!ground/policy.json` + `.gigacode/`; `uninstall.sh` снимает ровно его. Стейт прогонов и
  задеплоенный харнес в историю проекта не едут, конфигурация проекта — едет. Форма
  `ground/*`, а не `ground/`: re-include внутри исключённого каталога git не выполняет.
  `.gigacode/settings.json` держит абсолютные пути машины — коммит вреднее отсутствия файла;
  своё co-located версионируется через `git add -f`.
- [BR-19] Граница деструктива у `rm -rf <абсолютный путь>` проходит по КОРНЮ ПРОЕКТА:
  внутри — штатная уборка, снаружи (и сам корень, `/`, `~`, глоб, смешанные цели) — блок,
  fail-closed при нерезолвимом корне. tasks/011 расширил «опасную цель» до любого абсолютного
  пути ради `rm -rf /etc/passwd` и заодно накрыл `rm -rf <проект>/build`; eval пинил прежнее
  ожидание и был красным с тех пор. Пины: `TRmInsideProject`, три eval-проверки.
- [BR-21] Стори = бэк-часть и/или фронт-часть, у каждой своя спека; бэк и фронт — в разных репо
  (2026-10-15). Отсюда forge-ui — ПОСТАВКА того же источника (профиль `ui`), а не форк и не ветка
  рядом с full: control-plane общий, фиксы достаются обеим поставкам. Связь частей — ключ Jira и
  обязательные поля шапок (`**Фронт-часть:**` в `sdd.md` проверяет `check_sdd_doc.py`,
  `**Бэк-часть:**` в `ui-spec.md` — `check_ui_spec.py`): отсутствие поля не значит «нет».
  Реестр веток получил поле `doc_approval` — `update.py` больше не держит копию «какие шаги
  требуют утверждённого документа». Пины: `test_install_kinds.py`, `test_branches_registry.py`,
  `test_check_ui_spec.py`. Дизайн и этапы — `tasks/019-forge-ui.md`.
- [BR-22] forge и forge-ui — РАЗДЕЛЬНЫЕ extension'ы ВНУТРИ проекта (2026-10-30):
  `<project>/.gigacode/extensions/<forge|forge-ui>/`, одна поставка на репо (общие хуки дважды не
  гоняются). Файлы в проекте — GigaCode режет shell вне каталога проекта (почему откатили
  2026-08-28); рантайм грузит extensions только из `~/.gigacode/extensions` (загрузка из проекта в
  коде qwen-code 0.21.14/0.22.2 есть, но не вызывается) — туда кладётся ССЫЛКА (`extensions link`),
  рантайм читает по ней манифест, `hooks/hooks.json`, скиллы, команды. Имя уникально на проект
  (`forge-<каталог>-<хеш пути>`): реестр ссылок общий. Включение — `disable --scope user` +
  `enable --scope workspace` для своей поставки. С 0.7.1 проверка конфликтов через `extensions list`
  сохраняет настройки остальных поставок. Правила рантайма не покрывают
  проекты вне `$HOME`, поэтому хук идёт через `_run_hook.py` и вне своего проекта молчит. Пути и
  интерпретатор зашиты при установке (без `${CLAUDE_PLUGIN_ROOT}`); переезд проекта —
  `deploy-local.sh` extension'а. Каталог extension'а целиком форжевый: install подменяет его,
  uninstall сносит — надгробия и реестр нужны теперь только для снятия старой co-located раскладки
  (её `install.sh` снимает сам). Проверено на стоковом qwen 0.22.2, на GigaCode — нет. Пины:
  `hooks/test_forge_extension.py`, `hooks/test_uninstall.py`, `test_install_kinds.py`,
  `test_tombstones.sh`.

### BLOCKER и Thrust (компактно)

- [BLOCKER-0 / 2026-07-04] Матчеры на канон-имена (`run_shell_command`/`write_file`/`edit`),
  не на `Bash`/`Write` — иначе deny-first хуки выпадают из execution-plan.
- [BLOCKER-1 / 2026-07-04] `state-write-guard.py` + `record_approval.py` как единственный
  легальный писатель; whitelist R1-auto для `judges/` и `ground/phases/`.
- [Thrust-1 / universal] Решение = обязательный артефакт `pipeline.json`; пустой ответ →
  `update._check_required_skip` → `exit 3`.
- [Thrust-3] `check_brd_doc.py` (детерминированный: бизнес-секции, отсутствие кода/SQL) —
  хард-гейт `00-brd`; brd-judge понижен до advisory; `--from-output` AND-ит LLM с полом.
- [Thrust-4] `checkstyle/ktlint/detekt/spotless` в `BUILD_CMD_RE`
  (inline-phase-guard + sod). [forge-ui 3.4] + `npm|pnpm|yarn|npx … run|build|test|exec`, `tsc`, `vite`,
  `playwright` — как КОМАНДА в начале сегмента, а не слово в пути или аргументе.
- [Thrust-5 / 2026-07-04] Скоуп-чек и дизайн-шаг ветки в `GATE_RESULT_PREFIXES`;
  `INGEST_FLOOR_PHASES` расширен (brd/eval standalone AND, build/delivery гибрид);
  тавтология-floor вшит; `evidence-enforcer` запрещал `Co-Authored-By`
  (сам хук снят позже вместе с доставкой — BR-13).
- [Thrust-6 / 2026-08-10] `risk_ladder.current_step_id` ставит `in_progress`; `phase_approvals`
  требуют `fix-plan-<feature>` для `fix-red`/`fix-green`; `sources.story` — required_decisions
  `fix-diag`; `pipeline.mode` действует только в паре с `pipeline.mode_task`.
- [Thrust-7 / 2026-08-12] `state-write-guard` извлекает реальные ЦЕЛИ записи в Bash
  (`_write_targets`); `required_decisions_on_close` форсит решение в точке вопроса;
  `update.py` не закрывает `fix-diag`/`fix-spec` без канонических имён;
  промпты содержат ЯВНЫЕ ПУТИ к артефактам плана + правило «расходишься с планом —
  `status:"failed"`»; `spec_cli` подсказывает короткую форму.
- [Thrust-8 / 2026-08-12] `inline-phase-guard` смотрит не один шаг
  (`risk_ladder.ready_step_ids`); `tdd-guard` привязан к задаче через
  `pipeline_phases.task_of_artifact`; `eval-guard` использует слаг из
  `manifest.context.feature` (опционален) и `current_step_id`; `skill_paths` — двухшаговый
  резолв (проект → бандл); `config.py set` различает `null` и осознанный `none` через
  `none_is_value`; `state-recorder` берёт последний объект с `step_id`, не по длине JSON.
- [Thrust-9 / 2026-08-12] `gate_cmd_expect` (префикс шага → допустимые токены `--cmd`/
  `--compile-cmd`) — отказ ДО запуска, если гейта фазы нет в команде; `update.py --skip-judges`
  теперь R4 с approval-маркером `skip-judges-<feature>`; пропуск RED-шага — детерминированно
  по task-plan (`all_tasks_test_exempt`/`task_is_test_exempt`).
- [Thrust-10 / 2026-09-28] Закрыты шесть обходов, найденных внешним аудитом харнеса.
  Каждый — «enforcement снимается дешевле, чем выполняется»:
  - **R4-гейты читали всю строку.** `shlex.split` не срезает комментарии и не делит
    команду по операторам, поэтому дописанный где угодно `--list`/`--dry-run` снимал гейт,
    ничего не запуская: `override_judge … # не использую --list` → rc 0. Так открывались
    ТРИ гейта из четырёх (`gate_override`, `policy_repin`, `rollback`). Теперь общий
    `gate-guard._gated_argv` берёт argv ТОГО сегмента, который запускает гейтящийся скрипт.
    Пины: `TSegmentedArgv`.
  - **Согласие было самомаркируемым** — см. «Approval markers → `--evidence`» выше.
    Пины: `TConsentIsExternal`, `TestConsentEvidenceRequired`.
  - **Мастер-ключ к состоянию.** `_CP_RE` был регистрозависимым при регистронезависимой ФС
    (`GROUND/…/manifest.json` проходил), `rm`/`mv`/`touch` манифеста не ловились вовсе — а
    без манифеста ВСЕ хуки становятся noop. Добавлены `re.IGNORECASE`, отдельная ветка
    `_unlink_targets` (живой control-plane; `ground/archive/` чистить по-прежнему можно) и
    цели `ground/inventory/**`, `ground/statements/*/*/task-plan.json`.
    Пины: `TStateMasterKey`.
  - **ReDoS вместо блокировки.** Паттерн `\brm\b(?:\s+(?:-\S+|--\w[\w-]*))*…` имел
    двусмысленную альтернативу под `*`: `rm --recursive`×28 считался **131.8 с** при
    таймауте хука 40 с, а таймаут рантайм читает как «возражений нет». Заменён разбором
    argv (`_rm_bare_dangerous_target`), 0.03 с. Пины: `TNoReDoS`, `TBareDangerousTargets`.
  - **Модель отключала enforcement штатной командой.** `config.py set quality.tdd false`
    проходил все хуки с exit 0. Теперь переключатели enforcement — R4
    (`risk-policy.json:quality_downgrade`, явный СПИСОК параметров: в `quality.*` живут и
    факты о проекте — `build_command`/`test_command`/`jacoco_configured`, их гейтить нельзя).
    Два слоя: `gate-guard.check_quality_downgrade` + сам `config.py`.
    Пины: `TQualityDowngradeIsR4`, `test_enforcement_switches_are_r4`.
  - **`03-jira` не гейтилась ничем** — единственная фаза с необратимым внешним эффектом.
    Добавлены gate-result (`check_jira.py`), `phase_approvals["03-jira"]` и матчер `mcp__.*`
    в write-цепочке `settings.hooks.json` (иначе создание задач шло мимо всех хуков).
  Попутно: `matcher: "*"` на `SubagentStart`/`SubagentStop` — невалидный regex
  (`new RegExp("*")` падает), заменён на отсутствие matcher'а, как в соседних группах;
  `eval-guard` определяет ветку сам (namespace стейта + префикс шага) вместо
  project-wide `quality.eval_enabled=false`, который брифы писали ради его молчания.

### Документные гейты

> **[DVT-02…04] СНЯТЫ вместе с доставкой.** Пайплайн заканчивается верифицированным
> артефактом: commit/push/PR/отчёт в Jira делает пользователь сам. В дереве нет и не должно
> быть `doc_review_push.py`, `story_branch_push.py`, `check_delivery`,
> `gate-guard.check_branch_protection`, пинов `TDocReview`/`TBranchProtection` и фаз
> `07-deliver`/`07-report`. Если встретишь их упоминание — это доковый мусор, а не контракт.

- [DVT-01] Override гейтов = R4 с approval-маркером (`gate-override-<judge>`).
  Пины: `TGateOverride`.
- [DVT-01a] Закрыть `00-brd`/`02-sdd` нельзя без approval-маркера `<doc>-approved-<slug>`
  (`update._check_doc_approval`, `_DOC_APPROVAL_STEPS`) и без PASS `<doc>-judge`. Документ
  при этом остаётся в рабочем дереве — коммитить его пайплайн не пытается.
- [DVT-05] RED-гейт по-тестовый: 1 red + N green ≠ успех. Общий `junit_report.py` требует
  отчёты (fail-closed без них), ≥1 выполненный тест, зелёных НОЛЬ.
- [DVT-06] Baseline зелёного ДО разработки: `module_tests.py snapshot --from-taskplan` пишет
  `test-baseline.json`; `check_regression` блокирует ТОЛЬКО новые регрессии.
- [DVT-08] Требование spec-judge «в `docs/feature-pipeline/` только текущая фича» стало
  выполнимым: доки прошлых фич убирает архивация (BR-17), архив-сиблинг в проверку не входит.
- [DVT-07] Архитектурный граунд + гейт межмодульных зависимостей:
  `check_architecture.py --emit-ground` строит `architecture-ground.json`;
  `check_module_deps` ловит НОВЫЕ межмодульные зависимости. Политика
  `quality.module_dep_policy` = `graph` | `deny_new` | `policy` | `off`.

## Известные ограничения и не закрытые зоны

### Ограничения рантайма

- **`additionalContext` только в `hookSpecificOutput`** — рантайм читает ТОЛЬКО оттуда.
- **`agent_type`/`agent_id` приходят ТОЛЬКО на `SubagentStart`/`SubagentStop`** — в
  `PreToolUse` их нет ни у оркестратора, ни у субагента (замерено e2e на qwen-code 0.21.14).
  SoD через `agent_caps` поэтому неактивен by design; основной SoD форсит `sod-enforcer` по id
  активного шага, а актора для `inline-phase-guard` даёт отметка сессии `subagent_scope.py`.
- **Инструмент `agent` в headless надо разрешить заранее** (`--allowed-tools`; флагов
  `-y`/YOLO и `--experimental-hooks` в gigacode 26.9 нет — сессия с ними не стартует) — иначе
  рантайм не даёт его выполнить, и модель уходит делать работу фазы сама (прямо в блок
  inline-phase-guard). Отсюда канон запуска — **интерактив** (`gigacode` → `/forge <задача>`);
  headless описан отдельным режимом с `--allowed-tools` и предзаписью решений (INSTALL.md §3). Отказ
  inline-phase-guard различает «actor-сигнал работает» и «`SubagentStart` не приходил вовсе»,
  чтобы вторая причина не читалась как первая и не уводила в цикл перезапусков (tasks/008).
- **Сбой блокирующего PreToolUse**. `_run_hook.py --blocking` переводит исключение или
  неожиданный код хука в exit 2. Принудительная остановка по таймауту зависит от рантайма.
  Тяжёлые гейты запускает оркестратор.
- **Extensions — только из `~/.gigacode/extensions`, включение — правилами путей.** `disable --scope
  user` = «выключен под `$HOME`»: в проекте вне `$HOME` без forge extension другого проекта остаётся
  включённым — хуки там молчат (`_run_hook.py`), но `/forge` и MCP-серверы видны ([BR-22]).
- **`$(...)`/backticks/`find -exec`/`ls -R` РЕЖЕТСЯ** → в SKILL.md/доках заменены на
  `Glob`/`Grep`/`Read`. `fork-syntax-guard.py` объясняет замену.
- **Вход через `router` не форсится** (нет события «скилл выбран»). Смягчения: `gate-guard`
  форсит критичность, `check_fix_scope.py` ловит неверный выбор fix.
- **Блокировки работают ТОЛЬКО если хук попал в execution-plan** — матчер против КАНОН-имени
  (`run_shell_command`/`write_file`/`edit`).
- **Payload-схема хуков подтверждена по snake_case** (`hook_event_name`/`session_id`/`cwd`/
  `tool_name`); `gate-guard` не сравнивает generic-тип с `allowed_skills` фазы (`tasks/008`).
- **`stop_hook_active` на `Stop` приходит `true` ВСЕГДА**, включая первый Stop свежей сессии
  (замерено e2e). Как защита от петли поле бесполезно — `phase-gate` его не читает и держит
  одноразовость собственным маркером сессии (`tasks/012`).

### Принятые риски

- **Активная фича — по mtime манифеста.** `risk_ladder.active_manifest` берёт самый свежий
  `ground/statements/*/*/manifest.json` по ВСЕМ namespace (full/fix). Если в репозитории
  две фичи В РАБОТЕ, гейты более свежей применяются к работе по другой. Корректный выбор
  требует явного маркера активного прогона — отдельная работа, в `tasks/012` не входит.
  Завершённые прогоны из выборки убраны архивацией (BR-17) — риск сузился с «все прогоны,
  что когда-либо были» до «две незакрытые фичи одновременно».

### Открытые задачи (`tasks/`)

- **001** — падающий `hooks/tests/test_project_resolver.py::test_find_project_root` в
  source-репо (нет git/build-маркеров).
- **004** — инициализация git в source-репо (или адаптация тестов). Связано с 001.
- **005** — накладные расходы `grounding-evidence` на каждый `read_file` (наблюдение).

Закрытые: 002 (счётчик скиллов в README), 003 (манифесты, won't-fix — модель снята), 006 (неактуальна: тест проходит и входит в прогон),
**007** (локаут харнеса: форточка на команды восстановления + проверка путей/интерпретатора
в preflight), **008** (пинцет по `agent_type`), **009** (`level_requirements` по фазе, а не по
литеральному id шага), **010** (EDD требовал зелёную сюиту до кода), **011** (ложные блоки на
обычной работе: чтение, jira-ключ, fork-syntax, плейсхолдеры-секреты, JPA-гейт, `rm -rf`),
**012** (мёртвые гейты: фазовый блок чтения, eligibility в `live_state`, Stop-хук, два
резолвера корня), **013** (отказ гейта закрытия выглядел крахом; escape-hatch и `--skill`
вели в чужой namespace; preflight не видел, что рантайм читает ДРУГОЙ каталог настроек — всё найдено e2e-прогоном на qwen CLI), **014** (инвертированная полярность RED-судьи, слепые причины отказа чекеров, однострочный детектор Given-When-Then — найдено первым прогоном full-ветки против настоящей сборки Gradle+JaCoCo, а также гейт покрытия, молча проходивший на любом одномодульном проекте).

### Аудит харнеса 2026-09-28 — что подтвердилось и что осталось

Два внешних отчёта. Первый (`FORGE_WRAPPERS_AUDIT_2026-09-25`) **признан негодным**: он
сравнивал `forge/skills/` с плоским legacy-каталогом оператора `.gigacode/` рядом с репо и
на этом основании объявил «22 пропущенных компонента» и «пайплайн не стартует». Это не цель
деплоя — установщик требует явный `<target>` и ставит в `<target>/.gigacode/`,
деплой в себя запрещён. Половина его находок вообще про скиллы, которых в forge нет
(`pdf`, `pptx`, `plantuml-to-png`, `java-uml-spec`, …). Не опираться на него.

Второй (`HARNESS_AUDIT_2026-09-28`) в основном валиден: 23 утверждения подтверждены
прогонами, 9 опровергнуты. Закрытое — [Thrust-10] выше. Поправки к отчёту: базовая линия
зелёная под системным 3.9 (их красный тест — артефакт homebrew-3.12); `rm -rf /etc/passwd`
блокировался и ДО правок (мёртвая регулярка, которую они цитируют, живёт в
`forgeExtArchive/`); матчеры уже были на канон-именах (BLOCKER-0 закрыт раньше).

**Подтверждено, но НЕ закрыто** — брать в следующий заход:

- ~~Гонка писателей манифеста~~ — закрыто (tasks/016): `update.py` держит read-modify-write
  под замком прогона (`_project.exclusive_lock`, `manifest.lock`) и пишет через свой tmp на
  процесс. Остальные писатели манифеста (add_steps, config.py, rollback, init) замок не берут —
  они не работают параллельно шагам, но это следующий кандидат.
- ~~`grounding-evidence` слушает только Claude-алиасы~~ — закрыто в tasks/015
  (`_READ_FILE_TOOLS` содержит `read_file`).
- **`in_progress` не проставляет никто автоматически** (`pipeline_phases.py:282` это прямо
  признаёт). CLI-путь есть (`update.py --status in_progress`), но раз его никто не зовёт,
  интерлок отката `rollback.py:421` («откат только между шагами») мёртв.
- **`minor-defect-fix` дублирует триггеры `forgefix`** при противоположном контракте:
  обещает коммиты/push/PR/отчёт в Jira, которых пайплайн не делает. Выбор скилла
  недетерминирован.
- **PII в git.** `.gigacode/` рядом с репо (пути машины в `minor-defect-fix/config.json`,
  прод-спека `java-uml-spec/test/storage-spec.md` + 9 SVG) **уже в истории** — 165 файлов
  отслеживаются, `.gitignore` каталог не покрывает. Это не будущий риск, а свершившийся.
- Мелочь: `evidence_ok` ищет нерекурсивно; `agent_caps` перематчивают (`(?i)…|dev|…`);
  инертные секции `policy.json` (`security.*`, `risk.deny_first`, `evidence.threshold`) —
  либо начать читать, либо перестать писать (см. `hooks/DEPLOY.md`).

### Аудит 2026-11-07 — закрыто

Найдено живыми payload'ами хуков при зелёных 214/214; пины — `hooks/test_audit_2026_11_07.py`,
`skills/specgraph/scripts/test_audit_fixes.py`, тесты record_gate/gate-guard.

- `record_gate`: гейт обязан стоять в позиции исполняемой команды; `|| true`, `;`, `|`, `&`, перевод
  строки и комментарий в `--cmd` — отказ (подстрочная проверка пропускала `гейт || true` и `echo гейт`).
- Согласие привязано к действию (вопрос/ответ называют действие класса, одна реплика — один класс);
  согласия плана и документов требуют цитату (см. §Approval markers).
- state-write-guard: Write через симлинк каталога резолвится; охраняются `architecture-policy.json`,
  `test-baseline.json`, `spec-map.json`, журналы `forge-consent-*`/`forge-subagent-*`; файлы мастера из
  карты пишет только merge; доки фичи не уносятся `mv` наружу, `find -delete`, `rmtree`; сбой разбора на
  вызове с control-plane — отказ.
- Общий разбор целей записи (`_shell_targets`): `git apply`/`patch` (пути из патча), `git checkout/restore`
  по путям, `node -e`, `awk >`. git-discard разбирается им же (`sh -c`, `eval`, `env`, `VAR=`, `xargs`) и
  ловит сброс каталога целиком.
- destructive-blocker: `rm -rf ..`/`.git`, `find ..`-удаление, force-push `+ref`; чтение про human_override
  больше не режется.
- spec-graph: прогон `GRAPH-<N>` заводится и шаги закрываются командами из `graph_status.run`; единицы
  отчитываются `{"step_id", "status": "unit"}` (origin без закрытия); `graph-check` — шаг оркестратора;
  имена без `" * ? < >`, точки в конце и имён CON/NUL; коллизии имён и путей — без учёта регистра.
- install.sh не везёт неотслеживаемые каталоги `skills/*`; update.sh --force не падает на `--with-graph`.

**Не закрыто:** слияние в мастер адресует требования только по названию (правка существующего пункта,
перенесённое вручную — вечное `new`); human_override — только POSIX; UI-ключи согласий без цитаты;
`python3 script.py`/`tar x`/`git stash pop` как запись мимо гардов (best-effort по природе).

## Что НЕ входит в скоуп этого документа

- **Установка** → `INSTALL.md`
- **Control-plane хуков** (полный ростер, порядок, диагностика) → `hooks/DEPLOY.md`
- **Входной обзор** → `README.md`
- **Реестр скиллов** (owner/validity/evals) → `SKILLS-REGISTRY.md`
- **Пользовательское руководство** → `docs/user-guide.md`
- **Типовые проблемы** → `docs/troubleshooting.md`

История изменений — git-история этого репозитория.
