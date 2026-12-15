#!/usr/bin/env python3
"""Index and search reusable project components, without changing DS/MCP configuration."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from forge_ui import project_components as PC


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, type=Path)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--paths", nargs="+", help="каталоги компонентов от корня проекта")
    group.add_argument("--query", help="название или описание блока")
    args = parser.parse_args(argv)
    try:
        result = PC.build(args.project, args.paths) if args.paths else PC.query(args.project, args.query)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OSError, KeyError, TypeError) as e:
        print(f"Ошибка индекса: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
