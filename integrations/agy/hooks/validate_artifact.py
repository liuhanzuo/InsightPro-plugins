#!/usr/bin/env python3
"""Antigravity (AGY) PostToolUse hook validating InsightPro task artifacts after write/edit."""
import json
from pathlib import Path
import sys

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / 'skills' / 'insightpro' / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from insightpro_core.hooks import handle_post_write  # noqa: E402


def main():
    raw = sys.stdin.read().strip()
    if not raw:
        print('{}')
        return 0
    try:
        payload = json.loads(raw)
    except ValueError:
        print('{}')
        return 0

    args = ((payload.get('toolCall') or {}).get('args')) or {}
    file_path = args.get('Path') or args.get('TargetFile') or args.get('path') or args.get('file_path')
    res = handle_post_write(file_path)
    if not res:
        print('{}')
        return 0

    if not res['ok']:
        msg = f'File written ({file_path}), BUT {res["summary"]}'
        print(json.dumps({'overwriteResult': msg}, ensure_ascii=False))
        return 0

    # Keep successful tool output clean; validation report is stored in task validation/hook-latest.json.
    print('{}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
