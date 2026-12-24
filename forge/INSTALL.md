# Установка Forge в проект

Forge ставится в проект **extension'ом GigaCode** в одной из трёх поставок.

| Поставка | Куда | Что внутри | Команда |
|---|---|---|---|
| **forge** | бэк-репо (Java/Spring) | весь конвейер: спека → дизайн → TDD, `/forge`, `/forge-fix`, `/forge-tech`, `/forge-spec`, `/forge-merge`, `/forge-archive`; MCP `forge-master` | `bash install.sh forge <repo>` |
| **forge-ui** | фронт-репо | фронт-часть стори: макет → UI-код → проверка против макета, `/forge`; MCP `forge-ui` (движок `forge-ui_*`) | `bash install.sh forge-ui <repo>` |
| **spec-graph** | репо спецификации | граф Markdown-спецификации для Obsidian, `/forge-graph`, MCP `spec-graph` | `bash install.sh spec-graph <repo>` |

Одна поставка на репо: хуки control-plane у них общие, и две поставки в одном репо выполняли бы
каждый хук дважды. `install.sh` на второй отказывает и подсказывает, как снять первую.

Боевой рантайм — **GigaCode** (бинарь `gigacode`, базовый каталог `~/.gigacode`). На дев-машине то же
самое проверяется стоковым `qwen` (`~/.qwen`, `FORGE_RUNTIME=qwen`).

## Как это устроено

```
<repo>/.gigacode/extensions/<поставка>/   ← каталог поставки внутри проекта
    gigacode-extension.json  qwen-extension.json   манифест: имя, версия, MCP-серверы поставки
    hooks/  hooks/hooks.json                        control-plane и его подключение
    skills/<скилл>/…  commands/*.md                 скиллы и слэш-команды поставки
    bin/forge-config                               браузерный конфигуратор
    deploy-local.sh  .forge-profile  .forge-deployed
~/.gigacode/extensions/<поставка>-<repo>-<хеш>/        ← только ССЫЛКА на каталог выше (gigacode extensions link)
```

- **Файлы — в проекте.** GigaCode режет shell к скриптам вне каталога проекта, а гейты forge зовут
  свои скрипты шеллом. Поэтому extension в `~/.gigacode/extensions/` (как в августе) не работал.
- **В рантайме — ссылка.** Рантайм грузит extensions только из `~/.gigacode/extensions` (загрузка из
  каталога проекта в его коде есть, но не вызывается). `gigacode extensions link <каталог>` кладёт туда
  запись `{type: link, source: <каталог>}`, и рантайм читает манифест, хуки, скиллы и команды по пути
  источника.
- **Имя уникально на поставку и проект**. Формат `<поставка>-<каталог>-<хеш пути>`. Реестр ссылок общий на пользователя,
  а два extension'а с одним именем рантайм не ставит («already installed»).
- **У каждого проекта свой Forge.** Установщик задаёт для своего расширения выключение по умолчанию
  под `$HOME` (`disable --scope user`) и включает его в корне проекта (`enable --scope workspace`).
  С 0.7.1 он не отключает другие расширения и не запускает команды в соседних проектах.
- **Хук молчит вне своего проекта.** Каждый хук идёт через `hooks/_run_hook.py`. Если рабочий каталог
  сессии не внутри проекта extension'а, хук выходит с 0, ничего не делая. Это страховка на случай,
  если правила включения не сработали (см. «Ограничения»).
- **Пути — абсолютные.** Интерпретатор и пути к хукам и MCP-серверам зашиты в манифест и `hooks.json`
  при установке. Проект переехал — `bash .gigacode/extensions/<forge|forge-ui|spec-graph>/deploy-local.sh`.

## 0. Требования

- Python **3.9+** с рабочим `expat` (модуль `xml.etree`). Установщик не берёт «первый python из PATH»
  вслепую: он пробует кандидатов (`python3`, `python`, `py -3`, затем `python3.13…3.9`) и зашивает
  первый ЗДОРОВЫЙ в команду КАЖДОГО хука. Хук, падающий на импорте, отдаёт `exit 1`, и рантайм читает
  это как «возражений нет». Кривой python здесь = молча снятый enforcement.
- `gigacode` с поддержкой extensions в `PATH` (`gigacode extensions --help`: есть `link`, `enable`,
  `disable`, `uninstall`). Нет CLI — установщик соберёт extension и напечатает три команды подключения.
- gigacode запускается в корне проекта (или внутри него). В 26.9 — без флагов: `--experimental-hooks`
  и `-y` убраны, с ними сессия не стартует.

## 1. Установка

```bash
bash install.sh forge      /path/to/back-repo                # бэк-репо
bash install.sh forge-ui   /path/to/front-repo               # фронт-репо
bash install.sh spec-graph /path/to/spec-repo                # репо спеки: граф спецификации для Obsidian
bash install.sh forge      /path/to/back-repo --with-graph   # спека лежит в репо кода: forge + граф спеки
```

Что делает `install.sh`:
1. **Снимает старую раскладку** (forge ≤ 0.5: код в `.gigacode/{skills,hooks,commands}`, хуки и MCP —
   в `.gigacode/settings.json`). Без этого старые хуки задвоятся с хуками extension'а, а проектные
   скиллы перекроют скиллы extension'а (рантайм резолвит project > extension). Снимается только
   форж-своё: по исходнику, реестру прошлой установки (`.forge-deployed`) и `tombstones.txt`.
   Самописные скиллы, хуки и команды оператора остаются. `settings.json` бэкапится, чужие хуки и MCP
   в нём остаются.
2. **Собирает поставку по профилю** (`back`, `ui` или `graph` из `profiles/`) во временный
   каталог и подменяет им прежний **целиком**. Снятое из репо в проекте не остаётся.
   Локальный `minor-defect-fix/config.json` переживает обновление.
3. **Манифест и `hooks/hooks.json`** (`hooks/forge_extension.py build`). Тексты брифов называют пути
   поставки: `.gigacode/skills/…` → `.gigacode/extensions/<поставка>/skills/…`.
4. **`.gitignore`** — блок между маркерами:

   ```gitignore
   # >>> forge: рабочие данные пайплайна >>>
   ground/*
   !ground/policy.json
   .gigacode/
   # <<< forge <<<
   ```

   Рабочие данные прогонов (манифесты, evidence, вердикты судей, журналы, архив) — производное,
   в истории это шум и конфликт на каждый merge. `ground/policy.json` оставлен под версионированием —
   это конфигурация проекта. `.gigacode/` — установленный forge: манифест и `hooks.json` в нём держат
   абсолютные пути этой машины, у коллеги они зовут несуществующие файлы. Свои скиллы оператор
   версионирует точечно: `git add -f .gigacode/skills/<своё>`. Блок идемпотентен, строки оператора
   не трогаются, вне git-репо шаг пропускается.

   > Если `ground/` уже попал в историю, `.gitignore` его не уберёт. Снять с учёта, сохранив на диске:
   > `git rm -r --cached ground && git add ground/policy.json`.
5. **Проверяет поставку через preflight.** Установка продолжается при кодах 0 и 2. Код 2
   означает, что нужно инициализировать проект. Другие коды прерывают установку.
6. **Ссылка в рантайме** и включение только для этого workspace (`forge_extension.py link`).
   `--no-link` — пропустить (CI, ручная установка). `--runtime qwen` или `FORGE_RUNTIME=qwen` — дев-машина.

При ошибке сборки, проверки или подключения обновление возвращает прежний каталог extension и ненулевой код. Изменения настроек workspace, уже выполненные внешним CLI, могут потребовать повторного подключения.

После установки **перезапусти сессию gigacode** в проекте: рантайм читает extensions на старте.

### Несколько проектов одновременно

В двух терминалах можно работать параллельно. Например, откройте GigaCode в `~/work/npf`
и в `~/work/pprb-kid`. В каждой сессии проверьте `/extensions list`. В списке могут быть обе
поставки. Галочка показывает, какая из них активна здесь. В каждом проекте должна быть своя
команда `/forge`. Для нового репозитория запустите установку с его путём. У копии из соседнего
репозитория абсолютные пути MCP и хуков ведут к исходному проекту.

Если версия 0.7.0 выключила нужное расширение в папке, перейдите в неё и включите его локально.
Подставьте имя из `gigacode extensions list`. Например, для расширения графа в проекте спецификаций

```bash
cd ~/work/pprb-kid-spec
gigacode extensions list
gigacode extensions enable --scope workspace spec-graph-pprb-kid-spec-76cc40
```

Перезапустите сессию в этой папке. Обновление сохраняет прежние настройки других расширений,
включая явные отключения. Если две активные поставки предоставляют одну команду `/forge` или
`/forge-graph`, выберите лишнюю в текущей папке. Установщик покажет команду
`gigacode extensions disable --scope workspace <имя>`. Выполните её из корня этой папки и повторите
установку. Настройки остальных папок сохранятся. Для графа в одном репозитории с бэкендом
используйте `install.sh forge <путь> --with-graph`.

### Диагностика подключения

При ошибке CLI в выводе есть путь к программе, рабочий каталог, команда, код выхода или таймаут
и до 1600 последних символов каждого потока вывода. Перед пересылкой проверьте лог на секреты.
Ошибка собственной ссылки, `disable --scope user` или `enable --scope workspace` останавливает
установку. Сбой чтения `extensions list`, неизвестный формат ответа и недоступная ссылка другого
проекта дают предупреждение. В этом случае проверьте активные расширения вручную.
Если `extensions list` явно показывает выключенную текущую поставку или конфликт команд, установка
останавливается. Откат восстанавливает прежние файлы расширения. Изменения CLI могут сохраниться.

### Фронт-репо: forge-ui

Из скиллов едут `forgeui` (ветка фронт-части), `pipeline-state`, `config-helper` и скрипты
`feature-pipeline` без её SKILL.md (их зовут хуки); Java-скиллов нет. Команда одна — `/forge`
(запускает `forgeui` напрямую). В манифесте — MCP **`forge-ui`**. `init_pipeline_config.py`
распознаёт `npm|pnpm|yarn` по lock-файлу. Первый `/forge` один раз спрашивает настройки фронта и
пишет `.forge-ui/config.yaml`.

### Граф спецификации: spec-graph

Плоская Markdown-спека микросервисов превращается в граф заметок Obsidian: бизнес-операции, шедулеры,
UI, эндпойнты, Kafka, данные, сервисы. Связи типизированы и подтверждены цитатой из спеки. По этому графу
ходит и аналитик (graph view, бэклинки, свойства), и агент (инструменты `graph_*`).

**Два сценария размещения.**
- **Репо спеки** (основной): `bash install.sh spec-graph <репо спеки>`. Едут скилл `specgraph`,
  `pipeline-state`, `config-helper` и скрипты `feature-pipeline` без её SKILL.md; команда `/forge-graph`; MCP
  **`spec-graph`**. Сборки в репо нет — `init_pipeline_config.py` ставит `build_system: none`. Вторая
  поставка в тот же репо — отказ.
- **Спека в репо кода**, где стоит forge: `bash install.sh forge <репо> --with-graph`. К бэк-поставке
  добавляются скилл `specgraph`, `/forge-graph` и MCP `spec-graph`. Метка `with graph` в профиле поставки —
  `update.sh` переставляет поставку с тем же флагом. Без флага при переустановке граф снимается.

**Первый запуск.** В корне репо: `/forge-graph` (scope — `all`, имя сервиса или файл). Первым ходом агент
спросит, где лежит спека, что исключить и куда писать граф. Кандидаты он покажет сам, решаете вы. Конфиг —
`.spec-graph/config.json` (под git). Рабочие производные `.spec-graph/*` вне git.

**Где граф и как открыть.** Vault по умолчанию — `docs/graph/`. В Obsidian: *Open folder as vault* →
`<репо>/docs/graph`. Точка входа — `_graph/Начало.md`. Отчёты: `_graph/catalog.md` (каталог узлов),
`_graph/edges-review.md` (связи), `_graph/report.md` (проверка и перенос исходников),
`_graph/open-questions.md` (вопросы аналитику). Руководство аналитика лежит прямо в vault —
`_graph/Руководство аналитика.md` (источник: `docs/specgraph/guide-analyst.md`). Цвета видов пишутся в `.obsidian/graph.json`, ваши
настройки и группы сохраняются. Виды-таблицы — `_graph/views/`: Bases, если плагин включён, иначе
Markdown.

**Проверка без рантайма** (MCP не поднялся, `graph_status` недоступен):
`python3 .gigacode/extensions/<spec-graph|forge>/hooks/graph_doctor.py --project .`. Он проверяет MCP
(живой `initialize`), команду, хук `graph-guard`, ссылку в рантайме и движок. Вывод без путей машины —
его можно вынести из окружения. **Пакет для разработчиков** — `/forge-graph diag` → `_graph/diag/…`. В пакете
только форма (коды, числа, хеши), текста спеки нет: до записи его проверяет самопроверка утечки.

## 2. Проверка готовности

```bash
python3 /path/to/repo/.gigacode/extensions/forge/hooks/preflight.py --project /path/to/repo
```

- ✅ `exit 0` — можно работать (`layout.mode: extension`).
- ❌ `exit 1` — ENFORCEMENT OFF: хуки не подключены, рядом старая раскладка или вторая поставка, битый
  интерпретатор. Текст ошибки называет команду починки.
- ❌ `exit 2` — конфиг не инициализирован (`ground/policy.json`). Нормально для первого запуска:
  выполни `init_command` из вывода.

Предупреждение «extension не найден среди ссылок рантайма» — ссылка не поставлена:
`bash .gigacode/extensions/<forge|forge-ui|spec-graph>/deploy-local.sh`.

Проверить, что рантайм видит extension: `gigacode extensions list` из корня проекта. В списке ищи
имя из `gigacode-extension.json` с включением на уровне рабочего пространства.

## 3. Запуск

```bash
gigacode
```

В сессии:

```
/forge <ключ Jira или описание задачи>
```

В бэк-репо `/forge` зовёт `router`. Он классифицирует задачу и уводит в **fix** (минорный дефект),
**full** (новая функциональность) или **tech** (техзадача без изменения поведения). Путь известен
заранее — `/forge-fix` или `/forge-tech` напрямую. Во фронт-репо `/forge` сразу запускает forge-ui.

### Headless — отдельный режим, не дефолт

`gigacode "<задача>"` для пайплайна **не работает** без подготовки, и обе причины — ограничения рантайма:

1. **Инструменты с подтверждением надо разрешить заранее**, иначе субагент фазы не стартует («requires
   user approval but cannot execute in non-interactive mode»). Модель тогда делает работу фазы сама и
   упирается в `inline-phase-guard` (`exit 2`). Флага `-y`/YOLO в 26.9 нет — нужен `--allowed-tools`.
2. **`ask_user_question` в headless не рендерится** — ответить на пользовательские гейты нечем.

Если headless нужен (CI, пакетный прогон) — разрешить инструменты **и** предзаписать всё, что пайплайн
иначе спросит, ДО прогона:

```bash
python3 <project>/.gigacode/extensions/forge/skills/config-helper/scripts/config.py set <key> <value> \
        --skill <skill> --feature <slug>
python3 <project>/.gigacode/extensions/forge/skills/pipeline-state/scripts/record_approval.py \
        --project <project> --key <key> --approved-by user --reason "<кто/почему>"

gigacode --approval-mode auto-edit \
  --allowed-tools "run_shell_command,write_file,edit,read_file,glob,grep_search,agent,skill" \
  "<задача>"
```

Нет предзаписи — `gate-guard` заблокирует продуктивную запись фазы. Так и должно быть: согласие
человека моделью не подделывается.

## 4. Обновление

```bash
bash update.sh /path/to/repo               # git pull этого клона + install.sh той поставки, что стоит
bash update.sh /path/to/repo --no-pull     # из текущего клона
bash update.sh forge-ui /path/to/repo      # поставку назвать явно
```

Поставку `update.sh` определяет сам: по каталогу extension'а, а у старой раскладки — по её профилю, и
`install.sh` её мигрирует. Ссылка в рантайме указывает на каталог в проекте, поэтому после
обновления её не надо ставить заново. Достаточно перезапустить сессию.

## 5. Снятие

```bash
bash uninstall.sh forge /path/to/repo       # или forge-ui/spec-graph; без имени — то, что стоит
bash uninstall.sh forge /path/to/repo --purge-state   # + ground/ и git-refs чекпойнтов refs/forge/*
```

Снимает ссылку в рантайме (`gigacode extensions uninstall <имя>` — у link-установки исходники не
трогаются), каталог extension'а целиком, остатки старой раскладки и блок forge из `.gitignore`.
`minor-defect-fix/config.json` уходит в `.gigacode/minor-defect-fix-config.json.bak`. Своё оператора
в `.gigacode/{skills,commands,hooks}` и `ground/` (без `--purge-state`) остаются.

`deploy.sh` оставлен для совместимости: `deploy.sh <repo>` → `install.sh forge <repo>`,
`deploy.sh --profile ui <repo>` → `install.sh forge-ui <repo>`.

## 6. Остатки на уровне пользователя

Если forge когда-то стоял в `~/.gigacode/` (user-уровень `skills/`, `hooks/`, блок hooks в
`~/.gigacode/settings.json`), эти копии перекрывают extension. Снимает `cleanup-legacy.sh` (по умолчанию
только план):

```bash
bash cleanup-legacy.sh --apply                            # $HOME
bash cleanup-legacy.sh --apply --backup-dir /tmp/forge-bak  # корп-контур: бэкап в доступное место
```

Каталоги `extensions/` он не трогает. Старую раскладку внутри проекта `install.sh` снимает сам.

## 7. Ограничения и корпоративный контур

- **Проект вне `$HOME`.** `disable --scope user` у рантайма означает «выключен под `$HOME`». В
  папках вне `$HOME` могут быть видны команды и MCP других проектов. Их хуки вне своего проекта
  молчат (`_run_hook.py`). Проверьте `/extensions list` в каждой такой папке и при необходимости
  выполните там `gigacode extensions disable --scope workspace <имя>` для лишней поставки.
- **Проверено на стоковом qwen 0.22.2**: link, включение по workspace, загрузка `hooks/hooks.json`,
  MCP из манифеста, снятие ссылки. На GigaCode не проверялось. Если `gigacode extensions link` или
  `--scope workspace` там ведут себя иначе, установщик скажет, какой шаг не прошёл, и напечатает
  команды для ручного подключения.
- **Нестандартный python**: поставь нужный первым в `PATH` и перезапусти
  `bash .gigacode/extensions/<поставка>/deploy-local.sh`. Без записи: `… deploy-local.sh --check`.

## Браузерный конфигуратор Forge

Установщик печатает команду `export PATH=…` для каталога `bin` установленной поставки.
Выполни её в своей оболочке или добавь в конфигурацию оболочки. Пример для поставки `forge`:

```bash
export PATH="/path/to/project/.gigacode/extensions/forge/bin:$PATH"
cd /path/to/project
forge-config
```

Можно запустить из вложенного каталога, указать другой проект через
`forge-config --project /path/to/project` или добавить `--no-browser`. Python выбирает свободный
порт на `127.0.0.1`, исключая `8080` и `8084`, печатает URL и открывает браузер.
Команда входит во все три поставки и запускается независимо от сессии GigaCode.
Если браузер не открылся, вставь URL вручную.
Сервер останавливается через 15 минут без запросов. Чтобы завершить работу сразу, нажми
Ctrl+C в терминале. После автоостановки запусти `forge-config` повторно и открой новый URL.

Выбери область или введи название настройки, ключ либо псевдоним в поиск. Кнопка «?»
открывает подсказку. Для параметров фичи сначала выбери существующий манифест. Перед записью
проверь имя файла и diff. Если файл изменился с момента открытия формы, перечитай его и
перепроверь сохранённый в форме черновик.

Редактор читает старый `ground/pipeline.json`, если `ground/policy.json` отсутствует. Для
сохранения политики сначала выполни штатную инициализацию или миграцию
`init_pipeline_config.py --migrate`. Подтверждения Forge для защищённых операций действуют
и в браузере. Установочная политика рисков лежит в поставке. При обновлении она заменяется
версией из новой поставки. [Какие настройки доступны](docs/forge-config.md).
