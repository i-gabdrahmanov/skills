#!/usr/bin/env python3
"""merge_delta_to_master.py — движок слияния принятой дельты (sdd.md) в требования-мастер.

Операции наши: требование мастера — блок с проверяемым утверждением и вложенными сценариями.
Тождество требования держит стабильный ID, поэтому переименование не рвёт связь и отдельной
операции «renamed» не нужно.

ФОРМА мастера (уровень и вид заголовка требования, схема ID, стиль сценариев, якоря разделов,
провенанс) здесь НЕ зашита — её держит `spec_grammar.Grammar`: форже-родной `### REQ-0007: …`
это лишь дефолт (`spec_grammar.NATIVE`), а проект со своей спекой описывается профилем
(`analyze_spec.py` детектит, `spec.grammar.*` в policy.json подтверждает). Формат, который
профилем не выражается, — отказ (`status: unsupported`), а не запись в чужой документ
форже-блоками.

Операции плана:
  add    — кандидата дельты нет в мастере (совпадений по названию не нашлось)
  modify — название совпало, содержимое отличается (применяется только с явного разрешения)
  same   — название и содержимое совпали (идемпотентность: повторный merge ничего не делает)

Пользовательский вход — `spec_cli.py` (status/diff/merge/remove/check/migrate); этот модуль
можно звать и напрямую как CLI для скриптов.

Политика forge-no-delivery: пишет ТОЛЬКО в рабочее дерево клона мастер-репо; git add/commit/push
НЕ делает — это пользователь.

Usage:
    merge_delta_to_master.py --sdd <sdd.md> --feature <slug> [--project-root <root>]
        [--capability <cap>] [--spec <spec.md>] [--template <tpl>] [--id-prefix REQ]
        [--dry-run] [--allow-modify] [--modify REQ-0007] [--json]
Exit: 0 = ок, 2 = ошибка (нет дельты / не резолвится мастер), 3 = есть неразрешённые modify.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import date
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import spec_grammar as SG  # noqa: E402

DEFAULT_ID_PREFIX = SG.NATIVE["requirement"]["id_prefix"]

_GWT = SG._GWT
_HEADING = SG._HEADING
_FROM_TAG = SG._FROM_TAG

# Маркеры разделов мастера — дефолт из профиля (форже-родные значения). Живой разбор ходит
# через grammar.section_span: у проекта со своим мастером якоря другие.
_SEC_REQUIREMENTS = list(SG.NATIVE["requirements_section"])
_SEC_SCENARIOS_LEGACY = ["сценарии (given", "scenarios"]   # легаси-заголовки — только для migrate
_SEC_AUDIT = list(SG.NATIVE["audit_section"])

# Маркеры разделов дельты (sdd.md).
_SEC_DELTA_FUNC = ["функциональные требования", "given-when-then"]
_SEC_DELTA_ACCEPT = ["критерии приёмки", "критерии приемки", "acceptance"]
_SEC_DELTA_PURPOSE = ["назначение и результат", "purpose"]


# ── общие утилиты ──────────────────────────────────────────────────────

_norm = SG._norm
_norm_block = SG._norm_block


def _tags(text: str) -> list[str]:
    return _FROM_TAG.findall(text)


def grammar_for(prefix: str = DEFAULT_ID_PREFIX, grammar: "SG.Grammar | None" = None) -> "SG.Grammar":
    """Грамматика для операции: переданный профиль либо форже-родной с нужным префиксом ID."""
    if grammar is not None:
        return grammar
    profile = json.loads(json.dumps(SG.NATIVE))
    profile["requirement"]["id_prefix"] = prefix or DEFAULT_ID_PREFIX
    return SG.Grammar(profile)


def _req_pat(prefix: str) -> "re.Pattern[str]":
    return grammar_for(prefix).req_pattern()


def _h2_span(lines: list[str], markers: list[str]) -> "tuple[int, int] | None":
    """Границы раздела уровня `##` ВМЕСТЕ с его подзаголовками: (idx заголовка, idx конца)."""
    return SG.section_span(lines, markers)


# ── разбор мастера ─────────────────────────────────────────────────────

def parse_master(text: str, prefix: str = DEFAULT_ID_PREFIX,
                 grammar: "SG.Grammar | None" = None) -> list[dict]:
    """Требования мастера: [{id, num, title, statement, scenarios, tags, start, end}]."""
    return grammar_for(prefix, grammar).parse(text)


def render_requirement(rid: str, title: str, statement: str, scenarios: list[str],
                       tags: list[str], grammar: "SG.Grammar | None" = None) -> list[str]:
    return grammar_for(DEFAULT_ID_PREFIX, grammar).render(rid, title, statement, scenarios, tags)


# ── разбор дельты (sdd.md) ─────────────────────────────────────────────

def _delta_title(delta_text: str) -> str:
    for line in delta_text.splitlines():
        m = re.match(r"^#\s+SDD:\s*(.+?)\s*$", line)
        if m:
            return m.group(1).strip()
    return ""


def _section_lines(lines: list[str], markers: list[str]) -> list[str]:
    span = _h2_span(lines, markers)
    return lines[span[0] + 1:span[1]] if span else []


_STEP_OPEN = re.compile(r"(?i)^\s*(?:[-*]\s+)?(?:\*\*|__)?\s*(?:given|when|then)\b")
_GIVEN_OPEN = re.compile(r"(?i)^\s*(?:[-*]\s+)?(?:\*\*|__)?\s*given\b")
_STEP_CONT = re.compile(r"(?i)^\s*(?:[-*]\s+)?(?:\*\*|__)?\s*(?:given|when|then|and|but)\b")
_BULLET = re.compile(r"^\s*[-*]\s+")


def _gwt_split(lines: list[str]) -> "tuple[list[str], list[str]]":
    """(сценарии, остальные строки). Сценарий — строка Given-When-Then либо шаги подряд.

    Аналитик пишет сценарий и одной строкой, и столбиком — `- **Given** …` / `- **When** …` /
    `- **Then** …`. Столбик раньше не узнавался: шаги склеивались в утверждение требования
    («0 сценар.»), а разбор мастера после записи читал ту же строку уже сценарием — план
    давал `~`, и только что записанное объявлялось «не подтверждено» (KIDPPRB-10815)."""
    scen: list[str] = []
    rest: list[str] = []
    group: list[str] = []

    def flush() -> None:
        joined = " ".join([group[0].strip()] + [_BULLET.sub("", l).strip() for l in group[1:]])
        if _GWT.search(joined):
            scen.append(joined)
        else:
            rest.extend(group)
        group.clear()

    for line in lines:
        if line.lstrip().startswith("#"):
            if group:
                flush()
            heading = _HEADING.match(line)
            if heading and len(heading.group(1)) >= 4:
                rest.append(heading.group(2).strip())
            continue
        if _GWT.search(line):
            if group:
                flush()
            scen.append(line.strip())
        elif group and _GIVEN_OPEN.match(line):
            flush()
            group.append(line)
        elif group and _STEP_CONT.match(line):
            group.append(line)
        elif _STEP_OPEN.match(line):
            if group:
                flush()
            group.append(line)
        else:
            if group:
                flush()
            rest.append(line)
    if group:
        flush()
    return scen, rest


def _gwt_lines(lines: list[str]) -> list[str]:
    out, seen = [], set()
    for s in _gwt_split(lines)[0]:
        n = _norm(s)
        if n and n not in seen:
            seen.add(n)
            out.append(s)
    return out


def parse_delta(delta_text: str) -> list[dict]:
    """Кандидаты в требования из дельты: [{title, statement, scenarios}].

    В структуре §3 каждый `###` начинает требование. Вложенные заголовки принадлежат
    этому требованию. Общий текст §3 и уникальный материал §7 получают собственные
    блоки. Плоская дельта даёт одно требование на фичу.
    """
    lines = delta_text.splitlines()
    func_span = _h2_span(lines, _SEC_DELTA_FUNC)
    acceptance_span = _h2_span(lines, _SEC_DELTA_ACCEPT)
    func = lines[func_span[0] + 1:func_span[1]] if func_span else []
    acceptance = lines[acceptance_span[0] + 1:acceptance_span[1]] if acceptance_span else []
    title = _delta_title(delta_text)

    subs: list[dict] = []
    prelude: list[str] = []
    cur: "dict | None" = None
    for number, line in enumerate(func, start=func_span[0] + 2 if func_span else 1):
        m = _HEADING.match(line)
        if m and len(m.group(1)) == 3:
            if cur:
                subs.append(cur)
            cur = {"title": m.group(2).strip(), "body": [], "line": number}
        elif cur is not None:
            cur["body"].append(line)
        else:
            prelude.append(line)
    if cur:
        subs.append(cur)

    if subs:
        def candidate(name, body, line):
            _, rest = _gwt_split(body)
            stmt = " ".join(line.strip() for line in rest if line.strip())
            return {"title": name, "statement": stmt or name, "scenarios": _gwt_lines(body),
                    "line": line}

        out = [candidate(s["title"], s["body"], s["line"]) for s in subs]
        if any(line.strip() for line in prelude):
            out.insert(0, candidate(f"{title} — общие требования".lstrip(" —"), prelude, func_span[0] + 2))
        seen = {_norm(scenario) for req in out for scenario in req["scenarios"]}
        if acceptance_span:
            criteria = candidate(f"{title} — критерии приёмки".lstrip(" —"), acceptance,
                                 acceptance_span[0] + 2)
            criteria["scenarios"] = [s for s in criteria["scenarios"] if _norm(s) not in seen]
            if criteria["scenarios"] or criteria["statement"] != criteria["title"]:
                out.append(criteria)
        return out

    scen = _gwt_lines(func) or []
    for extra in _gwt_lines(acceptance):
        if _norm(extra) not in {_norm(x) for x in scen}:
            scen.append(extra)

    purpose = [l.strip() for l in _section_lines(lines, _SEC_DELTA_PURPOSE)
               if l.strip() and not l.lstrip().startswith("#")]
    prose = [line.strip() for section in (func, acceptance)
             for line in _gwt_split(section)[1] if line.strip()]
    source = func_span or acceptance_span
    return [{"title": title, "statement": " ".join(purpose + prose) or title,
             "scenarios": scen, "line": source[0] + 2 if source else 1}]


# ── план операций ──────────────────────────────────────────────────────

def _as_written(c: dict, g: "SG.Grammar") -> dict:
    """Кандидат глазами разбора мастера: render → parse той же грамматикой.

    Сравнивать дельту с мастером «как записано в дельте» нельзя: что считать утверждением, а
    что сценарием, мастер решает своим стилем (gwt-inline/bullet/…), и повторный план по
    собственной записи давал `~` вместо `=` — merge объявлял записанное неподтверждённым."""
    got = g.parse("\n".join(g.render(g.next_id([]), c["title"], c["statement"],
                                     c["scenarios"], [])))
    return got[0] if len(got) == 1 else c


def plan_ops(master_reqs: list[dict], candidates: list[dict],
             grammar: "SG.Grammar | None" = None) -> list[dict]:
    """Сопоставление по нормализованному названию: same | modify | add."""
    g = grammar_for(DEFAULT_ID_PREFIX, grammar)
    by_title = {_norm(r["title"]): r for r in master_reqs}
    ops: list[dict] = []
    for c in candidates:
        existing = by_title.get(_norm(c["title"]))
        if existing is None:
            ops.append({"op": "add", "id": None, "cand": c})
            continue
        w = _as_written(c, g)
        same_stmt = _norm(existing["statement"]) == _norm(w["statement"])
        same_scen = ("\n".join(g.scenario_key(x) for x in existing["scenarios"])
                     == "\n".join(g.scenario_key(x) for x in w["scenarios"]))
        ops.append({"op": "same" if (same_stmt and same_scen) else "modify",
                    "id": existing["id"], "cand": c, "existing": existing})
    return ops


def format_ops(ops: list[dict]) -> list[str]:
    sign = {"add": "+", "modify": "~", "same": "="}
    return [f"{sign[o['op']]} {o['id'] or '<new>'}: {o['cand']['title']}"
            f" ({len(o['cand']['scenarios'])} сценар.)" for o in ops]


# ── применение ─────────────────────────────────────────────────────────

def _append_audit(lines: list[str], entry: str, grammar: "SG.Grammar | None" = None,
                  details: "list[str] | None" = None) -> bool:
    """Запись журнала + подпункты (`details`, напр. сверка с кодом по задачам). Дедуп — по
    главной строке: повторный merge того же не дублирует запись вместе с подпунктами."""
    g = grammar_for(DEFAULT_ID_PREFIX, grammar)
    span = g.section_span(lines, "audit")
    if span is None:
        return False
    i, end = span
    if any(_norm(entry) == _norm(l) for l in lines[i + 1:end]):
        return False
    k = end
    while k - 1 > i and not lines[k - 1].strip():
        k -= 1
    lines[k:k] = [entry] + list(details or [])
    return True


def ensure_sections(text: str, grammar: "SG.Grammar", req_heading: "str | None" = None,
                    audit_heading: "str | None" = None) -> "tuple[str, list[str]]":
    """Дописать в КОНЕЦ мастера недостающие разделы требований и журнала. (текст, добавленные).

    Нужно мастеру-прозе (API-дока сервиса): требований своей формы в нём нет, и требования
    фич живут в отдельном разделе. Прозу не трогаем — только хвост файла. Заголовок берём
    из карты (как его назвал человек), иначе — из первого якоря грамматики."""
    lines = text.splitlines()
    added = []
    for which, head in (("requirements", req_heading), ("audit", audit_heading)):
        if grammar.section_span(lines, which) is not None:
            continue
        markers = grammar.requirements_section if which == "requirements" else grammar.audit_section
        if not head:
            if not markers:
                continue
            head = markers[0][:1].upper() + markers[0][1:]
        while lines and not lines[-1].strip():
            lines.pop()
        lines += ["", f"## {head}", ""]
        added.append(head)
    return ("\n".join(lines) + "\n" if added else text), added


def _num_of(rid: "str | None", g: "SG.Grammar"):
    """Номер из свежевыданного ID — чтобы следующая вставка в том же прогоне его учла."""
    if not rid:
        return None
    if g.kind == "numbered":
        return rid
    tail = rid.rsplit("-", 1)[-1]
    return int(tail) if tail.isdigit() else None


def apply_ops(text: str, ops: list[dict], *, prefix: str, feature: str, today: str,
              allow_modify: bool = False, modify_ids: "set[str] | None" = None,
              grammar: "SG.Grammar | None" = None, impl: "dict | None" = None) -> dict:
    """Применяет план к тексту мастера. Возвращает {text, added, modified, blocked, audit}.

    `impl` — итог сверки плана задач с кодом (impl_check.check): дельта — намерение, и журнал
    мастера пишет рядом с «добавлено …», что из этого реально есть в коде."""
    g = grammar_for(prefix, grammar)
    modify_ids = modify_ids or set()
    lines = text.splitlines()
    tag = g.provenance_tag(feature, today)

    added, modified, blocked = [], [], []

    # 1. modify — правим на месте, с хвоста, чтобы не сдвигать индексы предыдущих блоков
    mods = [o for o in ops if o["op"] == "modify"]
    for o in mods:
        if not (allow_modify or o["id"] in modify_ids):
            blocked.append(o)
    doable = [o for o in mods if all(o is not b for b in blocked)]
    for o in sorted(doable, key=lambda x: x["existing"]["start"], reverse=True):
        ex, c = o["existing"], o["cand"]
        tags = [t for t in ex["tags"] if t != tag] + ([tag] if tag else [])
        block = g.render(ex.get("rid", ex["id"]) if ex["num"] is not None else None,
                         c["title"], c["statement"], c["scenarios"], tags)
        lines[ex["start"]:ex["end"]] = block
        modified.append(ex["id"])

    # 2. add — в конец §5, ID продолжают нумерацию (после правок перечитываем мастер)
    adds = [o for o in ops if o["op"] == "add"]
    if adds:
        span = g.section_span(lines, "requirements")
        if span is None:
            sec = g.requirements_section[0] if g.requirements_section else "требований"
            return {"text": "\n".join(lines) + "\n", "added": [], "modified": modified,
                    "blocked": blocked, "audit": False,
                    "error": f"в мастере нет раздела «{sec}» — проверь шаблон либо якорь "
                             f"spec.grammar.requirements_section"}
        used = parse_master("\n".join(lines), prefix, g)
        insert_at = span[1]
        while insert_at - 1 > span[0] and not lines[insert_at - 1].strip():
            insert_at -= 1
        block: list[str] = []
        for o in adds:
            rid = g.next_id(used)
            c = o["cand"]
            # Тождество без ID держит название — оно и попадает в отчёт операций.
            used.append({"id": rid or c["title"], "num": _num_of(rid, g), "title": c["title"]})
            block += [""] + g.render(rid, c["title"], c["statement"], c["scenarios"],
                                     [tag] if tag else [])
            added.append(rid or c["title"])
            o["id"] = rid or c["title"]
        lines[insert_at:insert_at] = block

    # 3. журнал изменений
    audit = False
    if added or modified:
        parts = []
        if added:
            parts.append(f"добавлено {', '.join(added)}")
        if modified:
            parts.append(f"изменено {', '.join(modified)}")
        details = None
        if impl is not None:
            import impl_check
            parts.append(impl_check.summary(impl))
            details = impl_check.journal_lines(impl)
        audit = _append_audit(lines, f"- {today} — {feature}: {'; '.join(parts)}", g, details)

    return {"text": "\n".join(lines) + "\n", "added": added, "modified": modified,
            "blocked": blocked, "audit": audit}


def remove_requirement(text: str, rid: str, *, reason: str, today: str,
                       prefix: str = DEFAULT_ID_PREFIX,
                       grammar: "SG.Grammar | None" = None) -> dict:
    """Снимает требование по ID и пишет причину в журнал изменений."""
    g = grammar_for(prefix, grammar)
    reqs = parse_master(text, prefix, g)
    target = next((r for r in reqs if r["id"] == rid), None)
    if target is None:
        return {"status": "error", "error": f"требования {rid} нет в мастере"}
    lines = text.splitlines()
    del lines[target["start"]:target["end"]]
    _append_audit(lines, f"- {today} — снято {rid} «{target['title']}»: {reason}", g)
    return {"status": "ok", "text": "\n".join(lines) + "\n", "removed": rid,
            "title": target["title"]}


# ── резолв путей / шаблон ──────────────────────────────────────────────

def template_skeleton(template_path: Path, capability: str) -> str:
    """Достаёт fenced ```markdown-скелет из master-spec-template.md и подставляет капабилити."""
    raw = template_path.read_text(encoding="utf-8")
    m = re.search(r"```markdown\n(.*?)\n```", raw, re.S)
    body = m.group(1) if m else raw
    return body.replace("<capability>", capability) + "\n"


# обратная совместимость с прежним именем
_template_skeleton = template_skeleton


def default_template() -> Path:
    return Path(__file__).resolve().parent.parent / "references" / "master-spec-template.md"


def resolve_spec(project_root: Path, capability: "str | None" = None,
                 explicit: "str | None" = None) -> "tuple[Path, str]":
    """Путь мастер-спеки и капабилити через skill_paths (master separate-repo aware)."""
    if explicit:
        return Path(explicit), (capability or "capability")
    # Без дублей: resolve_spec зовётся не один раз за процесс (archive.delta_state ходит по
    # прогонам), а голый insert растил sys.path на ДВЕ записи за вызов — 100 записей на
    # 50 вызовов, и каждый последующий импорт в процессе становился медленнее.
    for _p in (Path(__file__).resolve().parent,
               Path(__file__).resolve().parents[2] / "feature-pipeline" / "scripts"):
        if str(_p) not in sys.path:
            sys.path.insert(0, str(_p))
    import skill_paths
    # Подтверждённая карта мастера — первоисточник пути: раскладка «каталог = сервис» с
    # разными именами файлов шаблоном docs.master.spec_path не выражается.
    try:
        import spec_map
        m = spec_map.confirmed(project_root)
    except Exception:  # noqa: BLE001 — карты нет/битая: шаблон, как раньше
        m = None
    if m:
        caps = m.get("capabilities") or {}
        cap = capability or (next(iter(caps)) if len(caps) == 1 else None)
        if cap in caps:
            return spec_map.spec_path(project_root, m, cap), cap
    cap = capability or skill_paths.master_capability(project_root)
    return skill_paths.master_spec_path(project_root, capability=cap), cap


def spec_options(project_root: Path) -> dict:
    """Блок `spec` из ground/{policy.json|pipeline.json} (поведение мастера).

    Phase 0 v2 refactor: двойной рид policy.json → pipeline.json через _config_loader."""
    try:
        from _config_loader import load_project_config
        cfg = load_project_config(project_root) or {}
    except Exception:
        # Fallback (на случай битого бандла): только legacy pipeline.json.
        p = Path(project_root) / "ground" / "pipeline.json"
        try:
            cfg = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        except (json.JSONDecodeError, OSError):
            cfg = {}
    return cfg.get("spec") or {}


# ── запись мастера: замок и атомарность ────────────────────────────────

def master_lock(spec_path: Path):
    """Замок на read-plan-write мастера. Два параллельных merge читали один и тот же файл,
    нумеровали свои требования одной пачкой ID и писали поверх друг друга: проигравший терял
    фичу целиком — 200 требований и строку журнала, 10 из 10 повторов (боевой прогон v0.4.6,
    SA-1). Замок — в temp-каталоге, по пути мастера: файл-замок рядом со спекой оседал бы в
    репо доков."""
    hooks = Path(__file__).resolve().parents[3] / "hooks"
    if str(hooks) not in sys.path:
        sys.path.insert(0, str(hooks))
    from _project import exclusive_lock
    key = hashlib.sha1(str(Path(spec_path).resolve()).encode("utf-8")).hexdigest()[:16]
    return exclusive_lock(Path(tempfile.gettempdir()) / f"forge-master-{key}.lock")


def write_master(spec_path: Path, text: "str | bytes") -> None:
    """Атомарно: tmp рядом и os.replace — оборванная запись не оставит мастер обрезанным.

    Пишем в ЦЕЛЬ симлинка. Мастер из соседнего репо часто подключён ссылкой из репо кода
    (`docs/specs/<сервис>/spec.md → ../spec-repo/…`), а os.replace по пути ссылки подменяет
    саму ссылку обычным файлом: настоящий мастер не получал ничего, а в репо кода оседала
    копия spec.md с записью (боевой прогон KIDPPRB-10815, v0.6)."""
    target = Path(os.path.realpath(spec_path))
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    if isinstance(text, bytes):
        tmp.write_bytes(text)
    else:
        tmp.write_text(text, encoding="utf-8")
    try:
        import shutil
        shutil.copymode(target, tmp)      # права мастера (группа на запись и т.п.) — как были
    except OSError:
        pass
    os.replace(tmp, target)


def delta_candidates(delta_text: str) -> "tuple[list[dict], dict | None]":
    """(кандидаты дельты, отказ) — отказ, если сливать нечего или сопоставлять нельзя.

    Пустая дельта давала кандидата без названия, и в мастер уходил блок `### REQ-NNN: ` с
    журнальной строкой, а состояние дельты становилось «слито» (SA-2). Два требования с одним
    названием: сопоставление с мастером идёт по названию, первое выпадало из него навсегда, а
    `--allow-modify` перезаписывал второе первым — близнецы и вечный drifted (SA-3)."""
    cands = [c for c in parse_delta(delta_text)
             if (c.get("title") or "").strip() or (c.get("statement") or "").strip()
             or c.get("scenarios")]
    if not cands:
        return [], {"status": "error", "kind": "empty-delta",
                    "error": "в дельте нет требований — сливать нечего"}
    seen: "set[str]" = set()
    dups: "list[str]" = []
    for c in cands:
        k = _norm(c["title"])
        if k in seen and c["title"] not in dups:
            dups.append(c["title"])
        seen.add(k)
    if dups:
        return cands, {"status": "error", "kind": "duplicate-titles",
                       "error": ("в дельте несколько требований с одним названием: "
                                 + ", ".join(f"«{t}»" for t in dups)
                                 + " — мастер сопоставляется по названию: переименуй или слей "
                                   "их в дельте, затем повтори")}
    return cands, None


# ── верхнеуровневая операция ───────────────────────────────────────────

def merge(sdd_path: Path, spec_path: Path, template_path: Path, feature: str, capability: str,
          *, prefix: str = DEFAULT_ID_PREFIX, dry_run: bool = False,
          allow_modify: bool = False, modify_ids: "set[str] | None" = None,
          grammar: "SG.Grammar | None" = None, ensure: bool = False,
          headings: "tuple[str | None, str | None]" = (None, None),
          impl: "dict | None" = None, superseded: "set[str] | None" = None) -> dict:
    """`ensure` — дописать недостающий раздел требований/журнала в конец существующего мастера
    (по подтверждению человека). Без него отсутствие раздела — статус `no-section` ещё на
    плане, а не ошибка посреди записи. Запись — под master_lock (см. там)."""
    kw = dict(prefix=prefix, dry_run=dry_run, allow_modify=allow_modify, modify_ids=modify_ids,
              grammar=grammar, ensure=ensure, headings=headings, impl=impl, superseded=superseded)
    if dry_run:
        return _merge_paths(sdd_path, spec_path, template_path, feature, capability, **kw)
    with master_lock(spec_path):
        return _merge_paths(sdd_path, spec_path, template_path, feature, capability, **kw)


def _merge_paths(sdd_path, spec_path, template_path, feature, capability, *, dry_run, **kw):
    if not sdd_path.is_file():
        return {"status": "error", "error": f"нет дельты (sdd.md): {sdd_path}"}
    delta = sdd_path.read_text(encoding="utf-8")
    current = spec_path.read_text(encoding="utf-8") if spec_path.exists() else None
    result = plan_merge(delta, current, spec_path, template_path, feature, capability, **kw)
    text = result.pop("text", None)
    written = False
    if dry_run and result["status"] in ("ok", "blocked"):
        result.update(status="ok", dry_run=True, added=[], modified=[])
    elif not dry_run and text is not None and text != current:
        spec_path.parent.mkdir(parents=True, exist_ok=True)
        write_master(spec_path, text)
        written = True
    result["master_written"] = written
    return result


def plan_merge(delta: str, current: "str | None", spec_path: Path, template_path: Path,
               feature: str, capability: str, *, prefix: str,
               allow_modify: bool = False, modify_ids: "set[str] | None" = None,
               grammar: "SG.Grammar | None" = None, ensure: bool = False,
               headings: tuple = (None, None), impl: "dict | None" = None,
               superseded: "set[str] | None" = None) -> dict:
    """Build and validate the candidate master in memory."""
    g = grammar_for(prefix, grammar)
    ok, why = g.supported()
    if not ok:
        # Fail-closed: форма мастера не выражается профилем. Писать сюда форже-блоками —
        # это порча чужого документа, а не «слияние», поэтому останавливаемся.
        return {"status": "unsupported", "spec": str(spec_path), "reasons": why,
                "profile": g.describe(),
                "error": "формат требований-мастера не описан профилем: " + "; ".join(why)}

    today = date.today().isoformat()
    candidates, refusal = delta_candidates(delta)
    if refusal:
        return {**refusal, "spec": str(spec_path)}

    created = current is None
    if created:
        if not g.is_native():
            # Мастера нет по настроенному пути, а форма проекта известна — почти всегда это
            # docs.master.spec_path, который ещё не поправили (мастер лежит там, где его нашёл
            # ресерч). Создавать здесь форже-шаблон значит навязать проекту формат, от которого
            # его как раз и уводили, а вернуть "error" — соврать вызывающему, что «делать
            # нечего»: _state_of посчитал бы дельту слитой и отпустил её в архив мимо мастера.
            why = [f"мастера нет по настроенному пути ({spec_path}), а форма мастера у проекта "
                   f"своя — проверь docs.master.spec_path (/forge-spec research показывает, где "
                   f"мастер найден) либо заведи мастер сам"]
            return {"status": "unsupported", "spec": str(spec_path), "reasons": why,
                    "profile": g.describe(), "error": why[0]}
        text = template_skeleton(template_path, capability)
    else:
        text = current

    ops = plan_ops(parse_master(text, prefix, g), candidates, g)
    # Требования стори, которые позже переписал её слитый фикс: расхождение с мастером тут
    # ожидаемо, и «~» откатил бы правку фикса старой дельтой стори.
    for o in ops:
        if o["op"] == "modify" and _norm(o["cand"]["title"]) in (superseded or set()):
            o["op"] = "same"

    sections_added: list[str] = []
    if any(o["op"] == "add" for o in ops) \
            and g.section_span(text.splitlines(), "requirements") is None:
        if not ensure:
            sec = headings[0] or (g.requirements_section[0] if g.requirements_section
                                  else "требований")
            return {"status": "no-section", "spec": str(spec_path), "section": sec,
                    "ops": format_ops(ops), "kinds": [o["op"] for o in ops],
                    "error": f"в мастере нет раздела «{sec}» — его можно дописать в конец "
                             f"файла (--ensure-sections), прозу выше движок не трогает"}
        text, sections_added = ensure_sections(text, g, *headings)

    blocked = [o["id"] for o in ops if o["op"] == "modify"
               and not (allow_modify or o["id"] in (modify_ids or set()))]
    result = {"status": "blocked" if blocked else "ok", "spec": str(spec_path),
              "created": created, "sections_added": sections_added, "feature": feature,
              "capability": capability, "ops": format_ops(ops),
              "kinds": [o["op"] for o in ops], "blocked": blocked,
              "added": [], "modified": [], "audit_added": False, "candidates": len(candidates)}
    # Compare against the original candidates. Render/parse normalization is useful
    # for comparison, but must not silently discard scenarios in the target grammar.
    lossy = [f"{c['title']} (строка {c['line']})" for c in candidates
             if not {g.scenario_key(s) for s in c["scenarios"]}.issubset(
                 g.scenario_key(s) for s in _as_written(c, g)["scenarios"])]
    if lossy:
        return {"status": "error", "kind": "lossy-master-format",
                "error": "формат мастера не сохраняет сценарии дельты целиком: " + ", ".join(lossy)}
    if (blocked and not modify_ids) or all(o["op"] == "same" for o in ops):
        return result
    res = apply_ops(text, ops, prefix=prefix, feature=feature, today=today,
                    allow_modify=allow_modify, modify_ids=modify_ids, grammar=g, impl=impl)
    if res.get("error"):
        return {"status": "error", "error": res["error"]}
    remaining = [o for o in plan_ops(parse_master(res["text"], prefix, g), candidates, g)
                 if o["op"] != "same" and o.get("id") not in blocked
                 and not (o["op"] == "modify" and _norm(o["cand"]["title"]) in (superseded or set()))]
    if remaining:
        return {"status": "error", "kind": "unrepresentable-delta",
                "error": "будущий мастер не содержит дельту целиком: " + "; ".join(format_ops(remaining))}
    return {**result, "text": res["text"], "added": res["added"], "modified": res["modified"],
            "audit_added": res["audit"]}


def main() -> int:
    ap = argparse.ArgumentParser(description="Merge accepted delta (sdd.md) into master spec.")
    ap.add_argument("--sdd", required=True, help="путь к принятой дельте sdd.md")
    ap.add_argument("--feature", required=True, help="slug фичи (провенанс)")
    ap.add_argument("--project-root", default=".")
    ap.add_argument("--capability", default=None)
    ap.add_argument("--spec", default=None, help="явный путь к specs/<cap>/spec.md (минует резолвер)")
    ap.add_argument("--template", default=None, help="путь к master-spec-template.md")
    ap.add_argument("--id-prefix", default=None)
    ap.add_argument("--dry-run", action="store_true", help="показать план операций, не писать")
    ap.add_argument("--allow-modify", action="store_true", help="применить все ~ (modify)")
    ap.add_argument("--modify", action="append", default=[], help="применить modify только для ID")
    ap.add_argument("--ensure-sections", action="store_true",
                    help="дописать недостающий раздел требований/журнала в конец мастера")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    project_root = Path(args.project_root).resolve()
    try:
        spec_path, capability = resolve_spec(project_root, args.capability, args.spec)
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"status": "error", "error": f"не резолвится мастер: {e}"},
                         ensure_ascii=False))
        return 2

    prefix = args.id_prefix or spec_options(project_root).get("id_prefix") or DEFAULT_ID_PREFIX
    template_path = Path(args.template) if args.template else default_template()
    grammar = SG.load_profile(project_root)
    if args.id_prefix:                      # явный префикс перекрывает профиль
        grammar.id_prefix = args.id_prefix

    result = merge(Path(args.sdd), spec_path, template_path, args.feature, capability,
                   prefix=prefix, dry_run=args.dry_run, allow_modify=args.allow_modify,
                   modify_ids=set(args.modify), grammar=grammar,
                   ensure=args.ensure_sections)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result["status"] == "unsupported":
        print(f"✗ {result.get('error')}")
        print(result.get("profile", ""))
        print("   Уточни профиль: config.py set spec.grammar.<ручка> <значение> "
              "(разбор — /forge-spec research)")
    elif result["status"] in ("error", "no-section"):
        print(f"✗ {result.get('error')}")
    else:
        head = "план" if result.get("dry_run") else "merge"
        print(f"{head} → {result['spec']}"
              f"{' (создан из шаблона)' if result['created'] else ''}")
        for line in result["ops"]:
            print(f"   {line}")
        if not result.get("dry_run"):
            print(f"   добавлено: {len(result['added'])}, изменено: {len(result['modified'])}")
            print("   Напоминание: закоммить/запушь мастер-репо сам (forge не коммитит).")
        if result["blocked"]:
            print(f"   ! требуют подтверждения (modify): {', '.join(result['blocked'])}")

    if result["status"] == "error":
        return 2
    if result["status"] in ("unsupported", "no-section"):
        return 3                             # нужно решение человека, а не «ошибка скрипта»
    return 3 if result["blocked"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
