#!/usr/bin/env python3
"""spec_cli.py — работа с требованиями-мастером (`specs/<cap>/spec.md`) ПО ЗАПРОСУ.

Мастер обновляет пользователь командой `/forge-spec`, а не пайплайн: фаза 06 в него не пишет,
она лишь сообщает о расхождении. Здесь сидит весь разбор аргументов, чтобы слэш-команда была
тонкой обёрткой и не зависела от того, как модель поймёт подкоманду.

Подкоманды:
  status                     что в мастере + какие дельты фич ещё не слиты
  diff <slug>                план операций (+ / ~ / =), ничего не пишет
  merge <slug> [--all]       слить дельту в мастер — либо СВЕРИТЬ её с ним (--master-first)
  edit --capability <сервис> заменить точную цитату в тексте мастера по подтверждённому плану
  remove <ID> --reason R     снять требование с указанием причины
  check                      гейт состава мастера (check_master_spec)
  migrate                    перенести плоский легаси-мастер (§Требования + §Сценарии) на ID

Режим — ФЛАГ КОМАНДЫ, а не ключ конфига: это выбор на одну операцию, и ждать перепинивания
политики прогона он не обязан.
  (без флага, дефолт)   мастер собирается ИЗ дельт: merge дописывает в него требования фичи.
  --master-first        мастер ведёт аналитик, дельта выделяется ИЗ него. Тогда merge в мастер
                        не пишет, а СВЕРЯЕТ: план слияния обязан быть пустым, любая операция
                        (+/~) — расхождение (exit 3). Требование действительно введено дельтой —
                        значит это обычное слияние: запусти без флага.

Присутствие задачи в мастере проверяется В ЛЮБОМ РЕЖИМЕ и печатается отчётом — до операции и
ещё раз после записи. Доки уезжают в архив только на ПОДТВЕРЖДЁННОМ merged; всё, что не
сошлось, — exit 3 с диагнозом и списком вариантов, выбирает пользователь.

Дельта — намерение. Перед записью merge сверяет task-plan.json фичи с кодом (impl_check.py) и
пишет итог в журнал мастера по задачам; часть плана в коде не найдена — exit 3 not-implemented
(`--allow-unimplemented` сливает с отметкой, что не сделано).

По успеху слияния/сверки доки фичи уезжают в <docs_base>/archive/ (archive.py; `--no-archive`
отключает) — ПОСЛЕ всей пачки: стори уносит свои fixes/, и фикс обязан быть слит до того.
Архивация — best-effort: её отказ не меняет код выхода самого слияния.

Политика forge-no-delivery: пишем только в рабочее дерево клона мастер-репо; коммит/push —
на пользователе.

Exit: 0 = ок, 2 = ошибка, 3 = нужно решение пользователя (неразрешённые modify).
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import re
import sys
from contextlib import ExitStack, redirect_stdout
from datetime import date
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(SCRIPT_DIR.parents[1] / "feature-pipeline" / "scripts"))

import check_master_spec as gate          # noqa: E402
import impl_check as IC                   # noqa: E402
import merge_delta_to_master as engine    # noqa: E402
import spec_grammar as SG                 # noqa: E402
import spec_map as SM                     # noqa: E402


def _skill_paths():
    import skill_paths
    return skill_paths


def _resolve(args) -> "tuple[Path, Path, str, dict]":
    """(project_root, spec_path, capability, spec_opts) — для команд над ОДНИМ мастером
    (remove/check/migrate). По карте с несколькими сервисами сервис обязан быть назван:
    молча взять «первый» значит снять требование не в той спеке."""
    root = Path(args.project_root).resolve()
    m = SM.confirmed(root)
    if m and not args.spec and not args.capability and len(m.get("capabilities") or {}) > 1:
        raise SM.MapError("в карте мастера несколько сервисов — укажи --capability "
                          f"({', '.join(sorted(m['capabilities']))})")
    spec_path, capability = engine.resolve_spec(root, args.capability, args.spec)
    return root, spec_path, capability, engine.spec_options(root)


def _prefix(opts: dict, cli: "str | None") -> str:
    return cli or opts.get("id_prefix") or engine.DEFAULT_ID_PREFIX


_GRAMMAR_CACHE: dict = {}


def grammar(root: Path, prefix: "str | None" = None, cap: "str | None" = None,
            m: "dict | None" = None) -> "SG.Grammar":
    """Профиль формы мастера (NATIVE ← детект ← policy.json).

    С подтверждённой картой детект берётся из неё — у каждого сервиса своя форма, и авто-скан
    всей базы (который и выбирал навигационный индекс мастером) не запускается.

    Перед первым обращением снимается ресерч формата (`analyze_spec --if-missing`): без него
    проект со своей спекой разбирался бы форже-грамматикой — то есть никак. Скан идемпотентен
    и по отпечатку мастера, поэтому дешёвый; его отказ не должен ронять команду, поэтому
    best-effort.
    """
    if m is not None and cap:
        key = f"{root}::{cap}"
        if key not in _GRAMMAR_CACHE:
            _GRAMMAR_CACHE[key] = SG.load_profile(
                root, detected={"grammar": SM.grammar_dict(m, cap), "confidence": 1.0,
                                "matches_native": False})
        g = _GRAMMAR_CACHE[key]
        if prefix and prefix != g.id_prefix:
            g.id_prefix = prefix
        return g
    key = str(root)
    if key not in _GRAMMAR_CACHE:
        try:
            import analyze_spec
            analyze_spec.ensure(root)
        except Exception:  # noqa: BLE001 — детект не поднялся: работаем на policy + NATIVE
            pass
        _GRAMMAR_CACHE[key] = SG.load_profile(root)
    g = _GRAMMAR_CACHE[key]
    if prefix and prefix != g.id_prefix:
        g.id_prefix = prefix
    return g


def _cap_grammar(root: Path, prefix: "str | None", cap: "str | None") -> "SG.Grammar":
    m = SM.confirmed(root)
    if m and cap in (m.get("capabilities") or {}):
        return grammar(root, prefix, cap, m)
    return grammar(root, prefix)


def _drop_cache(root: Path) -> None:
    for k in [k for k in _GRAMMAR_CACHE if k == str(root) or k.startswith(f"{root}::")]:
        _GRAMMAR_CACHE.pop(k, None)


def _where(root: Path, args, slug: str, sdd: Path, prefix: "str | None") -> dict:
    """Куда сливать ЭТУ дельту: {spec, cap, g, headings, map, why} либо {problem, error}.

    Подтверждённая карта — сервис дельты по карте. Без карты по-старому работаем ТОЛЬКО на
    однозначном мастере: в базе нет ничего, кроме настроенного пути. Иначе (репо спек с
    сервисами, навигационными индексами и т.п.) — сначала research: угадывать, в какой из
    файлов писать, merge не будет."""
    cli_cap = getattr(args, "capability", None)
    explicit = getattr(args, "spec", None)
    m = SM.confirmed(root)
    if m and not explicit:
        cap, why, cands = SM.delta_capability(m, slug, sdd, cli_cap)
        if cap is None:
            if cli_cap:
                return {"problem": "error",
                        "error": f"сервиса «{cli_cap}» в карте нет (есть: {', '.join(cands)})"}
            return {"problem": "no-capability", "candidates": cands,
                    "error": f"{why} — в спеку какого сервиса сливать, решаешь ты"}
        e = SM.entry_for(m, cap) or {}
        return {"spec": SM.spec_path(root, m, cap), "cap": cap,
                "g": grammar(root, prefix, cap, m),
                "headings": (e.get("requirements_heading"), e.get("audit_heading")),
                "map": m, "why": why}
    if not explicit:
        amb = SM.ambiguous(root)
        if amb:
            draft = SM.load(root)
            if draft:
                err = ("карта мастера не подтверждена (или снята с другой базы) — проверь "
                       "её и подтверди: /forge-spec research --confirm")
            else:
                names = ", ".join(Path(a).name for a in amb[:4]) + (" …" if len(amb) > 4 else "")
                err = (f"структура мастера не снята: в базе {len(amb)} файл(ов) помимо "
                       f"настроенного пути ({names}) — сначала /forge-spec research")
            return {"problem": "no-map", "error": err}
    spec_path, cap = engine.resolve_spec(root, cli_cap, explicit)
    return {"spec": spec_path, "cap": cap, "g": grammar(root, prefix), "headings": (None, None),
            "map": None, "why": None}


def _unsupported(g: "SG.Grammar", root: Path) -> int:
    """Единый отказ «форма мастера не описана профилем» — exit 3 (нужно решение человека)."""
    ok, why = g.supported()
    if ok:
        return 0
    print("✗ формат требований-мастера не описан профилем:", file=sys.stderr)
    for r in why:
        print(f"   - {r}", file=sys.stderr)
    print(g.describe(), file=sys.stderr)
    print("   Разбор и готовые команды: /forge-spec research", file=sys.stderr)
    return 3


def _features(root: Path) -> list[tuple[str, Path]]:
    """Дельты: [(slug, sdd.md)] из <docs_base>/feature-pipeline/.

    Два уровня, потому что фикс живёт ВНУТРИ папки своей стори:
      • дельта фичи   — <feature>/sdd.md            → slug 'STOR-100'
      • дельта фикса  — <feature>/fixes/<bug>/sdd.md → slug 'STOR-100/fixes/BUG-512'
    Фикс без известной стори лежит плоско (<bug>/sdd.md) и попадает в первый случай."""
    try:
        base = _skill_paths().feature_docs_dir(root)
    except Exception:  # noqa: BLE001
        return []
    if not base.exists():
        return []
    out = []
    for d in sorted(p for p in base.iterdir() if p.is_dir()):
        sdd = d / "sdd.md"
        if sdd.exists():
            out.append((d.name, sdd))
        fixes = d / "fixes"
        if fixes.is_dir():
            for f in sorted(p for p in fixes.iterdir() if p.is_dir()):
                fix_sdd = f / "sdd.md"
                if fix_sdd.exists():
                    out.append((f"{d.name}/fixes/{f.name}", fix_sdd))
    return out


def _short(slug: str, feats: list[tuple[str, Path]]) -> str:
    """Как звать дельту в подсказке пользователю. У фикса полный слаг — `STOR-100/fixes/BUG-512`
    (папка внутри стори), но `_targets` принимает и короткий ключ бага, пока он однозначен.
    Печатали при этом длинный: команда мерджа выглядела громоздко, хотя достаточно `BUG-512`."""
    if "/fixes/" not in slug:
        return slug
    bug = slug.rsplit("/fixes/", 1)[1]
    collisions = sum(1 for s, _ in feats if s.endswith(f"/fixes/{bug}") or s == bug)
    return bug if collisions == 1 else slug


def _provenance(slug: str) -> str:
    """Строка провенанса `[from: …]` для мастера. У дельты фикса первым токеном обязана стоять
    СТОРИ: провенанс парсится до первого пробела (find_spec_anchor._FROM_SLUG), и по нему потом
    ищется якорь следующего бага. 'STOR-100/fixes/BUG-512' → 'STOR-100 fix/BUG-512'."""
    if "/fixes/" in slug:
        story, bug = slug.split("/fixes/", 1)
        return f"{story} fix/{bug}"
    return slug


def _master_text(spec_path: Path) -> str:
    return spec_path.read_text(encoding="utf-8", errors="replace") if spec_path.exists() else ""


def _write_if_unchanged(spec_path: Path, before: str, after: str) -> bool:
    """Записать мастер, только если он не менялся с чтения: remove/migrate читали файл,
    ждали подтверждения и писали поверх — параллельный merge терялся целиком (SA-1).
    Под тем же замком, что и merge; запись атомарная."""
    with engine.master_lock(spec_path):
        if _master_text(spec_path) != before:
            print("✗ мастер изменился, пока шла операция (параллельный merge?) — ничего не "
                  "записано, повтори команду", file=sys.stderr)
            return False
        engine.write_master(spec_path, after)
    return True


def _remind(spec_path: Path) -> None:
    print(f"   Мастер: {spec_path}")
    print("   Коммит/push мастер-репо — на тебе, forge не коммитит.")


# ── подкоманды ─────────────────────────────────────────────────────────

def _in_master(master_text: str, slug: str, g: "SG.Grammar") -> "bool | None":
    """Помнит ли мастер эту задачу — по провенансу. None: формат провенанса не ведёт.

    Тем же пробником ищет след дельты судья (run_judge.check_spec), поэтому ответ у них один.
    Запрос строится от `_provenance(slug)`, а не от сырого слага: у дельты фикса провенанс —
    `<стори> fix/<баг>`, и поиск по `STOR-100/fixes/BUG-512` не нашёл бы ничего никогда.

    Гейтом это НЕ служит: у мастера с `provenance: none` тега нет и не будет, и блокировать по
    нему значило бы запретить такому проекту архивацию навсегда. Гейт — состояние дельты.
    """
    if getattr(g, "provenance", "from-bracket") == "none":
        return None
    return g.provenance_query(_provenance(slug)) in master_text


def _master_enabled(root: Path) -> bool:
    """docs.master.enabled — ведётся ли мастер вообще."""
    try:
        from _config_loader import load_project_config
        cfg = load_project_config(Path(root)) or {}
    except Exception:  # noqa: BLE001
        return False
    docs = cfg.get("docs") if isinstance(cfg, dict) else None
    master = (docs or {}).get("master") if isinstance(docs, dict) else None
    return bool((master or {}).get("enabled")) if isinstance(master, dict) else False


def _classify(kinds: list[str]) -> str:
    """Состояние дельты относительно мастера по плану операций."""
    if any(k == "add" for k in kinds):
        return "new"        # требований дельты в мастере нет
    if any(k == "modify" for k in kinds):
        return "drifted"    # дельта изменилась после слияния
    return "merged"


def _superseded(slug: str, sdd: Path, spec_path: Path, capability: str, prefix: str,
                g: "SG.Grammar | None", *, read_plan=None) -> "set[str]":
    """Названия требований стори, переписанные её СЛИТЫМИ фиксами (fixes/*/sdd.md).

    Фикс точечно правит требование стори, и после его слияния дельта стори с мастером
    расходится законно: считать её «drifted» значит навсегда запереть стори вне архива, а
    сливать её «~» — откатить правку фикса старым намерением."""
    if "/fixes/" in slug:
        return set()
    out: "set[str]" = set()
    for fix in sorted(sdd.parent.glob("fixes/*/sdd.md")):
        fslug = f"{slug}/fixes/{fix.parent.name}"
        text = fix.read_text(encoding="utf-8", errors="replace")
        if read_plan is None:
            if _state_of(fslug, fix, spec_path, capability, prefix, g) != "merged":
                continue
        else:
            plan = read_plan(fslug, text)
            if plan["status"] != "ok" or _classify(plan["kinds"]) != "merged":
                continue
        out |= {engine._norm(c["title"]) for c in engine.parse_delta(text)}
    return out


def _state_of(slug: str, sdd: Path, spec_path: Path, capability: str, prefix: str,
              g: "SG.Grammar | None" = None) -> str:
    """Состояние дельты по плану слияния (dry-run): new | drifted | merged | unknown-format.

    Ошибка разбора оставляет состояние неизвестным для архивации."""
    return _plan_state(slug, sdd, spec_path, capability, prefix, g)[0]


def _plan_state(slug: str, sdd: Path, spec_path: Path, capability: str, prefix: str,
                g: "SG.Grammar | None" = None) -> "tuple[str, dict]":
    """(состояние, план) — план нужен отчёту пост-проверки: ЧТО разошлось после записи."""
    plan = engine.merge(sdd, spec_path, engine.default_template(), slug, capability,
                        prefix=prefix, dry_run=True, grammar=g,
                        superseded=_superseded(slug, sdd, spec_path, capability, prefix, g))
    if plan["status"] == "unsupported":
        # Форму мастера не разобрали — «слито» это или нет, неизвестно. Врать «merged»
        # нельзя: на этом состоянии стоит гейт архивации, и требование уехало бы мимо мастера.
        return "unknown-format", plan
    if plan["status"] == "no-section":
        return "new", plan  # раздела требований нет — значит и требований дельты там нет
    if plan["status"] == "error":
        # Дубли названий — дельта не слита и слиться не может, пока человек не разведёт их:
        # «делать нечего» тут значило бы отпустить её в архив мимо мастера.
        return ("drifted" if plan.get("kind") == "duplicate-titles" else "unknown-format"), plan
    return _classify(plan.get("kinds", [])), plan


def delta_state(project_root, slug: str) -> str:
    """Публичный вход для archive.py: new | drifted | merged | unknown-format | no-master | no-delta.

    Архивация не имеет права утащить в архив дельту, которую мастер ещё не видел: доки уезжают
    из обхода `_features`, и требование пропало бы молча."""
    root = Path(project_root)
    if not _master_enabled(root):
        return "no-master"
    prefix = _prefix(engine.spec_options(root), None)
    for s, sdd in _features(root):
        if s != slug:
            continue
        try:
            w = _where(root, argparse.Namespace(capability=None, spec=None), s, sdd, prefix)
        except Exception:  # noqa: BLE001 — мастер не резолвится: гейт не давим
            return "unknown-format"
        if w.get("problem"):
            # Нет карты / сервис не выбран: слита ли дельта — НЕИЗВЕСТНО, архивация держит.
            return "unknown-format"
        return _state_of(s, sdd, w["spec"], w["cap"], prefix, w["g"])
    return "no-delta"


def _archive_one(root: Path, slug: str, dry_run: bool = False, planned_nested=()) -> dict:
    """Убрать доки сведённой/сверенной фичи в архив. Best-effort: отказ гейта архивации — не
    провал слияния (типичный отказ — сверку запустили посреди незавершённого прогона).

    Гейт состояния дельты архивация пересчитывает САМА: `assume_merged` честится только на
    dry-run, где мастер ещё не записан. На реальном переносе она смотрит на мастер, а не на
    слово вызывающего."""
    _ps = str(SCRIPT_DIR.parents[1] / "pipeline-state" / "scripts")
    if _ps not in sys.path:
        sys.path.insert(0, _ps)
    fail = {"ok": False, "target": None, "source": None}
    try:
        import archive
    except Exception as e:  # noqa: BLE001
        return dict(fail, error=f"архивация недоступна ({e})")
    try:
        res = archive.archive_feature(root, slug, dry_run=dry_run, assume_merged=dry_run,
                                      planned_nested=planned_nested, stable_target=True)
        return {"ok": True, "error": None, "target": res["target"], "source": res["source"]}
    except archive.Fail as e:
        return dict(fail, error=str(e).split("\n")[0].strip())
    except SystemExit:
        return dict(fail, error="манифест прогона нечитаем")


def cmd_status(args) -> int:
    root = Path(args.project_root).resolve()
    m = SM.confirmed(root)
    if m and not args.spec:
        return _status_map(root, m, args)
    if not args.spec:
        amb = SM.ambiguous(root)
        if amb:
            draft = SM.load(root)
            if args.json:
                print(json.dumps({"map": "draft" if draft else None, "ambiguous": amb,
                                  "features": [s for s, _ in _features(root)]},
                                 ensure_ascii=False, indent=2))
                return 0
            print(f"Требования-мастер: {SM.master_base(root)}")
            print(f"   структура не снята: в базе {len(amb)} файл(ов) помимо настроенного пути "
                  f"({', '.join(Path(a).name for a in amb[:4])}{' …' if len(amb) > 4 else ''})")
            print("   → /forge-spec research --confirm" if draft
                  else "   → /forge-spec research — снять карту мастера, потом --confirm")
            feats = _features(root)
            if feats:
                print(f"   дельт фич: {len(feats)} — слить их можно после подтверждения карты")
            return 0
    return _status_single(args)


def _status_map(root: Path, m: dict, args) -> int:
    """Статус по карте: по каждому сервису — сколько требований и какие дельты куда."""
    prefix = _prefix(engine.spec_options(root), args.id_prefix)
    caps = m.get("capabilities") or {}
    per: dict = {c: {"new": [], "drifted": [], "merged": [], "unknown-format": []} for c in caps}
    unassigned: list = []
    feats = _features(root)
    for slug, sdd in feats:
        cap, why, cands = SM.delta_capability(m, slug, sdd, args.capability)
        if cap is None:
            unassigned.append({"slug": slug, "why": why, "candidates": cands})
            continue
        g = grammar(root, prefix, cap, m)
        st = _state_of(slug, sdd, SM.spec_path(root, m, cap), cap, prefix, g)
        per[cap][st].append(slug)
    out = {}
    for cap in sorted(caps):
        sp = SM.spec_path(root, m, cap)
        g = grammar(root, prefix, cap, m)
        text = _master_text(sp)
        reqs = engine.parse_master(text, prefix, g) if text else []
        out[cap] = {"spec": str(sp), "exists": sp.exists(), "form": caps[cap].get("form"),
                    "requirements": len(reqs),
                    "sections_present": bool(caps[cap].get("sections_present")),
                    **{k.replace("-", "_"): v for k, v in per[cap].items()}}
    if args.json:
        print(json.dumps({"map": "confirmed", "base": m.get("base"), "capabilities": out,
                          "unassigned": unassigned}, ensure_ascii=False, indent=2))
        return 0
    print(f"Требования-мастер по карте ({len(caps)} сервис(ов)): {m.get('base')}")
    for cap, o in out.items():
        line = f"   [{cap}] {Path(o['spec']).name}: требований {o['requirements']}"
        if not o["sections_present"]:
            line += " (раздела требований нет — merge --ensure-sections)"
        print(line)
        for key, label in (("new", "НЕ слито"), ("drifted", "РАЗОШЛОСЬ"), ("merged", "актуально"),
                           ("unknown_format", "ФОРМАТ НЕ РАЗОБРАН")):
            if o[key]:
                print(f"      {label}: {', '.join(o[key])}")
    if unassigned:
        print(f"   без сервиса ({len(unassigned)}): "
              + ", ".join(u["slug"] for u in unassigned))
        u = unassigned[0]
        print(f"   → /forge-merge {_short(u['slug'], feats)} --capability <сервис>"
              f"   (кандидаты: {', '.join(u['candidates'][:6])})")
    todo = [s for o in out.values() for s in o["new"] + o["drifted"]]
    if todo:
        print(f"   → /forge-merge {_short(todo[0], feats)}   (или /forge-merge --all)")
    return 0


def _status_single(args) -> int:
    root, spec_path, capability, opts = _resolve(args)
    text = _master_text(spec_path)
    prefix = _prefix(opts, args.id_prefix)
    g = grammar(root, prefix)
    reqs = engine.parse_master(text, prefix, g) if text else []
    scen = sum(len(r["scenarios"]) for r in reqs)

    # «Слито» определяем ПЛАНОМ, а не подстрокой провенанса: отредактированная после merge
    # дельта провенанс сохраняет, но мастер уже расходится с ней.
    state: dict[str, list[str]] = {"new": [], "drifted": [], "merged": [], "unknown-format": []}
    seen: dict = {}
    for slug, sdd in _features(root):
        st = _state_of(slug, sdd, spec_path, capability, prefix, g)
        state[st].append(slug)
        seen[slug] = _in_master(text, slug, g)
    total = sum(len(v) for v in state.values())
    # План говорит «слито», а следа дельты в мастере нет — значит совпали названия, а не
    # происхождение. Молчать об этом нельзя: на «слито» стоит гейт архивации.
    ghosts = [sl for sl in state["merged"] if seen.get(sl) is False]

    if args.json:
        print(json.dumps({"spec": str(spec_path), "exists": spec_path.exists(),
                          "capability": capability, "requirements": len(reqs),
                          "scenarios": scen, "features": total,
                          "grammar_native": g.is_native(),
                          "grammar_supported": g.supported()[0],
                          "in_master": seen,
                          "new": state["new"], "drifted": state["drifted"],
                          "merged": state["merged"],
                          "unknown_format": state["unknown-format"]},
                         ensure_ascii=False, indent=2))
        return 0

    print(f"Требования-мастер [{capability}]: {spec_path}")
    if not spec_path.exists():
        print("   мастера ещё нет — создастся из шаблона при первом merge")
    else:
        print(f"   требований: {len(reqs)}, сценариев: {scen}")
    ok_fmt, why_fmt = g.supported()
    if not ok_fmt:
        print("   ФОРМАТ МАСТЕРА НЕ ОПИСАН ПРОФИЛЕМ: " + "; ".join(why_fmt))
        print("   → /forge-spec research — разбор формы спеки проекта")
    elif not g.is_native():
        print(f"   формат: свой (профиль проекта) — «{g.requirements_section[0] if g.requirements_section else 'без раздела'}», "
              f"{g.kind}/{g.scenario_style}; разбор: /forge-spec research")
    if not total:
        print("   дельт фич не найдено")
        return 0
    if state["new"]:
        print(f"   НЕ слито ({len(state['new'])} из {total}): {', '.join(state['new'])}")
    if state["drifted"]:
        print(f"   РАЗОШЛОСЬ после слияния ({len(state['drifted'])}): "
              f"{', '.join(state['drifted'])}")
    if state["merged"]:
        print(f"   актуально ({len(state['merged'])}): {', '.join(state['merged'])}")
    if ghosts:
        print(f"   ! провенанс не подтверждает ({len(ghosts)}): {', '.join(ghosts)} — "
              f"план говорит «актуально», следа дельты в мастере нет")
    if state["unknown-format"]:
        print(f"   ФОРМАТ МАСТЕРА НЕ РАЗОБРАН ({len(state['unknown-format'])}): "
              f"{', '.join(state['unknown-format'])}")
        print("   → /forge-spec research — снять профиль формата и применить его")
    todo = state["new"] + state["drifted"]
    if todo:
        first = _short(todo[0], _features(root))
        print(f"   → /forge-merge {first}   (или /forge-merge --all)")
        print(f"     мастер ведёт аналитик — сверка без записи: /forge-merge {first} --master-first")
    return 0


def _run_merge(args, slug: str, sdd: Path, spec_path: Path, capability: str,
               prefix: str, dry: bool, g: "SG.Grammar | None" = None,
               headings: "tuple" = (None, None), impl: "dict | None" = None) -> dict:
    return engine.merge(sdd, spec_path, engine.default_template(), _provenance(slug), capability,
                        prefix=prefix, dry_run=dry, allow_modify=args.allow_modify,
                        modify_ids=set(args.modify or []), grammar=g,
                        ensure=bool(getattr(args, "ensure_sections", False)), headings=headings,
                        impl=impl,
                        superseded=_superseded(slug, sdd, spec_path, capability, prefix, g))


def cmd_diff(args) -> int:
    root = Path(args.project_root).resolve()
    prefix = _prefix(engine.spec_options(root), args.id_prefix)
    targets = _targets(root, args)
    if targets is None:
        return 2
    rc = 0
    for slug, sdd in targets:
        w = _where(root, args, slug, sdd, prefix)
        if w.get("problem"):
            print(f"✗ {slug}: {w['error']}")
            for c in w.get("candidates") or []:
                print(f"     → /forge-spec diff {_short(slug, _features(root))} --capability {c}")
            rc = 2 if w["problem"] == "error" else (rc or 3)
            continue
        spec_path, capability, g = w["spec"], w["cap"], w["g"]
        if _unsupported(g, root):
            rc = rc or 3
            continue
        res = _run_merge(args, slug, sdd, spec_path, capability, prefix, dry=True, g=g,
                         headings=w["headings"])
        if res["status"] in ("unsupported", "no-section"):
            print(f"✗ {slug}: {res['error']}")
            rc = rc or 3
            continue
        if res["status"] == "error":
            print(f"✗ {slug}: {res['error']}")
            rc = 2
            continue
        print(f"{slug} → {spec_path.name}{f' [{capability}]' if w['map'] else ''}"
              f"{' (мастер будет создан из шаблона)' if res['created'] else ''}"
              f"{' (будет дописан раздел: ' + ', '.join(res['sections_added']) + ')' if res.get('sections_added') else ''}")
        for line in res["ops"] or ["   (в дельте нет требований)"]:
            print(f"   {line}")
        if args.master_first and _classify(res["kinds"]) != "merged":
            print("   ! расхождение с мастером — мастер первичен, дельту приводят к нему")
            rc = rc or 3
            continue
        if res["blocked"]:
            short = _short(slug, _features(root))
            print(f"   ! modify требует подтверждения: {', '.join(res['blocked'])}")
            print(f"     → /forge-merge {short} --allow-modify"
                  f"  (или --modify {res['blocked'][0]})")
            rc = rc or 3
    return rc


def _story_of(slug: str) -> "str | None":
    return slug.split("/fixes/", 1)[0] if "/fixes/" in slug else None


def _targets(root: Path, args) -> "list[tuple[str, Path]] | None":
    """Дельты для обработки. При --all — ВСЕ; актуальные отсеет план (kinds == same),
    иначе отредактированная после merge дельта никогда бы не переисследовалась."""
    feats = _features(root)
    if getattr(args, "all", False):
        if not feats and not args.json:
            print("Дельт фич не найдено.")
        return feats
    slug = getattr(args, "slug", None)
    if not slug:
        print("✗ укажи <slug> фичи или --all", file=sys.stderr)
        return None
    for s, p in feats:
        if s == slug:
            return [(s, p)]
    # Дельту фикса зовут по ключу бага ('BUG-512'), а лежит она внутри стори
    # ('STOR-100/fixes/BUG-512') — принимаем короткое имя, пока оно однозначно.
    short = [(s, p) for s, p in feats if s.endswith(f"/fixes/{slug}")]
    if len(short) == 1:
        return short
    if len(short) > 1:
        print(f"✗ «{slug}» неоднозначен — найден в нескольких стори: "
              f"{', '.join(s for s, _ in short)}. Укажи полный слаг.", file=sys.stderr)
        return None
    if args.sdd:
        return [(slug, Path(args.sdd))]
    print(f"✗ дельта «{slug}» не найдена (ожидался <docs>/feature-pipeline/{slug}/sdd.md "
          f"либо <docs>/feature-pipeline/<стори>/fixes/{slug}/sdd.md)", file=sys.stderr)
    return None


# ── отчёт о слиянии/сверке ─────────────────────────────────────────────

_STATE_WHY = {
    "new": "требований дельты в мастере нет",
    "drifted": "дельта разошлась с мастером после слияния",
    "merged": "дельта и мастер совпадают",
    "unknown-format": "форма мастера не разобрана — состояние неизвестно",
}

_PROBLEM_WHY = {
    "no-map": "структура мастера не снята",
    "no-capability": "не определено, в спеку какого сервиса сливать",
}


def _presence(v) -> str:
    if v is None:
        return "не определяется (формат мастера не ведёт провенанс)"
    return "да" if v else "нет"


def _choices(row: dict) -> list:
    """Варианты решения по диагнозу — и в текст отчёта, и в --json.

    Выбирает ПОЛЬЗОВАТЕЛЬ: ни один из них команда не применяет сама. Поэтому вариантов всегда
    несколько и среди них есть «ничего не сливать»: односложная подсказка читалась бы как
    указание, а это ровно то место, где угадывать нельзя."""
    slug, short = row["slug"], row["short"]
    p = row.get("problem")
    if p == "divergence":
        return [
            {"id": "align-delta", "slug": slug, "title": "Привести дельту к мастеру",
             "detail": "мастер первичен — правится sdd.md фичи, а не мастер", "command": None},
            {"id": "merge-anyway", "slug": slug,
             "title": "Всё-таки слить эти требования в мастер",
             "detail": "требование действительно введено дельтой",
             "command": f"/forge-merge {short}"},
            {"id": "archive-force", "slug": slug, "title": "Убрать доки мимо мастера",
             "detail": "требования останутся только в дельте — осознанный шаг",
             "command": f"/forge-archive put {short} --force --reason '<почему>'"},
        ]
    if p == "not-implemented":
        impl = row.get("impl") or {}
        return [
            {"id": "finish", "slug": slug, "title": "Доделать реализацию и слить потом",
             "detail": "в коде нет части плана задач: "
                       + "; ".join(r["id"] for r in impl.get("tasks", [])
                                   if r["status"] != "done"),
             "command": None},
            {"id": "merge-partial", "slug": slug,
             "title": "Слить с отметкой «реализовано частично»",
             "detail": "в журнал мастера уйдёт по строке на задачу: что есть в коде, чего нет",
             "command": f"/forge-merge {short} --allow-unimplemented"},
            {"id": "align-delta", "slug": slug, "title": "Сузить дельту до сделанного",
             "detail": "убрать из sdd.md требования, которых нет в коде, и слить остаток",
             "command": None},
        ]
    if p == "blocked-modify":
        blocked = row.get("blocked") or []
        return [
            {"id": "allow-modify", "slug": slug, "title": "Применить все ~ (modify)",
             "detail": "содержимое требований мастера заменится содержимым дельты",
             "command": f"/forge-merge {short} --allow-modify"},
            {"id": "modify-one", "slug": slug, "title": "Применить точечно",
             "detail": f"блокированы: {', '.join(blocked) or '—'}",
             "command": f"/forge-merge {short} --modify {blocked[0] if blocked else '<ID>'}"},
            {"id": "align-delta", "slug": slug, "title": "Привести дельту к мастеру",
             "detail": "мастер остаётся как есть", "command": None},
        ]
    if p == "no-map":
        return [
            {"id": "research", "slug": slug, "title": "Снять карту мастера",
             "detail": "какие сервисы, где чей файл, какой формы — пишется в ground/spec-map.json",
             "command": "/forge-spec research"},
            {"id": "confirm", "slug": slug, "title": "Подтвердить снятую карту",
             "detail": "после проверки; без подтверждения merge в такой мастер не пишет",
             "command": "/forge-spec research --confirm"},
        ]
    if p == "no-capability":
        out = [{"id": "capability", "slug": slug, "title": f"Слить в спеку сервиса «{c}»",
                "detail": "выбор запомнится в карте для этой дельты",
                "command": f"/forge-merge {short} --capability {c}"}
               for c in (row.get("candidates") or [])[:8]]
        out.append({"id": "map-module", "slug": slug, "title": "Сопоставить модуль кода сервису",
                    "detail": "дальше сервис дельты будет определяться по модулю сам",
                    "command": "/forge-spec research --map-module <модуль>=<сервис>"})
        return out
    if p == "no-section":
        cap = f" --capability {row['capability']}" if row.get("capability") else ""
        return [
            {"id": "ensure-sections", "slug": slug,
             "title": "Дописать раздел требований в конец мастера",
             "detail": "только заголовки в хвост файла; текст выше не меняется",
             "command": f"/forge-merge {short}{cap} --ensure-sections"},
            {"id": "edit", "slug": slug, "title": "Изменить формулировку в тексте мастера",
             "detail": "отдельная правка по цитате с предпросмотром; дельта останется на сверку",
             "command": f"/forge-spec edit{cap} --before '<цитата>' --after '<новый текст>'"},
            {"id": "set-spec", "slug": slug, "title": "Выбрать другой файл мастера сервиса",
             "detail": "если требования этого сервиса живут не в этом файле",
             "command": "/forge-spec research --set <сервис>=<путь>"},
        ]
    if p == "unknown-format":
        return [
            {"id": "research", "slug": slug, "title": "Снять профиль формы мастера",
             "detail": "без него движок не разбирает чужую спеку и не пишет в неё",
             "command": "/forge-spec research"},
        ]
    if p == "not-confirmed":
        return [
            {"id": "diff", "slug": slug, "title": "Посмотреть, что осталось несведённым",
             "detail": "мастер записан, но проверка не подтвердила требования",
             "command": f"/forge-spec diff {short}"},
            {"id": "research", "slug": slug, "title": "Снять профиль формы мастера",
             "detail": "разбор мог не увидеть только что записанное",
             "command": "/forge-spec research"},
            {"id": "archive-force", "slug": slug, "title": "Заархивировать осознанно",
             "detail": "доки уедут, хотя присутствие в мастере не подтверждено",
             "command": f"/forge-archive put {short} --force --reason '<почему>'"},
        ]
    return []


def _print_choices(r: dict) -> None:
    ch = _choices(r)
    if not ch:
        return
    print(f"     ! нужно решение — {r['problem']}")
    for i, c in enumerate(ch, 1):
        print(f"        {i}) {c['title']} ({c['detail']})")
        if c["command"]:
            print(f"           {c['command']}")
    print("        Выбор за тобой: forge сам не выбирает.")


def _print_report(rows: list, verify: bool, dry: bool) -> None:
    """Отчёт печатается ВСЕГДА, в обоих режимах и при любом исходе.

    Пользователь обязан видеть три вещи по каждой задаче: помнит ли её мастер, что стало с
    мастером и что стало с доками. Раньше гладкий прогон печатал только «✅ добавлено N» —
    и вопрос «а доехало ли требование до мастера» оставался без ответа."""
    mode = "сверка (--master-first)" if verify else "слияние"
    if dry:
        mode += ", dry-run"
    specs = {(r.get("spec"), r.get("capability")) for r in rows if r.get("spec")}
    head = f"\nОтчёт /forge-merge — {mode}"
    if len(specs) == 1:
        sp, cap = next(iter(specs))
        head += f"     мастер: {sp} [{cap}]"
    print(head)
    for r in rows:
        print(f"\n  {r['short']}")
        if len(specs) > 1 and r.get("spec"):
            print(f"     мастер-файл: {r['spec']} [{r['capability']}]")
        if r["problem"] == "error":
            print(f"     ✗ {r['error']}")
            continue
        if r["problem"] and r["problem"] != "error" and r.get("error"):
            print(f"     ✗ {r['error']}")
        if r["problem"] in _PROBLEM_WHY:
            # Куда сливать — не определено: присутствие и состояние дельты мерить не к чему.
            print(f"     мастер:      {r['master_note']}")
            print(f"     доки:        {r['docs_note']}")
            _print_choices(r)
            continue
        was, now = r["in_master_before"], r["in_master_after"]
        line = _presence(was)
        if now is not None and now != was:
            line += f" → {_presence(now)}"
        print(f"     в мастере:   {line}")
        st, after = r["delta_state_before"], r["delta_state_after"]
        arrow = f" → {after}" if after and after != st else ""
        # Поясняем ИТОГОВОЕ состояние: после стрелки пояснение к исходному читалось бы как
        # противоречие («new → merged — требований дельты в мастере нет»).
        final = after or st
        print(f"     дельта:      {st}{arrow} — {_STATE_WHY.get(final, final)}")
        impl = r.get("impl")
        if impl:
            print(f"     код:         {IC.summary(impl)}")
            for t in impl.get("tasks") or []:
                print(f"        {'✓' if t['status'] == 'done' else '✗'} {IC.task_line(t)}")
        print(f"     мастер:      {r['master_note']}")
        print(f"     доки:        {r['docs_note']}")
        if r["ops"] and (r["problem"] or r["master_written"] or dry):
            for op in r["ops"]:
                print(f"        {op}")
        if dry and r["patch"]:
            print("\n".join(r["patch"]))
        if r.get("after_ops"):
            print("     после записи разбор видит:")
            for op in r["after_ops"]:
                print(f"        {op}")
        _print_choices(r)
    tally = {k: sum(1 for r in rows if r.get("did") == k)
             for k in ("merged", "verified", "actual", "skipped")}
    todo = sum(1 for r in rows if r["problem"] and r["problem"] != "error")
    errs = sum(1 for r in rows if r["problem"] == "error")
    arch = sum(1 for r in rows if r["archived"])
    print(f"\nИтог: слито {tally['merged']}, сверено {tally['verified']}, "
          f"актуально {tally['actual']}, отменено {tally['skipped']}, "
          f"требует решения {todo}, ошибок {errs}; доки в архив — {arch}.")


def _row(slug: str, short: str) -> dict:
    return {"slug": slug, "short": short,
            "in_master_before": None, "in_master_after": None,
            "delta_state_before": None, "delta_state_after": None,
            "ops": [], "added": [], "modified": [], "blocked": [],
            "master_written": False, "archived": False, "archive_target": None,
            "archive_error": None, "archive_planned": False, "archive_eligible": False,
            "patch": [], "problem": None, "error": None, "did": None,
            "master_note": "не тронут", "docs_note": "остались на месте",
            "spec": None, "capability": None, "candidates": [], "impl": None,
            "after_ops": []}


def _digest(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


def _optional_bytes(path: Path) -> "bytes | None":
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _archive_batch(root, rows, *, dry, disabled):
    if disabled:
        for row in rows:
            if row["archive_eligible"]:
                row["docs_note"] = "остались на месте (--no-archive)"
        return
    eligible = {row["slug"]: row for row in rows if row["archive_eligible"]}
    for slug, row in eligible.items():
        if _story_of(slug) in eligible:
            continue
        a = _archive_one(root, slug, dry_run=dry, planned_nested=eligible)
        row.update(archive_planned=dry and a["ok"], archived=not dry and a["ok"],
                   archive_target=a["target"], archive_error=a["error"])
        if a["ok"]:
            row["docs_note"] = f"{'dry-run: ' if dry else ''}{a['source']} → {a['target']}"
        else:
            row["docs_note"] = f"остались на месте: {a['error']}  (/forge-archive put {row['short']})"
    for slug, row in eligible.items():
        story = _story_of(slug)
        if story not in eligible:
            continue
        host = eligible[story]
        for key in ("archive_planned", "archived", "archive_target", "archive_error"):
            row[key] = host[key]
        if host["archived"] or host["archive_planned"]:
            prefix = "dry-run: уедут" if dry else "уехали"
            row["docs_note"] = f"{prefix} вместе со стори {story} → {host['archive_target']}"
        else:
            row["docs_note"] = f"остались на месте вместе со стори {story}: {host['archive_error']}"


def _prepare_batch(root, args, feats, targets):
    prefix = _prefix(engine.spec_options(root), args.id_prefix)
    rows, writes, originals, current, bindings, sources = [], {}, {}, {}, {}, {}
    opts = dict(allow_modify=args.allow_modify, modify_ids=set(args.modify or []),
                ensure=args.ensure_sections)
    template = engine.default_template()
    spec_map_path = SM.map_path(root)
    sources[spec_map_path] = _optional_bytes(spec_map_path)

    for slug, sdd in targets:
        row = _row(slug, _short(slug, feats))
        rows.append(row)
        w = _where(root, args, slug, sdd, prefix)
        if w.get("problem"):
            row.update(problem=w["problem"], error=w["error"],
                       candidates=w.get("candidates") or [], delta_state_before="unknown-format")
            continue

        spec, cap, g = w["spec"], w["cap"], w["g"]
        target = Path(spec).resolve()
        row.update(spec=str(spec), capability=cap)
        if target not in originals:
            originals[target] = _optional_bytes(target)
            blob = originals[target]
            current[target] = blob.decode("utf-8") if blob is not None else None
        previous = current[target]
        delta = sdd.read_bytes()
        task_file = sdd.with_name(IC.PLAN_NAME)
        try:
            task = _optional_bytes(task_file)
        except OSError as exc:
            row.update(problem="invalid-plan", error=f"{IC.PLAN_NAME} нечитаем: {exc}")
            continue
        sources[sdd] = delta
        sources[task_file] = task
        bindings[slug] = {"sdd": str(sdd.resolve()), "delta": _digest(delta),
                          "task_plan": _digest(task) if task is not None else None,
                          "target": str(target), "grammar": g.signature(), "headings": w["headings"],
                          "nested": {}}
        row["in_master_before"] = _in_master(previous or "", slug, g)

        def read_fix(fslug, text):
            bindings[slug]["nested"][fslug] = _digest(text.encode("utf-8"))
            return engine.plan_merge(text, previous, spec, template, fslug, cap, prefix=prefix, grammar=g)

        superseded = _superseded(slug, sdd, spec, cap, prefix, g, read_plan=read_fix)
        raw = delta.decode("utf-8")
        impl = row["impl"] = IC.check(root, sdd.parent, slug.split("/")[-1])
        if _optional_bytes(task_file) != task:
            row.update(problem="stale-plan", error="task-plan изменился при проверке")
            continue
        result = engine.plan_merge(raw, previous, spec, template, _provenance(slug), cap,
                                   prefix=prefix, grammar=g, headings=w["headings"], impl=impl,
                                   superseded=superseded, **opts)
        status = result["status"]
        if status not in ("ok", "blocked"):
            problem = {"unsupported": "unknown-format", "no-section": "no-section"}.get(status, "error")
            row.update(problem=problem, error=result["error"], ops=result.get("ops") or [],
                       delta_state_before="new" if status == "no-section" else "unknown-format")
            continue

        row.update(ops=result["ops"], blocked=result["blocked"])
        state = row["delta_state_before"] = _classify(result["kinds"])
        if args.master_first and state != "merged":
            row.update(problem="divergence", master_note="не тронут (режим сверки — мастер первичен)")
            continue
        if impl["status"] == "invalid-plan" or (
                impl["status"] in ("partial", "not-implemented")
                and (state != "merged" or not args.no_archive) and not args.allow_unimplemented):
            row.update(problem="invalid-plan" if impl["status"] == "invalid-plan" else "not-implemented",
                       error=IC.summary(impl), master_note="не тронут (реализация не подтверждена кодом)")
            continue
        if row["blocked"] and not args.master_first:
            row["problem"] = "blocked-modify"
        text = result.get("text")
        if not args.master_first and text is not None and text != previous:
            current[target] = text
            row.update(added=result["added"], modified=result["modified"],
                       patch=list(difflib.unified_diff((previous or "").splitlines(), text.splitlines(),
                                                       fromfile=str(spec), tofile=str(spec), lineterm="")),
                       did="dry-run", master_note=(f"план записи: добавлено {len(result['added'])}, "
                                                   f"изменено {len(result['modified'])}"
                                                   + (", будет дописан раздел: " + ", ".join(result["sections_added"])
                                                      if result["sections_added"] else "")))
            writes[slug] = (target, text, w, prefix, result["sections_added"])
        elif state == "merged":
            row.update(did="verified" if args.master_first else "actual",
                       master_note=("не тронут (сверка прошла — дельта совпадает с мастером)"
                                    if args.master_first else "не тронут (мастер актуален, делать нечего)"))
        row["archive_eligible"] = row["problem"] is None and (state == "merged" or slug in writes)

    _archive_batch(root, rows, dry=True, disabled=args.no_archive)
    identity = {"inputs": bindings, "master": {str(p): _digest(b) if b is not None else None
                                                for p, b in originals.items()},
                "map": _digest(sources[spec_map_path]) if sources[spec_map_path] is not None else None,
                "root": str(root),
                "mode": args.master_first, "modify": sorted(opts["modify_ids"]),
                "allow_modify": opts["allow_modify"], "ensure_sections": opts["ensure"],
                "no_archive": args.no_archive, "allow_unimplemented": args.allow_unimplemented,
                "batch": args.all, "rows": rows}
    plan_id = _digest(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    return rows, writes, originals, plan_id, sources


def _apply_batch(root, args, rows, writes, targets):
    by_slug = dict(targets)
    failed_targets = set()
    for row in rows:
        row["archive_eligible"] = row["archive_planned"]
        row["archive_planned"] = False
        slug = row["slug"]
        if slug not in writes:
            continue
        target, text, w, prefix, sections = writes[slug]
        if target in failed_targets:
            row.update(problem="error", archive_eligible=False,
                       error="предыдущая дельта для того же мастера завершилась ошибкой")
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            engine.write_master(target, text)
            row.update(master_written=True,
                       master_note=f"записано: добавлено {len(row['added'])}, изменено {len(row['modified'])}",
                       did="merged" if row["problem"] is None else None)
            if w["map"] is not None:
                if sections:
                    SM.mark_sections(root, w["cap"])
                SM.bind_delta(root, slug, w["cap"])
            row["in_master_after"] = _in_master(_master_text(target), slug, w["g"])
            row["delta_state_after"], after = _plan_state(slug, by_slug[slug], target,
                                                          w["cap"], prefix, w["g"])
            if row["problem"] is None and row["delta_state_after"] != "merged":
                row.update(problem="not-confirmed", archive_eligible=False,
                           after_ops=[op for op in after.get("ops") or [] if not op.startswith("=")],
                           error="мастер ЗАПИСАН, но перечитанный разбор видит расхождение — "
                                 "записанное не удаляй, не переноси и не переписывай руками")
        except (ValueError, OSError, SM.MapError) as exc:
            failed_targets.add(target)
            row.update(problem="error", archive_eligible=False, error=str(exc))
    _archive_batch(root, rows, dry=False, disabled=args.no_archive)


def _merge_report(rows, args, rc, *, plan_id=None, problem=None, error=None, preview=False):
    first = next((r for r in rows if r.get("spec")), {})
    if args.json:
        print(json.dumps({"mode": "master-first" if args.master_first else "delta-first",
                          "spec": first.get("spec"), "capability": first.get("capability"),
                          "dry_run": preview, "exit": rc, "plan_id": plan_id,
                          "problem": problem, "error": error,
                          "features": [{k: v for k, v in r.items()
                                        if k not in ("master_note", "docs_note", "archive_eligible")} for r in rows],
                          "choices": [c for r in rows for c in _choices(r)]},
                         ensure_ascii=False, indent=2))
    else:
        if problem:
            print(f"✗ {problem}: {error}")
        if plan_id:
            print(f"plan_id={plan_id}")
        if rows:
            _print_report(rows, args.master_first, preview)
        if not preview:
            for spec in dict.fromkeys(r["spec"] for r in rows if r.get("spec")):
                _remind(Path(spec))
    return rc


def cmd_merge(args) -> int:
    root = Path(args.project_root).resolve()
    if not _master_enabled(root):
        if args.plan_id and not args.dry_run:
            return _stale_merge([], args, None)
        return _merge_report([], args, 3, problem="master-disabled",
                             error="требования-мастер выключен (docs.master.enabled=false)",
                             preview=args.dry_run)
    targets = _targets(root, args)
    if targets is None:
        if args.plan_id and not args.dry_run:
            return _stale_merge([], args, None)
        return _merge_report([], args, 2, problem="no-delta", error="не найдена дельта для слияния",
                             preview=args.dry_run)
    feats = _features(root)
    rows, writes, originals, plan_id, _ = _prepare_batch(root, args, feats, targets)
    if args.dry_run:
        return _merge_report(rows, args, _merge_exit(rows), plan_id=plan_id, preview=True)
    if args.plan_id and args.plan_id != plan_id:
        return _stale_merge(rows, args, plan_id)
    if not writes and not any(row["archive_planned"] for row in rows):
        return _merge_report(rows, args, _merge_exit(rows), plan_id=plan_id)
    if not args.plan_id and not args.yes:
        prompt = sys.stderr if args.json else sys.stdout
        with redirect_stdout(prompt):
            print(f"plan_id={plan_id}")
            _print_report(rows, args.master_first, True)
        if not _confirm(f"Применить план {plan_id}?", prompt):
            return _merge_report([], args, 3, plan_id=plan_id, problem="cancelled",
                                 error="применение отменено")

    # Lock shared masters in canonical path order. Re-plan before any write to
    # detect a changed target, map, delta, evidence, or batch membership.
    with ExitStack() as locks:
        for path in sorted({*originals, SM.map_path(root).resolve()}):
            locks.enter_context(engine.master_lock(path))
        if not _master_enabled(root):
            return _stale_merge([], args, None)
        latest = _targets(root, args)
        if latest is None:
            return _stale_merge([], args, None)
        _GRAMMAR_CACHE.clear()
        rows, writes, _, current_id, sources = _prepare_batch(root, args, _features(root), latest)
        if current_id != plan_id:
            return _stale_merge(rows, args, current_id)
        if any(_optional_bytes(path) != original for path, original in (sources | originals).items()):
            return _stale_merge([], args, None)
        if any(Path(w["spec"]).resolve() != target for target, _, w, _, _ in writes.values()):
            return _stale_merge([], args, None)
        if args.plan_id:
            import forge_events
            consent = forge_events.approval(root, f"merge-plan-{plan_id}")
            if not consent or forge_events.consent_quote_problem(consent.get("evidence") or ""):
                return _merge_report(rows, args, 3, plan_id=plan_id, problem="approval-required",
                                     error=f"нужно подтверждение merge-plan-{plan_id}", preview=True)
        _apply_batch(root, args, rows, writes, latest)
    return _merge_report(rows, args, _merge_exit(rows), plan_id=plan_id)


def _merge_exit(rows):
    if any(row["problem"] == "error" for row in rows):
        return 2
    return 3 if any(row["problem"] for row in rows) else 0


def _stale_merge(rows, args, plan_id):
    return _merge_report(rows, args, 3, plan_id=plan_id, problem="stale-plan",
                         error="входы или план изменились, требуется новый предпросмотр",
                         preview=True)


def cmd_edit(args) -> int:
    """Replace one unambiguous passage in the confirmed master without parsing its prose."""
    root = Path(args.project_root).resolve()
    if args.spec or not args.capability or not args.before.strip():
        print("Укажи --capability из карты и непустой фрагмент --before.")
        return 2
    m = SM.confirmed(root)
    if not _master_enabled(root) or not m:
        print("Для правки нужен включённый мастер и подтверждённая карта (/forge-spec research).")
        return 3
    target = SM.spec_path(root, m, args.capability).resolve()
    if target.suffix.lower() != ".md" or not target.is_file():
        print(f"Ожидается существующий файл спецификации Markdown: {target}")
        return 2

    def still_mapped():
        current = SM.confirmed(root)
        return (_master_enabled(root) and current == m
                and SM.spec_path(root, current, args.capability).resolve() == target)

    with ExitStack() as locks:
        for path in sorted({target, SM.map_path(root).resolve()}):
            locks.enter_context(engine.master_lock(path))
        if not still_mapped():
            print("stale-plan: карта мастера изменилась, повтори предпросмотр.")
            return 3
        original = target.read_bytes()
        text = original.decode("utf-8")
        identity = [str(root), str(target), args.capability, m, _digest(original),
                    args.before, args.after]
        plan_id = _digest(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        if args.plan_id is not None and args.plan_id != plan_id:
            print("stale-plan: файл, карта или замена изменились, повтори предпросмотр.")
            return 3

        # MCP master_read normalizes CRLF to LF. Match either spelling, retaining the
        # exact bytes outside the selected passage (including mixed line endings).
        lines = args.before.replace("\r\n", "\n").split("\n")
        anchor = re.compile(r"(?:\r\n|(?<!\r)\n)".join(re.escape(line) for line in lines))
        match = anchor.search(text)
        if not match or anchor.search(text, match.start() + 1):
            print("Исходный фрагмент должен встречаться ровно один раз. Уточни цитату из мастера.")
            return 3
        newline = re.search(r"\r?\n", match.group()) or re.search(r"\r?\n", text)
        replacement = args.after.replace("\r\n", "\n").replace("\n", newline.group() if newline else "\n")
        edited = text[:match.start()] + replacement + text[match.end():]
        if edited == text:
            print("Текст уже совпадает, запись не требуется.")
            return 0
        key = f"edit-plan-{plan_id}"
        if args.plan_id is None:
            for line in difflib.unified_diff(text.splitlines(True), edited.splitlines(True),
                                             fromfile=str(target), tofile=str(target)):
                if line.endswith("\n"):
                    print(line, end="")
                else:
                    print(line + "\n\\ No newline at end of file")
            print(f"plan_id={plan_id}\nДля применения нужно согласие {key}.")
            return 0
        import forge_events
        consent = forge_events.approval(root, key)
        if not consent or forge_events.consent_quote_problem(consent.get("evidence") or ""):
            print(f"approval-required: нужно подтверждение {key}.")
            return 3
        if not still_mapped() or target.read_bytes() != original:
            print("stale-plan: мастер изменился, повтори предпросмотр.")
            return 3
        engine.write_master(target, edited.encode("utf-8"))
    print(f"Правка применена: {target}")
    return 0


def cmd_remove(args) -> int:
    root, spec_path, capability, opts = _resolve(args)
    prefix = _prefix(opts, args.id_prefix)
    if not spec_path.exists():
        print(f"✗ мастера нет: {spec_path}", file=sys.stderr)
        return 2
    g = _cap_grammar(root, prefix, capability)
    if _unsupported(g, root):
        return 3
    text0 = _master_text(spec_path)
    res = engine.remove_requirement(text0, args.req_id,
                                    reason=args.reason, today=date.today().isoformat(),
                                    prefix=prefix, grammar=g)
    if res["status"] != "ok":
        print(f"✗ {res['error']}", file=sys.stderr)
        return 2
    if not args.yes and not _confirm(f"Снять {args.req_id} «{res['title']}»?"):
        print("отменено")
        return 0
    if not _write_if_unchanged(spec_path, text0, res["text"]):
        return 2
    print(f"✅ снято {res['removed']} «{res['title']}» — причина в журнале изменений")
    _remind(spec_path)
    return 0


def cmd_research(args) -> int:
    """Ресерч СТРУКТУРЫ мастера: какие сервисы, где чей файл, какой формы.

    Пишет карту `ground/spec-map.json` (черновик) — в мастер не пишет ничего. Человек её
    проверяет, правит (`--set/--ignore/--map-module`) и подтверждает (`--confirm`); merge в
    неоднозначный мастер идёт только по подтверждённой карте.

    Exit: 0 — карта подтверждена / мастер однозначен; 3 — черновик ждёт решения; 2 — ошибка.
    """
    root = Path(args.project_root).resolve()
    try:
        import analyze_spec
    except Exception as e:  # noqa: BLE001
        print(f"✗ детектор недоступен: {e}", file=sys.stderr)
        return 2

    if args.apply_research:
        raw = Path(args.apply_research)
        try:
            research = json.loads(raw.read_text(encoding="utf-8") if raw.exists()
                                  else args.apply_research)
        except (OSError, json.JSONDecodeError, ValueError) as e:
            print(f"✗ не читается JSON ресерчера: {e}", file=sys.stderr)
            return 2
        path = analyze_spec.out_path(root)
        result = analyze_spec.load_cache(path) or analyze_spec.analyze(root)
        result["research"] = research
        result = analyze_spec._apply_research(result, research)
        analyze_spec.write(result, path)
        _drop_cache(root)
        print(analyze_spec.describe(result))
        return 0

    edits = bool(args.confirm or args.set or args.ignore or args.map_module)
    try:
        if edits:
            m = SM.load(root)
            for spec in args.set or []:
                cap, _, rel = spec.partition("=")
                if not cap or not rel:
                    raise SM.MapError(f"--set ждёт <сервис>=<путь>, получено «{spec}»")
                m = SM.set_spec(root, cap.strip(), rel.strip())
            for rel in args.ignore or []:
                m = SM.add_ignore(root, rel.strip())
            for spec in args.map_module or []:
                mod, _, cap = spec.partition("=")
                if not mod or not cap:
                    raise SM.MapError(f"--map-module ждёт <модуль>=<сервис>, получено «{spec}»")
                m = SM.map_module(root, mod.strip(), cap.strip())
            if args.confirm:
                m = SM.confirm(root)
        else:
            prev = SM.load(root)
            m = SM.build(root, prev=None if args.refresh else prev, only=args.capability)
            if prev and prev.get("status") == "confirmed" and _same_structure(prev, m) \
                    and prev.get("base") == m.get("base"):
                m["status"] = "confirmed"
                m["confirmed_at"] = prev.get("confirmed_at")
            SM.save(root, m)
            # Профиль формы для однозначного мастера (одиночный файл по настроенному пути) —
            # как раньше: им пользуются гейт состава и судья.
            try:
                analyze_spec.ensure(root, refresh=args.refresh)
            except Exception:  # noqa: BLE001
                pass
    except SM.MapError as e:
        print(f"✗ {e}", file=sys.stderr)
        return 2
    _drop_cache(root)

    if args.json:
        print(json.dumps(m, ensure_ascii=False, indent=2))
    else:
        print(SM.describe(m, SM.map_path(root)))
    if m.get("status") == "confirmed":
        return 0
    return 0 if (m.get("layout") == "empty" or not SM.ambiguous(root)) and not edits else 3


def _same_structure(a: dict, b: dict) -> bool:
    """Карта по сути та же: те же сервисы, файлы и формы — подтверждение переживает рескан."""
    def sig(m):
        return sorted((c, e.get("spec"), e.get("form"))
                      for c, e in (m.get("capabilities") or {}).items())
    return sig(a) == sig(b)


def cmd_check(args) -> int:
    root, spec_path, capability, opts = _resolve(args)
    # Phase 0 v2 refactor: убран хардкод ground/pipeline.json — gate._cfg делает
    # двойной рид policy.json → pipeline.json через load_project_config.
    policy = gate._load_policy(None, args.policy, root)
    prefix, floor, profile = gate._load_spec_opts(None, args.id_prefix, None, root)
    foreign = SM.is_foreign(root, spec_path)
    if foreign:
        profile = "detected"          # состав чужой спеки не форжев — проверяем только требования
    v = gate.check(spec_path, policy, id_prefix=prefix, scenario_floor=floor,
                   grammar=_cap_grammar(root, prefix, capability), profile=profile,
                   foreign=foreign)
    if args.json:
        print(json.dumps(v, ensure_ascii=False, indent=2))
    else:
        print(f"Master spec check [{policy}, {v['requirements']} требований]: "
              f"{'✓ PASS' if v['status'] == 'pass' else '✗ FAIL'}")
        for e in v["errors"]:
            print(f"  ✗ {e}")
        for w in v["warnings"]:
            print(f"  · warn: {w}")
    return 0 if v["status"] == "pass" else 2


_LEGACY_REQ = re.compile(r"^\s*[-*]\s+(.*)$")


def cmd_migrate(args) -> int:
    """Плоский легаси-мастер (§Требования списком + §Сценарии списком) → блоки с ID.

    Сценарии привязываются к требованию по совпадению провенанса `[from: <feature> ...]`.
    Сценарии без пары уходят в требование-хвост, чтобы ничего не потерять молча.

    Только для форже-родной формы: переписать чужой мастер в форже-грамматику — это не
    миграция, а подмена формата проекта.
    """
    root, spec_path, capability, opts = _resolve(args)
    prefix = _prefix(opts, args.id_prefix)
    if not spec_path.exists():
        print(f"✗ мастера нет: {spec_path}", file=sys.stderr)
        return 2
    g = _cap_grammar(root, prefix, capability)
    if not g.is_native():
        print("✗ у проекта своя форма мастера — migrate её не переписывает:", file=sys.stderr)
        print(g.describe(), file=sys.stderr)
        print("   Легаси-переход на ID имеет смысл только для форже-родного формата.",
              file=sys.stderr)
        return 3
    text = _master_text(spec_path)
    if engine.parse_master(text, prefix):
        print("Мастер уже в формате требований с ID — миграция не нужна.")
        return 0

    lines = text.splitlines()
    req_span = engine._h2_span(lines, engine._SEC_REQUIREMENTS)
    scen_span = engine._h2_span(lines, engine._SEC_SCENARIOS_LEGACY)
    if req_span is None:
        print("✗ не найден раздел требований — нечего мигрировать", file=sys.stderr)
        return 2

    def _items(span):
        if span is None:
            return []
        return [l for l in lines[span[0] + 1:span[1]]
                if _LEGACY_REQ.match(l) and l.strip() not in ("-", "*")]

    reqs = [l for l in _items(req_span) if not engine._GWT.search(l)]
    scens = [l for l in _items(scen_span) if engine._GWT.search(l)]

    def _feat(s: str) -> str:
        m = re.search(r"\[from:\s*([^\s\]]+)", s)
        return m.group(1) if m else ""

    blocks, used = [], set()
    for n, r in enumerate(reqs, 1):
        title = engine._FROM_TAG.sub("", _LEGACY_REQ.match(r).group(1)).strip(" .")
        tags = engine._tags(r)
        mine = [s for s in scens if _feat(s) and _feat(s) == _feat(r)]
        used.update(id(s) for s in mine)
        blocks += [""] + engine.render_requirement(
            f"{prefix}-{n:04d}", title, title, [s.strip() for s in mine], tags)
    orphans = [s for s in scens if id(s) not in used]
    if orphans:
        blocks += [""] + engine.render_requirement(
            f"{prefix}-{len(reqs) + 1:04d}", "Требуется уточнение (перенесённые сценарии)",
            "Сценарии легаси-мастера без привязки к требованию — разнести по требованиям вручную.",
            [s.strip() for s in orphans], [])

    head = lines[req_span[0]]
    if "и сценарии" not in head.lower():
        head = re.sub(r"^(#{2}\s*\d*\.?\s*).*$", r"\1Требования и сценарии (Requirements)", head)
    new_section = [head, "Накопленный перечень требований капабилити: одно требование —"
                         " один подзаголовок с ID и вложенными сценариями."] + blocks + [""]

    first, second = sorted([req_span, scen_span or req_span], key=lambda s: s[0])
    out = lines[:first[0]] + new_section
    if scen_span is not None and scen_span != req_span:
        mid = lines[first[1]:second[0]] if first[1] < second[0] else []
        out += mid + lines[second[1]:]
    else:
        out += lines[first[1]:]

    if args.dry_run:
        print("\n".join(new_section))
        print(f"\n(dry-run: перенесено требований {len(reqs)}, сценариев "
              f"{len(scens)}, без пары {len(orphans)})")
        return 0
    if not _write_if_unchanged(spec_path, text, "\n".join(out) + "\n"):
        return 2
    print(f"✅ мигрировано: требований {len(reqs)}, сценариев {len(scens)}"
          f"{f', без пары {len(orphans)}' if orphans else ''}")
    print("   Проверь результат: /forge-spec check")
    _remind(spec_path)
    return 0


def _confirm(question: str, stream=None) -> bool:
    """Вопрос идёт в `stream` (дефолт stdout). При --json — в stderr: приглашение в stdout
    сделало бы вывод команды неразбираемым."""
    try:
        print(f"{question} [y/N] ", end="", file=stream or sys.stdout, flush=True)
        return input().strip().lower() in ("y", "yes", "д", "да")
    except EOFError:
        return False


# ── argparse ───────────────────────────────────────────────────────────

def _common_flags(p, *, sub: bool) -> None:
    """Общие флаги. На подкомандах — с SUPPRESS, чтобы не затирать значения из головы:
    работают обе формы, `spec_cli.py --project-root X status` и `... status --project-root X`."""
    d = argparse.SUPPRESS if sub else None
    p.add_argument("--project-root", default="." if not sub else d)
    p.add_argument("--capability", default=d, help="имя капабилити (дефолт docs.master.capability)")
    p.add_argument("--spec", default=d, help="явный путь к specs/<cap>/spec.md")
    p.add_argument("--id-prefix", default=d)
    p.add_argument("--json", action="store_true", default=False if not sub else d)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="spec_cli.py", description=__doc__.split("\n")[0])
    _common_flags(ap, sub=False)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def _merge_flags(p):
        _common_flags(p, sub=True)
        p.add_argument("--allow-modify", action="store_true", help="применить все ~ (modify)")
        p.add_argument("--modify", action="append", default=[], help="применить modify только для ID")
        p.add_argument("--sdd", default=None, help="явный путь к дельте sdd.md")
        p.add_argument("--master-first", action="store_true",
                       help="мастер первичен: не дописывать его, а СВЕРИТЬ с ним дельту")
        p.add_argument("--ensure-sections", action="store_true",
                       help="дописать недостающий раздел требований/журнала в конец мастера")

    s = sub.add_parser("status", help="что в мастере и какие дельты не слиты")
    _common_flags(s, sub=True)
    s.set_defaults(func=cmd_status)

    d = sub.add_parser("diff", help="план операций без записи")
    d.add_argument("slug", nargs="?")
    d.add_argument("--all", action="store_true", help="по всем неслитым дельтам")
    _merge_flags(d)
    d.set_defaults(func=cmd_diff)

    m = sub.add_parser("merge", help="слить дельту в мастер (--master-first — сверить с ним)")
    m.add_argument("slug", nargs="?")
    m.add_argument("--all", action="store_true", help="слить все неслитые дельты")
    m.add_argument("--yes", "-y", action="store_true", help="не спрашивать подтверждения")
    m.add_argument("--dry-run", action="store_true",
                   help="показать план слияния и предстоящий перенос доков, ничего не записать")
    m.add_argument("--plan-id", help="SHA-256 согласованного предпросмотра")
    m.add_argument("--no-archive", action="store_true",
                   help="не убирать доки сведённой фичи в <docs_base>/archive/")
    m.add_argument("--allow-unimplemented", action="store_true",
                   help="слить, хотя часть плана задач в коде не найдена (отметка в журнале)")
    _merge_flags(m)
    m.set_defaults(func=cmd_merge)

    e = sub.add_parser("edit", help="заменить фрагмент текста мастера из карты")
    e.add_argument("--project-root", default=argparse.SUPPRESS)
    e.add_argument("--capability", default=argparse.SUPPRESS)
    e.add_argument("--before", required=True, help="точная цитата из файла")
    e.add_argument("--after", required=True, help="новый текст на месте цитаты")
    edit_mode = e.add_mutually_exclusive_group()
    edit_mode.add_argument("--dry-run", action="store_true", help="показать diff (по умолчанию)")
    edit_mode.add_argument("--plan-id", help="применить подтверждённый предпросмотр")
    e.set_defaults(func=cmd_edit)

    r = sub.add_parser("remove", help="снять требование")
    r.add_argument("req_id")
    r.add_argument("--reason", required=True)
    r.add_argument("--yes", "-y", action="store_true")
    _common_flags(r, sub=True)
    r.set_defaults(func=cmd_remove)

    c = sub.add_parser("check", help="гейт состава мастера")
    c.add_argument("--policy", choices=("hard", "applicability", "soft"), default=None)
    _common_flags(c, sub=True)
    c.set_defaults(func=cmd_check)

    g = sub.add_parser("migrate", help="плоский легаси-мастер → требования с ID")
    g.add_argument("--dry-run", action="store_true")
    _common_flags(g, sub=True)
    g.set_defaults(func=cmd_migrate)

    rs = sub.add_parser("research", help="структура мастера: карта сервисов и их спек")
    rs.add_argument("--refresh", action="store_true",
                    help="пересканировать с нуля (ручные правки карты сбрасываются)")
    rs.add_argument("--confirm", action="store_true", help="подтвердить карту: merge пойдёт по ней")
    rs.add_argument("--set", action="append", default=[], metavar="СЕРВИС=ПУТЬ",
                    help="выбрать файл мастера сервиса (путь относительно базы мастера)")
    rs.add_argument("--ignore", action="append", default=[], metavar="ПУТЬ",
                    help="исключить файл/каталог базы из карты")
    rs.add_argument("--map-module", action="append", default=[], metavar="МОДУЛЬ=СЕРВИС",
                    help="модуль кода → сервис (по нему определяется сервис дельты)")
    rs.add_argument("--apply-research", default=None,
                    help="JSON субагента-ресерчера: вмержить в детект")
    _common_flags(rs, sub=True)
    rs.set_defaults(func=cmd_research)
    return ap


def main(argv: "list[str] | None" = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except Exception as e:  # noqa: BLE001
        print(f"✗ {type(e).__name__}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
