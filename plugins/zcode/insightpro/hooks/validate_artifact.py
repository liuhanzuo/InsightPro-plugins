#!/usr/bin/env python3
"""ZCode PostToolUse process hook validating InsightPro task artifacts (fail-open)."""
import json
import os
from pathlib import Path
import sys

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / 'skills' / 'insightpro' / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from insightpro_core.hooks import handle_post_write  # noqa: E402


def _clean_path(value):
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or '\x00' in stripped:
        return None
    return stripped


def main():
    try:
        raw = sys.stdin.read().strip()
        if not raw:
            print('{}')
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            print('{}')
            return 0

        tool_input = payload.get('tool_input')
        if not isinstance(tool_input, dict):
            tool_input = {}
        file_path = (
            _clean_path(tool_input.get('file_path'))
            or _clean_path(tool_input.get('path'))
            or _clean_path(tool_input.get('filePath'))
        )
        if not file_path:
            print('{}')
            return 0
        cwd = _clean_path(payload.get('cwd'))
        if cwd and not os.path.isabs(file_path):
            file_path = os.path.join(cwd, file_path)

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
    except Exception:
        print('{}')
        return 0


if __name__ == '__main__':
    sys.exit(main())
