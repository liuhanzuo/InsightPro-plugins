#!/usr/bin/env python3
"""Qoder PostToolUse hook validating InsightPro task artifacts after Write/Edit."""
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

    tool_input = payload.get('tool_input') or {}
    if not isinstance(tool_input, dict):
        tool_input = {}
    file_path = tool_input.get('file_path') or tool_input.get('path') or tool_input.get('filePath')
    res = handle_post_write(file_path)
    if not res:
        print('{}')
        return 0

    out = {
        'hookSpecificOutput': {
            'hookEventName': 'PostToolUse',
            'additionalContext': res['summary'],
        }
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
