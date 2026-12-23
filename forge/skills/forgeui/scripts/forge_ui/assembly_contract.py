"""Evidence carried by a signed assembly plan: visible slots, geometry and project reuse."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re

from . import canon as C


def tables(node):
    result = []
    for current in C.iter_nodes(node, visible_only=True):
        name = str(current.get("name", "")).strip().lower()
        component = str((current.get("component") or {}).get("figmaName", "")).strip().lower()
        if any(value in ("table", "datatable", "data grid", "datagrid", "таблица") or value.startswith("таблица ")
               for value in (name, component)):
            result.append(current)
    return result


def facts(node):
    """The builder sees explicit visual constraints, not only component names."""
    inputs, rows = [], []
    for current in C.iter_nodes(node, visible_only=True):
        component = current.get("component") or {}
        slots = component.get("content")
        if isinstance(slots, list) and any(re.search(r"field|input|поле", str(value), re.I)
                                           for value in (current.get("name", ""), component.get("figmaName", ""))):
            inputs.append({"id": current["id"], "size": current.get("size", {}),
                           "visibleTextSlots": [{k: slot[k] for k in ("id", "name", "text") if k in slot} for slot in slots],
                           "rule": "No extra visible label or helper text; use the actual component API to disable defaults."})
        children = [child for child in current.get("children") or [] if not child.get("occluded")]
        if (current.get("layout") or {}).get("direction") == "row" and len(children) > 1:
            if any(re.search(r"field|input|поле", str((child.get("component") or {}).get("figmaName", "")), re.I)
                   for child in children):
                rows.append({"id": current["id"], "layout": current["layout"],
                             "children": [{"id": child["id"], "size": child.get("size", {})} for child in children]})
    visible_tables = tables(node)
    if not inputs and not rows and not visible_tables:
        return {}
    table_checks = []
    for table in visible_tables:
        headers = []
        for child in C.iter_nodes(table, visible_only=True):
            component = child.get("component") or {}
            if str((component.get("variants") or {}).get("Type", "")).lower() == "sort":
                headers.append({"id": child["id"], "texts": [slot["text"] for slot in component.get("content", [])
                                                              if isinstance(slot.get("text"), str)]})
        table_checks.append({"id": table["id"], "sortableHeaders": headers,
                             "acceptance": "Check actual ascending/descending ordering for dates, numbers and text; icon alone is not behavior."})
    return {"inputs": inputs, "inputRows": rows, "tables": table_checks,
            "rules": ["Only visible canonical nodes are implemented; a specification cannot resurrect hidden layers by assertion.",
                      "A visual sort icon is not sorting behavior. Verify dates, numbers and strings using the chosen table API."]}


def reuse(root, node, given):
    """Require inspectable source evidence before implementing a table from scratch."""
    wanted = {item["id"]: item for item in tables(node)}
    if given is None:
        given = []
    if not isinstance(given, list) or any(not isinstance(item, dict) for item in given):
        return [], ["plan.projectReuse: нужен список {id, decision: reuse|new, files, reason, component?, importPath?}"]
    found, problems = {}, []
    allowed = {"id", "decision", "files", "reason", "component", "importPath"}
    for item in given:
        node_id = item.get("id")
        if not isinstance(node_id, str) or node_id not in wanted or node_id in found:
            problems.append("plan.projectReuse: неизвестный или повторяющийся id таблицы")
            continue
        found[node_id] = item
        if set(item) - allowed:
            problems.append(f"plan.projectReuse {node_id}: неизвестные поля")
        if item.get("decision") not in ("reuse", "new"):
            problems.append(f"plan.projectReuse {node_id}: decision = reuse | new")
        if not isinstance(item.get("reason"), str) or not item["reason"].strip() or len(item["reason"]) > 1000:
            problems.append(f"plan.projectReuse {node_id}: объясни пригодность компонента или причину новой реализации")
        files = item.get("files")
        if not isinstance(files, list) or not files or any(not isinstance(value, str) for value in files):
            problems.append(f"plan.projectReuse {node_id}: нужны реально проверенные исходники проекта в files")
            continue
        hashes = {}
        for value in files:
            path = Path(value)
            try:
                if path.is_absolute() or "\\" in value or ":" in value or ".." in path.parts or path.parts[0] != "src":
                    raise ValueError()
                source = (Path(root) / path).resolve()
                source.relative_to(Path(root).resolve())
                source.relative_to((Path(root) / "src").resolve())
                if source.suffix.lower() not in (".tsx", ".ts", ".jsx", ".js", ".vue"):
                    raise ValueError()
                hashes[value] = hashlib.sha256(source.read_bytes()).hexdigest()
            except (ValueError, OSError, IndexError):
                problems.append(f"plan.projectReuse {node_id}: исходник {value!r} не является доступным файлом в src")
        if item.get("decision") == "reuse" and any(not isinstance(item.get(key), str) or not item[key].strip()
                                                   for key in ("component", "importPath")):
            problems.append(f"plan.projectReuse {node_id}: для reuse укажи проверенные component и importPath")
        found[node_id] = dict(item, sourceSha256=hashes)
    for node_id in wanted.keys() - found.keys():
        problems.append(f"projectReuse: для таблицы {node_id} сначала проверь проектный компонент и запиши решение; "
                        "пустой поиск ДС не разрешает писать новую таблицу. Нужны files и reason")
    return [found[key] for key in sorted(found)], problems


def input_from_plan(plan):
    return [{key: value for key, value in item.items() if key != "sourceSha256"}
            for item in plan.get("projectReuse", []) if isinstance(item, dict)]


def markdown(plan):
    contract = plan.get("assemblyContract") or {}
    if not contract and not plan.get("projectReuse"):
        return []
    lines = ["## Проверяемые условия сборки", "",
             "Скрытые слои не строятся. Новые видимые подписи из названий слоёв и умолчаний библиотеки запрещены.", ""]
    for field in contract.get("inputs", []):
        names = ", ".join(str(slot.get("name", "")) for slot in field["visibleTextSlots"]) or "нет"
        lines.append(f"- Поле `{field['id']}`: size `{C.dumps(field['size'])}`; видимые слоты: {names}.")
    for row in contract.get("inputRows", []):
        lines.append(f"- Строка `{row['id']}`: `{C.dumps(row['layout'])}`; сохранять одну строку и размеры детей из канона.")
    for choice in plan.get("projectReuse", []):
        lines.append(f"- Таблица `{choice['id']}`: {choice['decision']}; компонент `{choice.get('component', 'новая реализация')}`; "
                     f"исходники: {', '.join(choice['files'])}. Основание: {choice['reason']}")
    for table in contract.get("tables", []):
        if table["sortableHeaders"]:
            lines.append(f"- Таблица `{table['id']}`: сортируемых заголовков {len(table['sortableHeaders'])}; "
                         "приёмка — клики, оба направления и правильный порядок дат/чисел/текста, не только иконки.")
    return lines + ["", "Сортировка проверяется кликами и порядком дат/чисел/строк; успешная компиляция этого не доказывает.", ""]
