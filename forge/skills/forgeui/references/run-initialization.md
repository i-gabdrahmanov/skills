# Инициализация прогона forgeui

Команды выполняются из фронт-репо. `<forge>` — установленный extension, `<toplevel>` —
корень фронта, `<KEY>` — ключ задачи. Не запускай их в репозитории исходников extension.

## Переход с .daiver

Если `forge_ui_status` обнаружил `.daiver`, не начинай проект как пустой. Версия с `.forge-ui` требует
повторного импорта. Сохрани резервную копию старого каталога. Не переименовывай его и не копируй
старые планы, подписи, кэш, решения и историю проверок в новый каталог.

1. В прежней версии зафиксируй список треков и кадров, URL, пути исходников, выходные каталоги и настройки.
   Проверь, что реальные пути после разрешения ссылок остаются внутри фронт-репозитория, а SHA-256
   требований совпадают с прежними манифестами. При расхождении восстанови исходные материалы.
2. Сверь настройки и размещение существующего кода с проектом. Если нового конфига нет, выполни
   `forge_ui_init` по согласованным настройкам. Передай исходные экспорты и изображения через inbox,
   повтори `forge_ui_pixso_pull` с прежними именами треков и кадров, затем `forge_ui_normalize`.
3. Сверь список кадров и источники через `forge_ui_status` и `forge_ui_track_manifest`. Пересобери планы,
   проверь пути, получи новые подписи и повтори проверки. Старые подписи не подтверждают новый план.

## Запуск

```sh
python3 <forge>/hooks/preflight.py --project <toplevel>
```

Exit 0 — продолжить; 1 — остановиться и исправить установку; 2 — выполнить init_command
из ответа и повторить preflight. Затем создай стейт namespace forgeui:

```sh
python3 <forge>/skills/pipeline-state/scripts/init.py --project <toplevel> --skill forgeui --feature <KEY> --steps @<forge>/skills/forgeui/references/manifest-steps.json
```

После init.py зафиксируй решения (auto_max_risk — sensitive, поэтому --confirm):

```sh
python3 <forge>/skills/config-helper/scripts/config.py --project <toplevel> set inputs.mode ui --skill forgeui --feature <KEY>
python3 <forge>/skills/config-helper/scripts/config.py --project <toplevel> set decisions.mode_task <KEY> --skill forgeui --feature <KEY>
python3 <forge>/skills/config-helper/scripts/config.py --project <toplevel> set decisions.auto_max_risk R2 --confirm --skill forgeui --feature <KEY>
python3 <forge>/skills/config-helper/scripts/config.py --project <toplevel> set decisions.criticality medium --skill forgeui --feature <KEY>
```

Каталог документов задачи определяет резолвер, не догадка:

```sh
python3 <forge>/skills/feature-pipeline/scripts/skill_paths.py feature-docs --project <toplevel> --feature <KEY>
```

Вывод — `<storydir>`, спека строго `<storydir>/ui-spec.md`. Закрывай шаг только после
прохождения его гейта через record_gate:

```sh
python3 <forge>/skills/pipeline-state/scripts/update.py --project <toplevel> --skill forgeui --feature <KEY> --step-id <id> --status completed
```
