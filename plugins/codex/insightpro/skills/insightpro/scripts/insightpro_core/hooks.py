"""Core lifecycle hook handler shared by AGY and Claude Code thin adapter wrappers."""
import os
from pathlib import Path
import re

from . import CORE_VERSION, SCHEMA_VERSION
from .artifacts.store import TaskStore
from .utils import read_json, utc_now
from .validation.validator import SCOPE_DISCLAIMER, validate_blueprint, validate_idea, validate_review

_VERSION_RE = re.compile(r'^v(\d{3,})\.json$')


def detect_task_artifact(file_path):
    """Identify an InsightPro task idea or review JSON only inside an authentic InsightPro task workspace."""
    if not file_path:
        return None
    abs_file = os.path.abspath(str(file_path))
    if os.path.islink(abs_file):
        return None
    p = Path(abs_file).resolve()
    if p.suffix.lower() != '.json' or not p.is_file():
        return None

    if p.parent.parent.name == 'ideas':
        task_dir = p.parents[2]
        if TaskStore.is_insightpro_task_dir(task_dir):
            return task_dir, 'idea', p
    if p.parent.parent.name == 'blueprints':
        task_dir = p.parents[2]
        if TaskStore.is_insightpro_task_dir(task_dir):
            return task_dir, 'blueprint', p
    if p.parent.name == 'reviews':
        task_dir = p.parents[1]
        if TaskStore.is_insightpro_task_dir(task_dir):
            return task_dir, 'review', p
    return None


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
    if payload is None:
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
            'errors': [{'layer': 'L1', 'code': 'INVALID_JSON', 'message': f'{target_path.name} is not valid JSON'}],
            'warnings': [],
            'evidence_summary': {},
            'scope_disclaimer': SCOPE_DISCLAIMER,
        }
        report_path, _ = store.save_validation_report(task_dir, fail_report, name='hook-latest', expected_generation=live_gen)
        return {
            **fail_report,
            'report_path': str(report_path) if report_path else None,
            'summary': f'InsightPro validation FAILED for {target_path.name}: invalid JSON.',
        }

    if kind == 'idea':
        m = _VERSION_RE.match(target_path.name)
        if m:
            report = validate_idea(task_dir, target_path.parent.name, version=int(m.group(1)), update_store_status=False)
        else:
            report = validate_idea(task_dir, payload, update_store_status=False)
    elif kind == 'blueprint':
        m = _VERSION_RE.match(target_path.name)
        if m:
            report = validate_blueprint(task_dir, target_path.parent.name, version=int(m.group(1)), update_store_status=False)
        else:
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
