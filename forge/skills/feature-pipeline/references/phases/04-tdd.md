# Фаза 04-tdd — Build (per-task, TDD RED → GREEN)

> Бриф фазы feature-pipeline. Общие правила — в SKILL.md (он уже в контексте): субагенты
> ОБЯЗАТЕЛЬНЫ (явный `agent()`), стейт — SKILL.md §0.5, ре-итерация и exit 3 = стоп-и-спроси —
> SKILL.md §0.6, override — SKILL.md §0.6.1. Нумерация секций ниже — историческая (§ из
> монолитного SKILL.md), внутри брифа она самодостаточна.
>
> **Гейт закрытия фазы:** per-task: red-judge PASS → record_gate(check_tests_red) → закрой 04-test-<id>; build+reuse-judge PASS → record_gate(check_acceptance --expect green) → закрой 04-build-<id>
>
> **Критерии приёмки ↔ тесты.** Каждый критерий `acceptance[]` задачи получает ID
> `<фича>:<задача>.<n>` (печатает `check_acceptance.py <task-plan> --list`), и над тест-методом,
> который его проверяет, стоит маркер `// @acceptance <ID>`. RED-гейт требует тест на каждый
> критерий и чтобы он упал; GREEN-гейт — чтобы каждый такой тест прошёл. Это и есть проверка
> «реализация совпадает с приёмкой»: без неё задача закрывалась зелёной сьютой, не проверив
> ни одного критерия.
>
> **Не всё проверяется тестом.** Критерий `{"verify": "manual", "reason": …}` в task-plan
> тест не требует — его подтверждает человек. Перед GREEN-гейтом задачи с такими критериями
> покажи пользователю каждый (текст + reason + что именно посмотреть, по коду/стенду) и спроси,
> проверено ли и как. На его ответ — `record_approval.py --key acceptance-<ID с ':' → '-'>
> --kind acceptance --approver user --evidence "<дословная фраза пользователя>"` (точную команду
> печатает сам гейт). Ручное подтверждение заменяет тест, поэтому оно того же класса, что
> override гейта: цитата сверяется с транскриптом (gate-guard), пересказ не пройдёт. «Нет» —
> критерий не выполнен: верни задачу в GREEN.

## 7. Фаза 3 — Build (по задачам, **TDD: RED → GREEN**)

**🚨 ВСЕ шаги Build — через agent(). Оркестратор НЕ пишет код, НЕ правит файлы.**

По умолчанию (`pipeline.json quality.tdd: true`) каждая задача делается по TDD: **сначала тесты
(они падают), потом код, который их зеленит.** Иди по `task-plan.tasks` в порядке `depends_on`.

### 7.0 Baseline зелёного (ОБЯЗАТЕЛЬНО, ОДИН раз, ДО первого кода)

Перед любой правкой кода сними **отметку зелёного** по тестам затронутых модулей — чтобы потом
детерминированно отличить «я сломал существующий тест» (регресс) от «тест и так был красный»
(pre-existing/infra). На прогоне #3 агент сломал Spring-тесты и не признал — это закрывает дыру.
```bash
python3 <project>/.gigacode/skills/feature-pipeline/scripts/module_tests.py snapshot \
    --root "<project>" --from-taskplan "<папка фичи>/task-plan.json" \
    --out "<project>/ground/statements/feature-pipeline/<slug>/test-baseline.json"
```
Гоняется ОДИН раз (модули из `task-plan.tasks[].modules`). Файл `test-baseline.json` = отметка;
её сверяет регресс-гейт в бриф `05-verify.md` §8. Если затронутый модуль уже красный — это зафиксируется как
pre-existing и НЕ будет считаться твоей виной (но видно в отчёте).

### 7.0.1 Освобождённые задачи (test-exempt) — БЕЗ RED-шага

Задачи, которые НЕ пишут тестируемый код, не проходят RED-цикл: **НЕ заводи** для них
`04-test-<id>`, red-judge и record_gate(check_tests_red) — идут сразу в GREEN (`04-build-<id>`,
он по-прежнему проходит build-judge + reuse-judge + check_build).

Задача **test-exempt**, если выполнено ЛЮБОЕ:
- `task.no_test == true` (разовое исключение в task-plan для «других не тестируемых» задач), ИЛИ
- ВСЕ её `layers` ∈ `pipeline.json quality.no_test_layers` (дефолт: `migration`, `entity`, `dto`,
  `repository`). Смешанная задача (напр. `repository`+`service`) — **НЕ** exempt, RED нужен.

Типовые exempt: liquibase-миграции (`migration`), JPA-сущности (`entity`), DTO, Spring Data
репозитории (`repository`). Слои `service`/`controller`/`scheduler` **всегда** требуют RED.

> Это оптимизация плана шагов — детерминированный пол дублируют `check_tests_red` (PASS для exempt)
> и `tdd-guard` (пропускает запись exempt-задачи и любую запись в `src/main/resources`: liquibase/
> yml). Настройка списка — через config-helper («не тестируй миграции и jpa-репо» →
> `quality.no_test_layers`).
>
> Шаг `04-test-<id>` уже заведён (напр. план изменился после `add_steps`) — не оставляй его
> висеть: `update.py --step-id 04-test-<id> --status skipped`. Для exempt-задачи пропуск
> разрешён детерминированно (тот же предикат по task-plan); для задачи с кодом — нет.

### 7.1 Per-task: RED (субагент-тестописатель)

> **ВАЖНО: TDD RED = тесты ОБЯЗАНЫ падать.** Если метод/класс уже частично реализован
> в кодовой базе — тесты должны падать на assert'ах времени выполнения (не компиляции):
> - проверять, что возвращаемое значение не соответствует ожидаемому (`assertNull`, `assertThrows`)
> - использовать разные сценарии (пустой список, неверный статус, умерший поток)
> - не использовать mock-стабы, которые «просто проходят» — mock должен верифицировать
>   НЕВЕРНОЕ поведение, которое будет исправлено в GREEN
>
> **Проверка RED:** `check_tests_red.py` — compile OK + ПО-ТЕСТОВО (JUnit XML прогона):
> выполнился ≥1 тест и ВСЕ выполненные упали. Exit-кода раннера НЕдостаточно: один красный
> тест валит весь прогон, и N зелёных новых тестов (вакуумных — проходят без реализации)
> сходили бы за RED. Все тесты проходят — это GREEN; есть зелёные в прогоне — FAIL
> (перепиши их падающими). Укажи задачу через `--task`. `--test-filter` доступен
> для точечной диагностики.

Контракт `4.1` первым делом читает скилл `test-writer` (персона тестописателя: правила RED/GREEN
+ конвенции тестовой базы проекта, кэшируемые при первом запуске в
`ground/inventory/test-conventions.json` скриптом `analyze_tests.py --if-missing`).

Для каждой задачи вызови agent() с контрактом тестописателя `get_prompt.py 4.1`:
```
agent(
  subagent_type="general-purpose",
  description="TDD red: tests for <taskId> in <slug>",
  prompt="<вывод `get_prompt.py 4.1`; подставь: taskId, slug, ID+тексты критериев из `check_acceptance.py --list --task <taskId>`, tech-design сигнатуры>"
)
```

### 7.2 Подготовка сигнатур и проверка RED

После возврата `step_id` и `test_files` проверь, что у `@InjectMocks` есть конкретная
реализация. Сопоставь каждый вызов с техдизайном и исходниками. На объявленном типе
переменной должен быть доступен метод с подходящими аргументами. Учитывай перегрузки
в существующих интерфейсах и унаследованные методы.

- Если сигнатура доступна, оставь исходник без изменений. Ошибку теста верни тестописателю.
- Если не хватает запланированного класса, метода или перегрузки, вызови субагента
  `get_prompt.py 4.2` с `test_files`, `notes`, задачей и техдизайном. Он добавит заглушку
  через Write в файл из `artifacts` задачи и проверит компиляцию тестов. В существующем
  типе разрешён один метод за запись, в интерфейсе — `default`. В новом интерфейсе
  разрешены только объявления методов без реализации.
- Если хук отклонил заглушку или тесты не компилируются, разбери причину до запуска судьи.

Запускай red-judge, когда все нужные сигнатуры доступны и тест может проверить поведение.
```
agent(subagent_type="general-purpose", description="red-judge for <taskId>",
      prompt="<вывод `get_prompt.py 7.2` (red-judge)>")
```
red-judge — гибрид: детерминированный пол (прогон тестов фичи — они обязаны падать) плюс
вердикт субагента (тесты специфицируют acceptance, а не являются пустышками). **Сохрани
JSON субагента в файл и ингестни** — ингест сам пересчитывает пол и AND-ит с вердиктом:
```bash
# verdict.json — JSON, который вернул субагент red-judge ({"passed":..., "blocking_issues":[...]})
python3 <project>/.gigacode/skills/feature-pipeline/scripts/run_judge.py red <slug> --step-id 04-test-<taskId> --from-output verdict.json
```
> Отдельный `--recheck` здесь НЕ нужен: ингест уже прогнал детерминированный слой, а он
> запускает тестовый сьют — второй прогон стоит времени и ничего не добавляет. Ре-итерация
> после FAIL — новый вердикт субагента через `--from-output` (§0.6), а не повторный запуск
> судьи на том же артефакте.

**При PASS — зафиксируй RED-гейт через раннер и закрой `04-test-<taskId>`** (без evidence от
`record_gate` update.py шаг не закроет — самоотчёт субагента не доказательство):
```bash
python3 <project>/.gigacode/skills/pipeline-state/scripts/record_gate.py \
    --project <project> --skill feature-pipeline --feature <slug> --step-id 04-test-<taskId> \
    --cmd "python3 <project>/.gigacode/skills/feature-pipeline/scripts/check_tests_red.py <папка>/task-plan.json --root <project> --task <taskId>"
```
В стандартном запуске Gradle гейты выбирают модули и методы по критериям `--task`.
Для каждого параметризованного метода создаётся отдельный отчёт. При своей команде
настрой фильтр и проверь, что JUnit сохраняет имена методов. Каждый отмеченный тест
должен выполниться. Ошибка инициализации JUnit или пропуск теста блокируют RED.

Для записи гейта указывай план именно этой фичи и корень того же проекта. После запуска
не меняй файлы задачи до закрытия шага. Если файлы изменились, повтори проверку.
```bash
python3 <project>/.gigacode/skills/pipeline-state/scripts/update.py \
    --skill feature-pipeline --feature <slug> --step-id 04-test-<taskId> --status completed
```

### 7.3 Per-task: GREEN — реализация (субагент java-spring-dev)

Дождись закрытия RED этой задачи. Сохрани тестовые файлы, по которым прошёл RED,
включая новые файлы вне индекса Git. Если меняется сам тест или критерий приёмки,
переоткрой соответствующий RED и повтори цикл. Зависимые шаги вернутся в pending.

```
agent(
  subagent_type="general-purpose",
  description="GREEN: code for <taskId> in <slug>",
  prompt="<вывод `get_prompt.py 4.3` (полный контракт); подставь: taskId, slug, task-plan, tech-design, список временных заглушек §4.2>"
)
```

### 7.4 Judge-gate GREEN: build-judge

После возврата субагента — запусти build-judge:
```
agent(subagent_type="general-purpose", description="build-judge for 04-build-<taskId> in <slug>",
      prompt="<вывод `get_prompt.py 7.3` (build-judge); подставь slug, taskId и diff задачи>")
```
build-judge — гибрид: вердикт считает СУБАГЕНТ, а run_judge на ингесте АВТОМАТИЧЕСКИ
применяет детерминированный пол (stubs/TODO в изменённом src/main) и AND-ит с вердиктом
(`INGEST_FLOOR_PHASES`) — LLM-«PASS» на коде со стабами не сохранится как passed:true.
**Сохрани JSON-вердикт субагента в файл и передай его через `--from-output`**
(иначе вердикта на диске не будет и шаг не закроется), затем подтверди `--recheck`:
```bash
# verdict.json — ответ субагента с judge, feature_slug и step_id по контракту §7.3
python3 <project>/.gigacode/skills/feature-pipeline/scripts/run_judge.py build <slug> --step-id 04-build-<taskId> --from-output verdict.json
python3 <project>/.gigacode/skills/feature-pipeline/scripts/run_judge.py build <slug> --step-id 04-build-<taskId> --recheck
```

И execution-gate — критерии приёмки задачи прогоном её маркированных тестов (каждый обязан
ПРОЙТИ) плюс артефакты задачи на диске:
```bash
python3 <project>/.gigacode/skills/feature-pipeline/scripts/check_acceptance.py "<папка>/task-plan.json" --root <project> --task <taskId> --expect green
```

### 7.5 Judge-gate GREEN: reuse-judge (после build-judge, ДО закрытия шага)

После того как build-judge дал PASS — запусти reuse-judge (судья качества: нет велосипедов,
дублирующих доступные библиотеки/util проекта). Гибрид: LLM-субагент + детерминированный regex.

Шаг 1 — LLM-субагент (контракт: `get_prompt.py 7.7`):
```
agent(subagent_type="general-purpose", description="reuse-judge for 04-build-<taskId> in <slug>",
      prompt="<вывод `get_prompt.py 7.7` (reuse-judge); подставь slug, taskId, diff задачи и путь к scan/reuse.json>")
```
Шаг 2 — ингест вердикта и детерминированная проверка велосипедов по git diff:
```bash
# verdict.json — ответ субагента с judge, feature_slug и step_id по контракту §7.7
python3 <project>/.gigacode/skills/feature-pipeline/scripts/run_judge.py reuse <slug> --step-id 04-build-<taskId> \
  --from-output verdict.json --diff-base <base> --project-root <project>
python3 <project>/.gigacode/skills/feature-pipeline/scripts/run_judge.py reuse <slug> --step-id 04-build-<taskId> \
  --recheck --diff-base <base> --project-root <project>
```
`<base>` — родительская ветка/коммит задачи (как в check_coverage). Если каталога
`scan/reuse.json` нет — он создаётся в фазе 1 (grounding) через project-grounder.

**FAIL → ре-итерация** (раздел 0.6): ошибки в errors.json, верни код java-spring-dev на
доработку — замени велосипед на библиотеку/util из каталога. Закрывай `04-build-<taskId>`
только когда **оба** судьи (build-judge И reuse-judge) PASS (`required_judges` шага — оба).

Закрой `04-build-<taskId>` явной командой, только когда **оба** судьи PASS. Перед закрытием
зафиксируй build-гейт через раннер (без evidence от `record_gate` update.py шаг не закроет;
команда — только `check_acceptance.py --expect green`, record_gate другую для 04-build не примет):
```bash
python3 <project>/.gigacode/skills/pipeline-state/scripts/record_gate.py \
    --project <project> --skill feature-pipeline --feature <slug> --step-id 04-build-<taskId> \
    --cmd "python3 <project>/.gigacode/skills/feature-pipeline/scripts/check_acceptance.py <папка>/task-plan.json --root <project> --task <taskId> --expect green"
python3 <project>/.gigacode/skills/pipeline-state/scripts/update.py \
    --skill feature-pipeline --feature <slug> --step-id 04-build-<taskId> --status completed
```

> Если `quality.eval_enabled: false` — хук пропускает eval-проверки.
> Если `quality.tdd: false` — допускается старый порядок.

---
