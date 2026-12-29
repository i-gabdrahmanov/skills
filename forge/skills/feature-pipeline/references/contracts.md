# Контракты судей (Judges)

> **Статус:** Утверждено
> **Дата:** 2026-06-07
> **PDLC:** v3.5

## 1. Назначение

Судьи — субагенты-верификаторы, которые проверяют качество артефактов фазы feature-pipeline
**до** того, как шаг закрывается в pipeline-state. Каждый судья отвечает за свою фазу,
возвращает JSON-вердикт. Если `passed: false` — главный агент **блокирует** переход
к следующей фазе.

Судьи решают проблему «слепого прогона» — когда пайплайн помечает шаги как completed,
но качество артефактов не проверено (реальные дефекты KIDPPRB-8639: stubs, мёртвый код,
отсутствие тестов, eval'ы не прогонялись).

## 2. Архитектура

```
┌────────────────────────────────────────────────────────────┐
│                    Главный агент                           │
│  после каждой фазы: запускает судью → проверяет вердикт   │
└──────┬────────────────────────────────────────┬───────────┘
       │ agent() call                            │ run_judge.py --recheck
       ▼                                         ▼
┌──────────────┐                        ┌──────────────────┐
│  LLM-судья   │  ─── JSON-вердикт ──▶  │ Детерминированная │
│  (субагент)  │                        │ проверка (exit 0) │
└──────────────┘                        └──────────────────┘
```

**Два уровня проверки:**
1. **LLM-судья (субагент)** — читает код/документы/контекст, выносит качественную оценку.
   Возвращает JSON с checks, blocking_issues, warnings.
2. **Детерминированная проверка (`run_judge.py --recheck`)** — верифицирует, что вердикт
   LLM-судьи существует и `passed: true`. Exit 0 = PASS, exit 1 = FAIL.

## 3. Состав судей

| # | Судья | Фаза | Что проверяет | Блокирует |
|---|-------|------|---------------|-----------|
| 0 | brd-judge | 0 (после BRD) | БТ на языке бизнеса, не спека с кодом? Нет код-токенов? | Шаг `00-brd` |
| 1 | eval-judge | 2.5 (после eval-plan) | Eval'ы покрывают acceptance? Пороги адекватны? Нет дубликатов? | Шаг `02-eval-plan` |
| 2 | red-judge | 3 — RED (после тестов) | Тесты специфицируют acceptance? Нет assertTrue? Есть негативные сценарии? | Шаг `04-test-<taskId>` |
| 3 | build-judge | 3 — GREEN (после кода) | Нет stubs? Нет мёртвого кода? Код = tech-design? | Шаг `04-build-<taskId>` |
| 3b | reuse-judge | 3 — GREEN (после build-judge) | Нет велосипедов? Не дублирует доступные библиотеки/util? | Шаг `04-build-<taskId>` |
| 4 | spec-judge | 5 (после Document) | Docs полны? Ground актуален? Нет мусора? | Шаг `06-spec` |

## 4. Формат вердикта

```json
{
  "$schema": "feature-pipeline/judge-verdict@1",
  "judge": "build-judge",
  "feature_slug": "kidpprb-8639",
  "evaluated_at": "2026-06-07T12:00:00Z",
  "verdict": "PASS" | "WARN" | "FAIL",
  "passed": true | false,
  "checks": [
    {
      "name": "No stubs in production code",
      "status": "PASS",
      "detail": "0 stub methods found",
      "severity": "error"
    }
  ],
  "blocking_issues": [
    "EmptyTaskCloserScheduler not deleted as per tech-design §3"
  ],
  "warnings": [
    "Scheduler calls stub methods — will throw at runtime"
  ],
  "summary": "4/5 checks passed. 1 blocking issue."
}
```

- `FAIL` + `passed: false` → **блокировка**: шаг не закрывается
- `WARN` + `passed: true` → предупреждения, не блокирует
- `PASS` + `passed: true` → всё ок, шаг можно закрывать

## 5. Хранение вердиктов

```
ground/statements/feature-pipeline/<slug>/
├── manifest.json        # состояние шагов
├── events.jsonl         # ЖУРНАЛ EVIDENCE: вердикты судей, origin, гейты, overrides
├── <step-id>.json       # содержательные выходы субагентов
└── journal/files.jsonl  # изменённые файлы (для отката)
ground/approvals.jsonl   # согласия человека (проектные, не пофичные)
```

Вердикты судей — строки журнала вида
`{"kind":"judge","judge":"brd-judge","produced_by":"run_judge","passed":true,…}`.
Отдельных файлов `judges/<name>.json` больше нет: факт-на-файл давал ~30 файлов на прогон,
а провенанс проверялся неровно. Пишет строки `run_judge.py`, читает свёртка
(`hooks/forge_events.py`); запись без ожидаемого `produced_by` не засчитывается.
Прогоны, начатые до миграции, дочитываются со старой раскладки автоматически.

## 6. Порядок интеграции в пайплайн

Подробные инструкции по вызову каждого судьи — в SKILL.md feature-pipeline.
Кратко:

0. **brd-judge**: после создания `brd.md`, перед Гейтом 1 (закрытием `00-brd`).
   Гибрид: детерминированный `run_judge.py brd` (код-токены) + LLM-субагент (стиль БТ vs спека).
1. **eval-judge**: после `build_evals_from_design.py`, перед закрытием `02-eval-plan`
2. **red-judge** проверяет тесты после подготовки сигнатур (§4.2), включая перегрузки в существующих интерфейсах, до закрытия `04-test-<taskId>`
3. **build-judge**: после реализации + зелёных тестов, перед закрытием `04-build-<taskId>`
3b. **reuse-judge**: после build-judge (PASS), перед закрытием `04-build-<taskId>` —
    гибрид: `run_judge.py reuse` (regex велосипедов по git diff) + LLM по каталогу `scan/reuse.json`
4. **spec-judge**: после спецадаптера, перед закрытием `06-spec` —
   это финальный судья пайплайна (доставку делает пользователь сам)

## 7. Критерии FAIL по каждому судье

### 7.0 brd-judge
- В тексте БТ есть код-токен: имя класса/сущности/поля/таблицы, метод/сигнатура, SQL/JPQL,
  пакет, фрагмент кода, имя метрики, название топика/очереди, тип исключения
- Есть fenced-блок кода (```)
- Требование описывает реализацию (последовательность вызовов), а не бизнес-эффект/правило
- Внутренние имена модулей/сервисов поданы как дизайн, а не как внешняя система по имени
- Документ БТ (brd.md / <slug>-brd.md) не найден

### 7.1 eval-judge
- Хотя бы одна задача без compile eval'а
- Хотя бы один acceptance criteria не покрыт eval'ом
- coverage_threshold < 0.5 или test_pass_threshold < 0.8
- Eval'ы ссылаются на несуществующий task_id

### 7.2 red-judge
- Тест не компилируется или Mockito не может создать тестируемый объект через `@InjectMocks`
- Хотя бы одна задача без тестов
- Есть тест с assertTrue(true) или без assert'ов
- Acceptance criteria не покрыт ни одним тестом
- Все тесты — только happy path (нет негативных)
- Использован @SpringBootTest без уважительной причины

### 7.3 build-judge
- Stubs в production-коде (UnsupportedOperationException)
- Не удалён класс, который tech-design предписывает удалить
- Coverage ниже порога для любого изменённого файла
- @Transactional + Kafka без afterCommit (если это проблема)
- Код не компилируется
- Новые checkstyle-нарушения

### 7.3b reuse-judge
- Новый код вручную дублирует доступную библиотечную утилиту (библиотека есть в
  `scan/reuse.json.dependencies`): ручная проверка коллекции/строки на null/пустоту,
  ручной null-default/null-check вместо `CollectionUtils`/`StringUtils`/`Objects`/`Optional`
- Новый util/helper-класс дублирует существующий `project_util` из каталога
- (WARN, не блок) stdlib-замена по эвристике; похожий util с другой сигнатурой

### 7.4 spec-judge
- brd.md, tech-design.md или task-plan.json отсутствуют
- manifest.json в ground отсутствует
- инвентарь (ground/inventory/grounding-excerpt.json) отсутствует или пуст