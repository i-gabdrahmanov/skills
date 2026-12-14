#!/usr/bin/env python3
"""Saved report.reviewed.html → verify-decisions.json. Run after the human saves the report."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from forge_ui.verify.review_import import extract, ReviewImportError


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--output", type=Path, help="verify-decisions.json кадра/трека; по умолчанию рядом с HTML")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(extract(args.report, args.output), ensure_ascii=False))
    except (ReviewImportError, OSError, ValueError) as e:
        print(f"Ошибка: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
