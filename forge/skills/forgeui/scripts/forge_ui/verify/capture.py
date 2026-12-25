"""capture.py — `forge_ui_screenshot`: один вызов снимает реализацию (спека §14.3, §14.6, константы §20.4).

Пишет в папку итерации `actual.png` + `actual.html` + `snapshot.json` (для эталонного рендера, `target: reference` —
`reference.png` + `reference-snapshot.json`: HTML эталона уже лежит рядом, его написал рендер). Снимок страницы
(`assets/dom-snapshot.js`) — ЕДИНСТВЕННЫЙ источник измеренных значений пайплайна, снимается КАЖДУЮ итерацию.

Порядок: открыть адрес → дождаться готовности (`readiness.py`) → проиграть рецепт открытия (клик, ввод … —
глаголы `recipe.ACTION_VERBS`, «выполнить JS» среди них нет) → снова дождаться → `waitForSelector` /
`waitForGone` → снимок и PNG. Страница НЕ готова — файлы всё равно пишутся (агенту нужно видеть, что там), а в
ответе `ready: false`: дефекты такого захвата не сравнивают и не репортят.

Честность против «подожди ещё»: второй ИДЕНТИЧНЫЙ вызов в ту же папку отказ — одна папка итерации не должна
получить два противоречивых вердикта; правильный ход — поднять `waitMs` или назвать загрузчик. Отпечаток вызова
лежит в самом `snapshot.json` (`capture.fingerprint`). Пока есть `capture.pending`, захват нужно повторить даже с теми же параметрами.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import struct
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import canon as CN
from .. import config as CFG
from .. import recipe as RC
from .. import track as TR
from ..browser import cdp as CD
from . import implementation as IMPL
from . import match as MT
from . import readiness as RD

TARGETS = ("implementation", "reference")
FILES = {"implementation": {"png": "actual.png", "html": "actual.html", "snapshot": "snapshot.json"},
         "reference": {"png": "reference.png", "html": None, "snapshot": "reference-snapshot.json"}}
MIN_WAIT_MS = 2000                      # меньше тишины DOM (1500) + паузы не хватит даже страннице без единой задержки
MAX_WAIT_MS = 300000
UNDER_RENDER_RATIO = 0.5                # элементов меньше половины узлов макета — захват недорисован (спека §14.3)
MAX_FONTS_CHECKED = 20
MAX_TEXT_SHOTS = 8                    # предел групп при множестве наложенных друг на друга текстов
SCRIPT_PATH = Path(__file__).resolve().parents[1] / "assets" / "dom-snapshot.js"
_script_cache: List[str] = []


class CaptureError(Exception):
    """Захват невозможен или отказан: сообщение адресовано агенту и говорит, что делать."""


def script() -> str:
    if not _script_cache:
        _script_cache.append(SCRIPT_PATH.read_text(encoding="utf-8"))
    return _script_cache[0]


def _js(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True)


# ── клавиши ──────────────────────────────────────────────────────────────────

_KEYS: Dict[str, Tuple[str, int]] = {                  # имя → (code, windowsVirtualKeyCode)
    "Enter": ("Enter", 13), "Escape": ("Escape", 27), "Tab": ("Tab", 9), "Backspace": ("Backspace", 8), "Delete": ("Delete", 46),
    "ArrowUp": ("ArrowUp", 38), "ArrowDown": ("ArrowDown", 40), "ArrowLeft": ("ArrowLeft", 37), "ArrowRight": ("ArrowRight", 39),
    "Home": ("Home", 36), "End": ("End", 35), "PageUp": ("PageUp", 33), "PageDown": ("PageDown", 34), "Space": ("Space", 32),
}
_MODS = {"alt": 1, "control": 2, "ctrl": 2, "meta": 4, "cmd": 4, "shift": 8}


def key_event_params(spec: str) -> List[Dict[str, Any]]:
    """`"Enter"`, `"Control+A"`, `"Shift+Tab"` → пара событий Input.dispatchKeyEvent (нажатие, отпускание). Неизвестная клавиша — ValueError."""
    parts = [p for p in str(spec).split("+") if p != ""] if str(spec) != "+" else ["+"]
    if not parts:
        raise ValueError(f"клавиша «{spec}» пуста")
    mods = 0
    for p in parts[:-1]:
        bit = _MODS.get(p.lower())
        if bit is None:
            raise ValueError(f"модификатор «{p}» неизвестен (допустимы Alt, Control, Meta, Shift)")
        mods |= bit
    key = parts[-1]
    text = ""
    if key in _KEYS:
        code, vk = _KEYS[key]
        if key == "Enter":
            text = "\r"
        elif key == "Space":
            key, text = " ", " "
    elif len(key) == 1:
        up = key.upper()
        code = ("Key" + up) if up.isalpha() else ("Digit" + key if key.isdigit() else "")
        vk = ord(up)
        text = key
    else:
        raise ValueError(f"клавиша «{key}» неизвестна (одиночный символ или {', '.join(sorted(_KEYS))})")
    if mods & (1 | 2 | 4):
        text = ""                                        # сочетание — не ввод символа
    down: Dict[str, Any] = {"type": "keyDown", "key": key, "code": code, "windowsVirtualKeyCode": vk, "modifiers": mods}
    if text:
        down["text"] = text
    up_ev = {"type": "keyUp", "key": key, "code": code, "windowsVirtualKeyCode": vk, "modifiers": mods}
    return [down, up_ev]


# ── PNG ──────────────────────────────────────────────────────────────────────

def png_size(data: bytes) -> Optional[Dict[str, int]]:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    w, h = struct.unpack(">II", data[16:24])
    return {"w": w, "h": h}


def fingerprint(parts: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=True).encode("utf-8")).hexdigest()[:16]


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


# ── страница ─────────────────────────────────────────────────────────────────

class _Driver:
    """Тонкая обвязка вкладки: вызовы dom-snapshot.js, ожидание с прокачкой событий (диалоги закрываются сами)."""

    def __init__(self, page: Any):
        self.page = page

    def sleep(self, seconds: float) -> None:
        self.page.conn.pump(seconds)

    def ensure(self) -> None:
        """Скрипт ставится ДО документа (Page.addScriptToEvaluateOnNewDocument); если страница его не получила — доставляем вручную."""
        self.page.evaluate("window.__forge_ui ? 1 : (window.__forge_ui = (" + script() + ")(), window.__forge_ui.install(), 2)")

    def call(self, expr: str, *, timeout: Optional[float] = None, await_promise: bool = False) -> Any:
        return self.page.evaluate("window.__forge_ui." + expr, timeout=timeout, await_promise=await_promise)

    def poll(self) -> Dict[str, Any]:
        """Один замер готовности. Сбой вызова (страница уходит на другую, скрипт оборван) — это «ещё не готово», а не исключение."""
        try:
            self.ensure()
            return self.call("poll()", timeout=CD.ACTION_TIMEOUT)
        except CD.CdpError as e:
            if isinstance(e, (CD.TargetClosed, CD.CdpDisconnected)):
                raise
            return {"sig": None, "loading": [{"reason": "page", "element": str(e)[:120]}], "sinceMutationMs": 0}

    def wait_ready(self, wait_ms: float) -> Dict[str, Any]:
        return RD.wait_ready(self.poll, wait_ms, sleep=self.sleep, clock=time.monotonic)

    # — рецепт —
    def _located(self, selector: str, scroll: bool, timeout: float, need_visible: bool = True) -> Dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            r = self.call(f"locate({_js(selector)}, {_js(scroll)})", timeout=CD.ACTION_TIMEOUT)
            if r.get("bad"):
                raise CaptureError(f"селектор «{selector}» некорректен: {r.get('message')}")
            if r.get("found") and (r.get("visible") or not need_visible):
                return r
            if time.monotonic() >= deadline:
                why = "на странице нет" if not r.get("found") else "на странице есть, но не виден (нулевой размер, display:none или visibility:hidden)"
                raise CaptureError(f"элемент «{selector}» {why} за {int(timeout * 1000)} мс")
            self.sleep(0.1)

    def _mouse(self, kind: str, x: float, y: float, **extra: Any) -> None:
        self.page.send("Input.dispatchMouseEvent", dict({"type": kind, "x": x, "y": y}, **extra))

    def play(self, actions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Проигрывает шаги рецепта. Первый же сбой — CaptureError с номером шага: рецепт чинят, а не доигрывают наполовину."""
        done: List[Dict[str, Any]] = []
        for i, a in enumerate(actions):
            verb = a["verb"]
            try:
                self._do(verb, a)
            except CaptureError as e:
                raise CaptureError(f"рецепт, шаг {i + 1} ({verb}{' ' + a['selector'] if a.get('selector') else ''}): {e}")
            except CD.JsException as e:
                raise CaptureError(f"рецепт, шаг {i + 1} ({verb}): страница ответила ошибкой — {e}")
            done.append({"verb": verb})
            self.sleep(0.05)
        return done

    def _do(self, verb: str, a: Dict[str, Any]) -> None:
        t = CD.ACTION_TIMEOUT
        if verb in ("click", "dblclick", "hover"):
            r = self._located(a["selector"], True, t)
            x, y = r["x"], r["y"]
            self._mouse("mouseMoved", x, y)
            if verb == "hover":
                return
            for n in ((1,) if verb == "click" else (1, 2)):
                self._mouse("mousePressed", x, y, button="left", clickCount=n)
                self._mouse("mouseReleased", x, y, button="left", clickCount=n)
        elif verb == "fill":
            self._located(a["selector"], True, t)
            f = self.call(f"focus({_js(a['selector'])}, true)", timeout=t)
            if not f.get("editable"):
                raise CaptureError("элемент — не поле ввода (input, textarea, contenteditable)")
            if not f.get("focused"):
                raise CaptureError("поле не приняло фокус")
            self.page.insert_text(a["text"])
        elif verb == "press":
            if a.get("selector"):
                self._located(a["selector"], True, t)
                self.call(f"focus({_js(a['selector'])}, false)", timeout=t)
            try:
                events = key_event_params(a["key"])
            except ValueError as e:
                raise CaptureError(str(e))
            for ev in events:
                self.page.send("Input.dispatchKeyEvent", ev)
        elif verb == "select":
            self._located(a["selector"], True, t)
            r = self.call(f"selectOption({_js(a['selector'])}, {_js(a['value'])})", timeout=t)
            if not r.get("done"):
                raise CaptureError(str(r.get("reason") or "пункт не выбран"))
        elif verb == "waitFor":
            self._located(a["selector"], False, (a.get("ms") or t * 1000) / 1000.0)
        elif verb == "waitForGone":
            self._until_gone(a["selector"], (a.get("ms") or t * 1000) / 1000.0)
        elif verb == "wait":
            self.sleep(a["ms"] / 1000.0)
        elif verb == "scrollTo":
            r = self.call(f"scrollTo({_js(a['selector'])})", timeout=t)
            if r.get("bad"):
                raise CaptureError(f"селектор некорректен: {r.get('message')}")
            if not r.get("found"):
                raise CaptureError("на странице нет такого элемента")
        else:                                              # недостижимо: глагол проверен recipe.validate_actions
            raise CaptureError(f"глагол «{verb}» не поддержан")

    def _until_gone(self, selector: str, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while True:
            r = self.call(f"gone({_js(selector)})", timeout=CD.ACTION_TIMEOUT)
            if r.get("bad"):
                raise CaptureError(f"селектор «{selector}» некорректен: {r.get('message')}")
            if r.get("gone"):
                return
            if time.monotonic() >= deadline:
                raise CaptureError(f"элемент «{selector}» не исчез за {int(timeout * 1000)} мс")
            self.sleep(0.1)

    def try_wait(self, kind: str, selector: str, wait_ms: float) -> Optional[str]:
        """waitForSelector / waitForGone верхнего уровня: None — дождались, иначе причина (это ready:false, не исключение)."""
        try:
            if kind == "present":
                self._located(selector, False, wait_ms / 1000.0)
            else:
                self._until_gone(selector, wait_ms / 1000.0)
        except CaptureError as e:
            return str(e)
        return None


def _fonts_of(design: Optional[Dict[str, Any]]) -> List[str]:
    """Семейства шрифтов, которыми в макете набран текст (первое из стека), по порядку обхода, без повторов."""
    if not design:
        return []
    seen: List[str] = []
    for n in CN.iter_nodes(design["root"]):
        fam = (n.get("font") or {}).get("family")
        if n.get("text") and isinstance(fam, str) and fam and fam not in seen and n.get("occluded") is not True:
            seen.append(fam)
    return seen[:MAX_FONTS_CHECKED]


def _required_texts(design: Optional[dict]) -> dict:
    if not design:
        return {}
    visible = {}
    stack = [design["root"]]
    while stack:
        node = stack.pop()
        if node.get("occluded") or (node.get("style") or {}).get("opacity") == 0:
            continue
        visible[node["id"]] = node.get("box")
        stack.extend(node.get("children") or [])
    required = {}
    for item in CN.collect_texts(design["root"]):
        text = MT.norm_text(item["text"])
        if text and item["id"] in visible and item["overridden"] is not False:
            required.setdefault(text, []).append(visible[item["id"]])
    return required


def _text_groups(snap: dict, clip: Optional[dict], size: dict, required: dict) -> Tuple[list, list]:
    """Непересекающиеся области проверяем одним кадром. Дубликаты строк остаются отдельными проверками."""
    x = clip["x"] if clip else snap["page"]["scrollX"]
    y = clip["y"] if clip else snap["page"]["scrollY"]
    boxes, groups, uncertain = [], [], []
    for node in CN.iter_nodes(snap["root"]) if snap.get("root") else ():
        if MT.norm_text(node.get("text")) not in required:
            continue
        b = node.get("textBox") or node["box"]
        left, top = max(0, math.floor(b["x"] - x)), max(0, math.floor(b["y"] - y))
        right = min(size["w"], math.ceil(b["x"] + b["w"] - x))
        bottom = min(size["h"], math.ceil(b["y"] + b["h"] - y))
        if left >= right or top >= bottom:
            uncertain.append(node["id"])
            continue
        boxes.append((top, left, right, bottom, node["id"]))
    active = []
    for top, left, right, bottom, key in sorted(boxes):
        active = [r for r in active if r[0] > top]
        busy = {i for _, l, r, i in active if left < r and right > l}
        group = next((i for i in range(MAX_TEXT_SHOTS) if i not in busy), None)
        if group is None:
            uncertain.append(key)
            continue
        if group == len(groups):
            groups.append({})
        groups[group][key] = [left, top, right, bottom]
        active.append((bottom, left, right, group))
    return groups, uncertain


def _extra_copies(snap, required, painted, hidden):
    """Скрытые служебные копии исключаем только при наличии всех видимых экземпляров."""
    visible = {}
    for node in CN.iter_nodes(snap["root"]):
        if node["id"] in painted:
            visible.setdefault(MT.norm_text(node["text"]), []).append(painted[node["id"]])
    covered = set()
    for text, boxes in visible.items():
        if len(boxes) < len(required[text]):
            continue
        for box in required[text]:
            if not box:
                continue  # в auto-layout абсолютных координат нет
            match = next((r for r in boxes if r[0] < box["x"] + box["w"] and r[2] > box["x"]
                          and r[1] < box["y"] + box["h"] and r[3] > box["y"]), None)
            if match is None:
                break
            boxes.remove(match)
        else:
            covered.add(text)
    return {node["id"] for node in CN.iter_nodes(snap["root"])
            if node["id"] in hidden and MT.norm_text(node["text"]) in covered}


def _check_text(chrome: Any, driver: _Driver, snap: dict, png: bytes, clip: Optional[dict], required: dict) -> list:
    """Сравниваем исходный PNG со снимками без глифов и после их восстановления."""
    probe = chrome.new_page("about:blank")

    def evaluate(fn: str, data: bytes, *args: Any) -> Any:
        params = ", ".join(map(_js, (base64.b64encode(data).decode("ascii"), *args)))
        return probe.evaluate(f"{fn}({params})", await_promise=True, timeout=CD.NAV_TIMEOUT)

    try:
        script = SCRIPT_PATH.with_name("text-paint.js").read_text(encoding="utf-8")
        if evaluate(script, png):
            raise CaptureError("Получен однотонный PNG, хотя в макете есть текст. Проверь область захвата, "
                               "прозрачность, маски и перекрывающие слои. Повтори forge_ui_screenshot.")
        size = png_size(png)
        groups, uncertain = _text_groups(snap, clip, size, required)
        hidden, painted = set(), {}
        for group in groups:
            try:
                applied = driver.call(f"maskText({_js(list(group))}, {_js(clip)})")
                uncertain.extend(sorted(group.keys() - set(applied)))
                if not applied:
                    continue
                masked = _shot(driver.page, clip)
            finally:
                driver.call("unmaskText()")
            restored = _shot(driver.page, clip)
            # Один кадр без текста на группу, но отдельная проверка пикселей каждой графемы.
            boxes = [box for ranges in applied.values() for box in ranges]
            changed = evaluate("changedRegions", masked, boxes)
            unstable = evaluate("changedRegions", restored, [group[k] for k in applied]) if restored != png else [False] * len(applied)
            start = 0
            for i, (key, ranges) in enumerate(applied.items()):
                end = start + len(ranges)
                if changed is None or unstable is None or unstable[i]:
                    uncertain.append(key)
                elif not any(changed[start:end]):
                    hidden.add(key)
                elif (any(status != 1 for status in changed[start:end])
                      or any(l < 0 or r > size["w"] or t < 0 or b > size["h"] for l, t, r, b, *_ in ranges)):
                    uncertain.append(key)
                else:
                    painted[key] = group[key]
                start = end
        if hidden:
            extra = _extra_copies(snap, required, painted, hidden)
            if hidden - extra:
                key = min(hidden - extra)
                raise CaptureError(f"Скрытие текста {key} не изменило PNG в его области. Проверь отрисовку текста, "
                                   "маски и перекрывающие слои. Повтори forge_ui_screenshot.")
            for node in CN.iter_nodes(snap["root"]):
                if node.get("children"):
                    node["children"] = [child for child in node["children"] if child["id"] not in extra]
            snap["elements"] -= len(extra)
        return uncertain
    finally:
        probe.close()


def _design_count(design: Optional[Dict[str, Any]]) -> Optional[int]:
    if not design:
        return None
    n, stack = 0, [design["root"]]
    while stack:
        node = stack.pop()
        if node.get("occluded") is True:
            continue
        n += 1
        stack.extend(k for k in (node.get("children") or []) if isinstance(k, dict))
    return n


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
    except ValueError:
        return False
    return child != parent


def iteration_dir_ok(paths: Dict[str, Path], iteration_dir: Path) -> bool:
    """Папка итерации — подпапка `verify/` кадра или ровно его `baseline/` (база существующей страницы, 6.4: её читают регионы, сборка
    и проверка — подпапок у неё нет). Обе охраняет state-write-guard: пишет только движок."""
    real = iteration_dir.resolve()
    return _inside(real, paths["verify"].resolve()) or real == paths["baseline"].resolve()


def _previous_fingerprint(path: Path, measured: dict) -> Optional[str]:
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        if snapshot.get("inputs") != measured:
            return None
        cap = snapshot.get("capture")
    except (OSError, ValueError, UnicodeDecodeError, AttributeError):
        return None
    fp = cap.get("fingerprint") if isinstance(cap, dict) else None
    return fp if isinstance(fp, str) else None


def run(root: Path, track: str, frame: Optional[str], url: str, iteration_dir: Path, wait_ms: Any,
        actions: Optional[List[Dict[str, Any]]] = None, clip_selector: Optional[str] = None,
        wait_for_selector: Optional[str] = None, wait_for_gone: Optional[str] = None,
        target: str = "implementation") -> Dict[str, Any]:
    root = Path(root).resolve()
    if target not in TARGETS:
        raise CaptureError(f"target: «{target}» — допустимы {', '.join(TARGETS)}")
    if isinstance(wait_ms, bool) or not isinstance(wait_ms, (int, float)) or not (MIN_WAIT_MS <= wait_ms <= MAX_WAIT_MS):
        raise CaptureError(f"waitMs: число миллисекунд {MIN_WAIT_MS}…{MAX_WAIT_MS} (холодный dev-сервер 60000+, обычно 25000, "
                           f"перепроверка известной страницы 5000)")
    wait_ms = int(wait_ms)
    recipe: Dict[str, Any] = {}
    for key, val in (("actions", actions), ("clipSelector", clip_selector), ("waitForSelector", wait_for_selector),
                     ("waitForGone", wait_for_gone)):
        if val is not None:
            recipe[key] = val
    problems = RC.validate_recipe(recipe, "рецепт")
    if problems:
        raise CaptureError("; ".join(problems[:6]))

    manifest = TR.load(root, track)
    if manifest is None:
        raise CaptureError(f"трек «{track}» не найден: кадр заводит forge_ui_pixso_pull")
    try:
        paths = TR.frame_paths(root, manifest, frame)
    except TR.TrackError as e:
        raise CaptureError(str(e))
    if not iteration_dir_ok(paths, iteration_dir):
        raise CaptureError(f"iterationDir: папка итерации лежит под «{_rel(root, paths['verify'])}» (или «baseline») кадра, "
                           f"а не «{_rel(root, iteration_dir)}» — адрес берётся из forge_ui_verify_state")
    from . import evidence as EV
    EV.ensure_writable(paths, iteration_dir, CaptureError)
    from .. import page_base as PB
    f = TR.get_frame(manifest, frame)
    baseline = PB.in_baseline(paths, iteration_dir)
    configured_clip = (f.get("open") or {}).get("clipSelector")
    if target == "implementation" and configured_clip:
        recipe.setdefault("clipSelector", configured_clip)
    verify = CFG.load(root)["config"]["verify"]
    vp = verify["viewport"]
    viewport = (int(vp.get("width", 1280)), int(vp.get("height", 900)))
    requested = {"url": url, "recipe": recipe, "viewport": {"width": viewport[0], "height": viewport[1]}}
    if baseline and target == "implementation":
        why = EV.target_problem(TR.implementation_url(manifest, f["name"]), f, requested)
        if why:
            raise CaptureError(why)
    why = PB.capture_problem(root, manifest, f, iteration_dir, requested=requested if target == "implementation" else None)
    if why:
        raise CaptureError(why)
    try:
        measured = EV.measurement(root, manifest, frame, paths, baseline=baseline, verify=verify)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise CaptureError(f"Не удалось проверить входы: {exc}") from exc
    names = FILES[target]
    snap_path = iteration_dir / names["snapshot"]
    fp = fingerprint({"target": target, "url": url, "recipe": recipe, "waitMs": wait_ms, "viewport": list(viewport)})
    marker = iteration_dir / (EV.CAPTURE_PENDING if target == "implementation" else EV.REFERENCE_PENDING)
    if not marker.exists() and _previous_fingerprint(snap_path, measured) == fp:
        raise CaptureError(f"отказ: этот вызов уже выполнен в «{_rel(root, iteration_dir)}» с тем же waitMs={wait_ms}. «Подождать ещё» "
                           f"повтором не лечится — одна папка итерации не получает два вердикта. Подними waitMs либо назови "
                           f"загрузчик через waitForGone / waitForSelector")

    if target == "implementation" and _inside(iteration_dir.resolve(), paths["verify"].resolve()):
        drift = IMPL.pin_problems(IMPL.read_pin(paths["verifyState"], TR.get_frame(manifest, frame)), recipe, {"width": viewport[0], "height": viewport[1]})
        if drift:
            raise CaptureError("захват отличается от закреплённого прошлыми итерациями (рецепт, clip и viewport одинаковы во ВСЕХ итерациях, INV-C23): "
                               + "; ".join(drift) + ". Верни прежние значения — иначе дефекты разных итераций несравнимы")
    design: Optional[Dict[str, Any]] = None
    notes: List[str] = []
    if paths["canonical"].is_file():
        try:
            design = CN.read_canonical(paths["canonical"])
        except CN.CanonError as e:
            notes.append(f"каноническая модель кадра не прочитана ({e}) — число элементов и шрифты макета не сверены")

    if baseline and target == "implementation":
        try:
            backup = PB.begin_migration(root, paths, f)
        except (OSError, ValueError) as exc:
            raise CaptureError(f"Не удалось сохранить исходную базу страницы: {exc}") from exc
        if backup:
            notes.append(f"Исходная база сохранена в {_rel(root, backup)}. Заверши перенос через forge_ui_verify_compare и forge_ui_code_compare.")
    # До запуска сервера и Chrome отменяем и заменяемый снимок, и прежний вердикт цикла.
    # На самом первом вызове без браузера по-прежнему нечего отменять.
    invalidate = (snap_path.exists() or (iteration_dir / names["png"]).exists()
                  or (target == "implementation" and not baseline and paths["verifyState"].is_file()))
    if invalidate:
        iteration_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write(marker, b"pending")
    server = None
    if target == "implementation":
        from .. import run as RUN
        if RUN.mode_of(root, track)[0] == "autonomous":
            # автономия поднимает ЗАПИСАННЫЙ devCommand, если адрес не отвечает (§14.12, INV-D4); после захвата сервер убирается всегда
            from . import devserver as DEV
            try:
                server = DEV.start((manifest.get("implementation") or {}).get("devCommand"), root, url, "autonomous")
            except DEV.DevServerFailed as e:
                return e.blocked
            except DEV.DevServerError as e:
                raise CaptureError(str(e))
    try:
        chrome, stop = CD.launch_or_skip(verify, root=root, viewport=viewport,
                                         file_roots=[iteration_dir] if target == "reference" else [])
        if stop is not None:
            return stop
        iteration_dir.mkdir(parents=True, exist_ok=True)
        with chrome:
            # Не закрываем цикл по прежней итерации, если первый захват новой оборвался.
            if not invalidate:
                _atomic_write(marker, b"pending")
            try:
                got = _capture(chrome, url, viewport, wait_ms, recipe, _fonts_of(design), _required_texts(design))
            except CD.UrlRefused as e:
                raise CaptureError(f"адрес не пропущен: {e}")
            except (CD.BrowserError, CD.JsException) as e:
                raise CaptureError(f"браузер оборвал захват: {e}")
    finally:
        if server is not None:
            server.stop()
    if baseline and target == "implementation":
        # За время ожидания страницы исходники могли измениться.
        if problem := PB.capture_problem(root, manifest, f, iteration_dir, requested=requested):
            raise CaptureError(problem)
        try:
            if measured["pageSources"] != EV.page_sources(root, f):
                raise CaptureError("Входы базы изменились во время съёмки. Восстанови исходники и повтори захват")
        except OSError as exc:
            raise CaptureError(f"Не удалось проверить исходники базы: {exc}") from exc
    snap = got["snapshot"]

    design_nodes = _design_count(design) if target == "implementation" else None
    elements = snap.get("elements", 0)
    sanity: Optional[Dict[str, Any]] = None
    warnings: List[str] = list(notes)
    if design_nodes:
        under = elements < design_nodes * UNDER_RENDER_RATIO
        sanity = {"elements": elements, "designNodes": design_nodes, "underRendered": under}
        if under:
            warnings.append(f"страница отрисовала {elements} элементов при {design_nodes} узлах макета — захват недорисован "
                            f"(что бы ни говорил ready): не сравнивай, найди причину")
    missing = [f for f, ok in got["fonts"].items() if not ok]
    for fam in missing:
        warnings.append(f"шрифт макета «{fam}» не найден в браузере и не загружен страницей — метрики текста будут расходиться")
    truncated = EV.truncation_problem(snap)
    if truncated:
        warnings.append(truncated)
    if not snap.get("react", {}).get("found"):
        warnings.append("имён React-компонентов нет (прод-сборка, не React или только DOM-элементы): проверка идентичности "
                        "компонентов НЕ исполнялась — это не «исполнилась и чиста»")
    ready = got["ready"]
    capture_meta = {**requested, "target": target, "waitMs": wait_ms,
                    "fingerprint": fp, "ready": ready, "readiness": got["readiness"],
                    "clip": got["clip"], "png": got["pngSize"], "dialogs": got["dialogs"], "fonts": got["fonts"],
                    "warnings": warnings}
    snap["inputs"] = measured
    snap["capture"] = capture_meta
    if got["uncertain"]:
        capture_meta["textReview"] = got["uncertain"]
        warnings.append(f"Не удалось проверить видимость текста ({', '.join(got['uncertain'][:5])}). "
                        "До clean проверь этот текст через forge_ui_visual_review.")

    if target == "implementation" or (iteration_dir / names["png"]).is_file():
        if (iteration_dir / "visual-diff.json").is_file() or (iteration_dir / "visual-review.json").is_file():
            warnings.append("Снимок заменён. Для нового изображения повтори forge_ui_visual_diff и forge_ui_visual_review")
        for artifact in ("visual-diff.json", "diff.png", "diff-strip.png", "visual-review.json", "visual-review.md", "text-visibility.json", "report.html"):
            (iteration_dir / artifact).unlink(missing_ok=True)
    _atomic_write(iteration_dir / names["png"], got["png"])
    if names["html"]:
        _atomic_write(iteration_dir / names["html"], got["html"].encode("utf-8"))
    _atomic_write(snap_path, json.dumps(snap, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    marker.unlink()

    files = {k: _rel(root, iteration_dir / v) for k, v in names.items() if v}
    out: Dict[str, Any] = {
        "track": track, "frame": frame, "target": target, "url": url, "iterationDir": _rel(root, iteration_dir), "files": files,
        "ready": ready, "readiness": got["readiness"], "viewport": capture_meta["viewport"], "clip": got["clip"],
        "png": got["pngSize"], "elements": elements, "domElements": snap.get("domElements"),
        "react": snap.get("react"), "truncated": snap.get("truncated"), "fonts": got["fonts"],
        "dialogs": got["dialogs"], "warnings": warnings}
    if sanity:
        out["sanity"] = sanity
    if target == "implementation":
        out["captureScope"] = {"clipSelector": recipe["clipSelector"]} if "clipSelector" in recipe else {"page": True}
    if truncated:
        out["nextStep"] = truncated
    elif ready:
        out["nextStep"] = ("снимок готов: посмотри actual.png глазами и передай снимок на сравнение. Не делай второй такой же вызов в эту папку")
    else:
        out["nextStep"] = ("страница НЕ готова: НЕ сравнивай и НЕ репортуй дефекты этого снимка. Подними waitMs (повтор без изменений "
                           "будет отказан) либо назови загрузчик через waitForGone / ожидаемое через waitForSelector; "
                           "так и не поднялась — «страница никогда не догрузилась» и есть находка, остановись")
    if target == "implementation" and (not ready or (sanity and sanity["underRendered"])
                                       or any(snap.get("truncated", {}).values()) or not elements):
        request_screenshot(out, root, track, f["name"])
    return out


def request_screenshot(out: dict, root: Path, track: str, frame: str) -> None:
    """Ручной снимок помогает проверить область и состояние, измерения DOM остаются обязательными."""
    from .. import run as RUN
    if RUN.mode_of(root, track)[0] == "autonomous":
        out["nextStep"] += " Если повторный захват не удался, остановись и укажи причину в отчёте."
        return
    out["screenshotRequest"] = (f"Пришлите скриншот реализованного блока «{frame}» в нужном состоянии. "
                                "Покажите блок целиком с его границами, по возможности укажите размер окна.")
    out["nextStep"] += (" Проверь состояние и clipSelector. Если надёжный захват не получается, передай оркестратору "
                        "screenshotRequest. Скриншот пользователя служит для визуальной сверки, для измерений повтори захват.")


def _rel(root: Path, p: Path) -> str:
    try:
        return str(Path(p).resolve().relative_to(root)).replace("\\", "/")
    except ValueError:
        return str(p)


def _capture(chrome: Any, url: str, viewport: Tuple[int, int], wait_ms: int, recipe: Dict[str, Any],
             font_names: List[str], required: dict) -> Dict[str, Any]:
    page = chrome.new_page("about:blank", viewport=viewport)
    try:
        page.send("Page.addScriptToEvaluateOnNewDocument",
                  {"source": "window.__forge_ui = (" + script() + ")(); window.__forge_ui.install();"})
        try:
            page.navigate(url, wait="domcontentloaded", timeout=CD.NAV_TIMEOUT)     # не load: повисшая картинка не должна ронять захват —
            #                                                                         недогруженное ловит готовность (readyState, image-loading)
        except (CD.NavigationError, CD.CdpTimeout) as e:
            raise CaptureError(f"страница {url} не открылась: {e}. Запущен ли dev-сервер и верен ли адрес?")
        d = _Driver(page)
        d.ensure()
        readiness = d.wait_ready(wait_ms)
        ready = readiness["ready"]
        actions = recipe.get("actions") or []
        if actions and ready:                                   # на недогруженной странице рецепт не играем: он стал бы гаданием
            d.play(actions)
            second = d.wait_ready(max(RD.POLL_MS * 12, wait_ms - readiness["waitedMs"]))
            readiness = {"ready": second["ready"], "waitedMs": readiness["waitedMs"] + second["waitedMs"],
                         "polls": readiness["polls"] + second["polls"], "reasons": second["reasons"], "actionsPlayed": len(actions)}
            ready = readiness["ready"]
        elif actions:
            readiness["actionsPlayed"] = 0
            readiness["reasons"] = readiness["reasons"] + ["рецепт не проигран: страница не дождалась готовности"]
        if ready:
            for kind, key in (("present", "waitForSelector"), ("gone", "waitForGone")):
                if recipe.get(key):
                    why = d.try_wait(kind, recipe[key], wait_ms)
                    if why:
                        ready = False
                        readiness["ready"] = False
                        readiness["reasons"] = readiness["reasons"] + [f"{key}: {why}"]
        clip_sel = recipe.get("clipSelector")
        clip: Optional[Dict[str, Any]] = None
        if clip_sel:
            r = d.call(f"locate({_js(clip_sel)}, false, true)", timeout=CD.ACTION_TIMEOUT)
            if r.get("bad"):
                raise CaptureError(f"clipSelector «{clip_sel}» некорректен: {r.get('message')}")
            if not r.get("found"):
                raise CaptureError(f"clipSelector «{clip_sel}»: на странице такого элемента нет — область снимка не определить; "
                                   f"рецепт открытия выработан под другое состояние страницы")
            if r.get("ambiguous"):
                raise CaptureError(f"clipSelector «{clip_sel}»: найдено несколько элементов. Укажи уникальный корень блока")
            if not r.get("visible"):
                raise CaptureError(f"clipSelector «{clip_sel}»: элемент скрыт или имеет нулевой размер")
            b = r["box"]
            x0, y0 = int(b["x"] // 1), int(b["y"] // 1)
            x1, y1 = int(-(-(b["x"] + b["w"]) // 1)), int(-(-(b["y"] + b["h"]) // 1))
            if x1 - x0 <= 0 or y1 - y0 <= 0:
                raise CaptureError(f"clipSelector «{clip_sel}»: у элемента нулевой размер — область снимка пуста")
            clip = {"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0}
        snap_text = d.call("snapshot(" + _js({"rootSelector": clip_sel} if clip_sel else {}) + ")", timeout=CD.NAV_TIMEOUT)
        snap = json.loads(snap_text)
        if snap.get("rootMissing"):
            raise CaptureError(f"clipSelector «{clip_sel}» исчез между замерами")
        if snap.get("rootClipped"):
            raise CaptureError("Область снимка или её содержимое полностью скрыты. Проверь overflow, clip-path, "
                               "filter: opacity(0) и clipSelector, затем повтори forge_ui_screenshot")
        if snap.get("rootTransparent"):
            raise CaptureError("Область снимка скрыта. У корня или его предка opacity: 0 или filter: opacity(0). "
                               "Проверь состояние страницы и clipSelector")
        html = d.call(f"html({_js(clip_sel)})", timeout=CD.NAV_TIMEOUT)
        if html is None:
            raise CaptureError(f"clipSelector «{clip_sel}» исчез или стал неоднозначным во время съёмки")
        fonts = d.call(f"fonts({_js(font_names)})", timeout=6, await_promise=True) if font_names else {}
        png = _shot(page, clip)
        uncertain = _check_text(chrome, d, snap, png, clip, required) if ready and required else []
        return {"snapshot": snap, "html": html, "png": png, "pngSize": png_size(png), "ready": ready, "readiness": readiness,
                "clip": clip, "fonts": fonts, "dialogs": list(page.dialogs), "uncertain": uncertain}
    finally:
        page.close()


def _shot(page: Any, clip: Optional[Dict[str, Any]]) -> bytes:
    if clip is None:
        return page.screenshot(timeout=CD.NAV_TIMEOUT)
    res = page.send("Page.captureScreenshot",
                    {"format": "png", "captureBeyondViewport": True,
                     "clip": {"x": clip["x"], "y": clip["y"], "width": clip["width"], "height": clip["height"], "scale": 1}},
                    timeout=CD.NAV_TIMEOUT)
    return base64.b64decode(res["data"], validate=True)
