#!/usr/bin/env python3
"""Tests for AGY, Claude Code, Cursor, Qoder, Kimi Code, ZCode, OpenCode, and Pi hook wrappers."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
AGY_HOOK = ROOT / 'plugins' / 'agy' / 'insightpro' / 'hooks' / 'validate_artifact.py'
CC_HOOK = ROOT / 'plugins' / 'claude-code' / 'insightpro' / 'hooks' / 'validate_artifact.py'
CURSOR_HOOK = ROOT / 'plugins' / 'cursor' / 'insightpro' / 'hooks' / 'validate_artifact.py'
QODER_HOOK = ROOT / 'plugins' / 'qoder' / 'insightpro' / 'hooks' / 'validate_artifact.py'
KIMI_HOOK = ROOT / 'plugins' / 'kimi-code' / 'insightpro' / 'hooks' / 'validate_artifact.py'
ZCODE_HOOK = ROOT / 'plugins' / 'zcode' / 'insightpro' / 'hooks' / 'validate_artifact.py'
OPENCODE_HOOK = ROOT / 'plugins' / 'opencode' / 'insightpro' / 'hooks' / 'validate_artifact.py'
PI_HOOK = ROOT / 'plugins' / 'pi' / 'insightpro' / 'hooks' / 'validate_artifact.py'
WRAPPER_HOOKS = (CC_HOOK, QODER_HOOK, KIMI_HOOK, ZCODE_HOOK)
NODE_BIN = shutil.which('node')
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

    def test_kimi_zcode_and_opencode_hooks_and_node_lib(self):
        # Unrelated file ignored fast by OpenCode hook
        other = self.root / 'notes.md'
        other.write_text('# note\n', encoding='utf-8')
        r_other = self._run_hook(OPENCODE_HOOK, {'file_path': str(other)}, self.root)
        self.assertEqual(r_other.returncode, 0, r_other.stderr)
        self.assertEqual(json.loads(r_other.stdout), {})

        # Invalid idea inside authentic task workspace
        bad_dir = self.tdir / 'ideas' / 'idea-new-hooks'
        bad_dir.mkdir(parents=True)
        bad_path = bad_dir / 'latest.json'
        bad_path.write_text(json.dumps({'title': 'Incomplete'}), encoding='utf-8')
        rel_bad = str(bad_path.resolve().relative_to(self.root.resolve()))

        # 1. Literal Kimi Code kimi.plugin.json hook command (cwd = plugin root)
        kimi_root = ROOT / 'plugins' / 'kimi-code' / 'insightpro'
        kimi_manifest = json.loads((kimi_root / 'kimi.plugin.json').read_text(encoding='utf-8'))
        kimi_cmd = kimi_manifest['hooks'][0]['command']
        proc_kimi = subprocess.run(
            kimi_cmd,
            shell=True,
            input=json.dumps({'cwd': str(self.root), 'tool_input': {'path': rel_bad}, 'tool_output': 'Wrote file.'}),
            text=True,
            capture_output=True,
            cwd=str(kimi_root),
            timeout=30,
        )
        self.assertEqual(proc_kimi.returncode, 0, proc_kimi.stderr)
        kimi_out = json.loads(proc_kimi.stdout)
        self.assertIn('FAILED', kimi_out.get('message', ''))
        self.assertIn('FAILED', kimi_out.get('hookSpecificOutput', {}).get('updatedToolOutput', ''))

        # Truncated Kimi tool_output (>= 2000 chars) must NOT overwrite tool output
        proc_kimi_long = subprocess.run(
            kimi_cmd,
            shell=True,
            input=json.dumps({'cwd': str(self.root), 'tool_input': {'path': rel_bad}, 'tool_output': 'x' * 2000}),
            text=True,
            capture_output=True,
            cwd=str(kimi_root),
            timeout=30,
        )
        self.assertEqual(proc_kimi_long.returncode, 0, proc_kimi_long.stderr)
        kimi_long_out = json.loads(proc_kimi_long.stdout)
        self.assertNotIn('updatedToolOutput', kimi_long_out.get('hookSpecificOutput', {}))

        # 2. Literal ZCode hooks/hooks.json process executor (${ZCODE_PLUGIN_ROOT} substituted)
        zcode_root = ROOT / 'plugins' / 'zcode' / 'insightpro'
        zcode_hooks = json.loads((zcode_root / 'hooks' / 'hooks.json').read_text(encoding='utf-8'))
        zh = zcode_hooks['hooks']['PostToolUse'][0]['hooks'][0]
        self.assertEqual(zh['type'], 'process')
        argv = [zh['command'], *[a.replace('${ZCODE_PLUGIN_ROOT}', str(zcode_root)) for a in zh['args']]]
        proc_zcode = subprocess.run(
            argv,
            input=json.dumps({'cwd': str(self.root), 'tool_input': {'file_path': rel_bad}}),
            text=True,
            capture_output=True,
            cwd=str(self.root),
            timeout=30,
        )
        self.assertEqual(proc_zcode.returncode, 0, proc_zcode.stderr)
        zcode_out = json.loads(proc_zcode.stdout)
        self.assertIn('FAILED', zcode_out.get('hookSpecificOutput', {}).get('additionalContext', ''))

        # 3. OpenCode hook script direct test (relative path + cwd)
        r_oc = self._run_hook(OPENCODE_HOOK, {'cwd': str(self.root), 'path': rel_bad}, self.root)
        self.assertEqual(r_oc.returncode, 0, r_oc.stderr)
        oc_out = json.loads(r_oc.stdout)
        self.assertFalse(oc_out['ok'])
        self.assertIn('FAILED', oc_out['summary'])

        # 4. Symlink escape, `<symlink>/..` traversal, and NUL-byte fail-open rejected by new hooks
        decoy = self.root / 'decoy-new'
        decoy.mkdir()
        (decoy / 'ideas').symlink_to(self.tdir / 'ideas')
        traversal_path = f'{decoy}/ideas/../{bad_path.resolve().relative_to(self.tdir.resolve())}'
        for hook_script in (KIMI_HOOK, ZCODE_HOOK, OPENCODE_HOOK):
            for bad_input in (
                str(decoy / 'ideas' / 'idea-new-hooks' / 'latest.json'),
                traversal_path,
                str(bad_path) + '\x00evil',
            ):
                payload = (
                    {'file_path': bad_input}
                    if hook_script == OPENCODE_HOOK
                    else {'tool_input': {'file_path': bad_input}}
                )
                r_sym = self._run_hook(hook_script, payload, self.root)
                self.assertEqual(r_sym.returncode, 0, r_sym.stderr)
                self.assertEqual(json.loads(r_sym.stdout), {})

        # 5. OpenCode zero-dep ESM lib.js contract (if Node is available)
        if NODE_BIN:
            oc_root = ROOT / 'plugins' / 'opencode' / 'insightpro'
            lib_uri = (oc_root / 'lib.js').as_uri()
            script = f"""
import * as lib from {json.dumps(lib_uri)};
const skill = await lib.loadInsightProSkill({json.dumps(str(oc_root))});
const unrelated = lib.extractCandidatePaths('write', {{ path: 'src/app.py' }});
const nonTaskIdeas = lib.extractCandidatePaths('write', {{ path: 'src/ideas/demo.json' }});
const writeCand = lib.extractCandidatePaths('write', {{ path: 123, file_path: {json.dumps(rel_bad)} }});
const patchText = [
  '*** Begin Patch',
  '*** Add File: ' + {json.dumps(rel_bad)},
  '*** Update File: ' + {json.dumps(rel_bad)},
  '*** Update File: README.md',
  '*** End Patch',
].join('\\n');
const patchCand = lib.extractCandidatePaths('patch', {{ patchText }});
const summary = await lib.runArtifactValidation({json.dumps(str(oc_root))}, {json.dumps(rel_bad)}, {{ cwd: {json.dumps(str(self.root))} }});
const unrelatedSummary = await lib.runArtifactValidation({json.dumps(str(oc_root))}, {json.dumps(str(other))}, {{ cwd: {json.dumps(str(self.root))} }});
const failOpen = await lib.runArtifactValidation({json.dumps(str(oc_root))}, {json.dumps(rel_bad)}, {{ cwd: {json.dumps(str(self.root))}, pythonBin: '/nonexistent/python' }});
const rStr = lib.appendValidationToResult({{ content: 'Wrote file.' }}, [summary]);
const rPrim = lib.appendValidationToResult('plain', [summary]);
const rArr = lib.appendValidationToResult({{ content: [{{ type: 'text', text: 'ok' }}] }}, [summary]);
const rEmpty = lib.appendValidationToResult({{ output: 'ok' }}, [summary]);
const rNoop = lib.appendValidationToResult({{ content: 'same' }}, []);
console.log(JSON.stringify({{ skillId: skill.id, hasPaths: skill.content.includes('Resolved OpenCode Runtime Paths'), unrelated, nonTaskIdeas, writeCand, patchCand, summary, unrelatedSummary, failOpen, rStr, rPrim, rArr, rEmpty, rNoop }}));
"""
            proc_node = subprocess.run(
                [NODE_BIN, '--input-type=module', '-e', script],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc_node.returncode, 0, proc_node.stderr + proc_node.stdout)
            out = json.loads(proc_node.stdout)
            self.assertEqual(out['skillId'], 'insightpro')
            self.assertTrue(out['hasPaths'])
            self.assertEqual(out['unrelated'], [])
            self.assertEqual(out['nonTaskIdeas'], [])
            self.assertEqual(out['writeCand'], [rel_bad])
            self.assertEqual(out['patchCand'], [rel_bad])
            self.assertIn('FAILED', out['summary'])
            self.assertIsNone(out['unrelatedSummary'])
            self.assertIsNone(out['failOpen'])
            self.assertIn('[InsightPro Validation]', out['rStr']['content'])
            self.assertTrue(out['rPrim'].startswith('plain\n\n[InsightPro Validation]'))
            self.assertEqual(out['rArr']['content'][-1]['type'], 'text')
            self.assertIn('[InsightPro Validation]', out['rEmpty']['content'])
            self.assertEqual(out['rNoop']['content'], 'same')

    def test_pi_hook_and_extension_lib_contract(self):
        other = self.root / 'notes.md'
        other.write_text('# note\n', encoding='utf-8')
        bad_dir = self.tdir / 'ideas' / 'idea-pi-hooks'
        bad_dir.mkdir(parents=True)
        bad_path = bad_dir / 'latest.json'
        bad_path.write_text(json.dumps({'title': 'Incomplete'}), encoding='utf-8')
        rel_bad = str(bad_path.resolve().relative_to(self.root.resolve()))

        # Direct Pi hook wrapper test + traversal / NUL / symlink guards
        r_pi = self._run_hook(PI_HOOK, {'cwd': str(self.root), 'path': rel_bad}, self.root)
        self.assertEqual(r_pi.returncode, 0, r_pi.stderr)
        pi_out = json.loads(r_pi.stdout)
        self.assertFalse(pi_out['ok'])
        self.assertIn('FAILED', pi_out['summary'])
        hook_latest = json.loads((self.tdir / 'validation' / 'hook-latest.json').read_text(encoding='utf-8'))
        self.assertFalse(hook_latest['ok'])

        decoy = self.root / 'decoy-pi'
        decoy.mkdir()
        (decoy / 'ideas').symlink_to(self.tdir / 'ideas')
        traversal_path = f'{decoy}/ideas/../{bad_path.resolve().relative_to(self.tdir.resolve())}'
        for bad_input in (
            str(decoy / 'ideas' / 'idea-pi-hooks' / 'latest.json'),
            traversal_path,
            str(bad_path) + '\x00evil',
        ):
            r_sym = self._run_hook(PI_HOOK, {'file_path': bad_input}, self.root)
            self.assertEqual(r_sym.returncode, 0, r_sym.stderr)
            self.assertEqual(json.loads(r_sym.stdout), {})

        if NODE_BIN:
            pi_root = ROOT / 'plugins' / 'pi' / 'insightpro'
            lib_uri = (pi_root / 'extensions' / 'lib.js').as_uri()
            ext_uri = (pi_root / 'extensions' / 'insightpro.js').as_uri()
            script = f"""
import * as lib from {json.dumps(lib_uri)};
import initExt from {json.dumps(ext_uri)};
const unrelated = lib.extractCandidatePaths('write', {{ path: 'src/app.py' }});
const editCand = lib.extractCandidatePaths('edit', {{ file_path: {json.dumps(rel_bad)} }});
const summary = await lib.runArtifactValidation({json.dumps(str(pi_root))}, {json.dumps(rel_bad)}, {{ cwd: {json.dumps(str(self.root))} }});
const failOpen = await lib.runArtifactValidation({json.dumps(str(pi_root))}, {json.dumps(rel_bad)}, {{ cwd: {json.dumps(str(self.root))}, pythonBin: '/nonexistent/python' }});
const ev = {{ content: [{{ type: 'text', text: 'wrote' }}], structuredContent: {{ ok: true }} }};
const patched = lib.appendValidationToToolResult(ev, [summary]);
const noop = lib.appendValidationToToolResult(ev, []);
let handler = null;
initExt({{ on(name, fn) {{ if (name === 'tool_result') handler = fn; }} }});
const skippedErr = await handler({{ toolName: 'write', isError: true, input: {{ path: {json.dumps(rel_bad)} }}, content: [] }}, {{ cwd: {json.dumps(str(self.root))} }});
const liveRes = await handler({{ toolName: 'write', isError: false, input: {{ path: {json.dumps(rel_bad)} }}, content: [{{ type: 'text', text: 'ok' }}], structuredContent: {{ kept: 1 }} }}, {{ cwd: {json.dumps(str(self.root))} }});
console.log(JSON.stringify({{ unrelated, editCand, summary, failOpen, patched, noopIsUndefined: noop === undefined, skippedErrIsUndefined: skippedErr === undefined, liveRes }}));
"""
            proc_node = subprocess.run(
                [NODE_BIN, '--input-type=module', '-e', script],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc_node.returncode, 0, proc_node.stderr + proc_node.stdout)
            out = json.loads(proc_node.stdout)
            self.assertEqual(out['unrelated'], [])
            self.assertEqual(out['editCand'], [rel_bad])
            self.assertIn('FAILED', out['summary'])
            self.assertIsNone(out['failOpen'])
            self.assertEqual(out['patched']['structuredContent'], {'ok': True})
            self.assertIn('[InsightPro Validation]', out['patched']['content'][-1]['text'])
            self.assertTrue(out['noopIsUndefined'])
            self.assertTrue(out['skippedErrIsUndefined'])
            self.assertEqual(out['liveRes']['structuredContent'], {'kept': 1})
            self.assertIn('[InsightPro Validation]', out['liveRes']['content'][-1]['text'])

    def test_cursor_hook_command_payloads_and_boundary_safety(self):
        bad_dir = self.tdir / 'ideas' / 'idea-cursor-hooks'
        bad_dir.mkdir(parents=True)
        bad_path = bad_dir / 'latest.json'
        bad_path.write_text(json.dumps({'title': 'Incomplete'}), encoding='utf-8')
        rel_bad = str(bad_path.resolve().relative_to(self.root.resolve()))

        # 1. Literal hooks/hooks.json command with ${CURSOR_PLUGIN_ROOT} substituted (afterFileEdit)
        cur_root = ROOT / 'plugins' / 'cursor' / 'insightpro'
        cur_hooks = json.loads((cur_root / 'hooks' / 'hooks.json').read_text(encoding='utf-8'))
        self.assertEqual(cur_hooks['version'], 1)
        cmd = cur_hooks['hooks']['afterFileEdit'][0]['command'].replace('${CURSOR_PLUGIN_ROOT}', str(cur_root))
        proc_after = subprocess.run(
            cmd,
            shell=True,
            input=json.dumps({'file_path': rel_bad, 'workspace_roots': [str(self.root)]}),
            text=True,
            capture_output=True,
            cwd=str(self.root),
            timeout=30,
        )
        self.assertEqual(proc_after.returncode, 0, proc_after.stderr)
        out_after = json.loads(proc_after.stdout)
        self.assertIn('FAILED', out_after.get('additional_context', ''))
        hook_latest = json.loads((self.tdir / 'validation' / 'hook-latest.json').read_text(encoding='utf-8'))
        self.assertFalse(hook_latest['ok'])

        # 2. postToolUse payload shape + CURSOR_PROJECT_DIR fallback
        env = dict(os.environ, CURSOR_PROJECT_DIR=str(self.root))
        proc_post = subprocess.run(
            [sys.executable, str(CURSOR_HOOK)],
            input=json.dumps({'tool_input': {'file_path': rel_bad}}),
            text=True,
            capture_output=True,
            cwd='/tmp',
            env=env,
            timeout=30,
        )
        self.assertEqual(proc_post.returncode, 0, proc_post.stderr)
        self.assertIn('FAILED', json.loads(proc_post.stdout).get('additional_context', ''))

        # 2b. postToolUse skips read-only tools and errored tool calls
        for skipped_payload in (
            {'tool_name': 'Read', 'tool_input': {'file_path': rel_bad}},
            {'tool_name': 'Write', 'error': 'permission denied', 'tool_input': {'file_path': rel_bad}},
            {'tool_name': 'Edit', 'tool_response': {'isError': True}, 'tool_input': {'file_path': rel_bad}},
        ):
            r_skip = self._run_hook(CURSOR_HOOK, skipped_payload, self.root)
            self.assertEqual(r_skip.returncode, 0, r_skip.stderr)
            self.assertEqual(json.loads(r_skip.stdout), {})

        # 3. Symlink escape, <symlink>/.. traversal, and NUL byte fail-open rejected
        decoy = self.root / 'decoy-cursor'
        decoy.mkdir()
        (decoy / 'ideas').symlink_to(self.tdir / 'ideas')
        traversal_path = f'{decoy}/ideas/../{bad_path.resolve().relative_to(self.tdir.resolve())}'
        for bad_input in (
            str(decoy / 'ideas' / 'idea-cursor-hooks' / 'latest.json'),
            traversal_path,
            str(bad_path) + '\x00evil',
        ):
            r_sym = self._run_hook(CURSOR_HOOK, {'file_path': bad_input}, self.root)
            self.assertEqual(r_sym.returncode, 0, r_sym.stderr)
            self.assertEqual(json.loads(r_sym.stdout), {})


if __name__ == '__main__':
    unittest.main()
