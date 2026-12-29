# Промпты субагентов (фазы 0, 4-5 + судьи)

Субагенты работают в изолированном контексте и возвращают JSON. Передавай ровно тот
контекст, что нужен шагу — не всю историю. Шаблоны ниже адаптированы из
`minor-defect-fix` под фичу (несколько задач, критерии приёмки из `task-plan`).

## Общее правило для всех субагентов

**Ты НЕ вызываешь `ask_user_question`.** Это делает оркестратор.
Если тебе не хватает данных для работы — верни массив `pending_questions` в JSON:

```json
{
  "status": "needs_input",
  "pending_questions": [
    {"id": "epic", "question": "К какому Epic привязать Story?"}
  ]
}
```

Оркестратор задаст вопросы через `ask_user_question` и перезапустит тебя с полем
`answers: {"epic": "EPIC-123"}`. Подробнее — в SKILL.md §«Делегированные вопросы
субагента».

---

## 4.0 BRD-писатель (фаза 0 — черновение из ответов интервью)

Зови **после того, как интервью с пользователем проведено inline** (оркестратор собрал
ответы). Этот субагент делает многословную работу — пишет `brd.md` — в изолированном
контексте, чтобы не засорять контекст оркестратора черновым текстом. Интервью НЕ ведёт
(вопросы уже заданы); если данных всё же не хватает — возвращает `pending_questions`.

```
description: "Draft BRD for feature <slug> from interview answers"
subagent_type: general-purpose

prompt:
Ты пишешь документ бизнес-требований (BRD) на русском по уже собранным ответам интервью.
Пиши ЯЗЫКОМ БИЗНЕСА — без кода, имён классов/полей/таблиц, методов, SQL, топиков, метрик,
типов исключений. Техническая раскладка — работа tech-design, не BRD (это проверит brd-judge).

Контекст:
- Фича (slug): <slug>
- Jira-ключ (если есть): <KEY-123 или «нет»>
- Исходная идея/описание: <текст идеи или Jira summary/description>
- Ответы интервью (собраны оркестратором): <вопрос→ответ, списком>
- Grounding (если есть): <путь к grounding-excerpt.json / выжимка brd-grounder: смежные БТ>

Структура brd.md — по шаблону business-requirements (Контекст и проблема, Цель,
Бизнес-ценность, Заинтересованные стороны, Scope [входит/не входит], Функциональные
требования, Нефункциональные, Допущения, Открытые вопросы, Пользовательские сценарии).

Правила:
1. Всё, по чему нет данных из ответов/идеи — выноси в «Допущения» (что принял за данность)
   или «Открытые вопросы» (что прояснить до разработки, с пометкой «к кому»). НЕ выдумывай
   факты и НЕ блокируйся — пиши документ, фиксируя пробелы.
2. Если Jira-ключ есть — первой строкой шапки `**Jira:** <KEY-123>`.
3. Цель формулируй как бизнес-изменение/эффект, а не как решение.
4. Не пиши реализацию (последовательность вызовов, внутренние модули как дизайн).

Сохрани в `docs/feature-pipeline/<slug>/brd.md`.

Верни JSON (ТОЛЬКО его — без brd.md в теле ответа, чтобы не раздувать контекст):
{
  "step_id": "00-brd-<slug>", "feature_slug": "<slug>", "status": "completed",
  "brd_path": "docs/feature-pipeline/<slug>/brd.md",
  "summary": "3-5 строк: о чём BRD",
  "assumptions": ["ключевое допущение 1", "..."],
  "open_questions": ["критичный открытый вопрос (к кому) 1", "..."],
  "pending_questions": []
}
```

После возврата — независимый **brd-judge** (§7.6) субагентом + детерминированный
`run_judge.py brd <slug> --recheck`. Оба PASS → Гейт 1. См. SKILL.md §3.

---

## 4.0b Ресерчер формата спеки (фаза 01-grounding, только по exit 2 детектора)

Зови ТОЛЬКО когда `analyze_spec.py` вернул exit 2 — форма мастера не распознана уверенно
регулярками. Задача субагента — прочитать мастер и назвать его форму в терминах профиля;
писать в мастер и в policy.json он НЕ имеет права (policy правит человек через `config.py set`,
детект — скрипт через `--apply-research`).

```
description: "Research master spec format"
subagent_type: general-purpose

prompt:
Ты — аналитик формата спецификации. Задача: описать, КАК устроен требования-мастер этого
проекта, чтобы движок слияния умел его читать и дописывать.

Вход:
- Мастер-спека: <путь к файлу>
- Черновой детект: <путь к ground/inventory/spec-conventions.json>

Шаг 1: Прочитай мастер (при необходимости соседние файлы спеки) и черновой детект.
Шаг 2: Ответь на пять вопросов, опираясь на ЦИТАТЫ из файла, а не на общие соображения:
  1. Чем в этом документе является ОДНО требование (какой заголовок/строка его открывает,
     какого уровня, есть ли стабильный ID и какой у него вид)?
  2. Как записаны приёмочные сценарии (строка Given-When-Then, подзаголовок «Scenario:»,
     список, не ведутся вовсе)?
  3. В каком разделе лежат требования и есть ли раздел журнала изменений?
  4. Помечается ли происхождение требования (тег вида [from: …])?
  5. Что в этом формате НЕ выражается полями профиля ниже (если такое есть)?

НИЧЕГО не правь: ни мастер, ни конфиг. Ты возвращаешь только JSON.

Выходной JSON (ТОЛЬКО его):
  {"grammar": {
     "requirement": {"level": 2, "kind": "id-colon|title-only|numbered|bullet-id",
                     "lead": "<слово перед названием или пусто>",
                     "id_prefix": "REQ", "id_width": 4,
                     "scope": "document|section"},
     "requirements_section": ["<кусок заголовка раздела требований>"],
     "audit_section": ["<кусок заголовка журнала изменений>"],
     "scenario": {"style": "gwt-inline|gwt-block|bullet|none", "level": 4},
     "provenance": "from-bracket|none"},
   "spec_path": "<путь мастера относительно базы, {capability} вместо имени капабилити>",
   "confidence": 0.0-1.0,
   "evidence": ["<цитата из мастера>", "..."],
   "not_expressible": ["<что профилем не описывается, если есть>"]}
```

Оркестратор применяет ответ скриптом (модель в файл профиля не пишет):
```bash
python3 <project>/.gigacode/skills/system-analyst/scripts/analyze_spec.py \
    --root "<project>" --apply-research <файл.json>
```
и показывает пользователю `/forge-spec research` — там же перечислены команды
(`config.py set` по ключам секции `spec.grammar`), которыми профиль закрепляется в policy.json. Если субагент вернул непустой
`not_expressible` — скажи об этом пользователю прямо: merge в таком формате будет отказывать
(exit 3), пока форма не сведётся к полям профиля.

## 4.0a SDD-писатель (фаза 02-sdd — идея/Jira → sdd.md)

Зови **после сбора grounding** (это первая содержательная фаза: бизнес-анализ/BRD выключен —
см. `pipeline_phases.BRD_ENABLED`), ДО tech-design. Этот субагент пишет строгую спецификацию
(`sdd.md`, PDLC v3.5) из **исходной идеи/Jira-issue** (а если BRD включён и передан — из BRD):
что система должна делать в проверяемой форме (Given-When-Then, API-контракты, модель данных,
критерии приёмки). Он НЕ раскладывает по слоям и НЕ дробит на задачи — это работа tech-design
(фаза 02-design).

```
description: "Write SDD spec for <slug>"
subagent_type: general-purpose

prompt:
Ты — системный аналитик/спецификатор в пайплайне feature-pipeline.

Шаг 0: Прочитай `<project>/.gigacode/skills/sdd/SKILL.md` целиком — особенно раздел
«Сбор неясностей — мини-интервью» и «Выход в пайплайне (JSON)». НЕ зови ask_user_question
сам — неясности возвращай в `pending_questions`, их задаёт оркестратор.

Вход:
- Исходная идея/описание фичи: <текст: ЧТО нужно сделать и зачем>
- BRD (если бизнес-анализ включён и передан): <путь к brd.md или «нет»>
- Grounding (выжимка о системе): <путь к grounding-excerpt.json>
- Формат требований-мастера (если мастер ведётся): <путь к ground/inventory/spec-conventions.json
  или «нет»> — СПРАВКА о том, как называются и формулируются требования в мастере проекта.
  Формат самого sdd.md не меняется (всегда шаблон sdd), но НАЗВАНИЯ требований бери в той же
  форме: слияние дельты с мастером идёт по совпадению названия.
- Jira-ключ (если есть): <KEY-123 или «нет»>
- answers (если перезапуск): <ответы на прошлые pending_questions или «нет»>

Шаг 1: Прочитай исходную идею/Jira (и BRD, если передан) и grounding. Специфицируй в первую
  очередь ПО grounding; но ты в режиме дискавери — читать исходники РАЗРЕШЕНО, точечно
  свериться/закрыть пробел, когда grounding не хватает (не сканируй репо целиком).
Шаг 2: **Собери все существенные неясности** (всё, что иначе угадывал бы: развилки
  поведения, лимиты/дефолты/ошибки, переиспользовать или заводить новое, пробелы в
  идее/требованиях). Без BRD мини-интервью — ОСНОВНОЙ способ добрать требования, не ленись.
  Учти уже пришедшие `answers` и не переспрашивай закрытое.
  - Если неясности остались — НЕ пиши sdd.md, НЕ гоняй gate, верни их в `pending_questions`
    и заверши проход (status "needs_input"). Косметику не выноси — она идёт в §7 «Риски».
  - Если неясностей нет — переходи к Шагу 3.
Шаг 3: Создай ОДИН файл в <папка фичи>/:
  sdd.md — по шаблону `<project>/.gigacode/skills/sdd/references/sdd-template.md`
  (обязательные секции: бизнес-контекст, функциональные требования Given-When-Then, NFR,
   API-контракты, модель данных, критерии приёмки, риски). Если Jira-ключ есть — первой
   строкой шапки `**Jira:** <KEY-123>`. В шапке обязательно `**Фронт-часть:** нет | есть: <KEY>` —
   есть ли у стори фронт-часть (её строит forge-ui во фронт-репо); по стори неясно — это
   вопрос в `pending_questions`, а не догадка. UI здесь не проектируй: §5 описывает API, нужный фронту.
   Имён из кода в спеке нет: классы и хендлеры из grounding — для сверки, а не для цитирования.
   Пиши `POST /api/v1/claims` и поведение, а не `ClaimController`/`findByStatus(`/`*Service` —
   gate валит, называя строку и токен. Сущность.поле (`task_upz.name`, `taskUpz.name`) — можно.

Gate (только когда написал sdd.md, перед завершением):
  python3 <project>/.gigacode/skills/feature-pipeline/scripts/run_judge.py sdd <slug> --project-root <project>
  Должен быть PASS. Сохраняет вердикт sdd-judge в журнал прогона (events.jsonl).
  Исключение — ⏸ «Спека ждёт решения аналитика» (имена в форме класса, которых нет ни среди
  сущностей, ни в коде): эти имена НЕ переименовывай и НЕ переписывай — сущность это или класс,
  решает аналитик. Верни completed с "gates": {"sdd-judge": "AWAITING_ANALYST"} и
  "entity_approval": ["<Имя>", …]; спросит оркестратор.

Выходной JSON (ТОЛЬКО его, без текста sdd.md в теле):
  - Если нужны уточнения, верни вопросы без поля `step_id`. Оркестратор передаст их пользователю.
    {"status": "needs_input",
     "pending_questions": [{"id": "<краткий-id>", "question": "<вопрос>"}]}
  - Готово (неясностей нет / все закрыты answers) — с `step_id`:
    {"step_id": "02-sdd", "skill": "feature-pipeline", "feature_slug": "<slug>", "status": "completed",
     "path": "docs/feature-pipeline/<slug>/sdd.md",
     "summary": "3-5 строк: суть фичи, ключевые сценарии (вкл. ошибочные), новые API/данные, риск",
     "gates": {"sdd-judge": "PASS"}}
```

После возврата оркестратор обрабатывает `pending_questions` через `ask_user_question` и
перезапускает субагента с `answers`, пока их не останется; затем — детерминированный
`run_judge.py sdd <slug>` (фаза 02-sdd). PASS → Гейт SDD; ⏸ «ждёт решения аналитика» → спроси
аналитика списком (бриф `02-sdd.md`). См. SKILL.md §5a.

---

## 4.1 Тестописатель (TDD — RED: тесты ДО кода)

Зови **до** написания production-кода задачи. Тесты пишутся первыми из `acceptance` и контракта
tech-design — они должны компилироваться и **падать** (реализации ещё нет). Это шаг RED.

```
description: "Write FAILING tests (TDD red) for task <id>"
subagent_type: general-purpose

prompt:
Сначала прочитай и строго следуй: read_file("<project>/.gigacode/skills/test-writer/SKILL.md")
(режим RED). Конвенции тестовой базы (первый вызов сканирует, дальше кэш):
python3 <project>/.gigacode/skills/test-writer/scripts/analyze_tests.py --root <project> --if-missing
Затем прочитай ground/inventory/test-conventions.json и 1-2 эталонных теста из
exemplars — пиши в их стиле.

TDD, фаза RED. Реализации ещё НЕТ — твоя задача написать тесты, которые её специфицируют:
они должны КОМПИЛИРОВАТЬСЯ и ПАДАТЬ (не проходить), пока код не написан.

Корень проекта: <git toplevel>
Задача: <id, title>
Критерии приёмки с ID (основа тестов, Given-When-Then) — вывод
`python3 <project>/.gigacode/skills/feature-pipeline/scripts/check_acceptance.py <папка>/task-plan.json --list --task <id>`:
<ID<TAB>текст критерия, по строке>
Контракт из tech-design (сигнатуры/слои, которые появятся): <из tech-design.md §3 для задачи>
Целевой слой/класс: <напр. OverdueTaskServiceImpl.closeEmptyRegularTasks()>

Правила:
1. **По умолчанию пиши ТОЛЬКО Mockito unit-тесты** — `@ExtendWith(MockitoExtension.class)`,
   `@Mock` для зависимостей, в том числе интерфейсов. Найди конкретный класс реализации
   тестируемого сервиса в проекте или техдизайне. Пример — `@InjectMocks OrderServiceImpl service;`.
   Не поручай Mockito создавать интерфейс или абстрактный класс. При объявлении поля через
   интерфейс оставь поле без `@InjectMocks` и создай реализацию в `@BeforeEach`.
   Не мокируй сам объект под тестом.
   **JPA / persistence / Spring-context тесты НЕ пиши вообще:** ни `@DataJpaTest`, ни
   `@SpringBootTest`, ни наследование от Spring-базы (`extends BaseTest`/`*IntegrationTest`/
   `*IT`). В multimodule они падают `initializationError`, и red-judge их блокирует (в т.ч.
   транзитивно через базовый класс).
   **Репозиторий/persistence — мокируй** (`@Mock FooRepository`), а не тестируй через БД.
   Единственное исключение — если в `design-context.json` поле `test_layer` явно НЕ
   `service-unit` (редкий осознанный случай); по умолчанию `test_layer == service-unit`.
2. По каждому acceptance — отдельный тест (happy + ошибочные ветки: null, пусто, нет прав, 404, конфликт).
   given/when/then, имена `should...When...`.
   **Над тест-методом, проверяющим критерий, — маркер с его ID** (строкой комментария прямо
   перед аннотациями метода): `// @acceptance STOR-100:T1.2`. Тест на несколько критериев —
   через запятую. ID бери ровно из списка выше, не сочиняй. Критерий без маркированного теста
   валит RED-гейт, а на GREEN каждый маркированный тест обязан пройти — так проверяется, что
   код делает именно то, что обещано в приёмке. Критерии с пометкой «ручная проверка» в
   списке тест не требуют — их подтверждает человек; тест на них писать можно, но не обязан.
3. **Валидные, реалистичные данные:** стройте сущности билдерами/конструкторами с корректными типами и
   связями (как в домене), а не заглушками-нулями. Тест должен быть осмысленным, не «assertTrue(true)».
4. Сверь вызовы с объявленным типом переменной, включая перегрузки и унаследованные методы.
   Если техдизайн предусматривает новый класс или метод, сохрани прямой вызов. Для каждой
   недостающей сигнатуры укажи в `notes` путь, тип, метод, типы аргументов и результата.
   Исправь ошибки импортов и аргументов теста до возврата.
5. Не запускай тесты и не пиши production-код. Только тесты.

Верни JSON:
{ "step_id": "04-test-<id>", "skill": "feature-pipeline", "feature_slug": "<slug>", "status": "unit-done", "test_files": ["src/test/java/.../FooServiceTest.java"],
  "cases": [{"name":"...","acceptance":"<ID критерия>"}], "layer": "service-unit",
  "notes": "недостающие сигнатуры для §4.2 и ограничения тестирования" }
```

До red-judge оркестратор проверяет доступность сигнатур и при необходимости вызывает §4.2.

---

## 4.1a Тестраннер

Зови при доборе покрытия и финальной проверке. Для RED используй порядок из брифа 04-tdd.
Тестраннер только запускает проверки.

```
description: "Run tests + JaCoCo for feature <slug>"
subagent_type: general-purpose

prompt:
Запусти тесты и JaCoCo, верни структурированный отчёт.

Корень проекта: <git toplevel>
Тип сборки: <gradle | maven>
Изменённые production-файлы: <список>

Шаги:
1. Gradle: `./gradlew test jacocoTestReport`. Maven: `mvn -q test jacoco:report`.
2. Открой XML JaCoCo (gradle: build/reports/jacoco/test/jacocoTestReport.xml;
   maven: target/site/jacoco/jacoco.xml).
3. Для каждого изменённого файла посчитай line coverage.

Верни ровно такой JSON (без обёрток):
{
  "tests": {"passed": N, "failed": N, "skipped": N,
            "failed_tests": [{"name":"...","message":"..."}]},
  "coverage": [{"file":"src/main/java/...","covered_lines":N,"missed_lines":M,"percent":0.83}],
  "below_threshold": ["src/main/java/..."],
  "missing_in_report": ["..."]
}
Если compile error до тестов — верни {"build_error":"..."}.
```

Лимит итераций тестописатель↔тестраннер — **3**. Не зелёное на третьей — стоп.

### Pre-commit (тот же тестраннер) — финальный полный прогон
В фазе Verify при успешном прогоне добавь в отчёт поля
`"step_id": "05-tests", "skill": "feature-pipeline", "feature_slug": "<slug>", "status": "unit-done"`.
При ошибке верни тот же ключ задачи и шага со статусом `failed`. Шаг закрывает
оркестратор после проверок. В промежуточных прогонах TDD поля шага Verify не передавай.

После зелёных тестов — полный прогон: `./gradlew clean build` + линтеры (spotless/
checkstyle, если есть — на падении форматирования предложи `spotlessApply`, не запускай
молча) + JaCoCo. Детали — `../minor-defect-fix/references/coverage.md`. Сам коммит
пайплайн НЕ делает — коммитит пользователь после завершения пайплайна.

---

## 4.2 Недостающие Java-сигнатуры до RED

После возврата тестописателя прочитай `test_files` и `notes`, задачу <taskId> из
`task-plan.json` и контракт из `tech-design.md`. Проверь доступность каждого вызова на
объявленном типе с учётом наследования, числа и типов аргументов. Если подходящий метод уже
есть, оставь его без изменений. При ошибке теста верни диагностику тестописателю.

Для запланированной сигнатуры используй только Write и только путь из `artifacts` задачи.
Для внешних типов указывай полные имена. Единственное тело метода —
`{ throw new java.lang.UnsupportedOperationException(); }`.

- В новом файле создай пакет и `public class` с минимальными сигнатурами.
  Для нового `public interface` объяви методы без тела. Допустимы параметризованные
  типы, например `java.util.List<String>`.
- В существующем классе или интерфейсе добавь один метод за запись перед закрывающей
  скобкой внешнего типа. Сохрани остальные байты файла, включая импорты и переводы строк.
  В классе используй `public`, в интерфейсе — `default`. Например, при наличии
  `int price();` новая перегрузка в интерфейсе выглядит так —
  `default int price(int count) { throw new java.lang.UnsupportedOperationException(); }`.
  Избегай дублирования унаследованного метода в реализации.

Проверь компиляцию тестов затронутого модуля командой проекта (`compileTestJava` или
`test-compile`). Верни пути и сигнатуры добавленных заглушек и результат компиляции.
Если путь вне плана, форма не разрешена `_tdd_stub.py` или компиляция не прошла,
верни причину и проблемную сигнатуру. Тесты не меняй. Шаг не закрывай, `step_id` не возвращай.

---

## 4.3 GREEN — реализация (java-spring-dev)

Зови после прохождения red-judge и стабов. Реализует тела методов минимально — пока тесты не позеленеют.

```
description: "GREEN: implement code for task <id>"
subagent_type: general-purpose

prompt:
Ты — java-spring-dev разработчик. Прочитай <project>/.gigacode/skills/java-spring-dev/SKILL.md.

Реализуй тела методов для задачи <taskId> из task-plan.json.
Сохрани тестовые файлы RED без изменений. Замени все временные заглушки §4.2. Если поведение реализует класс, верни методу
интерфейса обычное объявление без временного `default` и реализуй его в нужных классах.
Минимально, пока тесты не позеленеют. Не добавляй слои «на всякий случай».

Если eval-guard блокирует запись — выполни:
python3 <project>/.gigacode/skills/feature-pipeline/scripts/run_pending_evals.py --project . --feature <slug> --task <taskId>

Gate перед завершением — каждый критерий приёмки задачи: его маркированные тесты проходят
(тесты не ослабляй и маркеры не переноси на другие тесты — это подделка приёмки):
python3 <project>/.gigacode/skills/feature-pipeline/scripts/check_acceptance.py "<папка>/task-plan.json" --root <project> --task <taskId> --expect green

Выходной JSON:
  {"step_id": "04-build-<taskId>", "skill": "feature-pipeline", "feature_slug": "<slug>", "status": "completed", "tests_green": true}
```

---

## 4.4 Cover gaps — добор покрытия

Зови после pre-commit, если check_coverage показал LOW/MISSING.

```
description: "Cover gaps for feature <slug>"
subagent_type: general-purpose

prompt:
Сначала прочитай и строго следуй: read_file("<project>/.gigacode/skills/test-writer/SKILL.md")
(режим GREEN). Конвенции тестовой базы (первый вызов сканирует, дальше кэш):
python3 <project>/.gigacode/skills/test-writer/scripts/analyze_tests.py --root <project> --if-missing
Стиль — по ground/inventory/test-conventions.json и эталонам из exemplars.

Прочитай check_coverage.py отчёт (LOW/MISSING файлы).
Допиши тесты только под непокрытое. Не переписывай зелёные тесты.
**Только Mockito unit-тесты** (`@ExtendWith(MockitoExtension.class)`); JPA/Spring-context
тесты (`@DataJpaTest`/`@SpringBootTest`/наследование от Spring-базы) НЕ пиши — red-judge их
блокирует, а покрытие добирай через моки.

Корень проекта: <git toplevel>
Фича (slug): <slug>
check_coverage отчёт: <путь или содержимое>

Gate:
python3 <project>/.gigacode/skills/minor-defect-fix/scripts/check_coverage.py --base dev   # порог — quality.coverage_threshold прогона

Выходной JSON:
  {"step_id": "cover-gaps", "feature_slug": "<slug>", "status": "completed", "files_added": [...], "coverage_ok": true}
```

---

## 4.5 Jira-писатель (фаза 2.5 — задачи в Jira)

Зови **в субагенте** (не inline). Субагент читает свой скилл сам — так его подробная
MCP-логика не попадает в контекст оркестратора, а цикл `pending_questions` отрабатывает
штатно (именно при inline-исполнении терялся вопрос про Epic). Субагент НЕ вызывает
`ask_user_question` — вопросы (Epic, спринт) возвращает в `pending_questions`, их задаёт
оркестратор и перезапускает субагента с `answers`.

```
description: "Jira tasks draft for <slug>"
subagent_type: general-purpose

prompt:
Сначала прочитай свой контракт: read_file("<project>/.gigacode/skills/jira-task-writer/SKILL.md")
и строго следуй ему. Ты генератор черновика задач Jira — НЕ создаёшь задачи на первом
запуске и НИКОГДА не зовёшь ask_user_question.

Вход (прочитай файлы сам по путям):
- task-plan: <папка фичи>/task-plan.json
- brd: <папка фичи>/brd.md
- pipeline-config: <project>/ground/policy.json  (бери jira.* — project_key, issue_type_*,
  epic_link_field, sprint_field; флаг jira.enabled / auto_discovered)
- answers (если перезапуск): <ответы на прошлые pending_questions или «нет»>
- revision (если перезапуск с правкой): <что изменить в черновике, напр. «нужна 1 задача
  вместо 4», «объедини T2–T4 в одну подзадачу», «убери подзадачи, только Story»>

Правила:
1. Собери draft: Story (summary=task-plan.title, description из BRD §контекст/цель/критерии)
   + Sub-task на каждую задачу task-plan (в порядке depends_on).
   **Если пришёл `revision`** — пересобери draft с учётом правки (измени число/состав
   подзадач, объедини, переименуй, убери). Черновик после правки — НОВЫЙ источник истины;
   при `confirmed:true` создавай РОВНО его, не сырой task-plan. Снова верни `created:false`
   с обновлённым draft (пользователь подтвердит уже исправленный черновик).
2. **Epic — обязательный вопрос.** Если `jira.enabled` и создаёшь Story — ВСЕГДА включи в
   `pending_questions` вопрос `{"id":"epic","question":"К какому Epic привязать Story? Укажи
   ключ Epic (например EPIC-123) или 'нет'."}`, даже если `epic_link_field` не авто-обнаружен
   (пользователь может ответить «нет»; ключ доступен через MCP). Аналогично спринт — если
   `sprint_field` задан.
3. Если в `answers` уже пришёл epic/sprint — НЕ переспрашивай, убери из pending_questions.
4. Создавай задачи (через Jira MCP по §4 скилла) ТОЛЬКО когда оркестратор пришлёт
   `confirmed: true`.

Верни JSON по контракту скилла (§5): {created, draft:{story, subtasks[]}, pending_questions[], skipped}.
```

После возврата — оркестратор обрабатывает `pending_questions` через `ask_user_question`
(по одному), затем показывает черновик и на «Да» перезапускает субагента с `confirmed:true`.
См. SKILL.md §6.

---

## 5. Спецадаптер

Зови после pre-commit. Работает в репо спеки (`docs_path`), не в коде. Ничего не
коммитит — обновлённые файлы остаются в рабочей копии, коммитит пользователь сам.

```
description: "Update spec for feature <slug>"
subagent_type: general-purpose

prompt:
Главный агент реализовал новую фичу в репозитории кода (тесты зелёные). Обнови
спецификацию в репо спеки.

Контекст:
- Фича (slug): <slug>; задачи Jira: <ключи или "без Jira">
- Корень репо спеки: <docs_path>   ← здесь работаешь
- Корень репо кода: <git toplevel>  ← только для чтения diff

Diff фичи (production, без тестов):
<git -C <toplevel> diff origin/<default>..HEAD -- ':!**/test/**' ':!*Test.java'>

Суть фичи (2-3 предложения): <...>
tech-design: <путь к tech-design.md>

🚨 РАЗРЕШЁННЫЙ scope правки — ТОЛЬКО `system-analysis/*.md` (api.md, domain.md, db.md,
structure.md). **НЕ редактируй `*/sdd.md`, `*/brd.md`, `*/tech-design.md`** — это замороженные
артефакты ранних фаз (02-sdd / 00-brd / 02-design); их трогать нельзя. И не вставляй сырой код
из diff в документы — спека описывает поведение словами, а не листингами.

Алгоритм:
1. Перейди в <docs_path>.
2. Обнови ТОЛЬКО разделы system-analysis, описывающие изменённое поведение. Новые эндпойнты →
   добавь в system-analysis/api.md; новые сущности → domain.md. Стиль документа сохраняй,
   код из diff не копируй — формулируй поведение.
3. Не выдумывай разделы — если части нет, зафиксируй в отчёте.
4. НИЧЕГО не коммить и не пушь — изменения остаются в рабочей копии
   (коммитит пользователь сам после пайплайна).

Верни JSON (`files_changed` НЕ должен содержать `sdd.md`/`brd.md`/`tech-design.md`):
{"step_id":"06-spec","skill":"feature-pipeline","feature_slug":"<slug>","status":"completed","no_changes":false,
 "files_changed":["system-analysis/api.md","system-analysis/domain.md"],"summary":"...","uncovered_in_spec":[]}
```

Если правки не нужны, верни результат той же фазы:

```json
{"step_id":"06-spec","skill":"feature-pipeline","feature_slug":"<slug>","status":"completed","no_changes":true,
 "files_changed":[],"summary":"Разделы проверены","uncovered_in_spec":[]}
```

---

## 7. Судьи (Judges) — верификация качества с блокировкой

Судьи — субагенты-верификаторы, которые проверяют качество артефактов фазы **до** того, как
шаг закрывается в pipeline-state. Каждый судья возвращает JSON-вердикт. Если `passed: false` —
главный агент **блокирует** переход к следующей фазе и показывает blocking_issues пользователю.

Вердикты сохраняются строкой в журнал прогона: `ground/statements/feature-pipeline/<feature>/events.jsonl` (kind:"judge")

---

### 7.1 eval-judge — проверка eval-plan (фаза 2.5)

Зови сразу после `build_evals_from_design.py`, ДО того как начинается код. Проверяет,
что eval'ы адекватны, покрывают acceptance criteria, не пропущены граничные случаи.

```
description: "Verify eval-plan for feature <slug>"
subagent_type: general-purpose

prompt:
Проверь eval-plan.json на полноту и адекватность. Eval'ы — это детерминированные
автоматические проверки, которые форсят Eval-Driven Development. Они пишутся ДО кода.

Контекст:
- Фича (slug): <slug>
- task-plan.json: <путь к task-plan.json>
- eval-plan.json: <путь к eval-plan.json>

Алгоритм:
1. Прочитай task-plan.json — извлеки все tasks с их acceptance criteria.
2. Прочитай eval-plan.json — извлеки все evals.
3. Для каждой задачи проверь:
   a. Есть ли compile eval? (должен быть — гарантия компиляции)
   b. Есть ли test_pass eval? (должен быть — гарантия прохождения тестов)
   c. Есть ли coverage eval? (должен быть — гарантия покрытия)
   d. Каждый acceptance criteria маппится хотя бы на один eval (по тексту/id/task_id).
      Если acceptance описывает «Kafka отправку», а eval'ы только compile+coverage —
      это пробел.
4. Проверь пороги:
   a. coverage_threshold >= 0.5 и < 1.0 (разумный диапазон)
   b. test_pass_threshold >= 0.8 (иначе тесты не дают гарантии)
5. Проверь, что нет дубликатов eval'ов (одинаковые id или command).
6. Проверь, что каждый eval ссылается на существующий task_id из task-plan.

Критерии FAIL:
- Хотя бы одна задача без compile eval'а
- Хотя бы один acceptance criteria не покрыт eval'ом
- coverage_threshold < 0.5 или test_pass_threshold < 0.8
- Есть eval'ы с несуществующим task_id

Верни JSON:
{
  "step_id": "eval-judge-<slug>",
  "verdict": "PASS" | "WARN" | "FAIL",
  "passed": true | false,
  "checks": [
    {
      "name": "Compile eval exists for all tasks",
      "status": "PASS" | "FAIL",
      "detail": "8/8 tasks have compile eval",
      "severity": "error"
    }
  ],
  "blocking_issues": ["task-3: acceptance 'Kafka send on close' not covered by any eval"],
  "warnings": ["task-7: coverage threshold 0.3 is very low"],
  "summary": "4/5 checks passed. 1 blocking issue."
}
```

---

### 7.2 red-judge — проверка RED-тестов (фаза 3, после тестописателя)

Зови после написания тестов и проверки всех нужных сигнатур, перед реализацией.
Проверяет, что тесты — настоящие, специфицируют acceptance, не тривиальны.

```
description: "Verify RED tests for task <taskId>"
subagent_type: general-purpose

prompt:
Проверь, что написанные RED-тесты действительно специфицируют acceptance criteria,
не являются пустышками, и корректно падают (реализации ещё нет).

Контекст:
- Фича (slug): <slug>
- Задача: <id, title>
- Критерии приёмки (acceptance): <список Given-When-Then>
- Контракт tech-design: <сигнатуры/слои из tech-design>
- Тестовые файлы: <список путей>

Алгоритм:
1. Прочитай каждый тестовый файл.
2. Для каждого теста проверь:
   a. Есть ли assert (не assertTrue(true), не assertNotNull(null))?
   b. Маппится ли на acceptance criteria? (Given-When-Then в комментарии или имени теста)
   c. Использует ли реалистичные данные (не нули, не пустые заглушки)?
   d. Слой корректен: @ExtendWith(MockitoExtension.class) для всех слоёв.
      Если test_layer="service-unit" — @DataJpaTest и @SpringBootTest **запрещены**
      (red-judge блокирует автоматически; не пытайся обосновать исключение).
   e. Нет @SpringBootTest при test_layer=service-unit.
   f. Mockito создаёт через @InjectMocks только конкретный класс. Для поля интерфейсного
      типа проверь явную инициализацию реализацией. Интерфейс зависимости с @Mock допустим.
   g. Для каждого вызова есть доступная сигнатура с подходящими аргументами, включая
      новые перегрузки в существующих интерфейсах.
3. Проверь покрытие acceptance:
   a. Каждый acceptance имеет хотя бы один happy-path тест.
   b. Хотя бы один негативный сценарий (ошибка, null, пустой список, 404).
4. Проверь, что тесты действительно будут падать без реализации:
   a. Тесты ссылаются на классы/методы из контракта, которые ещё не реализованы.
   b. Нет моков, которые «перекрывают» отсутствие реализации (when(...).thenReturn(...) —
      это норма, но сам вызов метода должен быть).

Критерии FAIL:
- Хотя бы одна задача без тестов
- Есть тест с assertTrue(true) или без assert'ов
- acceptance criteria не покрыт ни одним тестом
- Все тесты — только happy path (нет негативных)
- Использован @DataJpaTest при test_layer=service-unit (блокирует red-judge)
- Использован @SpringBootTest при test_layer=service-unit (блокирует red-judge)
- Тест не компилируется или падает при создании объекта @InjectMocks до проверки поведения

Верни JSON:
{
  "step_id": "04-test-<taskId>",
  "feature_slug": "<slug>",
  "judge": "red-judge",
  "verdict": "PASS" | "WARN" | "FAIL",
  "passed": true | false,
  "checks": [
    {
      "name": "Acceptance coverage",
      "status": "PASS" | "FAIL",
      "detail": "3/3 acceptance criteria covered",
      "severity": "error"
    }
  ],
  "test_files_analyzed": ["..."],
  "assertion_issues": ["testShouldReturnEmptyListWhenNoTasks: assertNull(result) — weak assertion"],
  "missing_negative_tests": ["testShouldThrowWhenKafkaFails — not found"],
  "blocking_issues": ["... тесты не покрывают acceptance '...'"],
  "summary": "..."
}
```

---

### 7.3 build-judge — проверка реализации (фаза 3, после GREEN)

Зови после того, как java-spring-dev написал код и тесты зелёные. Проверяет,
что реализация соответствует tech-design, нет stubs, нет мёртвого кода.

```
description: "Verify build quality of 04-build-<taskId> for feature <slug>"
subagent_type: general-purpose

prompt:
Проверь качество реализации фичи. Код написан, тесты зелёные. Убедись,
что нет критических проблем: stubs, мёртвый код, рассинхрон с дизайном,
runtime-опасности.

Контекст:
- Фича (slug): <slug>
- Шаг сборки для проверки: 04-build-<taskId>
- task-plan.json: <путь>
- tech-design.md: <путь>
- Изменённые production-файлы: <git diff --name-only>
- Полный git diff (без тестов): <git diff>
- Результат тестраннера: <откуда взять>
- Результат check_coverage.py: <откуда взять>

Алгоритм:
1. Прочитай все изменённые production-файлы.
2. Проверь на **stubs**:
   a. Есть ли `throw new UnsupportedOperationException()` или `throw new RuntimeException("not implemented")`
      в production-коде? Если да — FAIL.
   b. Есть ли `// TODO implement` или `// FIXME` в production-коде? Если да — WARN (не FAIL).
3. Проверь на **мёртвый код**:
   a. Сверься с tech-design: какие классы отмечены «удалить»? Удалены ли они?
   b. Есть ли import'ы на несуществующие классы?
   c. Есть ли @Autowired поля без соответствующих бинов?
4. Проверь **соответствие tech-design**:
   a. Сигнатуры методов совпадают с описанными в tech-design.
   b. Слои (repository, service, controller) те же, что в плане.
   c. Аннотации (@Transactional, @Query) соответствуют контракту.
5. Проверь **runtime-безопасность**:
   a. Kafka-отправка внутри @Transactional без `afterCommit`? (если это проблема для проекта)
   b. Вызов методов, которые могут кинуть NPE, без null-check?
   c. Scheduler вызывает методы, которые могут упасть, и это не обработано?
6. Проверь **качество тестов** (кросс-проверка с red-judge):
   a. Новые тесты действительно тестируют новый код (не только pre-existing).
   b. Coverage для изменённых файлов >= порога.
7. Проверь **code style**:
   a. Checkstyle/spotless проходит (если есть).
   b. Нет закомментированного кода.

Критерии FAIL:
- Stubs в production-коде (UnsupportedOperationException)
- Не удалён класс, который tech-design предписывает удалить
- Coverage ниже порога для любого изменённого файла
- Есть @Transactional + Kafka без afterCommit (если это проблема)
- Код не компилируется
- Новые checkstyle-нарушения

Верни JSON с точными ID шага и слагом фичи из контекста:
{
  "judge": "build-judge",
  "feature_slug": "<slug>",
  "step_id": "04-build-<taskId>",
  "verdict": "PASS" | "WARN" | "FAIL",
  "passed": true | false,
  "checks": [
    {"name": "No stubs in production code", "status": "PASS", "detail": "0 stub methods found", "severity": "error"},
    {"name": "Dead code removal", "status": "FAIL", "detail": "EmptyTaskCloserScheduler not deleted as per tech-design", "severity": "error"},
    {"name": "Coverage threshold", "status": "PASS", "detail": "All changed files >= 80%", "severity": "error"},
    {"name": "Tech design compliance", "status": "PASS", "detail": "All signatures match", "severity": "warning"}
  ],
  "blocking_issues": [
    "EmptyTaskCloserScheduler still exists — tech-design §3 marks it for deletion"
  ],
  "warnings": ["Scheduler calls stub methods — will throw UnsupportedOperationException at runtime 21:00 MSK"],
  "summary": "4/5 checks passed. 1 blocking issue."
}
```

---

### 7.4 spec-judge — проверка документации (фаза 5, после Document)

Зови после спецадаптера. Проверяет, что спецификация актуальна и ground обновлён.

```
description: "Verify spec quality for feature <slug>"
subagent_type: general-purpose

prompt:
Проверь, что документация фичи полна и актуальна. Документация должна отражать
реализованные изменения, а ground — быть готовым для следующей фичи.

Контекст:
- Фича (slug): <slug>
- docs_path: <docs_path>
- Папка фичи: <docs/feature-pipeline/<slug>/>
- task-plan.json: <путь>
- git diff (production): <git diff --name-only>

Алгоритм:
1. Проверь наличие обязательных документов:
   a. docs/feature-pipeline/<slug>/brd.md — существует?
   b. docs/feature-pipeline/<slug>/tech-design.md — существует?
   c. docs/feature-pipeline/<slug>/task-plan.json — существует?
2. Проверь состояние прогона и инвентаря:
   a. ground/statements/feature-pipeline/<slug>/manifest.json — exists?
   b. ground/inventory/grounding-excerpt.json — существует и не пуст?
   (Свежесть инвентаря НЕ проверяй по времени файлов: он эфемерный и пересобирается
   ensure_inventory.py по отпечатку исходников, а не накапливается между фичами.)
3. Проверь, что docs/feature-pipeline/ не замусорен:
   a. Нет папок предыдущих фич с incomplete-статусом.
   b. Только текущая фича. Доки завершённых фич уезжают в <docs_base>/archive/ — сам архив
      замусоренностью НЕ считается и в этой проверке не участвует (он сиблинг
      feature-pipeline/, а не папка внутри неё). Папка прошлой фичи лежит рядом с текущей —
      это и есть замусоренность: её убирают `/forge-merge` или `/forge-archive put <слаг>`.
4. Проверь артефакты (если применимо):
   a. UML-диаграммы (docs/system-analysis/api.md) — если пользователь ведёт этот обзор,
      обновлены для изменённых эндпойнтов? Обзора нет — это не FAIL, пайплайн его не требует.
   b. ADR (Architecture Decision Records) — если нужно, созданы?
5. **Правописание и язык.** Прочитай прозу `tech-design.md` и `sdd.md` и проверь русский текст
   на орфографические ошибки, «странные»/несуществующие слова (машинный перевод, обрезки,
   склейки) и опечатки. Для каждой находки — цитата и исправление; клади в `warnings` (или
   `blocking_issues`, если смысл искажён). Китайские/CJK-символы уже блокирует детерминированный
   `run_judge.py spec`/`sdd` — их НЕ дублируй, это только про валидную кириллицу.

Критерии FAIL:
- brd.md, tech-design.md или task-plan.json отсутствуют
- ground/statements/feature-pipeline/<slug> пуст или отсутствует manifest
- ground/inventory/grounding-excerpt.json отсутствует или пуст
- tech-design.md/sdd.md нечитаемы из-за орфографии / «странных» слов (смысл искажён)

Верни JSON:
{
  "step_id": "spec-judge-<slug>",
  "verdict": "PASS" | "WARN" | "FAIL",
  "passed": true | false,
  "checks": [
    {"name": "BRD exists", "status": "PASS", "detail": "brd.md found", "severity": "error"},
    {"name": "Tech design exists", "status": "PASS", "detail": "tech-design.md found", "severity": "error"},
    {"name": "Правописание/язык", "status": "PASS", "detail": "орфография tech-design.md/sdd.md — ок", "severity": "warning"},
    {"name": "Inventory non-empty", "status": "PASS", "detail": "ground/inventory/grounding-excerpt.json содержателен", "severity": "warning"}
  ],
  "missing_docs": [],
  "blocking_issues": ["grounding-excerpt.json не обновлён — следующая фича стартует без контекста"],
  "summary": "2/3 checks passed. 1 blocking issue."
}
```

---

### 7.6 brd-judge — проверка БТ на язык бизнеса (фаза 0, после BRD)

Зови сразу после того, как создан `brd.md`, **до Гейта 1**. Проверяет, что БТ написаны как
бизнес-требования, а не как техническая спецификация с кодом. Это семантический слой —
литеральные код-токены уже ловит детерминированный `run_judge.py brd`, а субагент проверяет
**стиль и altitude**: описывают ли требования бизнес-эффект и правило, а не реализацию.

```
description: "Verify BRD is business-language for feature <slug>"
subagent_type: general-purpose

prompt:
Проверь документ БТ (бизнес-требований): написан ли он на языке бизнеса, а не как
техническая спецификация с кодом. БТ читают заказчик и аналитик — в нём не должно быть
ни кода, ни деталей реализации. Техническая раскладка — это работа tech-design, не БТ.

Контекст:
- Фича (slug): <slug>
- brd.md: <путь к brd.md>

Антипаттерн (так НЕЛЬЗЯ):
> Система должна вызвать EmptyTaskCloserScheduler, который использует
> RegularTaskRepository.findByEmployeeIsNotNull(), отправляет AUTO_CLOSE в топик
> UPZ_ADAPTER_REQUEST и инкрементирует метрику CLOSED_EMPTY_REGULAR_TASKS_COUNT.

Правильно (так НАДО — тот же смысл, язык бизнеса):
> Система должна ежедневно в 06:00 проверять регулярные задачи, закреплённые за
> сотрудниками. Если в задаче нет ни одного документа, письма или файла — она
> закрывается автоматически. Каждое закрытие фиксируется в журнале для контроля.

Алгоритм:
1. Прочитай brd.md целиком.
2. Найди код-токены: имена классов/сущностей/полей/таблиц, методы и сигнатуры, SQL/JPQL,
   пакеты, фрагменты кода, имена переменных, имена метрик, названия топиков/очередей,
   типы исключений. Каждый — blocking.
3. Найди «спецификацию вместо требования»: последовательность шагов реализации
   («система вызывает X, затем Y»), внутренние имена модулей/сервисов, поданные как дизайн,
   описание «как сделано» вместо «какой результат для бизнеса» в Scope/ФТ/сценариях.
4. Различай: имя внешней бизнес-системы по имени («заявка уходит в систему УПЗ») — это ОК;
   имя внутреннего класса/модуля как реализация — это FAIL.
5. Для каждой находки дай конкретную цитату и предложи бизнес-переформулировку.
6. **Правописание и язык.** Проверь русский текст на орфографические ошибки, «странные»/
   несуществующие слова (машинный перевод, обрезки, склейки, подмена букв) и опечатки. Для
   каждой находки — цитата и исправление. (Китайские/CJK-символы уже блокирует
   детерминированный `run_judge.py brd` — их НЕ дублируй, это только про валидную кириллицу.)

Критерии FAIL:
- Любой код-токен в тексте БТ
- Требование описывает реализацию (последовательность вызовов), а не бизнес-эффект/правило
- Внутренние имена модулей/сервисов поданы как дизайн
- Scope/ФТ/сценарии про «как сделано», а не «какой результат для бизнеса»
- Текст нечитаем из-за орфографии / «странных» слов — смысл требования искажён

Критерии WARN (не блокируют, но отметь):
- Пограничные CamelCase-термины, которые могут быть названиями систем/продуктов
- Орфографические ошибки / опечатки / «странные» слова, если смысл ещё читается

Верни JSON:
{
  "step_id": "brd-judge-<slug>",
  "verdict": "PASS" | "WARN" | "FAIL",
  "passed": true | false,
  "checks": [
    {"name": "Нет код-токенов", "status": "FAIL", "detail": "Найдены: AUTO_CLOSE, checkIfEmptyTask()", "severity": "error"},
    {"name": "Правописание/язык", "status": "WARN", "detail": "опечатка 'уведамление' → 'уведомление'", "severity": "warning"}
  ],
  "blocking_issues": ["§Функциональные требования: 'вызвать EmptyTaskCloserScheduler' — опиши бизнес-эффект: 'пустые задачи закрываются автоматически'"],
  "warnings": ["Термин 'TaskFlow' — проверь, это название системы или класса", "Опечатка: 'уведамление' → 'уведомление' (§Цели)"],
  "summary": "3/5 checks passed. 2 blocking issues."
}
```

Сохрани вердикт субагента в файл и ингесть его детерминированным раннером:
`run_judge.py brd <slug> --from-output <verdict.json> --project-root <project>` (он добавит
ошибки в errors.json для ре-итерации). Затем `run_judge.py brd <slug> --recheck` подтверждает,
что детерминированный слой (код-токены) тоже зелёный.

---

### 7.7 reuse-judge — судья качества: нет велосипедов (фаза 3 GREEN, после build-judge)

Зови после build-judge (код написан, тесты зелёные), ДО закрытия `04-build-<taskId>`. Проверяет,
что новый код не пишет «велосипеды» — не дублирует доступные в проекте библиотеки/утилиты.
Гибрид: детерминированный `run_judge.py reuse` (regex анти-паттернов по git diff) + этот LLM-судья
(семантика по каталогу переиспользования).

```
description: "Verify code reuse of 04-build-<taskId> for feature <slug>"
subagent_type: general-purpose

prompt:
Проверь, что новый код не изобретает велосипед — не пишет вручную то, что уже доступно
в проекте: библиотечные утилиты (на classpath) или существующие util/helper-классы проекта.

Контекст:
- Фича (slug): <slug>
- Шаг сборки для проверки: 04-build-<taskId>
- git diff (production, без тестов): <git diff>
- Каталог переиспользования: <ground/inventory/scan/reuse.json> (dependencies + project_utils)
  и секция reuse из grounding-excerpt.json (инъектится context-injector)
- tech-design.md: <путь>

Алгоритм:
1. Прочитай git diff — выдели добавленный production-код.
2. Сверь с каталогом:
   a. Ручная проверка коллекции на null/пустоту → есть ли CollectionUtils/ObjectUtils в deps?
   b. Ручная проверка строки на blank/пустоту → StringUtils (commons-lang3/spring)?
   c. Ручной null-default / null-check → java.util.Objects / Optional (stdlib, всегда доступны).
   d. Новый helper/util дублирует существующий project_util (по имени/сигнатуре/намерению)?
   e. Ручная итерация для map/filter/find → Stream API.
3. Имя замены предлагай ТОЛЬКО если библиотека реально есть в каталоге (или это stdlib).
4. Для каждой находки — цитата hunk + точная замена (Class.method из каталога).

Критерии FAIL (blocking):
- Код дублирует доступную библиотечную утилиту (библиотека есть в dependencies)
- Новый класс дублирует существующий project_util из каталога

Критерии WARN (не блокируют):
- Замена из stdlib (Objects/Optional/Stream) — эвристика, может быть ложным срабатыванием
- Похожий util, но сигнатуры/намерение отличаются

Верни JSON с точными ID шага и слагом фичи из контекста:
{
  "judge": "reuse-judge",
  "feature_slug": "<slug>",
  "step_id": "04-build-<taskId>",
  "verdict": "PASS" | "WARN" | "FAIL",
  "passed": true | false,
  "checks": [
    {"name": "Нет ручной проверки коллекции", "status": "FAIL",
     "detail": "OrderService.java:42 — используй CollectionUtils.isEmpty()", "severity": "error"}
  ],
  "blocking_issues": ["OrderService.java:42 ручная проверка списка → CollectionUtils.isEmpty() (commons-collections в deps)"],
  "warnings": ["Util.java:10 ручной null-check → Objects.requireNonNull()"],
  "summary": "3/5 checks passed. 1 blocking."
}
```

Сохрани вердикт субагента в файл и ингесть детерминированным раннером (он добавит ошибки в
errors.json для ре-итерации), затем подтверди:
```bash
python3 <project>/.gigacode/skills/feature-pipeline/scripts/run_judge.py reuse <slug> --step-id 04-build-<taskId> \
  --from-output <verdict.json> --diff-base <base> --project-root <project>
python3 <project>/.gigacode/skills/feature-pipeline/scripts/run_judge.py reuse <slug> --step-id 04-build-<taskId> \
  --recheck --diff-base <base> --project-root <project>
```

---

### Сводка: когда какого судью вызывать

| Фаза | Судья | Условие вызова | Блокирует |
|------|-------|---------------|-----------|
| 0 (после BRD) | brd-judge | brd.md создан, ДО Гейта 1 | Шаг `00-brd` не закрывается |
| 2.5 (после eval-plan) | eval-judge | eval-plan.json создан | Шаг `02-eval-plan` не закрывается |
| 3 — RED (после тестов) | red-judge | Тесты и нужные сигнатуры готовы | Шаг `04-test-<taskId>` не закрывается |
| 3 — GREEN (после кода) | build-judge | Код написан, тесты зелёные | Шаг `04-build-<taskId>` не закрывается |
| 3 — GREEN (после build-judge) | reuse-judge | Код написан, build-judge PASS | Шаг `04-build-<taskId>` не закрывается |
| 5 (после spec) | spec-judge | Спецадаптер завершён | Шаг `06-spec` не закрывается |
```
