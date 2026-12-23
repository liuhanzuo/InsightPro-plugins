"""Core lifecycle hook handler shared by AGY, Claude Code, Qoder, Kimi Code, ZCode, and OpenCode wrappers."""
import os
from pathlib import Path

from . import CORE_VERSION, SCHEMA_VERSION
from .artifacts.store import TaskStore
from .utils import ensure_within, read_json, utc_now
from .validation.validator import SCOPE_DISCLAIMER, validate_blueprint, validate_idea, validate_review


def _has_symlink_to(start_path, stop_dir):
    """Return True if start_path or any ancestor up to and including stop_dir is a symlink."""
    cur = start_path
    while True:
        if cur.is_symlink():
            return True
        if cur == stop_dir:
            return False
        parent = cur.parent
        if parent == cur:
            return True
        cur = parent


def detect_task_artifact(file_path):
    """Identify an InsightPro task idea, blueprint, or review JSON only inside an authentic task workspace."""
    if not isinstance(file_path, (str, os.PathLike)):
        return None
    raw_str = os.fspath(file_path)
    if not raw_str or '\x00' in raw_str:
        return None
    # Reject parent-traversal segments before abspath() can lexically collapse `<symlink>/..`.
    if '..' in Path(raw_str).parts:
        return None
    raw_p = Path(os.path.abspath(raw_str))
    if raw_p.suffix.lower() != '.json':
        return None

    kind = None
    raw_task_dir = None
    if raw_p.parent.parent.name == 'ideas':
        kind = 'idea'
        raw_task_dir = raw_p.parents[2]
    elif raw_p.parent.parent.name == 'blueprints':
        kind = 'blueprint'
        raw_task_dir = raw_p.parents[2]
    elif raw_p.parent.name == 'reviews':
        kind = 'review'
        raw_task_dir = raw_p.parents[1]
    else:
        return None

    if _has_symlink_to(raw_p, raw_task_dir.parent):
        return None
    if not TaskStore.is_insightpro_task_dir(raw_task_dir):
        return None

    task_dir = raw_task_dir.resolve()
    p = raw_p.resolve()
    try:
        ensure_within(p, task_dir)
    except ValueError:
        return None
    if not p.is_file():
        return None
    return task_dir, kind, p


def handle_post_write(file_path):
    """Validate an InsightPro task artifact after write/edit; return None immediately for unrelated files."""
    detected = detect_task_artifact(file_path)
    if not detected:
        return None

    task_dir, kind, target_path = detected
    store = TaskStore()
    meta = store.load_task(task_dir)
    live_gen = meta.get('evidence_generation', 1)
    payload = read_json(target_path, default=None)
    if payload is None or not isinstance(payload, dict):
        err_code = 'INVALID_JSON' if payload is None else 'INVALID_ARTIFACT_TYPE'
        err_msg = (
            f'{target_path.name} is not valid JSON'
            if payload is None
            else f'{target_path.name} must contain a JSON object'
        )
        fail_report = {
            'ok': False,
            'status': 'fail',
            'verification_status': 'unverified',
            'task_id': meta['task_id'],
            'target': f'{kind}:{target_path.name}',
            'checked_at': utc_now(),
            'evidence_generation': live_gen,
            'core_version': CORE_VERSION,
            'schema_version': SCHEMA_VERSION,
            'artifact_kind': kind,
            'file': str(target_path),
            'errors': [{'layer': 'L1', 'code': err_code, 'message': err_msg}],
            'warnings': [],
            'evidence_summary': {},
            'scope_disclaimer': SCOPE_DISCLAIMER,
        }
        report_path, _ = store.save_validation_report(task_dir, fail_report, name='hook-latest', expected_generation=live_gen)
        return {
            **fail_report,
            'report_path': str(report_path) if report_path else None,
            'summary': f'InsightPro validation FAILED for {target_path.name}: {err_msg}.',
        }

    if kind == 'idea':
        report = validate_idea(task_dir, payload, update_store_status=False)
    elif kind == 'blueprint':
        report = validate_blueprint(task_dir, payload, update_store_status=False)
    else:
        report = validate_review(task_dir, payload)

    report_path, _ = store.save_validation_report(
        task_dir,
        report,
        name='hook-latest',
        expected_generation=report.get('evidence_generation', live_gen),
    )
    err_msgs = '; '.join(f'[{e["code"]}] {e["message"]}' for e in report['errors'][:5])
    warn_msgs = '; '.join(f'[{w["code"]}] {w["message"]}' for w in report['warnings'][:3])
    if not report['ok']:
        summary = f'InsightPro validation FAILED ({target_path.name}): {err_msgs}'
    elif report['warnings']:
        summary = (
            f'InsightPro validation passed with verification_status={report["verification_status"]} '
            f'({target_path.name}); notes: {warn_msgs}'
        )
    else:
        summary = (
            f'InsightPro validation passed (verification_status={report["verification_status"]}) '
            f'for {target_path.name}.'
        )

    return {
        'ok': report['ok'],
        'status': report['status'],
        'verification_status': report['verification_status'],
        'artifact_kind': kind,
        'file': str(target_path),
        'report_path': str(report_path) if report_path else None,
        'errors': report['errors'],
        'warnings': report['warnings'],
        'summary': summary,
    }
