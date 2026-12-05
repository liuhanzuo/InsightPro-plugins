#!/usr/bin/env python3
"""Tests for Core evidence ledger integrity, security boundaries, secret redaction, and concurrency."""
from concurrent.futures import ProcessPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / 'core'
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from insightpro_core.artifacts.store import TaskStore  # noqa: E402
from insightpro_core.evidence.ledger import (  # noqa: E402
    EvidenceIntegrityError,
    EvidenceLedger,
    extract_verified_evidence,
    merge_shards,
    read_all_records,
)
from insightpro_core.knowledge.client import APIError  # noqa: E402
from insightpro_core.utils import validate_identifier  # noqa: E402


def _worker_concurrent_job(args):
    task_dir, worker_idx = args
    actor = f'worker-{worker_idx:02d}'
    ledger = EvidenceLedger.for_task(task_dir, actor=actor, base_url='https://insightpro-api.einsia.ai')
    payload = json.dumps(
        {
            'ok': True,
            'data': {
                'id': f'dom-I{worker_idx:04d}',
                'kind': 'insight',
                'statement': f'Insight from worker {worker_idx}',
            },
        }
    ).encode('utf-8')
    # Every worker writes its own shard + also writes one shared identical response to exercise content-addressed locking
    shared_payload = json.dumps(
        {'ok': True, 'data': {'id': 'dom-P0001', 'kind': 'problem', 'statement': 'Shared problem'}}
    ).encode('utf-8')
    ledger.record_api_response(
        method='GET',
        url=f'https://insightpro-api.einsia.ai/api/v1/entries/dom-I{worker_idx:04d}',
        status=200,
        raw_bytes=payload,
        attempt=1,
        max_attempts=1,
    )
    ledger.record_api_response(
        method='GET',
        url='https://insightpro-api.einsia.ai/api/v1/entries/dom-P0001',
        status=200,
        raw_bytes=shared_payload,
        attempt=1,
        max_attempts=1,
    )

    store = TaskStore()
    card = {
        'title': f'Worker {worker_idx} Idea',
        'problem': 'Problem dom-P0001',
        'mechanism': f'Insight dom-I{worker_idx:04d}',
        'previous_work': [
            {
                'title': f'W{i}',
                'url': f'https://example.com/{i}',
                'read_depth': 'abstract',
                'source_location': 'abstract',
                'overlap': 'x',
                'difference': 'y',
            }
            for i in range(3)
        ],
        'novelty_check': {
            'search_queries': ['q'],
            'closest_work': 'W0',
            'already_done_test': 'delta',
            'remaining_contribution': 'rem',
            'unresolved_risks': 'risk',
        },
        'experiment': 'exp',
        'failure_conditions': 'fail',
        'scientific_potential': 'cond',
    }
    # Write both a per-worker idea and a contended shared idea_id to exercise flock versioning
    store.save_idea(task_dir, dict(card), idea_id=f'idea-worker-{worker_idx:02d}', actor=actor)
    store.save_idea(task_dir, dict(card), idea_id='shared-contended-idea', actor=actor)
    return actor


class EvidenceAndConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = TaskStore(self.root / 'tasks')
        self.tdir, self.meta = self.store.init_task(question='Concurrency and security test')

    def tearDown(self):
        for p in self.root.rglob('*'):
            if p.is_file():
                try:
                    p.chmod(0o644)
                except OSError:
                    pass
        self.tmp.cleanup()

    def test_identifier_path_traversal_rejected(self):
        for bad in ('', '../escape', 'a/b', 'a\\b', '.hidden', 'foo..bar'):
            with self.assertRaises(ValueError):
                validate_identifier(bad, 'task_id')
            with self.assertRaises(ValueError):
                self.store.task_dir(bad)

    def test_secret_redaction_before_hashing(self):
        ledger = EvidenceLedger.for_task(self.tdir, actor='sec-tester')
        raw = json.dumps(
            {
                'ok': True,
                'data': {
                    'id': 'd-I0001',
                    'kind': 'insight',
                    'note': 'key sk-secret1234567890abcdef and bearer Bearer my-top-secret-jwt',
                },
            }
        ).encode('utf-8')
        rec = ledger.record_api_response(
            method='GET',
            url='https://insightpro-api.einsia.ai/api/v1/entries/d-I0001?api_key=verysecretkey123',
            status=200,
            raw_bytes=raw,
        )
        snap = self.tdir / rec['snapshot_path']
        shard_text = (self.tdir / 'evidence' / 'shards' / 'sec-tester.jsonl').read_text(encoding='utf-8')
        snap_text = snap.read_text(encoding='utf-8')
        self.assertNotIn('sk-secret1234567890abcdef', snap_text)
        self.assertNotIn('my-top-secret-jwt', snap_text)
        self.assertNotIn('verysecretkey123', shard_text)
        ev = extract_verified_evidence(self.tdir, expected_base_url='https://insightpro-api.einsia.ai')
        self.assertEqual(ev['integrity_errors'], [])
        self.assertIn('d-I0001', ev['entries_by_id'])

    def test_tamper_origin_conflict_and_symlink_detection(self):
        ledger = EvidenceLedger.for_task(self.tdir, actor='tamper-tester')
        raw = json.dumps({'ok': True, 'data': {'id': 'd-I0002', 'kind': 'insight'}}).encode('utf-8')
        rec = ledger.record_api_response(
            method='GET',
            url='https://insightpro-api.einsia.ai/api/v1/entries/d-I0002',
            status=200,
            raw_bytes=raw,
            request_id='req-1',
            attempt=1,
        )
        snap = self.tdir / rec['snapshot_path']
        snap.chmod(0o644)
        snap.write_text('{"tampered": true}\n', encoding='utf-8')

        ev = extract_verified_evidence(self.tdir, expected_base_url='https://insightpro-api.einsia.ai')
        self.assertTrue(any('TAMPERED_SNAPSHOT' in e for e in ev['integrity_errors']), ev['integrity_errors'])

        # Conflicting attempt in same shard
        shard = self.tdir / 'evidence' / 'shards' / 'tamper-tester.jsonl'
        with open(shard, 'a', encoding='utf-8') as fh:
            bad_rec = dict(rec, status=500)
            fh.write(json.dumps(bad_rec) + '\n')
        ev2 = extract_verified_evidence(self.tdir, expected_base_url='https://other-host.invalid')
        self.assertTrue(any('CONFLICTING_API_RECORD' in e for e in ev2['integrity_errors']))
        self.assertTrue(any('ORIGIN_MISMATCH' in e for e in ev2['integrity_errors']))

        # Symlink inside shards rejected cleanly
        outside = self.root / 'outside.jsonl'
        outside.write_text('{}\n', encoding='utf-8')
        link = self.tdir / 'evidence' / 'shards' / 'evil-link.jsonl'
        link.symlink_to(outside)
        ev3 = extract_verified_evidence(self.tdir)
        self.assertTrue(any('Symlinked' in e for e in ev3['integrity_errors']))

    def test_multiprocess_concurrent_shards_and_versioned_ideas(self):
        tasks = [(str(self.tdir), i) for i in range(1, 9)]
        with ProcessPoolExecutor(max_workers=4) as pool:
            actors = list(pool.map(_worker_concurrent_job, tasks))
        self.assertEqual(len(actors), 8)

        merged = merge_shards(self.tdir)
        self.assertEqual(len(merged), 16)
        ev = extract_verified_evidence(self.tdir, expected_base_url='https://insightpro-api.einsia.ai')
        self.assertEqual(ev['integrity_errors'], [])
        self.assertIn('dom-P0001', ev['entries_by_id'])
        for i in range(1, 9):
            self.assertIn(f'dom-I{i:04d}', ev['entries_by_id'])

        contended_dir = self.tdir / 'ideas' / 'shared-contended-idea'
        versions = sorted(p.name for p in contended_dir.glob('v*.json'))
        self.assertEqual(versions, [f'v{i:03d}.json' for i in range(1, 9)])

    def test_clean_task_evidence_downgrades_to_unverified(self):
        ledger = EvidenceLedger.for_task(self.tdir, actor='main')
        ledger.record_api_response(
            method='GET',
            url='https://insightpro-api.einsia.ai/api/v1/stats',
            status=200,
            raw_bytes=b'{"ok":true,"data":{"domains":856}}',
        )
        res = self.store.clean_task(self.tdir, evidence_only=True)
        self.assertFalse(res['logging_enabled'])
        self.assertFalse(self.store.load_task(self.tdir)['logging_enabled'])
        self.assertEqual(list((self.tdir / 'evidence' / 'responses').glob('*')), [])

    def test_worker_brief_all_roles_and_absolute_paths(self):
        self.store.save_idea(
            self.tdir,
            {
                'title': 'Seed Card',
                'problem': 'P',
                'mechanism': 'M',
                'previous_work': [{'title': 'w', 'url': 'u', 'read_depth': 'a', 'source_location': 's', 'overlap': 'o', 'difference': 'd'} for _ in range(3)],
                'novelty_check': {'search_queries': ['q'], 'closest_work': 'w', 'already_done_test': 'd', 'remaining_contribution': 'r', 'unresolved_risks': 'k'},
                'experiment': 'e',
                'failure_conditions': 'f',
                'scientific_potential': 'p',
            },
            idea_id='idea-seed',
            actor='explorer-a',
        )
        cli = ROOT / 'plugins' / 'codex' / 'insightpro' / 'skills' / 'insightpro' / 'scripts' / 'insightpro_cli.py'
        for role in ('explore', 'critique', 'revise', 'select', 'blueprint'):
            proc = subprocess.run(
                [
                    sys.executable,
                    str(cli),
                    'worker-brief',
                    '--task-dir',
                    str(self.tdir),
                    '--actor',
                    f'worker-{role}',
                    '--role',
                    role,
                    '--focus',
                    f'focus-{role}',
                    '--json',
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out['role'], role)
            self.assertEqual(out['cli_path'], str(cli.resolve()))
            self.assertTrue(Path(out['references_dir']).is_dir())
            self.assertEqual(out['task_dir'], str(self.tdir.resolve()))
            self.assertIn(f'--actor worker-{role}', out['brief'])
            self.assertIn(f'focus-{role}', out['brief'])
            if role in ('critique', 'select', 'blueprint'):
                self.assertIn('idea-seed', out['brief'])
            if role == 'blueprint':
                self.assertIn('save-blueprint', out['brief'])
                self.assertIn('blueprint.md', out['brief'])
            elif role == 'select':
                self.assertIn('evidence leads', out['brief'])
            elif role == 'revise':
                self.assertIn('no experimental', out['brief'])

    def test_task_status_before_validation(self):
        cli = ROOT / 'plugins' / 'codex' / 'insightpro' / 'skills' / 'insightpro' / 'scripts' / 'insightpro_cli.py'
        proc = subprocess.run(
            [sys.executable, str(cli), 'task-status', '--task-dir', str(self.tdir), '--json'],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data['ok'])
        self.assertIsNone(data['latest_validation'])

    def test_duplicate_paper_observations_merge_cleanly_and_rebuild_over_corrupt_ledger(self):
        l1 = EvidenceLedger.for_task(self.tdir, actor='worker-1')
        l2 = EvidenceLedger.for_task(self.tdir, actor='worker-2')
        r1 = l1.register_evidence(source_type='paper', title='Same Paper', url='https://arxiv.org/abs/2601.00001', content='Abstract text')
        r2 = l2.register_evidence(source_type='paper', title='Same Paper', url='https://arxiv.org/abs/2601.00001', content='Abstract text')
        self.assertNotEqual(r1['evidence_id'], r2['evidence_id'])
        self.assertEqual(r1['sha256'], r2['sha256'])
        self.assertEqual(r1['snapshot_path'], r2['snapshot_path'])

        # Corrupt derived ledger.jsonl deliberately; merge_shards must rebuild strictly from healthy shards/*.jsonl
        (self.tdir / 'evidence' / 'ledger.jsonl').write_text('{"corrupt": invalid json\n', encoding='utf-8')
        merged = merge_shards(self.tdir)
        self.assertEqual(len(merged), 2)
        ev = extract_verified_evidence(self.tdir)
        self.assertEqual(ev['integrity_errors'], [])
        self.assertEqual(sorted(ev['observed_actors']), ['worker-1', 'worker-2'])

    def test_actor_shard_mismatch_sha_reuse_tamper_and_unverified_full_context(self):
        l1 = EvidenceLedger.for_task(self.tdir, actor='alice')
        rec = l1.register_evidence(source_type='web', title='Valid', url='https://example.org/a', content={'ok': True})
        # Append forged row claiming another actor AND second row referencing same snapshot with mismatched sha256
        shard = self.tdir / 'evidence' / 'shards' / 'alice.jsonl'
        with open(shard, 'a', encoding='utf-8') as fh:
            forged_actor = dict(rec, evidence_id='ev-forged-actor', actor='bob')
            forged_sha = dict(rec, evidence_id='ev-forged-sha', sha256='0' * 64)
            fh.write(json.dumps(forged_actor) + '\n')
            fh.write(json.dumps(forged_sha) + '\n')

        # Write unreceipted full_domain_context.jsonl claiming dom-P9999
        (self.tdir / 'evidence' / 'full_domain_context.jsonl').write_text(
            json.dumps({'id': 'dom-P9999', 'kind': 'problem', 'statement': 'Injected'}) + '\n',
            encoding='utf-8',
        )
        ev = extract_verified_evidence(self.tdir)
        errs = '\n'.join(ev['integrity_errors'])
        self.assertIn('ACTOR_SHARD_MISMATCH', errs)
        self.assertIn('TAMPERED_SNAPSHOT', errs)
        self.assertIn('UNVERIFIED_FULL_CONTEXT', errs)
        self.assertNotIn('dom-P9999', ev['entries_by_id'])

    def test_structured_secret_redaction_before_hashing(self):
        ledger = EvidenceLedger.for_task(self.tdir, actor='sec')
        raw = json.dumps({'ok': True, 'data': {'api_key': 'super_secret_val', 'password': 'pw123', 'title': 'Clean'}}).encode('utf-8')
        rec = ledger.record_api_response(method='GET', url='https://insightpro-api.einsia.ai/api/v1/stats', status=200, raw_bytes=raw)
        snap = (self.tdir / rec['snapshot_path']).read_text(encoding='utf-8')
        self.assertNotIn('super_secret_val', snap)
        self.assertNotIn('pw123', snap)
        self.assertIn('[REDACTED]', snap)

    def test_clean_task_symlink_safe_and_generation_blocks_stale_worker(self):
        stale_worker = EvidenceLedger.for_task(self.tdir, actor='stale')
        stale_worker.record_api_response(
            method='GET',
            url='https://insightpro-api.einsia.ai/api/v1/stats',
            status=200,
            raw_bytes=b'{"ok":true,"data":{"domains":856}}',
        )
        self.store.save_validation_report(self.tdir, {'ok': True, 'status': 'pass', 'verification_status': 'verified', 'task_id': self.meta['task_id'], 'checked_at': 'x', 'errors': [], 'warnings': [], 'scope_disclaimer': 'd'})
        (self.tdir / 'outputs' / 'SEARCH_LOG.md').write_text('# stale\n', encoding='utf-8')

        # Place symlink pointing outside task with 0o600 perms — clean_task must unlink WITHOUT chmodding external target
        outside = self.root / 'outside_target.txt'
        outside.write_text('secret', encoding='utf-8')
        outside.chmod(0o600)
        (self.tdir / 'evidence' / 'evil_link.txt').symlink_to(outside)

        res = self.store.clean_task(self.tdir, evidence_only=True)
        self.assertEqual(res['evidence_generation'], 2)
        self.assertEqual(outside.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.tdir / 'validation' / 'latest.json').exists())
        self.assertFalse((self.tdir / 'outputs' / 'SEARCH_LOG.md').exists())

        # Stale worker opened before cleanup must NOT repopulate shards
        post = stale_worker.register_evidence(source_type='web', title='Late', url='https://example.org', content='late')
        self.assertFalse(post.get('persisted', True))
        self.assertEqual(list((self.tdir / 'evidence' / 'shards').glob('*.jsonl')), [])

    def test_worker_brief_modes_scope_and_constraints(self):
        strict_dir, _ = self.store.init_task(
            question='Strict test',
            scope='Keep math assumptions under Gaussian noise',
            mode='strict_single',
            cross_domains=['optimization'],
        )
        with self.assertRaises(ValueError):
            self.store.build_worker_brief(strict_dir, actor='w1', role='explore')

        brief = self.store.build_worker_brief(
            strict_dir,
            actor='w1',
            role='custom',
            assignment='Verify Lemma 2 citation accuracy',
            expected_return='Return JSON list of citation matches',
            access_mode='return-only',
            allow_strict_single_override=True,
        )
        self.assertEqual(brief['access_mode'], 'return-only')
        self.assertIn('Gaussian noise', brief['brief'])
        self.assertIn('optimization', brief['brief'])
        self.assertIn('Verify Lemma 2', brief['brief'])
        self.assertIn('--no-log', brief['brief'])

        full_dir, _ = self.store.init_task(
            question='Full context brief test',
            knowledge_mode='full',
            primary_domain='adaptive-compute-termination',
        )
        full_brief = self.store.build_worker_brief(full_dir, actor='w2', role='explore')
        self.assertIn('domain-context adaptive-compute-termination', full_brief['brief'])
        self.assertIn('full_domain_context.jsonl', full_brief['brief'])

    def test_init_task_validation_and_parent_version_conflict(self):
        with self.assertRaises(APIError):
            self.store.init_task(question='Bad base', api_base_url='https://user:pass@evil.example')
        t2, _ = self.store.init_task(question='Unique', task_id='dup-task')
        with self.assertRaises(FileExistsError):
            self.store.init_task(question='Dup', task_id='dup-task')

        base_card = {
            'title': 'C',
            'problem': 'P',
            'mechanism': 'M',
            'previous_work': [{'title': 'w', 'url': 'u', 'read_depth': 'a', 'source_location': 's', 'overlap': 'o', 'difference': 'd'} for _ in range(3)],
            'novelty_check': {'search_queries': ['q'], 'closest_work': 'w', 'already_done_test': 'd', 'remaining_contribution': 'r', 'unresolved_risks': 'k'},
            'experiment': 'e',
            'failure_conditions': 'f',
            'scientific_potential': 'p',
        }
        self.store.save_idea(t2, base_card, idea_id='c1', verification_status='verified')
        self.store.save_idea(t2, dict(base_card, title='C2'), idea_id='c1', parent_version=1)
        with self.assertRaises(ValueError):
            self.store.save_idea(t2, dict(base_card, title='Stale'), idea_id='c1', parent_version=1)

    def test_audit_lifecycle_locks_symlink_latest_and_brief_fixes(self):
        # 1. Symlinked latest.json must fail boundary check BEFORE reading outside file (A-P2-1)
        outside = self.root / 'outside.json'
        outside.write_text(json.dumps({'version': 9, 'provenance': {'actor': 'evil'}}), encoding='utf-8')
        sym_dir = self.tdir / 'ideas' / 'sym-latest'
        sym_dir.mkdir(parents=True)
        (sym_dir / 'latest.json').symlink_to(outside)
        with self.assertRaises(ValueError):
            self.store.save_idea(self.tdir, {'title': 'T'}, idea_id='sym-latest', actor='alice')
        (sym_dir / 'latest.json').unlink()

        # 2. Stale-generation receipt, validation report, and write_full_context blocked after clean_task (B-P1-1, B-P1-2)
        old_ledger = EvidenceLedger.for_task(self.tdir, actor='worker-old')
        old_ledger.record_api_response(
            method='GET',
            url='https://insightpro-api.einsia.ai/api/v1/stats',
            status=200,
            raw_bytes=b'{"ok":true,"data":{"domains":856}}',
        )
        _, saved = self.store.save_idea(
            self.tdir,
            {
                'title': 'Gen Test',
                'problem': 'P',
                'mechanism': 'M',
                'previous_work': [{'title': f'W{i}', 'url': f'https://example.org/{i}', 'read_depth': 'abstract', 'source_location': 'abs', 'overlap': 'o', 'difference': 'd'} for i in range(3)],
                'novelty_check': {'search_queries': ['q'], 'closest_work': 'W0', 'already_done_test': 'd', 'remaining_contribution': 'r', 'unresolved_risks': 'k'},
                'experiment': 'e',
                'failure_conditions': 'f',
                'scientific_potential': 'p',
            },
            idea_id='gen-idea',
        )
        self.store.clean_task(self.tdir, evidence_only=True)

        stale_binding = {
            'idea_id': 'gen-idea',
            'version': 1,
            'content_sha256': saved['content_sha256'],
            'evidence_generation': 1,
            'verification_status': 'verified',
            'checked_at': '2026-12-05T00:00:00+00:00',
        }
        res_upd = self.store.update_idea_status(
            self.tdir,
            'gen-idea',
            'verified',
            expected_version=1,
            expected_content_sha256=saved['content_sha256'],
            validation_binding=stale_binding,
            expected_generation=1,
        )
        self.assertIsNone(res_upd)
        self.assertFalse((self.tdir / 'validation' / 'ideas' / 'gen-idea@v001.json').exists())
        self.assertEqual(self.store.load_idea(self.tdir, 'gen-idea')['verification_status'], 'unverified')

        rep_path, _ = self.store.save_validation_report(
            self.tdir,
            {
                'ok': True,
                'status': 'pass',
                'verification_status': 'verified',
                'task_id': self.meta['task_id'],
                'checked_at': 'x',
                'evidence_generation': 1,
                'errors': [],
                'warnings': [],
                'scope_disclaimer': 'd',
            },
            name='stale-report',
        )
        self.assertIsNone(rep_path)
        self.assertFalse((self.tdir / 'validation' / 'latest.json').exists())

        fc_res = old_ledger.write_full_context('dom', '{"id":"dom-P1","kind":"problem"}\n', {'complete': True})
        self.assertFalse(fc_res['persisted'])
        self.assertFalse((self.tdir / 'evidence' / 'full_domain_context.jsonl').exists())

        # Full task delete + recreate with SAME task_id gets a new task_instance_id blocking pre-delete ledger handle
        re_dir, _ = self.store.init_task(question='Recreate', task_id='recreated-tid')
        pre_del_ledger = EvidenceLedger.for_task(re_dir, actor='ghost')
        self.store.clean_task(re_dir, evidence_only=False)
        re_dir2, re_meta2 = self.store.init_task(question='Recreate 2', task_id='recreated-tid')
        self.assertIn('task_instance_id', re_meta2)
        ghost_res = pre_del_ledger.register_evidence(source_type='web', title='Ghost', url='https://example.org/g', content='x')
        self.assertFalse(ghost_res.get('persisted', True))
        self.assertEqual(list((re_dir2 / 'evidence' / 'shards').glob('*.jsonl')), [])

        # 3. worker-brief blueprint shared-write includes --file and full-mode return-only avoids writable task cmds (B-P2-6)
        full_dir, _ = self.store.init_task(question='Return-only full mode brief', knowledge_mode='full', primary_domain='dom')
        ro_full = self.store.build_worker_brief(full_dir, actor='reader', role='explore', access_mode='return-only')
        self.assertIn('Do NOT attempt to write', ro_full['brief'])
        self.assertIn('--output-dir <scratch_dir>', ro_full['brief'])
        self.assertNotIn('Export and read', ro_full['brief'])
        sw_bp = self.store.build_worker_brief(full_dir, actor='writer', role='blueprint', access_mode='shared-write')
        self.assertIn('save-blueprint --file <blueprint.json>', sw_bp['brief'])


if __name__ == '__main__':
    unittest.main()
