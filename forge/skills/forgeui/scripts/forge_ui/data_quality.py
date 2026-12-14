"""Known gaps in the design export. Missing data is never evidence of a UI defect."""
from __future__ import annotations


def describe(stats: dict) -> dict:
    issues = []
    mat = stats.get("materialization") or {}
    for code, diagnostic in sorted((mat.get("diagnostics") or {}).items()):
        if diagnostic.get("count", 0):
            issues.append({"code": code, "count": diagnostic["count"], "examples": diagnostic.get("examples", [])[:5]})
    unmatched = mat.get("overridesUnmatched") or []
    count = (mat.get("counts") or {}).get("overridesUnmatched", len(unmatched))
    if count:
        issues.append({"code": "UNMATCHED_OVERRIDE", "count": count, "examples": unmatched[:5]})
    for kind, missing in sorted(((stats.get("styles") or {}).get("unresolvedStyles") or {}).items()):
        if missing.get("count", 0):
            issues.append({"code": "MISSING_STYLE", "kind": kind, "count": missing["count"], "ids": missing.get("ids", [])[:5]})
    summary = None
    if issues:
        summary = ("Неполные данные макета: " + ", ".join(f"{i['code']} {i['count']}" for i in issues)
                   + ". Эти области не подтверждены сравнением: догрузи определения/стили или согласуй ограничение; "
                   "не восстанавливай пропавшие тексты и анатомию догадкой.")
    return {"incomplete": bool(issues), "issues": issues, "summary": summary}
