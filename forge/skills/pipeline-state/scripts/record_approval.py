#!/usr/bin/env python3
"""record_approval.py — фиксирует approval-маркер (строка в ground/approvals.jsonl) с провенансом.

Зачем (BLOCKER-1). Approval-маркеры — это «человек сказал да» для рисковых действий:
снятие детерминированного гейта (`gate-override-<judge>`, R4), доставка (`human-approval` R4,
`change-advisory` R5), чувствительные пути (`security-review` R3). Раньше маркер создавала САМА
модель прямым Write/echo в `ground/approvals/` — то есть сама себе выписывала согласие. Теперь
прямая запись туда заблокирована `state-write-guard`, а единственный легальный путь — ЭТОТ
скрипт, который штампует провенанс `produced_by:"record_approval"` (его проверяет gate-guard).

⚠️ Скрипт НЕ доказывает согласие сам по себе — он лишь централизует и логирует его. Запускать
ТОЛЬКО после ЯВНОГО «да» пользователя (сначала `ask_user_question`, покажи, что не сходится).
Молча вызывать этот скрипт ради само-разблокировки — прямое нарушение инварианта.

Usage:
    # одиночное согласие
    record_approval.py --project <root> --key gate-override-subagent-origin \\
        --approved-by user --reason "agent() недоступен на этом рантайме, деградация согласована" \\
        --evidence "<дословная фраза пользователя>"   # для ключей, снимающих enforcement"
    record_approval.py --project <root> --key human-approval --approved-by user --reason "..."

    # batch: для прогона на 30+ модулях (KIDPPRB-9254 п.6) — один вызов на все approvals,
    # атомарная запись в ground/approvals.jsonl, идемпотентность по ключу.
    record_approval.py --project <root> --batch approvals.yaml

Формат batch (YAML):
    approvals:
      - project: KIDPPRB-9254       # Jira-key / feature-slug (контекст, для аудита)
        key: phase-04               # обязательное поле
        kind: approval              # категория (approval / gate-override-… / human-approval)
        evidence: "sha256:..."      # доказательство
        approver: "tech-lead"       # кто согласовал (или approved_by: ...)
      - project: KIDPPRB-9254
        key: phase-05
        kind: approval
        evidence: "sha256:..."
        approver: "release-manager"

Допускается баре-список `[...]`. JSON — то же содержимое в JSON.

Свойства batch:
  • Атомарность: все записи валидируются ДО первого write, потом одним flock-вызовом
    пишутся в ground/approvals.jsonl. Падение на любой записи → ничего не записано.
  • Идемпотентность: повторный прогон того же батча пропускает ключи, по которым УЖЕ
    есть активное согласие (не revoked). После отзыва (rollback) — запись проходит
    заново, как и для одиночного режима.
  • Валидация: пустые key/reason отвергают весь батч (всё или ничего).

Exit: 0 — маркер записан (или ничего не изменилось при полной идемпотентности);
      2 — ошибка аргументов; 1 — ошибка batch.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

# `_util` живёт в двух scripts-каталогах (skills/config-helper/scripts и здесь) с разным
# содержимым. `hooks/risk_ladder.py` предзагружает config-helperский `_util` в sys.modules
# при первом импорте любого хука — и без сброса `from _util import …` ниже берёт ЧУЖОЙ
# модуль (нет approval_path → ImportError при сборе pytest в определённом порядке).
_HERE = Path(__file__).resolve().parent
if str(_HERE) in sys.path:
    sys.path.remove(str(_HERE))
sys.path.insert(0, str(_HERE))
_cached_util = sys.modules.get("_util")
if _cached_util is not None and getattr(_cached_util, "__file__", None) and \
        Path(_cached_util.__file__).resolve().parent != _HERE:
    del sys.modules["_util"]

from _util import approval_path, repo_root, safe_component  # noqa: E402,F401
import forge_events as FE

PRODUCED_BY = "record_approval"

# Санитайзер имени — общий с читателем (update._approval_marker_valid): своя копия здесь
# и отсутствие санитайза там уже расходились, маркер писался не туда, где его искали.
safe_key = safe_component


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── Batch-хелперы ────────────────────────────────────────────────────────────

class BatchFormatError(ValueError):
    """Структурная ошибка batch-файла (формат/парсинг). Ловится в cmd_batch и превращается
    в rc=1 + понятное сообщение. SystemExit тут НЕ используется — он минует unittest
    и ломает контракт тестов «rc=1 при ошибке формата»."""


def _load_batch_file(path: Path) -> list[dict]:
    """Прочитать YAML/JSON batch-файл и вернуть список approval-записей.

    Поддерживает:
      • {"approvals": [...]}  — обёртка (наш YAML-пример из саммари)
      • [...]                 — баре-список
    PyYAML покрывает оба варианта; если его нет — фолбэк на json для .json-файлов.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise BatchFormatError(f"batch-файл не читается: {path}: {e}")
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(text)
    except ImportError:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise BatchFormatError(
                f"batch-файл не парсится как JSON и PyYAML недоступен: {path}: {e}\n"
                f"  установите pyyaml или используйте .json")
    except Exception as e:  # noqa: BLE001
        raise BatchFormatError(f"batch-файл не парсится как YAML/JSON: {path}: {e}")

    if isinstance(data, dict) and isinstance(data.get("approvals"), list):
        return data["approvals"]
    if isinstance(data, list):
        return data
    raise BatchFormatError(
        f"batch-файл {path} должен содержать список approvals "
        f"(либо ключ 'approvals:' со списком, либо баре-список)")


# ── Ключи, СНИМАЮЩИЕ enforcement: цитата пользователя обязательна ────────────────────
# Второй слой гейта (первый — gate-guard.check_record_approval, он ещё и сверяет цитату с
# транскриптом сессии). Держится здесь, чтобы инвариант не пропадал при запуске мимо
# харнеса — ровно как у update.py --skip-judges и config.py repin.
#
# Почему именно цитата. Докстринг выше честно предупреждал: «скрипт НЕ доказывает согласие
# сам по себе». Этого предупреждения не хватило — approval оставался самомаркируемым, и
# цепочка «баннер подсказал команду → модель её выполнила → гейт снят» проходила без
# человека. Дословная фраза пользователя — единственное, что модель не может сочинить
# незаметно: она сверяется с транскриптом и остаётся в журнале под аудит.
# Какие ключи этого класса — FE.CONSENT_PREFIXES: список один на оба слоя.
_EVIDENCE_MIN_CHARS = 12          # «да», «ок», «+» цитатой пользователя не являются


def _evidence_required(key: str) -> bool:
    return FE.consent_required(key)


def _check_evidence(key: str, evidence: "str | None") -> "str | None":
    """Причина отказа, если для ключа нужна цитата пользователя, а её нет либо она — не
    согласие; иначе None.

    Цитата обязана выражать согласие (FE.consent_quote_problem): длины не хватало — батч
    проходил с `evidence: zzzzzzzzzzzzzzzzzz`, а отказ «никогда не откатывай …» годился
    согласием на откат. Транскрипта скрипт не видит, поэтому проверка смысла здесь — тот же
    словарь, что у gate-guard, без сверки с репликами."""
    if not _evidence_required(key):
        return None
    ev = (evidence or "").strip()
    ask = (f"  Сначала покажи пользователю, ЧТО снимается, и спроси прямо; затем повтори "
           f"команду с --evidence \"<его ответ дословно>\".\n"
           f"  gate-guard сверяет цитату с ПОСЛЕДНЕЙ репликой пользователя — пересказ своими "
           f"словами, постановка задачи и старые реплики не пройдут.")
    if len(ev) < _EVIDENCE_MIN_CHARS:
        return (f"--evidence обязателен для ключа '{key}': он снимает enforcement, поэтому "
                f"согласие фиксируется ДОСЛОВНОЙ фразой пользователя (не короче "
                f"{_EVIDENCE_MIN_CHARS} символов; «да»/«ок» цитатой не считаются).\n" + ask)
    problem = FE.consent_quote_problem(ev)
    if problem:
        return (f"--evidence для ключа '{key}' — не согласие: {problem}.\n"
                f"  Нужен ответ пользователя вида «да, …» / «согласен …» / «подтверждаю …».\n"
                + ask)
    return None


def _validate_approval_item(item: dict, idx: int, total: int) -> tuple[str, dict]:
    """Валидация одной записи approval. Возвращает (key, payload).

    payload — поля, которые пойдут в запись журнала помимо ts/kind/produced_by/key
    (эти контролируются писателем FE._append). reason — обязателен.

    Маппинг YAML → CLI: approver ↔ approved_by (принимаем оба), project — контекстная
    Jira-key (НЕ путь к репо; путь = --project скрипта), kind — категория согласия.

    ⚠️ Коллизия имён: в журнале `kind` зарезервировано за ТИПОМ СОБЫТИЯ (approval / gate /
    override / judge). В пользовательском API оставляем `kind` (как в саммари), но внутри
    храним под именем `approval_kind` — иначе свёртка forge_events его выкинет как
    контрольное поле, и категория потеряется.
    """
    if not isinstance(item, dict):
        raise ValueError(f"запись #{idx + 1}/{total}: ожидается объект, "
                         f"получен {type(item).__name__}")

    key = item.get("key")
    reason = item.get("reason")
    approver = item.get("approver") or item.get("approved_by")
    kind = item.get("kind") or "approval"
    evidence = item.get("evidence")
    # project в batch-файле — контекст (Jira-key), не путь. Сохраняем как feature
    # для аудита: ключи бывают и фичевые (gate-override-<judge>-<feature>) и общие
    # (human-approval, security-review, change-advisory).
    feature_ctx = item.get("project") or item.get("feature") or ""

    if not key or not isinstance(key, str):
        raise ValueError(f"запись #{idx + 1}/{total}: обязательное поле key (строка)")
    norm_key = safe_key(key)
    if not norm_key:
        raise ValueError(f"запись #{idx + 1}/{total}: key {key!r} после нормализации пуст")
    if norm_key.lower().startswith("design-approved-"):
        raise ValueError(f"запись #{idx + 1}/{total}: утверждение техдизайна записывается отдельно "
                         "с --design-sha256")
    if not reason or not isinstance(reason, str) or not reason.strip():
        raise ValueError(f"запись #{idx + 1}/{total}: обязательное поле reason "
                         f"(непустая строка) для ключа {key!r}")
    if not approver or not isinstance(approver, str):
        raise ValueError(f"запись #{idx + 1}/{total}: обязательное поле approver "
                         f"(строка) для ключа {key!r}")
    # Тот же инвариант, что в одиночном режиме: batch не должен быть обходным путём
    # для ключей, снимающих enforcement. Хук их в batch-файле не видит (он читает только
    # командную строку), поэтому здесь это ЕДИНСТВЕННЫЙ слой — валидация строгая.
    problem = _check_evidence(norm_key, evidence if isinstance(evidence, str) else None)
    if problem:
        raise ValueError(f"запись #{idx + 1}/{total}: {problem}")

    payload = {
        "approved_by": approver,
        "reason": reason.strip(),
        # approval_kind — пользовательская категория (см. docstring выше).
        "approval_kind": kind,
    }
    if evidence is not None and evidence != "":
        payload["evidence"] = evidence
    if feature_ctx:
        payload["feature"] = feature_ctx
    return norm_key, payload


def _build_approval_record(key: str, payload: dict, ts: str) -> dict:
    """Собрать dict записи журнала, повторяя формат FE.append_approval.

    Копия сделана ради ОДИНАКОВОГО ts у всего батча — иначе повторный прогон читает
    записи как отдельные события, и логика «последний grant после revoke побеждает»
    в FE.approval() видит их непоследовательно (revoke между двумя grant'ами с
    разными ts). Один ts на батч делает поведение детерминированным.
    """
    rec = {k: v for k, v in payload.items() if v is not None}
    rec.update({
        "ts": ts,
        "kind": "approval",
        "produced_by": PRODUCED_BY,
        "key": key,
    })
    return rec


def _atomic_batch_write(path: Path, records: list[dict]) -> None:
    """Записать все записи одним flock-вызовом. См. override_judge._atomic_batch_write."""
    if not records:
        return
    lines = [json.dumps(r, ensure_ascii=False) for r in records]
    content = "\n".join(lines) + "\n"
    from _project import append_locked
    append_locked(path, content)


def _approvals_lock(project: Path):
    """Замок на «проверил, что ключ не активен → дописал» (ground/approvals.lock).

    append_locked держит замок только на саму запись строки; проверка идемпотентности стояла
    снаружи, и два процесса успевали оба решить, что писать надо."""
    from _project import exclusive_lock
    return exclusive_lock(FE.approvals_path(project).with_suffix(".lock"))


def _active_approval_keys(project: Path) -> set[str]:
    """Множество ключей, по которым УЖЕ есть активное согласие.

    Активное = grant, после которого не было revoke (см. FE.approval). Идемпотентность
    батча: повторный прогон пропускает эти ключи. После revoke ключ возвращается в
    «можно согласовать снова», что и требуется (одно согласие = одно использование)."""
    log_path = FE.approvals_path(project)
    if not log_path.exists():
        return set()
    log = FE.read_log(log_path)
    granted_at: dict[str, int] = {}
    revoked_at: dict[str, int] = {}
    for i, rec in enumerate(log):
        if not isinstance(rec, dict):
            continue
        key = rec.get("key")
        if not isinstance(key, str):
            continue
        if FE._authentic(rec, "approval"):
            granted_at[key] = i
        elif FE._authentic(rec, "approval-revoked"):
            revoked_at[key] = i
    active = set()
    for k, gi in granted_at.items():
        if revoked_at.get(k, -1) <= gi:
            active.add(k)
    return active


# ── Одиночный режим (back-compat) ────────────────────────────────────────────

def cmd_single(args) -> int:
    """Записать ОДИН approval-маркер. Старое поведение скрипта сохранено 1:1."""
    key = safe_key(args.key)
    if not key:
        print("ERROR: пустой --key после нормализации", file=sys.stderr)
        return 2
    if not (args.reason or "").strip():
        print("ERROR: --reason обязателен (аудит согласия)", file=sys.stderr)
        return 2
    problem = _check_evidence(key, args.evidence)
    if problem:
        print("ERROR: " + problem, file=sys.stderr)
        return 2

    project = Path(args.project or repo_root()).resolve()
    design_approval = key.lower().startswith("design-approved-")
    design_digest = getattr(args, "design_sha256", None)
    if design_approval != bool(design_digest):
        print("ERROR: --design-sha256 обязателен для design-approved-<slug> и допустим только с ним",
              file=sys.stderr)
        return 2
    record = {
        "approved_by": args.approver or args.approved_by or "user",
        "reason": args.reason.strip(),
        # approval_kind — пользовательская категория (см. коллизию имён в _validate_approval_item).
        "approval_kind": args.kind or "approval",
    }
    if args.evidence:
        record["evidence"] = args.evidence
    if args.feature_ctx:
        record["feature"] = args.feature_ctx
    bind_file = getattr(args, "bind_file", None)  # программные вызовы собирают args без поля
    if key.startswith(FE.UI_SPEC_APPROVAL):
        try:
            spec = FE.ui_spec_file(project, key)
            if bind_file and (project / bind_file).resolve() != spec.resolve():
                raise ValueError(f"для {key} нужен файл {spec}")
            bind_file = spec
        except (OSError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
    if bind_file:
        # Согласие на КОНКРЕТНОЕ содержимое: план техзадачи (change-plan.json) задаёт скоуп
        # записи, и согласие на него не должно переживать правку плана. Хеш сверяет tech-guard.
        bound = Path(bind_file)
        if not bound.is_absolute():
            bound = project / bound
        try:
            record.update(FE.file_binding(project, bound))
        except OSError as e:
            print(f"ERROR: --bind-file {bind_file} не читается: {e}", file=sys.stderr)
            return 2

    # Идемпотентность для одиночного режима — мягкая: если ключ уже активен, не дублируем.
    # Для одиночного скрипта это поведение НОВОЕ (раньше было «всегда пишем»). Сделано
    # сознательно: batch-режим требует идемпотентности, а одиночный и batch должны
    # вести себя одинаково на одних и тех же данных. Если оператор хочет пересогласовать
    # ключ — сначала rollback/revoke, потом новый батч.
    # Исключение — --bind-file: согласие на ДРУГОЕ содержимое — это новое решение, а не повтор.
    # Иначе после правки привязанного файла «да» пользователя молча терялось (активно старое,
    # устаревшее согласие), и шаг, ждущий согласия на текущий файл, не закрывался никогда.
    with _approvals_lock(project):
        if design_approval:
            try:
                current = FE.design_approval_digest(project, key[len("design-approved-"):])
            except (OSError, ValueError) as exc:
                print(f"ERROR: не удалось вычислить версию техдизайна: {exc}", file=sys.stderr)
                return 2
            if current != design_digest:
                print("ERROR: версия техдизайна изменилась. Покажи актуальные артефакты и спроси заново.",
                      file=sys.stderr)
                return 2
            record["design_sha256"] = current
        active = FE.approval(project, key) if key in _active_approval_keys(project) else None
        binding = "design_sha256" if design_approval else "bound_sha256"
        rebind = bool(active and record.get(binding) and active.get(binding) != record[binding])
        if active and not rebind:
            out = FE.approvals_path(project)
            print(f"[record_approval] approval '{key}' уже активен — пропущено (идемпотентность) → {out}")
            print("[record_approval] ⚠️ это согласие должно было прозвучать от пользователя ЯВНО. "
                  "Если ты вызвал скрипт без реального «да» — останови работу и спроси.", file=sys.stderr)
            return 0
        FE.append_approval(project, key, **record)
    out = FE.approvals_path(project)

    print(f"[record_approval] approval '{key}' зафиксирован "
          f"(approved_by={record['approved_by']}, kind={record['approval_kind']}) → {out}")
    print("[record_approval] ⚠️ это согласие должно было прозвучать от пользователя ЯВНО. "
          "Если ты вызвал скрипт без реального «да» — останови работу и спроси.", file=sys.stderr)
    return 0


# ── Batch-режим ──────────────────────────────────────────────────────────────

def cmd_batch(args) -> int:
    """Атомарный batch-режим: один файл → N approval'ов одной транзакцией.

    Семантика идентична override_judge.cmd_batch:
      1. Парсим и валидируем ВСЕ записи до первого write.
      2. Идемпотентность: ключи с активным согласием пропускаются.
      3. Все «новые» записи пишутся одним write под flock.
    Лог approvals.jsonl — ПРОЕКТНЫЙ (не пофичный), поэтому группировка по feature не нужна.
    """
    path = Path(args.batch)
    if not path.exists():
        print(f"ERROR: --batch файл не найден: {path}", file=sys.stderr)
        return 1

    try:
        raw_items = _load_batch_file(path)
    except BatchFormatError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    if not raw_items:
        print(f"ERROR: batch-файл {path} пустой или не содержит approval-записей",
              file=sys.stderr)
        return 1

    project = Path(args.project or repo_root()).resolve()

    to_write: list[tuple[str, dict]] = []
    skipped: list[str] = []
    errors: list[str] = []

    for idx, item in enumerate(raw_items):
        try:
            key, payload = _validate_approval_item(item, idx, len(raw_items))
            if key.startswith(FE.UI_SPEC_APPROVAL):
                payload.update(FE.file_binding(project, FE.ui_spec_file(project, key)))
        except (OSError, ValueError) as e:
            errors.append(str(e))
            continue
        to_write.append((key, payload))

    if errors:
        print("ERROR: batch отвергнут целиком (атомарность):", file=sys.stderr)
        for e in errors:
            print(f"  • {e}", file=sys.stderr)
        return 1

    # Идемпотентность: читаем активные ключи и фильтруем дубли ПОСЛЕ валидации, ДО записи —
    # под одним замком с записью, иначе два параллельных батча оба видели ключ неактивным и
    # писали его дважды (боевой прогон v0.4.6: дубли грантов 12 из 12 повторов).
    log_path = FE.approvals_path(project)
    with _approvals_lock(project):
        active = _active_approval_keys(project)
        final = [(k, p) for (k, p) in to_write if k not in active]
        skipped.extend(k for (k, _) in to_write if k in active)

        ts = _iso_now()
        records = [_build_approval_record(k, p, ts) for (k, p) in final]

        if records:
            try:
                _atomic_batch_write(log_path, records)
            except Exception as e:  # noqa: BLE001
                print(f"ERROR: запись в {log_path} провалилась: {e}", file=sys.stderr)
                return 1

    # Отчёт
    if args.json:
        print(json.dumps({
            "status": "ok",
            "requested": len(to_write),
            "written": len(records),
            "skipped_existing": len(skipped),
            "skipped": skipped,
            "batch_file": str(path),
            "log": str(log_path),
        }, ensure_ascii=False))
    else:
        print(f"[record_approval] batch: запрошено {len(to_write)}, "
              f"записано {len(records)}, пропущено (уже активно) {len(skipped)}")
        if skipped:
            print("[record_approval] уже активные (идемпотентность):")
            for k in skipped:
                print(f"  • {k}")
        print(f"[record_approval] источник: {path}")
        print(f"[record_approval] журнал:   {log_path}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--project", default=None, help="Корень репо (default: git toplevel/cwd)")
    p.add_argument("--key", help="Ключ approval (напр. gate-override-<judge>, "
                                  "human-approval, security-review, change-advisory). "
                                  "Несовместим с --batch.")
    p.add_argument("--approved-by", help="[deprecated, use --approver] Кто согласовал "
                                         "(обычно user)")
    p.add_argument("--approver", help="Кто согласовал (обычно user). Алиас для --approved-by.")
    p.add_argument("--reason", help="Кто/почему — для аудита")
    p.add_argument("--kind", default=None,
                   help="Категория согласия (approval / gate-override-<…> / human-approval / "
                        "security-review / change-advisory). Дефолт: approval")
    p.add_argument("--evidence", default=None,
                   help="Ссылка на доказательство (sha256, ticket, отчёт)")
    p.add_argument("--feature-ctx", default=None,
                   help="Jira-key / feature-slug (контекст для аудита, не путь к репо)")
    p.add_argument("--bind-file", default=None,
                   help="Привязать согласие к содержимому файла (sha256): правка файла после "
                        "согласия его аннулирует. Нужен для tech-plan-<F> (change-plan.json)")
    p.add_argument("--design-digest", metavar="SLUG",
                   help="Вывести версию tech-design.md и task-plan.json без записи согласия")
    p.add_argument("--design-sha256", help="Версия, показанная пользователю при утверждении техдизайна")
    p.add_argument("--batch", help="Batch-режим: путь к YAML/JSON со списком approval'ов "
                                   "(см. саммари в шапке скрипта)")
    p.add_argument("--json", action="store_true")
    args = p.parse_args()

    if args.design_digest is not None:
        if args.key or args.batch or args.design_sha256 is not None:
            p.error("--design-digest несовместим с --key, --batch и --design-sha256")
        try:
            print(FE.design_approval_digest(Path(args.project or repo_root()).resolve(), args.design_digest))
        except (OSError, ValueError) as exc:
            print(f"ERROR: не удалось вычислить версию техдизайна: {exc}", file=sys.stderr)
            return 2
        return 0

    # Batch имеет приоритет; --batch несовместим с одиночными --key/--reason.
    if args.batch:
        if args.key or args.reason or args.approved_by or args.approver or args.bind_file or args.design_sha256:
            print("ERROR: --batch несовместим с --key/--reason/--approver "
                  "(они берутся из файла)", file=sys.stderr)
            return 2
        return cmd_batch(args)

    # Одиночный режим — обратная совместимость: --key и --reason обязательны.
    if not args.key:
        p.error("--key обязателен (кроме --batch)")
    if not args.reason:
        p.error("--reason обязателен (кроме --batch)")

    return cmd_single(args)


if __name__ == "__main__":
    sys.exit(main())
