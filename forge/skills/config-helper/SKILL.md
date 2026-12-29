---
name: config-helper
description: >
  Скилл-сопроводитель для настройки параметров forge: покрытие тестами, режим автономии и
  порог авто-аппрува (R0–R5), фиче-флаги (TDD, eval-driven, security-review), расположение
  доков (in-repo/separate-repo), Jira, инструмент миграций, фазы пайплайна и
  политику рисков. Пользователь говорит словами («подними покрытие до 90%», «выключи TDD»,
  «разреши авто-аппрув до R2», «куда класть доки», «включи security review», «настрой Jira»),
  а скилл находит нужный параметр и МЕНЯЕТ ЕГО ТОЛЬКО СКРИПТОМ — с валидацией, бэкапом и
  атомарной записью, никогда не правя JSON руками. Используй этот скилл всегда, когда нужно
  посмотреть или изменить любой параметр конвейера: «настрой параметр», «поменяй конфиг»,
  «измени настройку», «что сейчас стоит в настройках», «включи/выключи <гейт>», «поставь
  порог», «настрой пайплайн под проект».
---

# config-helper — безопасная настройка параметров forge

Скилл переводит запрос пользователя в вызов `config.py` для настройки проекта,
гейтов, политики рисков или конкретной фичи. Оператор может открыть те же группы
настроек в браузере через `/forge-config` в сессии GigaCode из корня бэк-репо.
Во всех поставках доступна также терминальная команда `forge-config`.

## ⚠️ Железное правило

**Ты (модель) НИКОГДА не редактируешь `ground/policy.json` (legacy: `pipeline.json`), `feature-gates.json` или
`risk-policy.json` через Edit/Write.** Для изменения используй `config.py`. Он проверяет
значение по реестру, делает бэкап и пишет атомарно.

## Что где живёт

| Логический файл | Путь | Что внутри |
|---|---|---|
| `pipeline` | `ground/policy.json` (v2; legacy-имя `pipeline.json` всё ещё читается через dual-read для обратной совместимости, но deprecated — будет удалено в v3.0) | quality, project, sdd, autonomy, docs, master, spec, adr, conventions, jira, harness, phases_override |
| `gates` | `ground/feature-gates.json` | bool-фиче-флаги рантайма (tdd_enforced, eval_driven_dev, security_review, …) |
| `risk` 🔒 | `<extension>/hooks/risk-policy.json` (в исходниках Forge — `hooks/risk-policy.json`) | autonomy_auto_max, default_level, destructive_blacklist, agent_caps (advanced, чувствительно) |
| `manifest` | `ground/statements/<skill>/<feature>/manifest.json` | `inputs.*`, `decisions.*` конкретной фичи |

Здесь `<extension>` означает каталог установленной поставки в `.gigacode/extensions/`.
Допустимые параметры `set` описаны в `references/params-registry.json`. Операции с
фазами и списками политики рисков доступны в подкомандах `phase` и `risk`.

## Алгоритм работы

1. **Найди параметр.** Запусти `list` и сопоставь запрос пользователя с `id` по полям
   `title` / `description` / `aliases`. Команды (полные пути — рантайм режет `$()`):
   ```bash
   python3 <extension>/skills/config-helper/scripts/config.py --project <project> list
   python3 <extension>/skills/config-helper/scripts/config.py --project <project> list --category quality --json
   ```
   `--project` можно опустить — скрипт сам возьмёт git toplevel / cwd.

2. **Покажи «было → станет».** Перед записью получи текущее значение и озвучь пользователю,
   что меняется:
   ```bash
   python3 .../config.py get quality.coverage_threshold
   ```

3. **Подтверждение.** Для `sensitive`-параметров (помечены 🔒: risk-policy, decisions.auto_max_risk),
   для правок `risk` и для изменения `phase` — **спроси явное подтверждение пользователя**, прежде
   чем писать. Для обычных параметров достаточно показать «было → станет».

4. **Примени.** Сначала можно прогнать `--dry-run`, затем записать:
   ```bash
   python3 .../config.py set quality.coverage_threshold 0.9 --dry-run
   python3 .../config.py set quality.coverage_threshold 0.9
   ```
   Для sensitive добавляй `--confirm` (только после согласия пользователя):
   ```bash
   python3 .../config.py set risk.autonomy_auto_max R2 --confirm
   ```

5. **Если запрос неоднозначен** (несколько кандидатов-параметров) — уточни у пользователя,
   какой именно. Не угадывай.

## Подкоманды config.py

| Команда | Назначение |
|---|---|
| `list [--category C] [--file pipeline\|policy\|gates\|risk\|manifest] [--json]` | каталог: id, текущее значение, источник (file/default), диапазон/enum, 🔒 |
| `get <id>` | текущее значение + default + источник |
| `set <id> <value> [--dry-run] [--confirm] [--skill S --feature F]` | валидирует, бэкапит, пишет атомарно; печатает было→стало |
| `phase <enable\|disable\|add> <phase-id> [--enabled-by EXPR] [--skill S] [--gates G...] [--desc D] [--after ID]` | мержит фазу в `phases_override`; для `add` `--after` задаёт позицию новой фазы (без него — в конец) |
| `risk <list-add\|list-remove> <key> <pattern> --confirm` | правка списков risk-policy (destructive_blacklist и др.); `list-remove` — **R4**: маркер `policy-downgrade-risk.<key>` |
| `risk cap-set <agent-regex> <R-level> --confirm` | separation-of-duties: кап риска по типу агента — **R4**: маркер `policy-downgrade-risk.agent_caps` |
| `validate [--strict] [--json]` | проверка конфига на ЧТЕНИЕ: типы/диапазоны/enum + кросс-проверки |

Exit-коды: `0` ок · `1` валидация/блок (sensitive без `--confirm`; `validate` нашёл ошибку) ·
`2` ошибка аргументов либо R4 без approval-маркера · `3` файл/параметр не найден.
`--confirm` — подтверждение намерения, а не согласие человека: ослабление политики
(`risk list-remove`, `cap-set`, `phase disable` обязательной фазы) требует маркера
`python3 <extension>/skills/pipeline-state/scripts/record_approval.py --key <ключ> --approved-by user --reason "<почему>" --evidence "<дословная фраза пользователя>"`,
одноразового.

### validate — конфиг проверяется на чтение, а не только на запись

`set` валидирует одно значение при записи. Но скиллы читают `ground/policy.json` (с dual-read fallback на legacy `pipeline.json` для обратной совместимости) с
фолбэком `{}`, и опечатка вроде `coverage_threshold: "0.8"` (строкой вместо числа) утекает
вглубь незамеченной. `validate` закрывает это: переиспользует тот же `params-registry.json` и
проверяет **уже лежащие в файле** значения:

- **типы/диапазоны/enum** известных параметров — ловит именно рассинхрон типа (строка там, где
  ждём число; значение вне диапазона; не из enum). Незаданные параметры берут валидный default —
  их не трогаем.
- **кросс-проверка JaCoCo**: если coverage-гейт активен (`quality.eval_enabled` + `coverage_threshold>0`),
  а `quality.jacoco_configured=false` — предупреждение: coverage в `--strict` будет FAIL без отчёта.

По умолчанию ошибки типов валят (`exit 1`), предупреждения только печатаются (`exit 0`).
`--strict` делает предупреждения тоже блокирующими — для использования как preflight-гейт.

```bash
python3 .../config.py validate            # дружелюбный вывод
python3 .../config.py validate --json     # для автоматики
python3 .../config.py validate --strict   # preflight: варнинги = ошибки
```

## Поведение при отсутствии файла

- `feature-gates.json` нет → `set` создаёт его со всеми дефолтами и применяет изменение.
- `ground/policy.json` нет, в том числе когда есть только legacy `pipeline.json` → `set` просит сначала запустить `init_pipeline_config.py` (exit 3).
- Идёт прогон → `set` project-wide ключа всё равно пройдёт (exit 0), но предупредит: прогон
  зафиксировал политику снимком на `init.py` и правку не увидит. Настройка применится со
  следующего прогона; применить к текущему — `repin`.
- `risk-policy.json` нет → не создаётся автоматически (exit 3).

> ## 🔒 Переключатели enforcement — R4
>
> **Протокол согласия не проходит — команда человеку.** Отказ R4 несёт поле `human` —
> ту же команду через `hooks/human_override.py`, готовую к вставке. Покажи её пользователю
> отдельным блоком, дословно, ничего не дописывая (что
> меняется и почему) и попроси выполнить в СВОЁМ терминале; сам её не запускай —
> хук режет, а скрипт без человека за клавиатурой не работает. Дождись его результата.
>
> `config.py set` по параметрам из `risk-policy.json:quality_downgrade.params` требует
> approval-маркера `policy-downgrade-<параметр>` с **цитатой пользователя**
> (`record_approval.py … --evidence "<его дословная фраза>"`, сверяется с транскриптом).
> Это пороги, которыми харнес меряет собственную работу: `quality.tdd`,
> `quality.eval_enabled`, `coverage_threshold`, `eval_threshold`, `max_judge_iterations`,
> `max_step_reopens`, `*_check`, `module_dep_policy`, `coverage_exclude_globs`,
> `no_test_layers`, `sdd.security_gate`, `autonomy.mode` и весь `security.*`.
>
> Почему так. Прямая запись в `ground/policy.json` и раньше резалась `state-write-guard`,
> а этот скрипт не гейтился ничем — enforcement снимался штатной командой, причём НА ВЕСЬ
> ПРОЕКТ: `policy.json` переживает прогон и действует на соседние. Снимок политики не
> спасал — он фиксируется на `init.py`, а окно ДО него было открыто.
>
> **ФАКТЫ о проекте в том же namespace гейт НЕ трогает** — `build_command`, `test_command`,
> `coverage_report`, `jacoco_configured`, `test_layer`, `compile_test_command`. Их
> настройка это и есть работа config-helper, спрашивать на них разрешение незачем.
>
> Чтение (`get`, `list`, `validate`) и `--dry-run` не гейтятся никогда.

## Примеры маппинга запроса → команды

| Пользователь сказал | Команда |
|---|---|
| «подними покрытие до 90%» 🔒 | `set quality.coverage_threshold 0.9` — **R4** (переключатель enforcement, см. рамку ниже) |
| «выключи TDD» 🔒 | `set quality.tdd false` — **R4**. Убирает RED-шаги `04-test-*` и блок tdd-guard; фазу Build НЕ гасит — код пишется всё равно; `tdd_enforced` — мёртвый gates-флаг, ничем не читается |
| «какая у нас команда сборки» | `set quality.build_command './gradlew build'` — это ФАКТ о проекте, не гейт: свободно |
| «применить настройку к идущему прогону» 🔒 | `repin --skill <S> --feature <F>` — **R4**: сначала `repin --dry-run` (покажи пользователю расхождение), затем после явного «да» `record_approval.py --key policy-repin-<feature> --approved-by user --reason "<почему>" --evidence "<его дословная фраза>"`, и только потом `repin`. Маркер одноразовый |
| «включи security review» | `set security_review true` |
| «разреши авто-аппрув до R2» 🔒 | `python3 <extension>/skills/feature-pipeline/scripts/set_criticality.py --criticality low --skill <skill> --feature <feature>` (фича-уровень; порог R2) — для project-wide уровня: `set risk.autonomy_auto_max R2 --confirm` |
| «доки клади в отдельный репо /abs/spec» | `set docs.mode separate-repo` + `set docs.repo_path /abs/spec` |
| «настрой Jira, ключ NPF» | `set jira.enabled true` + `set jira.project_key NPF` |
| «отключи фазу tdd в пайплайне» 🔒 | `phase disable 04-tdd` — **R4** (обязательная фаза): после явного «да» `record_approval.py --key policy-downgrade-phase.04-tdd --approved-by user --reason "<почему>" --evidence "<его фраза>"`, затем команда. Опциональные (`03-jira`, `02-eval-plan`) выключаются свободно |
| «запрети команду DROP SCHEMA» 🔒 | `risk list-add destructive_blacklist "DROP SCHEMA" --confirm` |
| «проверь, нет ли ошибок в конфиге» | `validate` |
| «JaCoCo подключён?» / «почему coverage падает» | `validate` (покажет кросс-проверку JaCoCo) |

## Тесты

`python3 scripts/test_config.py` — позитивные и негативные кейсы (валидация fail-closed,
бэкап, gates-скелет, phase-override, risk-мутации) на временном проекте.
