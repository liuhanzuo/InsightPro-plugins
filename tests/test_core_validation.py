#!/usr/bin/env python3
"""Tests for Core three-layer validator (Idea Cards, Reviews, degraded/partial modes, exports)."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / 'core'
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from insightpro_core.artifacts.store import TaskStore  # noqa: E402
from insightpro_core.evidence.ledger import EvidenceLedger  # noqa: E402
from insightpro_core.validation.validator import submit_review, validate_idea, validate_review, validate_task  # noqa: E402


def _make_card(problem_id='dom-P0001', insight_id='dom-I0001', works=None, include_web=True):
    novelty = {
        'search_queries': ['query one', 'query two'],
        'closest_work': 'Paper A',
        'already_done_test': 'Differs via mechanism X',
        'remaining_contribution': 'Concrete increment Y',
        'unresolved_risks': 'Risk Z',
    }
    if include_web:
        novelty.update(
            {
                'final_search': '6 queries across arXiv + OpenAlex',
                'closest_outside_library': 'Recent 2026 preprint',
                'library_web_crosscheck': 'Confirmed obstacle open on web',
            }
        )
    if works is None:
        works = [
            {
                'title': f'Prior Work {i}',
                'paper_id': 100 + i,
                'url': f'https://insightpro-api.einsia.ai/api/v1/papers/{100 + i}',
                'read_depth': 'structured_card',
                'source_location': 'InsightPro structured card',
                'overlap': 'Related objective',
                'difference': 'Distinct update rule',
            }
            for i in range(1, 4)
        ]
    return {
        'title': 'Sample Research Idea',
        'problem': f'Targets {problem_id} obstacle.',
        'mechanism': f'Builds on {insight_id} from dom.',
        'previous_work': works,
        'novelty_check': novelty,
        'experiment': 'Controlled ablation sketch.',
        'failure_conditions': 'Breaks when variance spikes.',
        'scientific_potential': 'Conditional: strong if gain holds under shift.',
    }


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = TaskStore(self.root / 'tasks')
        self.tdir, _ = self.store.init_task(question='Validation question', primary_domain='dom')
        self.ledger = EvidenceLedger.for_task(self.tdir, actor='main')

    def tearDown(self):
        for p in self.root.rglob('*'):
            if p.is_file():
                try:
                    p.chmod(0o644)
                except OSError:
                    pass
        self.tmp.cleanup()

    def _seed_entries_and_papers(self, include_papers=True):
        entries_payload = {
            'ok': True,
            'data': {
                'id': 'dom',
                'insights': [{'id': 'dom-I0001', 'kind': 'insight', 'unit': 'dom', 'statement': 'I1'}],
                'problems': [{'id': 'dom-P0001', 'kind': 'problem', 'unit': 'dom', 'statement': 'P1'}],
            },
        }
        self.ledger.record_api_response(
            method='GET',
            url='https://insightpro-api.einsia.ai/api/v1/domains/dom/overview',
            status=200,
            raw_bytes=json.dumps(entries_payload).encode('utf-8'),
        )
        if include_papers:
            batch_payload = {
                'ok': True,
                'data': {'papers': [{'paper_id': 101, 'title': 'Prior Work 1'}, {'paper_id': 102, 'title': 'Prior Work 2'}]},
            }
            self.ledger.record_api_response(
                method='POST',
                url='https://insightpro-api.einsia.ai/api/v1/papers/batch',
                status=200,
                raw_bytes=json.dumps(batch_payload).encode('utf-8'),
            )
            self.ledger.register_evidence(
                source_type='paper',
                title='Prior Work 3',
                url='https://arxiv.org/abs/2601.00003',
                content={'text': 'Captured excerpt'},
                verification_level='captured',
            )

    def test_fully_verified_idea_passes(self):
        self._seed_entries_and_papers(include_papers=True)
        card = _make_card()
        card['previous_work'][2] = {
            'title': 'Prior Work 3',
            'url': 'https://arxiv.org/html/2601.00003',
            'read_depth': 'excerpt',
            'source_location': 'Section 2',
            'overlap': 'Related framing',
            'difference': 'Novel bound',
        }
        _, saved = self.store.save_idea(self.tdir, card, idea_id='card-verified')
        rep = validate_idea(self.tdir, saved['idea_id'], require_web_crosscheck=True)
        self.assertTrue(rep['ok'])
        self.assertEqual(rep['status'], 'pass')
        self.assertEqual(rep['verification_status'], 'verified')
        self.assertEqual(rep['errors'], [])
        self.assertIn('does not establish scientific novelty', rep['scope_disclaimer'])
        self.assertEqual(self.store.load_idea(self.tdir, 'card-verified')['verification_status'], 'verified')

    def test_unknown_entry_id_and_missing_fields_fail(self):
        self._seed_entries_and_papers(include_papers=False)
        bad_id = _make_card(problem_id='dom-P9999', insight_id='dom-I0001')
        rep = validate_idea(self.tdir, bad_id)
        self.assertFalse(rep['ok'])
        self.assertEqual(rep['verification_status'], 'unverified')
        codes = {e['code'] for e in rep['errors']}
        self.assertIn('UNKNOWN_ENTRY_ID', codes)
        self.assertIn('MISSING_PROBLEM_EVIDENCE', codes)

        incomplete = {'title': 'Only title', 'previous_work': [{'title': '1'}]}
        rep2 = validate_idea(self.tdir, incomplete)
        self.assertFalse(rep2['ok'])
        codes2 = {e['code'] for e in rep2['errors']}
        self.assertIn('MISSING_FIELD', codes2)
        self.assertIn('TOO_FEW_WORKS', codes2)

    def test_cited_only_and_api_failure_downgrade_to_partial(self):
        self._seed_entries_and_papers(include_papers=False)
        self.ledger.record_api_response(
            method='GET',
            url='https://insightpro-api.einsia.ai/api/v1/search?q=x',
            status='unavailable',
            error='TimeoutError',
            attempt=3,
            max_attempts=3,
            retrying=False,
        )
        card = _make_card(include_web=False)
        _, saved = self.store.save_idea(self.tdir, card, idea_id='card-partial')
        rep = validate_idea(self.tdir, saved['idea_id'], require_web_crosscheck=False)
        self.assertTrue(rep['ok'])
        self.assertEqual(rep['status'], 'warn')
        self.assertEqual(rep['verification_status'], 'partial')
        wcodes = {w['code'] for w in rep['warnings']}
        self.assertIn('CITED_ONLY_WORKS', wcodes)
        self.assertIn('WEB_CROSSCHECK_INCOMPLETE', wcodes)
        self.assertIn('UPSTREAM_RETRIEVAL_FAILURES', wcodes)

        # Standalone / --no-log task downgrades to unverified cleanly
        nolog_dir, _ = self.store.init_task(question='No log', logging_enabled=False)
        _, s2 = self.store.save_idea(nolog_dir, card, idea_id='card-nolog')
        rep_nolog = validate_idea(nolog_dir, s2['idea_id'])
        self.assertTrue(rep_nolog['ok'])
        self.assertEqual(rep_nolog['verification_status'], 'unverified')

    def test_reviews_revision_invariants_and_export(self):
        self._seed_entries_and_papers(include_papers=True)
        card1 = _make_card()
        card1['previous_work'][2]['url'] = 'https://arxiv.org/abs/2601.00003'
        card2 = _make_card()
        card2['title'] = 'Second Idea To Withdraw'
        card2['previous_work'][2]['url'] = 'https://arxiv.org/abs/2601.00003'
        self.store.save_idea(self.tdir, card1, idea_id='idea-1', actor='a1')
        self.store.save_idea(self.tdir, card2, idea_id='idea-2', actor='a2')

        # Valid critique
        _, crit = self.store.save_review(
            self.tdir,
            {
                'kind': 'critique',
                'actor': 'critic-1',
                'notes': [{'target_actor': 'a1', 'idea_ids': ['idea-1'], 'assessment': 'Good', 'suggestion': 'Keep'}],
            },
        )
        self.assertTrue(validate_review(self.tdir, crit['review_id'])['ok'])

        # Mutated retain must fail
        bad_retain = {
            'kind': 'revision_response',
            'actor': 'a1',
            'decisions': [{'idea_id': 'idea-1', 'action': 'retain', 'reason': 'ok', 'idea': dict(card1, title='Mutated')}],
        }
        self.assertFalse(validate_review(self.tdir, bad_retain)['ok'])

        # Valid revise (a1) + withdraw (a2) via submit_review -> materializes validated v2 cleanly
        rev_card1 = dict(card1, title='Revised Idea One')
        _, saved_rev, rev_rep = submit_review(
            self.tdir,
            {
                'kind': 'revision_response',
                'actor': 'a1',
                'decisions': [{'idea_id': 'idea-1', 'action': 'revise', 'reason': 'Clarified', 'idea': rev_card1}],
            },
        )
        self.assertTrue(rev_rep['ok'])
        self.assertEqual(saved_rev['decisions'][0]['resulting_version'], 2)
        submit_review(
            self.tdir,
            {
                'kind': 'revision_response',
                'actor': 'a2',
                'decisions': [{'idea_id': 'idea-2', 'action': 'withdraw', 'reason': 'Duplicate', 'idea': card2}],
            },
        )

        # Selecting withdrawn idea fails and is NOT saved to reviews/
        bad_sel = {'kind': 'selection', 'actor': 'sel', 'selected': [{'rank': 1, 'idea_id': 'idea-2', 'reason': 'x'}]}
        self.assertFalse(validate_review(self.tdir, bad_sel)['ok'])
        bad_path, _, bad_rep = submit_review(self.tdir, bad_sel, review_id='bad-sel-not-saved')
        self.assertIsNone(bad_path)
        self.assertFalse(bad_rep['ok'])
        self.assertFalse((self.tdir / 'reviews' / 'bad-sel-not-saved.json').exists())

        # Valid selection of remaining active idea passes and drives export
        _, good_sel, sel_rep = submit_review(
            self.tdir,
            {'kind': 'selection', 'actor': 'sel', 'selected': [{'rank': 1, 'idea_id': 'idea-1', 'reason': 'Best overall'}]},
        )
        self.assertTrue(sel_rep['ok'])

        rep = validate_task(self.tdir)
        self.assertTrue(rep['ok'])

        exp = self.store.export_outputs(self.tdir)
        self.assertEqual(exp['idea_count'], 1)
        self.assertEqual(exp['withdrawn_count'], 1)
        ideas_out = json.loads(Path(exp['files']['IDEAS.json']).read_text(encoding='utf-8'))
        self.assertEqual(len(ideas_out), 1)
        self.assertEqual(ideas_out[0]['title'], 'Revised Idea One')
        self.assertEqual(ideas_out[0]['version'], 2)
        self.assertTrue((self.tdir / 'evidence' / 'ledger.jsonl').is_file())

    def test_version_bound_validation_no_cross_version_certification(self):
        self._seed_entries_and_papers(include_papers=True)
        card1 = _make_card()
        card1['previous_work'][2]['url'] = 'https://arxiv.org/abs/2601.00003'
        self.store.save_idea(self.tdir, card1, idea_id='ver-bound', actor='a1')
        # Save an unchecked incomplete v2
        self.store.save_idea(self.tdir, {'title': 'Incomplete v2'}, idea_id='ver-bound', actor='a1')
        # Re-validating historical v1 MUST NOT mark latest v2 as verified!
        rep_v1 = validate_idea(self.tdir, 'ver-bound', version=1)
        self.assertTrue(rep_v1['ok'])
        self.assertEqual(rep_v1['verification_status'], 'verified')
        self.assertEqual(self.store.load_idea(self.tdir, 'ver-bound')['version'], 2)
        self.assertEqual(self.store.load_idea(self.tdir, 'ver-bound')['verification_status'], 'unverified')
        self.assertTrue((self.tdir / 'validation' / 'ideas' / 'ver-bound@v001.json').is_file())

    def test_chronological_reviews_strict_matching_and_waived_ceiling(self):
        self._seed_entries_and_papers(include_papers=True)
        card1 = _make_card()
        card1['previous_work'][2]['url'] = 'https://arxiv.org/abs/2601.00003'
        self.store.save_idea(self.tdir, card1, idea_id='idea-chron', actor='a1')

        # 1. Valid selection recorded at seq 1 stays valid even AFTER idea-chron is retained & withdrawn later
        _, sel1, r1 = submit_review(
            self.tdir,
            {'kind': 'selection', 'actor': 'sel', 'selected': [{'rank': 1, 'idea_id': 'idea-chron', 'reason': 'Strongest at seq 1'}]},
            review_id='sel-early',
        )
        self.assertTrue(r1['ok'])

        # 2. Withdraw idea-chron later at seq 2 -> sel-early must STILL validate ok chronologically!
        _, _, r2 = submit_review(
            self.tdir,
            {'kind': 'revision_response', 'actor': 'a1', 'decisions': [{'idea_id': 'idea-chron', 'action': 'withdraw', 'reason': 'Withdrawn later', 'idea': card1}]},
            review_id='withdraw-later',
        )
        self.assertTrue(r2['ok'])
        self.assertTrue(validate_review(self.tdir, 'sel-early')['ok'])

        # Duplicate review_id rejected cleanly
        with self.assertRaises(FileExistsError):
            self.store.save_review(self.tdir, {'kind': 'critique', 'actor': 'c', 'notes': [{'idea_ids': ['idea-chron'], 'assessment': 'a', 'suggestion': 's'}]}, review_id='sel-early')

        # Conflicting actor rejected
        with self.assertRaises(ValueError):
            self.store.save_review(self.tdir, {'kind': 'critique', 'actor': 'bob', 'notes': [{'idea_ids': ['idea-chron'], 'assessment': 'a', 'suggestion': 's'}]}, actor='alice')

        # local_note cannot satisfy previous_work external capture, duplicate works rejected, contradicting paper_id vs URL rejected
        note_rec = self.ledger.register_evidence(source_type='local_note', title='My Note', content='local note')
        bad_work_card = _make_card()
        bad_work_card['previous_work'][0]['evidence_id'] = note_rec['evidence_id']
        bad_work_card['previous_work'][1] = dict(bad_work_card['previous_work'][1], url='https://insightpro-api.einsia.ai/api/v1/papers/999')
        bad_work_card['previous_work'][2] = dict(bad_work_card['previous_work'][0], title='Duplicate paper')
        rep_bad = validate_idea(self.tdir, bad_work_card)
        codes = {e['code'] for e in rep_bad['errors']}
        self.assertIn('EVIDENCE_WORK_MISMATCH', codes)
        self.assertIn('INCONSISTENT_WORK_IDENTITY', codes)
        self.assertIn('DUPLICATE_PREVIOUS_WORK', codes)

        # Numeric title rejected at schema boundary cleanly without uncaught exception
        num_card = _make_card()
        num_card['title'] = 123
        rep_num = validate_idea(self.tdir, num_card)
        self.assertFalse(rep_num['ok'])
        self.assertTrue(any(e['code'] == 'SCHEMA_TYPE_ERROR' for e in rep_num['errors']))

        # Waived --allow-missing-entry-ids with 0 matched entry IDs caps at partial
        waived_card = _make_card(problem_id='unreferenced', insight_id='unreferenced')
        waived_card['problem'] = 'Generic statement with no entry ID'
        waived_card['mechanism'] = 'Generic mechanism with no entry ID'
        waived_card['previous_work'][2]['url'] = 'https://arxiv.org/abs/2601.00003'
        rep_waived = validate_idea(self.tdir, waived_card, require_insightpro_evidence=False)
        self.assertTrue(rep_waived['ok'])
        self.assertEqual(rep_waived['verification_status'], 'partial')

        # 0-success critique cannot be 'verified'
        no_api_dir, _ = self.store.init_task(question='Zero API success')
        no_api_ledger = EvidenceLedger.for_task(no_api_dir, actor='c')
        no_api_ledger.record_api_response(method='GET', url='https://insightpro-api.einsia.ai/api/v1/stats', status=500, error='down', retrying=False)
        self.store.save_idea(no_api_dir, waived_card, idea_id='id0')
        crit_rep = validate_review(
            no_api_dir,
            {'kind': 'critique', 'actor': 'c', 'notes': [{'idea_ids': ['id0'], 'assessment': 'a', 'suggestion': 's'}]},
        )
        self.assertNotEqual(crit_rep['verification_status'], 'verified')

        # CLI save-idea and save-review must exit 1 with ok=False when validation fails
        import subprocess
        cli = ROOT / 'core' / 'bin' / 'insightpro_cli.py'
        bad_file = self.root / 'bad_card.json'
        bad_file.write_text(json.dumps({'title': 'Only title'}), encoding='utf-8')
        p_idea = subprocess.run(
            [sys.executable, str(cli), '--task-dir', str(self.tdir), 'save-idea', '--file', str(bad_file)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p_idea.returncode, 1, p_idea.stderr + p_idea.stdout)
        self.assertFalse(json.loads(p_idea.stdout)['ok'])


if __name__ == '__main__':
    unittest.main()
