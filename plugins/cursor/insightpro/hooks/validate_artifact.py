#!/usr/bin/env python3
"""Cursor `afterFileEdit` / `postToolUse` validator wrapper for InsightPro task artifacts (fail-open)."""
import json
import os
from pathlib import Path
import sys

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / 'skills' / 'insightpro' / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from insightpro_core.hooks import handle_post_write  # noqa: E402

_WRITE_TOOL_NAMES = frozenset(('write', 'edit', 'multiedit', 'strreplace', 'write_file', 'edit_file'))


def _clean_path(value):
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or '\x00' in stripped:
        return None
    return stripped


def _extract_file_path(payload):
    direct = _clean_path(payload.get('file_path')) or _clean_path(payload.get('path'))
    if direct:
        return direct
    tool_input = payload.get('tool_input')
    if isinstance(tool_input, dict):
        return (
            _clean_path(tool_input.get('file_path'))
            or _clean_path(tool_input.get('path'))
            or _clean_path(tool_input.get('filePath'))
        )
    return None


def _resolve_base_dir(payload):
    cwd = _clean_path(payload.get('cwd'))
    if cwd:
        return cwd
    roots = payload.get('workspace_roots')
    if isinstance(roots, list):
        for root in roots:
            cleaned = _clean_path(root)
            if cleaned:
                return cleaned
    return _clean_path(os.environ.get('CURSOR_PROJECT_DIR'))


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
        if payload.get('error'):
            print('{}')
            return 0
        tool_resp = payload.get('tool_response')
        if isinstance(tool_resp, dict) and (tool_resp.get('is_error') or tool_resp.get('isError')):
            print('{}')
            return 0
        tool_name = payload.get('tool_name')
        if isinstance(tool_name, str) and tool_name.strip():
            if tool_name.strip().lower() not in _WRITE_TOOL_NAMES:
                print('{}')
                return 0

        file_path = _extract_file_path(payload)
        if not file_path:
            print('{}')
            return 0

        base_dir = _resolve_base_dir(payload)
        if base_dir and not os.path.isabs(file_path):
            file_path = os.path.join(base_dir, file_path)

        res = handle_post_write(file_path)
        if not res:
            print('{}')
            return 0

        print(json.dumps({'additional_context': res['summary']}, ensure_ascii=False))
        return 0
    except Exception:
        print('{}')
        return 0


if __name__ == '__main__':
    sys.exit(main())
