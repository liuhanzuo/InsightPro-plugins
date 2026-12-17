#!/usr/bin/env python3
"""Tests for AGY, Claude Code, and Qoder thin PostToolUse hook wrappers."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
AGY_HOOK = ROOT / 'plugins' / 'agy' / 'insightpro' / 'hooks' / 'validate_artifact.py'
CC_HOOK = ROOT / 'plugins' / 'claude-code' / 'insightpro' / 'hooks' / 'validate_artifact.py'
QODER_HOOK = ROOT / 'plugins' / 'qoder' / 'insightpro' / 'hooks' / 'validate_artifact.py'
WRAPPER_HOOKS = (CC_HOOK, QODER_HOOK)
sys.path.insert(0, str(ROOT / 'core'))

from insightpro_core.artifacts.store import TaskStore  # noqa: E402
from insightpro_core.evidence.ledger import EvidenceLedger  # noqa: E402


class HookWrapperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = TaskStore(self.root / 'tasks')
        self.tdir, _ = self.store.init_task(question='Hook test')

    def tearDown(self):
        for p in self.root.rglob('*'):
            if p.is_file():
                try:
                    p.chmod(0o644)
                except OSError:
                    pass
        self.tmp.cleanup()

    def _run_hook(self, script, payload, cwd):
        return subprocess.run(
            [sys.executable, str(script)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            cwd=str(cwd),
            timeout=30,
        )

    def test_unrelated_files_ignored_fast(self):
        other = self.root / 'README.md'
        other.write_text('# hi\n', encoding='utf-8')
        r1 = self._run_hook(AGY_HOOK, {'toolCall': {'name': 'write_file', 'args': {'Path': str(other)}}}, AGY_HOOK.parent.parent)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(json.loads(r1.stdout), {})

        for hook_script in WRAPPER_HOOKS:
            r2 = self._run_hook(hook_script, {'tool_input': {'file_path': str(other)}}, hook_script.parent.parent)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(json.loads(r2.stdout), {})

    def test_invalid_and_valid_insightpro_artifacts(self):
        bad_card = {'title': 'Incomplete draft'}
        _, saved_bad = self.store.save_idea(self.tdir, bad_card, idea_id='idea-bad')
        bad_path = self.tdir / 'ideas' / 'idea-bad' / 'latest.json'

        r1 = self._run_hook(
            AGY_HOOK,
            {'toolCall': {'name': 'write_file', 'args': {'Path': str(bad_path)}}},
            AGY_HOOK.parent.parent,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        out1 = json.loads(r1.stdout)
        self.assertIn('File written', out1.get('overwriteResult', ''))
        self.assertIn('FAILED', out1.get('overwriteResult', ''))

        for idx, hook_script in enumerate(WRAPPER_HOOKS):
            input_key = 'filePath' if (hook_script == QODER_HOOK and idx == 1) else 'file_path'
            r2 = self._run_hook(
                hook_script,
                {'tool_input': {input_key: str(bad_path)}},
                hook_script.parent.parent,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            out2 = json.loads(r2.stdout)
            self.assertIn('FAILED', out2.get('hookSpecificOutput', {}).get('additionalContext', ''))
        self.assertTrue((self.tdir / 'validation' / 'hook-latest.json').is_file())

        # Now seed valid evidence + complete card and verify passing hook output
        ledger = EvidenceLedger.for_task(self.tdir, actor='main')
        ledger.record_api_response(
            method='GET',
            url='https://insightpro-api.einsia.ai/api/v1/domains/d/overview',
            status=200,
            raw_bytes=json.dumps(
                {
                    'ok': True,
                    'data': {
                        'insights': [{'id': 'd-I0001', 'kind': 'insight', 'unit': 'd'}],
                        'problems': [{'id': 'd-P0001', 'kind': 'problem', 'unit': 'd'}],
                    },
                }
            ).encode('utf-8'),
        )
        good_card = {
            'title': 'Valid Idea',
            'problem': 'Fixes d-P0001.',
            'mechanism': 'Uses d-I0001.',
            'previous_work': [
                {'title': f'W{i}', 'url': f'https://example.com/{i}', 'read_depth': 'abstract', 'source_location': 'abs', 'overlap': 'o', 'difference': 'd'}
                for i in range(3)
            ],
            'novelty_check': {
                'search_queries': ['q'],
                'closest_work': 'W0',
                'already_done_test': 'no',
                'remaining_contribution': 'yes',
                'unresolved_risks': 'low',
            },
            'experiment': 'sketch',
            'failure_conditions': 'none',
            'scientific_potential': 'promising',
        }
        self.store.save_idea(self.tdir, good_card, idea_id='idea-good')
        good_path = self.tdir / 'ideas' / 'idea-good' / 'latest.json'

        r3 = self._run_hook(
            AGY_HOOK,
            {'toolCall': {'name': 'edit_file', 'args': {'TargetFile': str(good_path)}}},
            AGY_HOOK.parent.parent,
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(json.loads(r3.stdout), {})

        for hook_script in WRAPPER_HOOKS:
            r4 = self._run_hook(
                hook_script,
                {'tool_input': {'file_path': str(good_path)}},
                hook_script.parent.parent,
            )
            self.assertEqual(r4.returncode, 0, r4.stderr)
            self.assertIn('passed', json.loads(r4.stdout)['hookSpecificOutput']['additionalContext'])

        # Invalid & valid Blueprint latest.json files trigger PostToolUse hooks symmetrically
        bad_bp_dir = self.tdir / 'blueprints' / 'bp-hook'
        bad_bp_dir.mkdir(parents=True)
        bad_bp_path = bad_bp_dir / 'latest.json'
        bad_bp_path.write_text(json.dumps({'title': 'Incomplete BP'}), encoding='utf-8')
        r5 = self._run_hook(
            AGY_HOOK,
            {'toolCall': {'name': 'write_file', 'args': {'Path': str(bad_bp_path)}}},
            AGY_HOOK.parent.parent,
        )
        self.assertEqual(r5.returncode, 0, r5.stderr)
        self.assertIn('FAILED', json.loads(r5.stdout).get('overwriteResult', ''))
        for hook_script in WRAPPER_HOOKS:
            r5_w = self._run_hook(
                hook_script,
                {'tool_input': {'file_path': str(bad_bp_path)}},
                hook_script.parent.parent,
            )
            self.assertEqual(r5_w.returncode, 0, r5_w.stderr)
            self.assertIn('FAILED', json.loads(r5_w.stdout)['hookSpecificOutput']['additionalContext'])

        prose = ' '.join(['Formalized mechanism with mathematical update rule, state transitions, and empirical diagnostics.'] * 2)
        valid_bp = {
            'title': 'Hook Valid Blueprint',
            'source_idea_id': 'idea-good',
            'source_version': 1,
            'sections': [{'number': i, 'heading': f'S{i}', 'content': f'Section {i}: {prose}'} for i in range(1, 10)],
            'sources': [{'path': 'ideas/idea-good/v001.json', 'reading_depth': 'structured_card', 'used_for': 'source card'}],
            'writer_additions': ['Section 4 update equation'],
            'unresolved': ['Out-of-distribution generalization'],
            'core_mechanism_status': 'preserved',
        }
        self.store.save_blueprint(self.tdir, valid_bp, blueprint_id='bp-good')
        good_bp_path = self.tdir / 'blueprints' / 'bp-good' / 'latest.json'
        for hook_script in WRAPPER_HOOKS:
            r6 = self._run_hook(
                hook_script,
                {'tool_input': {'file_path': str(good_bp_path)}},
                hook_script.parent.parent,
            )
            self.assertEqual(r6.returncode, 0, r6.stderr)
            self.assertIn('passed', json.loads(r6.stdout)['hookSpecificOutput']['additionalContext'])

    def test_unrelated_tracker_task_ignored_and_corrupt_json_overwrites_stale_hook(self):
        # Unrelated project with a coincidentally named task.json + reviews/fixture.json must NOT be touched
        tracker = self.root / 'tracker'
        (tracker / 'reviews').mkdir(parents=True)
        (tracker / 'task.json').write_text(json.dumps({'task_id': 'other', 'name': 'bug-tracker'}), encoding='utf-8')
        fixture = tracker / 'reviews' / 'fixture.json'
        fixture.write_text(json.dumps({'kind': 'critique'}), encoding='utf-8')

        r_ext = self._run_hook(AGY_HOOK, {'toolCall': {'name': 'write_file', 'args': {'Path': str(fixture)}}}, self.root)
        self.assertEqual(r_ext.returncode, 0, r_ext.stderr)
        self.assertEqual(json.loads(r_ext.stdout), {})
        self.assertFalse((tracker / 'validation').exists())
        for hook_script in WRAPPER_HOOKS:
            r_ext_w = self._run_hook(hook_script, {'tool_input': {'file_path': str(fixture)}}, self.root)
            self.assertEqual(r_ext_w.returncode, 0, r_ext_w.stderr)
            self.assertEqual(json.loads(r_ext_w.stdout), {})
            self.assertFalse((tracker / 'validation').exists())

        # Genuine InsightPro task with corrupt JSON must overwrite prior passing hook-latest.json
        corrupt = self.tdir / 'reviews' / 'bad.json'
        corrupt.parent.mkdir(parents=True, exist_ok=True)
        corrupt.write_text('{invalid json', encoding='utf-8')

        for hook_script in WRAPPER_HOOKS:
            self.store.save_validation_report(
                self.tdir,
                {'ok': True, 'status': 'pass', 'verification_status': 'verified', 'task_id': 'x', 'checked_at': 'x', 'errors': [], 'warnings': [], 'scope_disclaimer': 'd'},
                name='hook-latest',
            )
            r_bad = self._run_hook(hook_script, {'tool_input': {'file_path': str(corrupt)}}, self.root)
            self.assertEqual(r_bad.returncode, 0, r_bad.stderr)
            out_bad = json.loads(r_bad.stdout)
            self.assertIn('FAILED', out_bad['hookSpecificOutput']['additionalContext'])
            hook_saved = json.loads((self.tdir / 'validation' / 'hook-latest.json').read_text(encoding='utf-8'))
            self.assertFalse(hook_saved['ok'])
            self.assertEqual(hook_saved['errors'][0]['code'], 'INVALID_JSON')

    def test_qoder_declared_hook_command_and_boundary_safety(self):
        qoder_root = ROOT / 'plugins' / 'qoder' / 'insightpro'
        hooks_cfg = json.loads((qoder_root / 'hooks' / 'hooks.json').read_text(encoding='utf-8'))
        hook_cmd = hooks_cfg['hooks']['PostToolUse'][0]['hooks'][0]['command']

        bad_idea_dir = self.tdir / 'ideas' / 'idea-bad-cmd'
        bad_idea_dir.mkdir(parents=True)
        bad_v0001 = bad_idea_dir / 'v0001.json'
        bad_v0001.write_text(json.dumps({'title': 'Invalid 4-digit draft'}), encoding='utf-8')

        # 1. Execute literal hooks.json command with QODER_PLUGIN_ROOT resolved
        env = dict(os.environ, QODER_PLUGIN_ROOT=str(qoder_root))
        proc = subprocess.run(
            hook_cmd,
            shell=True,
            input=json.dumps({'tool_input': {'file_path': str(bad_v0001)}}),
            text=True,
            capture_output=True,
            cwd=str(self.root),
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertIn('FAILED', out['hookSpecificOutput']['additionalContext'])

        # 2. v0001.json validates its own payload rather than loading v001.json
        self.store.save_idea(
            self.tdir,
            {
                'title': 'Valid v001',
                'problem': 'p',
                'mechanism': 'm',
                'previous_work': [
                    {'title': f'W{i}', 'url': f'https://example.com/{i}', 'read_depth': 'abstract', 'source_location': 'abs', 'overlap': 'o', 'difference': 'd'}
                    for i in range(3)
                ],
                'novelty_check': {'search_queries': ['q'], 'closest_work': 'W0', 'already_done_test': 'no', 'remaining_contribution': 'yes', 'unresolved_risks': 'low'},
                'experiment': 's',
                'failure_conditions': 'n',
                'scientific_potential': 'p',
            },
            idea_id='idea-bad-cmd',
        )
        r_v4 = self._run_hook(QODER_HOOK, {'tool_input': {'file_path': str(bad_v0001)}}, self.root)
        self.assertEqual(r_v4.returncode, 0, r_v4.stderr)
        self.assertIn('FAILED', json.loads(r_v4.stdout)['hookSpecificOutput']['additionalContext'])

        # 3. Non-dict JSON array must return structured INVALID_ARTIFACT_TYPE failure, not crash
        arr_path = self.tdir / 'ideas' / 'idea-arr' / 'latest.json'
        arr_path.parent.mkdir(parents=True)
        arr_path.write_text('[]', encoding='utf-8')
        r_arr = self._run_hook(QODER_HOOK, {'tool_input': {'file_path': str(arr_path)}}, self.root)
        self.assertEqual(r_arr.returncode, 0, r_arr.stderr)
        self.assertIn('FAILED', json.loads(r_arr.stdout)['hookSpecificOutput']['additionalContext'])
        hook_saved = json.loads((self.tdir / 'validation' / 'hook-latest.json').read_text(encoding='utf-8'))
        self.assertEqual(hook_saved['errors'][0]['code'], 'INVALID_ARTIFACT_TYPE')

        # 4. Symlinked artifact directory in an unrelated workspace must never touch authentic task
        self.store.save_validation_report(
            self.tdir,
            {'ok': True, 'status': 'pass', 'verification_status': 'verified', 'task_id': 'x', 'checked_at': 'x', 'errors': [], 'warnings': [], 'scope_disclaimer': 'd'},
            name='hook-latest',
        )
        decoy = self.root / 'decoy-task'
        decoy.mkdir()
        (decoy / 'ideas').symlink_to(self.tdir / 'ideas')
        r_sym = self._run_hook(
            QODER_HOOK,
            {'tool_input': {'file_path': str(decoy / 'ideas' / 'idea-arr' / 'latest.json')}},
            self.root,
        )
        self.assertEqual(r_sym.returncode, 0, r_sym.stderr)
        self.assertEqual(json.loads(r_sym.stdout), {})
        hook_after = json.loads((self.tdir / 'validation' / 'hook-latest.json').read_text(encoding='utf-8'))
        self.assertTrue(hook_after['ok'])


if __name__ == '__main__':
    unittest.main()
