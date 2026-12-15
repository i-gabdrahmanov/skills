---
name: system-analyst
description: >
  Сканирует Java/Spring микросервис (одиночный или многомодульный) и собирает
  системный обзор: модули и их зависимости, REST API, async-интеграции (Kafka/
  RabbitMQ), JPA-модель, схему БД из миграций (Flyway/Liquibase), внешние клиенты,
  конфиг по профилям, сквозные аспекты (фильтры, AOP, scheduled). На выходе —
  папка с MD-файлами и Mermaid-диаграммами в репо спецификации. Используй когда
  пользователь говорит "проанализируй сервис", "собери обзор системы", "сделай
  системную аналитику", "что у нас тут за сервис", "распиши архитектуру проекта",
  или приходит на новый проект и хочет быстро понять, что в нём.
---

# System Analyst

> **Все пути — в `feature-pipeline/references/skill-paths.json` (секция `skills.system-analyst`).**
> Пути к pipeline-state — `skills.pipeline-state.scripts.*`, к хукам — `hooks.*`.
> Не используй `~/.gigacode/...` — читай из конфига.

Скилл собирает системный обзор существующего Java/Spring микросервиса. Не правит
код. Не подключается к БД (только миграции). На выходе — папка с MD-файлами и
Mermaid-диаграммами, готовая к коммиту в репо спецификации.

**Архитектура работы:** оркестратор → опрос пользователя о бизнес-намерении →
`structure-mapper` (синхронно, находит модули) → **детерминированный скан
`scripts/scan_all.py`** (ground truth по всем модулям: entities, endpoints, Kafka,
clients, config, aspects — без LLM, без лимитов токенов, без compact-усечения) →
LLM-обогащение и синтезаторы (use-cases, glossary, operations) поверх scan-JSON →
сборка MD → **самопроверка `scripts/verify_coverage.py`** (полнота против ground truth).

---

## 0. Предусловия

- Текущая директория — корень репо кода (Java/Spring, Gradle или Maven).
- В `<project>/ground/policy.json` задан `docs.docs_path` (и `docs.mode` = in-repo/separate-repo); legacy `pipeline.json` тоже читается через dual-read
  для текущего проекта — именно отсюда `skill_paths` резолвит каталог доков и скана. Если нет —
  задай через config-helper (`config.py set docs.docs_path ... --confirm`), не правь JSON руками.
- БД: только миграции. Если нет Flyway/Liquibase — db-mapper вернёт пустой
  результат, это нормально.
- Подключён скилл **`pipeline-state`** — без него нельзя резюмировать пайплайн
  после обрыва. См. раздел 0.5.

## 0.5 Pipeline state (резюмирование при обрыве)

Каждый запуск system-analyst — это пайплайн из 11 шагов. Если один из
субагентов упёрся в свой лимит токенов или процесс прервался — без сохранения
state'а пользователь теряет всё сделанное.

**Конвенция state'а:**
`<project>/ground/statements/system-analysis/pipeline/`
- `manifest.json` — статусы шагов
- `<step-id>.json` — JSON-выход каждого завершённого субагента

### Шаг 0.5.1: проверка state'а в самом начале

Перед любыми вопросами и субагентами:

```bash
python <project>/.gigacode/skills/pipeline-state/scripts/read.py --skill system-analysis
```

Возможные результаты:
- `{"status": "no_state", ...}` — пайплайн не запускался. Иди по обычному пути.
- `{"status": "in_flight", "counts": {...}, "next_runnable": [...]}` — есть
  незавершённые шаги. **Покажи пользователю summary** и спроси:
  > "Найден предыдущий запуск пайплайна (начат: …, завершено: N/11, упало: M).
  >  Что делаем?
  >  1. Резюмировать — продолжить с неуспешных/незавершённых шагов
  >  2. Начать с нуля — старый state будет архивирован
  >  3. Показать собранную аналитику (если есть)"
- `{"status": "completed", ...}` — всё завершено. Спроси:
  > "Аналитика уже собрана для этого проекта.
  >  1. Перегенерировать с нуля
  >  2. Открыть готовые MD-файлы и выйти"

### Шаг 0.5.2: инициализация state'а (при свежем запуске)

Когда пользователь подтвердил скоуп и бизнес-намерение, инициализируй state
**до** запуска первого субагента:

```bash
python <project>/.gigacode/skills/pipeline-state/scripts/init.py --skill system-analysis \
    --steps '[
        {"id": "01-structure",      "title": "Map project structure"},
        {"id": "01b-scan",          "title": "Deterministic scan (ground truth)", "depends_on": ["01-structure"]},
        {"id": "02-api",            "title": "Map REST API",         "depends_on": ["01b-scan"]},
        {"id": "03-async",          "title": "Map Kafka/RabbitMQ",   "depends_on": ["01-structure"]},
        {"id": "04-domain",         "title": "Map JPA entities",     "depends_on": ["01-structure"]},
        {"id": "05-db",             "title": "DB schema",            "depends_on": ["01-structure"]},
        {"id": "06-integration",    "title": "External integrations","depends_on": ["01-structure"]},
        {"id": "07-config",         "title": "Configuration",        "depends_on": ["01-structure"]},
        {"id": "08-cross-cutting",  "title": "Filters/AOP/Scheduled","depends_on": ["01-structure"]},
        {"id": "09-use-cases",      "title": "Top use cases",        "depends_on": ["01-structure","02-api","04-domain","06-integration"]},
        {"id": "10-glossary",       "title": "Domain glossary",      "depends_on": ["01-structure","04-domain"]},
        {"id": "11-operations",     "title": "Ops & deployment",     "depends_on": ["01-structure"]},
        {"id": "99-assembled",      "title": "MD files assembled",   "depends_on": ["02-api","03-async","04-domain","05-db","06-integration","07-config","08-cross-cutting","09-use-cases","10-glossary","11-operations"]},
        {"id": "99-verify",         "title": "Coverage self-check",  "depends_on": ["99-assembled"]}
    ]' \
    --context '{"business_intent": "<кратко суть задачи>", "scope": "full"}'
```

### Шаг 0.5.3: обновление state'а после каждого субагента

После того как субагент N вернул JSON, **сразу же**:

```bash
python <project>/.gigacode/skills/pipeline-state/scripts/update.py --skill system-analysis \
    --step-id 02-api \
    --status completed \
    --output-stdin <<'EOF'
{ ... JSON, который вернул субагент ... }
EOF
```

Если субагент упал — обнови как `failed`:

```bash
python <project>/.gigacode/skills/pipeline-state/scripts/update.py \
    --project ... --skill system-analysis \
    --step-id 06-integration \
    --status failed \
    --error "session limit"
```

После всех 10 коллекторов/синтезаторов и сборки MD — финально:

```bash
python <project>/.gigacode/skills/pipeline-state/scripts/update.py \
    --project ... --skill system-analysis \
    --step-id 99-assembled \
    --status completed
```

### Шаг 0.5.4: выжимки для синтезаторов

Перед спавном **синтезатора** (use-cases, glossary, operations) собери
выжимки выходов коллекторов, на которые он опирается:

```bash
# Например для use-case-mapper:
python <project>/.gigacode/skills/pipeline-state/scripts/read.py \
    --project ... --skill system-analysis --excerpt-of 02-api > /tmp/api_ex.json
python <project>/.gigacode/skills/pipeline-state/scripts/read.py \
    --project ... --skill system-analysis --excerpt-of 04-domain > /tmp/domain_ex.json
python <project>/.gigacode/skills/pipeline-state/scripts/read.py \
    --project ... --skill system-analysis --excerpt-of 06-integration > /tmp/integration_ex.json
```

Вставляй эти выжимки прямо в промпт синтезатора (как контекст «вот что найдено
коллекторами, опирайся на это»). Это **не** полный JSON — это компактная сводка
(имена + counts + 5 примеров на массив).

### Что НЕ хранить в state'е

- Сами MD-файлы (они уже в `<docs_path>/system-analysis/`)
- Логи разговора (они в GigaCode)
- Учётки / токены / секреты (никогда)

---

## 1. Бизнес-намерение (важно!)

Код не отвечает на вопрос "зачем эта система существует". Без этого ответа отчёт
становится "техническим срезом", а не "системной аналитикой".

Спроси пользователя **одним коротким сообщением**:

> "Опиши в 2-3 предложениях, зачем этот сервис и какую бизнес-задачу он решает.
>  Если не уверен — можно сказать 'не знаю', и я попробую вывести из кода."

Запомни ответ — он пойдёт в README раздел "Бизнес-намерение". Если пользователь
говорит "не знаю" / "выведи сам" — после сканирования сделай гипотезу из имён
доменов, эндпоинтов, README и пометь её как `[гипотеза]`.

## 2. Скоуп

Спроси пользователя одним сообщением:

> "Что собираем?
>  1. Полный обзор (рекомендую) — все слои
>  2. Только API (REST + async)
>  3. Только данные (domain + DB)
>  4. Кастомный — перечисли, что нужно"

По умолчанию — полный. Если пользователь говорит "просто всё" или "давай" — иди в
полный.

Запомни выбор. На этапе 3 будешь вызывать только нужные субагенты.

---

## 2. Этап 1: structure-mapper (синхронно, всегда)

Этот субагент идёт первым. Его выход нужен другим — они получают список модулей.
**Запусти его явным вызовом тула `agent`** (не выполняй скан структуры сам) — блок ниже это
аргументы вызова `agent(subagent_type=..., description=..., prompt=...)`:

```
description: "Map project structure"
subagent_type: general-purpose

prompt:
Просканируй структуру Java/Spring проекта в текущей рабочей директории.

Шаги:
1. Определи систему сборки:
   - Gradle: есть build.gradle / build.gradle.kts и settings.gradle.
   - Maven: есть pom.xml.
2. Если settings.gradle содержит `include(...)` или pom.xml содержит <modules> —
   проект многомодульный. Иначе — одиночный (модуль = корень).
3. Для каждого модуля собери:
   - имя (из settings.gradle или <artifactId>),
   - путь относительно корня,
   - наличие src/main/java и src/test/java,
   - зависимости от ДРУГИХ модулей того же проекта (из build.gradle: `implementation project(':foo')`, или maven <dependency> на проектный artifactId).
4. Найди классы с @SpringBootApplication во всех модулях — это application entry points.
5. Прочитай build.gradle / pom.xml корня для общих зависимостей и версий Spring Boot.

Верни JSON:
{
  "build_system": "gradle" | "maven",
  "is_multi_module": true|false,
  "spring_boot_version": "3.2.1" | null,
  "java_version": "17" | null,
  "modules": [
    {
      "name": "proxy-service",
      "path": "proxy-service",
      "has_src_main": true,
      "has_src_test": true,
      "depends_on": ["springproxy"],
      "spring_boot_application": "com.example.proxy.ProxyApplication"
    }
  ]
}

Не читай исходники модулей — это сделают другие субагенты. Только структура.
```

---

## 2.5 Этап 1.5: детерминированный скан (ground truth) — ОБЯЗАТЕЛЬНО

Сразу после structure-mapper и **до** LLM-субагентов прогони детерминированный
сканер. За один проход по всем модулям он извлекает механические артефакты
(entities, endpoints, Kafka, clients, config, cross-cutting) и приписывает их к
модулям — без LLM, без compact-усечения, без лимитов токенов. Это источник истины,
против которого идёт самопроверка (§4.5).

```bash
python3 <project>/.gigacode/skills/system-analyst/scripts/scan_all.py \
    -o "<docs_path>/system-analysis/scan"
# несколько микросервис-репо: перечисли корни через пробел
```

> При `docs.mode=in-repo` можно **опустить `-o`** — скрипт сам резолвит канонический путь скана
> через `skill_paths` (из `ground/policy.json`; legacy `pipeline.json` тоже читается). При `docs.mode=separate-repo` `<docs_path>` обязан
> быть **абсолютным** путём спека-репо, иначе scan ляжет не туда.

На выходе — каталог `scan/`: `domain.json`, `api.json`, `async_consumers.json`,
`async_producers.json`, `integration.json`, `config.json`, `cross_cutting.json`,
`db.json`, `reuse.json`, `structure.json`, `summary.json`. У каждой категории — `total`,
`gate_total`, `counts_by_module`, полный `items[]`.

- **HARD** (точный счёт, проверяется гейтом): `domain` (@Entity), `api` (эндпойнты),
  `async_consumers` (@KafkaListener).
- **ADVISORY** (нечёткая семантика «что считать единицей» — гейт только предупреждает):
  integration, config, cross_cutting, db, async_producers, **reuse**.

> **Инвентарь и документация — разные вещи.** Машинный срез для гейтов пайплайна
> (`scan/*.json` + `grounding-excerpt.json`) живёт в `ground/inventory/`, снимается
> `ensure_inventory.py` и в git не едет — каталог самоигнорирующийся. Этот скилл делает другое:
> человекочитаемый обзор системы в `docs/system-analysis/` (MD + Mermaid), по запросу
> пользователя. Пайплайн его не требует и не обновляет.

> **`reuse.json` — каталог переиспользования** (для судьи качества `reuse-judge` и
> разработчика): `dependencies` (внешние библиотеки из build.gradle/pom — что доступно на
> classpath) + `project_utils` (внутрипроектные util/helper-классы с публичными сигнатурами).
> Строится за один детерминированный проход по всем модулям — фан-аут не нужен.
>
> **Опционально (большой/микросервисный проект): LLM-синтезатор `reuse-mapper`.** Для курации
> каталога (что именно даёт каждая зависимость — commons-lang3→StringUtils/ObjectUtils, guava→…;
> поиск дублей util-классов) добавь синтезатор-субагента, который читает срез `scan/reuse.json`
> своих модулей и пишет человекочитаемый `docs/system-analysis/reuse-catalog.md`. Фан-аут — по
> тому же правилу масштабирования, что и остальные синтезаторы (см. «Масштабирование»: >10
> модулей → волнами; несколько микросервис-репо → субагент на корень/группу). Малый проект —
> один проход без фан-аута, детерминированного `reuse.json` достаточно.

Сохрани шаг `01b-scan` в pipeline-state (output = `summary.json`).

> **Почему это главное:** раньше LLM-коллекторы грепали сами и из-за compact-режима +
> лимитов токенов находили лишь ~20% (14 из 55 entities, 21 из 93 endpoints — молча).
> Детерминированный скан даёт recall ≈ 100%; LLM остаётся для смысла, не для
> механического перечисления.

---

## 3. Этап 2: обогащение и синтез (LLM поверх scan-JSON)

> **Диспатч субагентов — ЯВНЫЙ вызов тула `agent`, не «сделай сам».** Каждый блок субагента ниже
> (и structure-mapper в §2) запускай вызовом тула, передавая его `prompt` как есть:
> ```
> agent(subagent_type="general-purpose", description="<имя маппера>",
>       prompt="<prompt блока + путь к корню, список модулей, относящийся срез scan-JSON>")
> ```
> Залп = несколько вызовов `agent(...)` в одном сообщении (см. «Масштабирование» — волнами на больших
> проектах). НЕ выполняй работу маппера inline в главном контексте — теряется изоляция и устойчивость.
> Каждый субагент возвращает JSON со своим `step_id` (его подхватывает хук `state-recorder`).

После скана LLM-субагенты больше **не грепают с нуля**. Для механических категорий
бери готовый полный список из scan-JSON и **обогащай** (описания, связи, назначение) —
**НИЧЕГО не выкидывай и не усекай**. Чисто механические таблицы (api/domain/async)
можно собрать прямо из scan-JSON вообще без субагента. Субагенты-синтезаторы
(use-cases, glossary, operations) получают **компактные excerpt'ы релевантных коллекторов**
(см. §0.5.4, `read.py --excerpt-of`), а **не** полный scan-JSON — это экономит токены и
не перегружает их контекст. Каждый субагент получает: путь к корню, список модулей, скоуп
и **относящийся к нему срез scan-JSON** (для механических обогатителей api/domain/async —
полный срез своей категории, без усечения).

### Масштабирование по размеру проекта

Количество субагентов в одном залпе зависит от размера:

| Модулей | Стратегия |
|---|---|
| ≤ 5 | Все 10 субагентов в одном сообщении — норм |
| 6-10 | Все 10 в одном сообщении, но усиль "будь лаконичен" в промптах |
| **> 10** | **Раздели на 2 волны**: волна 1 = коллекторы (api, async, domain, db, integration, config, cross-cutting); после её возврата — волна 2 = синтезаторы (use-case, glossary, operations) |

**Почему волны на больших проектах:** у каждого субагента свой лимит токенов
(независимый от главного агента). На проекте с 20+ модулями субагент может
прочитать 50+ файлов и упереться в лимит до возврата JSON. Залп из 10 на
большом проекте → обрывы у 30-50% субагентов.

Сначала прикинь размер по выходу structure-mapper. Многомодульный проект с
большим числом сервисов (≥10) и подмодулей (≥20) — обязательно волнами.

См. `references/subagents.md` для полных промптов каждого. Здесь — краткие описания.

### 3.1 api-mapper
Грепает `@RestController`, `@Controller`, `@RequestMapping`, `@GetMapping`, ...
Для каждого endpoint: HTTP метод, путь, request type, response type, security
аннотации, модуль. Пути резолвятся из String-констант (вкл. конкатенацию и кросс-файловые
константные классы). Эндпойнты из абстрактного базового контроллера приписываются
наследнику с его базовым путём. Возвращает JSON с массивом endpoints.

### 3.2 async-mapper
Грепает `@KafkaListener`, `KafkaTemplate.send`, `@SendTo`, `@StreamListener`, а также
функциональные биндинги spring-cloud-stream (`Consumer`/`Function`/`Supplier` @Bean при
наличии `org.springframework.cloud.stream`), `@RabbitListener`, `RabbitTemplate`.
Для каждого: topic/queue, message type, направление (producer/consumer), модуль.
Консьюмер с неразрешимым топиком всё равно считается (топик помечается `<unresolved>`).

### 3.3 domain-mapper
Грепает `@Entity`, `@Embeddable`, `@MappedSuperclass`. Для каждой entity: имя,
поля с типами, связи (`@OneToMany`/`@ManyToOne`/`@OneToOne`/`@ManyToMany`),
ключи, модуль.

### 3.4 db-mapper
Читает миграции Flyway (`src/main/resources/db/migration/V*.sql`) или Liquibase
(`db.changelog-master.xml/yaml` + дочерние). Восстанавливает финальную схему:
таблицы, колонки, типы, FK, индексы. Считает количество миграций.

### 3.5 integration-mapper
Грепает `@FeignClient`, `WebClient`, `RestTemplate`, `RestClient` (Spring 6.1+),
`OkHttpClient`, gRPC (`@GrpcClient`, сгенерированные `*Stub`), внешние SDK-клиенты
(если узнаваемы по импортам). Для каждого: target URL/имя сервиса (если есть в
аннотации или конфиге), методы.

### 3.6 config-mapper
Читает `application.yml`/`application-*.yml`/`application.properties` во всех
модулях. Возвращает: список профилей, ключевые свойства (datasource, kafka,
порт), feature flags (если есть). Diff между профилями по верхнеуровневым
ключам.

### 3.7 cross-cutting-mapper
Грепает `@Aspect`, `OncePerRequestFilter`, `HandlerInterceptor`, `@Scheduled`,
`@EventListener`, `ApplicationEventPublisher`. Для каждого: класс, метод,
краткая цель (из имени + 1-2 строки реализации).

### 3.8 use-case-mapper (синтезатор)
Анализирует связки `controller → service → repository/cache/external client`,
выбирает топ-5 типичных use case и для каждого собирает sequence-схему (кто кого
зовёт, в каком порядке). Возвращает JSON со списком use case и шагами вызовов.

### 3.9 glossary-mapper (синтезатор)
Выделяет доменные термины (классы entity/DTO/enum), группирует похожие, пытается
отличить их друг от друга по полям/использованию. Цель — глоссарий, чтобы
читатель понял "Artifact vs Document vs DynamicDocument — это одно или разное".

### 3.10 operations-mapper (синтезатор)
Читает деплой/опс-файлы: Dockerfile, compose.yaml, build.gradle plugins,
actuator-конфиг, env-переменные (из `${...}` плейсхолдеров), logback.xml,
скрипты. Возвращает: топология деплоя, список env-переменных, мониторинг-точки.

---

## 4. Этап 3: сборка MD-документов

Таблицы механических разделов (`api.md`, `domain.md`, `async.md`, `integrations.md`,
`config.md`, `cross-cutting.md`, `db.md`) строй **из scan-JSON** — это полные списки,
ничего не теряется. LLM добавляет нарратив, Mermaid-диаграммы и описания. Разделы
синтезаторов (`use-cases.md`, `glossary.md`, `operations.md`) — из их JSON. Пиши в
`<docs_path>/system-analysis/`:

```
<docs_path>/system-analysis/
├── README.md           # обзор + бизнес-намерение + ссылки + C4-Context Mermaid
├── structure.md        # модули + диаграмма зависимостей
├── api.md              # REST каталог + Mermaid sequence (если уместно)
├── async.md            # Kafka/RabbitMQ каталог + flowchart producers→consumers
├── domain.md           # JPA entities + Mermaid erDiagram
├── db.md               # DDL + Mermaid erDiagram (если миграций нет — заглушка)
├── integrations.md     # внешние клиенты + flowchart
├── config.md           # таблица свойств по профилям
├── cross-cutting.md    # фильтры/AOP/scheduled
├── use-cases.md        # топ-5 сценариев + Mermaid sequence-диаграммы
├── glossary.md         # доменные термины с различиями
└── operations.md       # Docker/compose, env vars, actuator, мониторинг
```

Если в скоупе только часть слоёв — генерируй только их. README всегда обновляется.

Шаблоны каждого файла — в `references/output-templates.md`. Главное:
- Заголовки `# / ##` строго по шаблону, чтобы потом скрипты могли парсить.
- Все диаграммы — Mermaid в ```mermaid блоках (GitHub их рендерит без плагинов).
- Таблицы с фиксированными колонками — для удобства diff'ов.

**Не перезаписывай существующие файлы без подтверждения.** Если папка
`system-analysis/` уже есть:
1. Скажи пользователю: "Папка `system-analysis/` уже существует. Перезаписать,
   обновить только изменённые секции, или сохранить в `system-analysis-<date>/`?"
2. По умолчанию — обновить (сравни с прошлой версией, замени только разделы с
   реальными изменениями).

---

## 4.5 Самопроверка полноты (ОБЯЗАТЕЛЬНО — gate)

После сборки MD прогони гейт — он сверяет записанное против scan-JSON:

```bash
python3 <project>/.gigacode/skills/system-analyst/scripts/verify_coverage.py \
    --scan "<docs_path>/system-analysis/scan" \
    --reported-counts '{"entities":<N в domain.md>,"endpoints":<N в api.md>,"async":<N consumer в async.md>}' \
    --code-root .
```

`--code-root .` включает независимый кросс-чек: грубый счёт `@Entity`/`@KafkaListener`/
`@*Mapping` по коду как нижняя граница против недосчёта **самого сканера** (основной gate
сверяет reported со scan и эту дыру не видит). Предупреждение `⚠ сканер недосчитал` —
повод разобраться/прогнать полный `system-analyst` заново, даже если HARD-категории
формально `pass`; шаг `99-verify` при этом не закрывай. (Тот же паттерн — в
`project-grounder` §grounding.)

- exit 0 / `pass` — полнота HARD-категорий подтверждена.
- exit 2 / `fail` — артефакты потеряны. Гейт печатает `missing N: <имена>` (например
  пропущенные entity). **НЕ закрывай шаг 99.** Недостающие HARD-артефакты добирай
  **механически из scan-JSON `items[]`** (они полные) на шаге сборки MD (§4) — это
  entity/endpoint/consumer, их источник scan, **не** синтезаторы; ре-ран
  use-cases/glossary/operations тут ничего не добавит. Прогони гейт снова, пока не `pass`.

Сохрани результат как шаг `99-verify` в pipeline-state. Так недосчёт перестаёт быть
молчаливым: оркестратор не пройдёт дальше с дырой в обзоре.

## 5. Уведомление пользователю

После записи:
1. Покажи путь к папке.
2. Сводка цифрами **с вердиктом самопроверки**:
   > "Просканировано 23 модуля. Полнота (self-check ✓): 55 entities, 93 REST endpoint,
   > 2 Kafka listener, 55 таблиц, 14 внешних клиентов."
3. Спроси:
   > "Коммитить в репо спеки (ветка `chore/system-analysis-<date>`)?
   > Или оставить локально?"
4. Если "коммитить" — создай ветку, коммит, push, опционально PR (по аналогии со
   спецадаптером в minor-defect-fix).

---

## 5.1 Требования-мастер (specs/) — co-located скрипты

Кроме системного обзора (`system-analysis/`), этот скилл co-located несёт скрипты
**требований-мастера** (`specs/<cap>/spec.md`). Их зовёт **пользователь по запросу** через
команды `/forge-spec` и `/forge-merge`, а не пайплайн: фаза `06-document` мастер не пишет, она
лишь показывает расхождение (`spec_cli.py status`).

- `scripts/spec_cli.py` — пользовательский вход: `status` (что в мастере + какие дельты не слиты
  или разошлись), `diff <slug>` (план операций без записи), `merge <slug>|--all` (слияние),
  `edit --capability <сервис> --before <цитата> --after <замена>` (правка авторского текста на месте),
  `remove <ID> --reason` (снять требование), `check`, `migrate` (плоский легаси-мастер → ID),
  `research` (форма спеки проекта). Весь разбор аргументов здесь, слэш-команда — тонкая обёртка.
- `scripts/spec_grammar.py` — ФОРМА мастера одним модулем: вид и уровень заголовка требования,
  схема ID, стиль сценариев, якоря разделов, провенанс. Профиль собирается слоями
  `policy.json (spec.grammar.*) → детект → форже-родной дефолт`; форма, которая профилем не
  выражается, — отказ (`unsupported`), а не запись форже-блоками в чужой документ. До этого
  модуля форма жила тремя копиями (движок, гейт, резолвер путей) и проект со своей спекой не
  разбирался вовсе.
- `scripts/spec_map.py` — КАРТА мастера (`ground/spec-map.json`): какие сервисы, где чей файл,
  какой формы, какие модули кода к ним относятся. Строится `research`, подтверждается человеком
  (`research --confirm`). По подтверждённой карте merge сам выбирает спеку сервиса для дельты, а
  без карты в неоднозначный мастер не пишет (exit 3 `no-map`).
- `scripts/analyze_spec.py` — ресерч формы: детерминированный детект мастера (частоты
  заголовков, вложенность разделов, стиль сценариев) → `ground/inventory/spec-conventions.json`
  с уверенностью, эталонами и готовыми командами `config.py set` (кроме пути мастера — путь
  держит карта). Идемпотентен по отпечатку
  мастера (`--if-missing`); exit 2 = форма не распознана, нужен субагент-ресерчер
  (`--apply-research <json>`).
- `scripts/merge_delta_to_master.py` — движок под `spec_cli`: разбор мастера и дельты, план
  операций (`add` / `modify` / `same`), применение, снятие требования. Единица мастера —
  `### <PREFIX>-NNNN: <название>` с утверждением и вложенными сценариями; тождество держит ID,
  поэтому переименование не рвёт связь. Пишет только в рабочее дерево клона мастер-репо,
  **коммит/push — на пользователе** (forge-no-delivery).
- `scripts/check_master_spec.py` — валидатор состава мастер-спеки (та же политика `sdd.security_gate`)
  плюс пол сценариев (`spec.scenario_floor`: у каждого требования ≥1 Given-When-Then);
  вшит в spec-judge (`run_judge spec`) и доступен как `/forge-spec check`. СОСТАВ разделов —
  ручка `spec.profile` (`forge` | `detected` | `minimal`): на чужом мастере разделы форже-шаблона
  не требуются, иначе гейт валится за структуру, которой у проекта никогда не было.
- `references/master-spec-template.md` — обязательный состав мастер-спеки.
- `scripts/check_adr.py` + `references/adr-template.md` — ADR (Architecture Decision Records,
  «почему так решили»: rationale+статус). ADR-файлы живут в `<master_base>/adr/`, автор — фаза
  02-design (tech-design), гейт — `check_adr` вшит в design-judge (`run_judge design`) при
  `adr.enabled`. Триггер/энфорс новых межмодульных связок — `check_architecture` на 05-verify при
  `adr.enforce_couplings` (запись `allowed_new` ссылается на accepted ADR). ADR из кода НЕ
  выводится (grounding — факты, ADR — обоснование).

Расположение мастера (in-repo или отдельный/удалённый репо) резолвится через `docs.master.*`
(см. `config.md`). Инвентарь пайплайна за `docs.master.*` НЕ следует — он всегда в
`ground/inventory/`.

---

## Когда чего НЕ делать

- Не подключайся к БД (даже если в config есть JDBC URL — это другая версия скилла).
- Не правь исходники проекта — только READ.
- Не генерируй sequence-диаграммы для всех endpoints — только если пользователь явно
  попросит топ-3-5. Это шумно и часто бесполезно.
- Не пытайся анализировать бизнес-логику сервисов — это не системная аналитика,
  это другая задача (потенциально defect-analyzer или manual review).
- Не запрашивай документацию у пользователя — скилл рисует то, что видит в коде.
  Если документация отличается — это сигнал для пользователя, не для скилла.

---

## Связь с другими скиллами

- `minor-defect-fix` — общий конфиг (`docs_path`). При фиксе бага в новом для
  пользователя сервисе полезно сначала запустить system-analyst для контекста.
- `defect-analyzer` — может ссылаться на разделы `system-analysis/api.md` и
  `domain.md`, если пользователь явно дал ссылки.

---

## Ссылки

- `scripts/scan_all.py` — детерминированный скан (ground truth), пишет `scan/*.json`.
- `scripts/verify_coverage.py` — gate самопроверки полноты (reported vs ground truth).
- `references/subagents.md` — промпты субагентов-обогатителей и синтезаторов этапа 2.
- `references/output-templates.md` — шаблоны MD-файлов с Mermaid-блоками.
