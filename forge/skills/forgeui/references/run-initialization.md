# Инициализация прогона forgeui

Команды выполняются из фронт-репо. `<forge>` — установленный extension, `<toplevel>` —
корень фронта, `<KEY>` — ключ задачи. Не запускай их в репозитории исходников extension.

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
