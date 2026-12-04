#!/usr/bin/env python3
"""Tests for Core three-layer validator (Idea Cards, Reviews, degraded/partial modes, exports)."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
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
        card1['previous_work'][2] = {
            'title': 'Prior Work 3',
            'url': 'https://arxiv.org/abs/2601.00003',
            'read_depth': 'excerpt',
            'source_location': 'Abstract',
            'overlap': 'o',
            'difference': 'd',
        }
        card2 = _make_card()
        card2['title'] = 'Second Idea To Withdraw'
        card2['previous_work'][2] = dict(card1['previous_work'][2])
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
        card1['previous_work'][2].pop('paper_id', None)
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
        card1['previous_work'][2].pop('paper_id', None)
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
        waived_card['previous_work'][2].pop('paper_id', None)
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
        cli = ROOT / 'core' / 'insightpro_cli.py'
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

    def test_canonical_arxiv_versions_and_doi_matching(self):
        self._seed_entries_and_papers(include_papers=False)
        api_rec = self.ledger.record_api_response(
            method='POST',
            url='https://insightpro-api.einsia.ai/api/v1/papers/batch',
            status=200,
            raw_bytes=json.dumps(
                {
                    'ok': True,
                    'data': {
                        'papers': [
                            {'paper_id': 101, 'title': 'Prior Work 1', 'arxiv': '2611.22778'},
                            {'paper_id': 102, 'title': 'Prior Work 2'},
                        ]
                    },
                }
            ).encode('utf-8'),
        )
        p_rec = self.ledger.register_evidence(
            source_type='paper',
            title='Versionless arXiv Paper',
            url='https://arxiv.org/abs/2611.22778',
            content={'text': 'Full paper excerpt'},
            verification_level='captured',
        )
        p_rec_v1 = self.ledger.register_evidence(
            source_type='paper',
            title='Legacy v1 Paper',
            url='https://arxiv.org/abs/math/0601001v1',
            content={'text': 'Legacy v1 full text'},
            verification_level='captured',
        )
        doi_rec = self.ledger.register_evidence(
            source_type='paper',
            title='ACL Paper',
            url='https://doi.org/10.18653/v1/2026.acl-long.1239',
            content={'text': 'ACL abstract and intro'},
            verification_level='captured',
        )

        # 1. Versionless capture matches v1/v2/pdf/10.48550 DOI, and v1 capture matches math.DG/0601001v1 & versionless;
        #    use paper_id=102 for work[0] so work[0] and work[2] represent genuinely distinct papers.
        for target_url, ev_ref in (
            ('https://arxiv.org/abs/2611.22778v1', p_rec['evidence_id']),
            ('https://arxiv.org/html/2611.22778v2', p_rec['evidence_id']),
            ('https://arxiv.org/pdf/2611.22778v1.pdf', None),
            ('https://doi.org/10.48550/arXiv.2611.22778', p_rec['evidence_id']),
            ('https://arxiv.org/%61bs/2611.22778', p_rec['evidence_id']),
        ):
            card = _make_card()
            card['previous_work'][0] = {
                'title': 'Prior Work 2',
                'paper_id': 102,
                'url': 'https://insightpro-api.einsia.ai/api/v1/papers/102',
                'read_depth': 'structured_card',
                'source_location': 'InsightPro card',
                'overlap': 'Related baseline',
                'difference': 'Distinct formulation',
            }
            card['previous_work'][1] = {
                'title': 'Legacy v1 Paper',
                'url': 'https://arxiv.org/html/math.DG/0601001v1',
                'evidence_id': p_rec_v1['evidence_id'],
                'read_depth': 'excerpt',
                'source_location': 'Section 2',
                'overlap': 'Related framing',
                'difference': 'Different bound',
            }
            card['previous_work'][2] = {
                'title': 'Versionless arXiv Paper',
                'url': target_url,
                'read_depth': 'excerpt',
                'source_location': 'Section 3',
                'overlap': 'Related stopping rule',
                'difference': 'Distinct probe',
            }
            if ev_ref is not None:
                card['previous_work'][2]['evidence_id'] = ev_ref
            card['previous_work'].append(
                {
                    'title': 'ACL Paper',
                    'url': 'http://dx.doi.org/10.18653/v1/2026.acl-long.1239',
                    'evidence_id': doi_rec['evidence_id'],
                    'read_depth': 'excerpt',
                    'source_location': 'Section 4',
                    'overlap': 'Related dynamics',
                    'difference': 'Distinct criterion',
                }
            )
            rep = validate_idea(self.tdir, card, require_web_crosscheck=True)
            self.assertTrue(rep['ok'], rep)
            self.assertEqual(rep['verification_status'], 'verified', rep)

        # 2. Explicit version mismatch: v1 capture CANNOT back cited v3, while v1 capture CAN back versionless citation
        v_ok_card = _make_card()
        v_ok_card['previous_work'][0]['url'] = 'https://insightpro-api.einsia.ai/api/v1/papers/101'
        v_ok_card['previous_work'][2] = {
            'title': 'Legacy Paper Versionless Citation',
            'url': 'https://arxiv.org/abs/math/0601001',
            'evidence_id': p_rec_v1['evidence_id'],
            'read_depth': 'excerpt',
            'source_location': 'Section 1',
            'overlap': 'o',
            'difference': 'd',
        }
        rep_v_ok = validate_idea(self.tdir, v_ok_card, require_web_crosscheck=True)
        self.assertTrue(rep_v_ok['ok'], rep_v_ok)
        self.assertEqual(rep_v_ok['verification_status'], 'verified')

        v_bad_card = _make_card()
        v_bad_card['previous_work'][2] = {
            'title': 'Legacy Paper Wrong Version',
            'url': 'https://arxiv.org/abs/math/0601001v3',
            'evidence_id': p_rec_v1['evidence_id'],
            'read_depth': 'excerpt',
            'source_location': 'Section 2',
            'overlap': 'o',
            'difference': 'd',
        }
        rep_v_bad = validate_idea(self.tdir, v_bad_card)
        self.assertIn('EVIDENCE_WORK_MISMATCH', {e['code'] for e in rep_v_bad['errors']})

        # 3. API paper_meta arxiv='2611.22778' agrees with URL arxiv=2611.22778v1, rejects 2611.99999v1
        api_match_card = _make_card()
        api_match_card['previous_work'][0]['url'] = 'https://arxiv.org/abs/2611.22778v1'
        api_match_card['previous_work'][0]['evidence_id'] = api_rec['evidence_id']
        api_match_card['previous_work'][2] = {
            'title': 'Legacy v1 Paper',
            'url': 'https://arxiv.org/abs/math/0601001v1',
            'read_depth': 'excerpt',
            'source_location': 'Section 1',
            'overlap': 'o',
            'difference': 'd',
        }
        rep_api = validate_idea(self.tdir, api_match_card, require_web_crosscheck=True)
        self.assertTrue(rep_api['ok'], rep_api)
        self.assertEqual(rep_api['verification_status'], 'verified')

        conflict_card = _make_card()
        conflict_card['previous_work'][0]['url'] = 'https://arxiv.org/abs/2611.99999v1'
        conflict_card['previous_work'][2]['url'] = 'https://arxiv.org/abs/math/0601001v1'
        rep_conflict = validate_idea(self.tdir, conflict_card)
        self.assertIn('INCONSISTENT_WORK_IDENTITY', {e['code'] for e in rep_conflict['errors']})

        # 4. Known alias pairs (paper_id<->arXiv, versionless<->versioned, math.DG<->math) trigger DUPLICATE_PREVIOUS_WORK
        for w0, w1, label in (
            (
                {
                    'title': 'API Paper 101',
                    'paper_id': 101,
                    'url': 'https://insightpro-api.einsia.ai/api/v1/papers/101',
                    'read_depth': 'structured_card',
                    'source_location': 'InsightPro card',
                    'overlap': 'o',
                    'difference': 'd',
                },
                {
                    'title': 'Same Paper via arXiv',
                    'url': 'https://arxiv.org/abs/2611.22778v1',
                    'read_depth': 'excerpt',
                    'source_location': 'Section 1',
                    'overlap': 'o',
                    'difference': 'd',
                },
                'paper_id_vs_arxiv',
            ),
            (
                {
                    'title': 'Paper A',
                    'url': 'https://arxiv.org/abs/2611.22778',
                    'read_depth': 'excerpt',
                    'source_location': 'Section 1',
                    'overlap': 'o',
                    'difference': 'd',
                },
                {
                    'title': 'Paper A v1',
                    'url': 'https://arxiv.org/html/2611.22778v1',
                    'read_depth': 'excerpt',
                    'source_location': 'Section 1',
                    'overlap': 'o',
                    'difference': 'd',
                },
                'versionless_vs_v1',
            ),
            (
                {
                    'title': 'Math Legacy',
                    'url': 'https://arxiv.org/abs/math/0601001v1',
                    'read_depth': 'excerpt',
                    'source_location': 'Section 1',
                    'overlap': 'o',
                    'difference': 'd',
                },
                {
                    'title': 'Math.DG Legacy',
                    'url': 'https://arxiv.org/html/math.DG/0601001v1',
                    'read_depth': 'excerpt',
                    'source_location': 'Section 1',
                    'overlap': 'o',
                    'difference': 'd',
                },
                'legacy_subject_class',
            ),
        ):
            dup_card = _make_card()
            dup_card['previous_work'][0] = w0
            dup_card['previous_work'][1] = w1
            dup_card['previous_work'][2] = {
                'title': 'ACL Paper',
                'url': 'https://doi.org/10.18653/v1/2026.acl-long.1239',
                'read_depth': 'excerpt',
                'source_location': 'Section 1',
                'overlap': 'o',
                'difference': 'd',
            }
            rep_dup = validate_idea(self.tdir, dup_card)
            self.assertIn('DUPLICATE_PREVIOUS_WORK', {e['code'] for e in rep_dup['errors']}, label)

        # 5. Non-arXiv host must NOT match captured arXiv paper, and percent-encoded DOI matches cleanly
        evil_card = _make_card()
        evil_card['previous_work'][2] = {
            'title': 'Spoofed Host',
            'url': 'https://evil.example/abs/2611.22778',
            'evidence_id': p_rec['evidence_id'],
            'read_depth': 'abstract',
            'source_location': 'abstract',
            'overlap': 'o',
            'difference': 'd',
        }
        rep_evil = validate_idea(self.tdir, evil_card)
        self.assertIn('EVIDENCE_WORK_MISMATCH', {e['code'] for e in rep_evil['errors']})

        pct_doi_rec = self.ledger.register_evidence(
            source_type='paper',
            title='Percent DOI Paper',
            url='https://doi.org/10.1000/456%23789',
            content={'text': 'DOI content'},
            verification_level='captured',
        )
        pct_card = _make_card()
        pct_card['previous_work'][2] = {
            'title': 'Percent DOI Paper',
            'url': 'https://dx.doi.org/10.1000/456%23789',
            'evidence_id': pct_doi_rec['evidence_id'],
            'read_depth': 'excerpt',
            'source_location': 'Section 1',
            'overlap': 'o',
            'difference': 'd',
        }
        rep_pct = validate_idea(self.tdir, pct_card, require_web_crosscheck=True)
        self.assertTrue(rep_pct['ok'], rep_pct)
        self.assertEqual(rep_pct['verification_status'], 'verified')

    def test_search_snapshot_matching_and_read_depth_truthfulness(self):
        self._seed_entries_and_papers(include_papers=True)
        arxiv_search_rec = self.ledger.register_evidence(
            source_type='arxiv',
            title='arXiv search query',
            url='https://export.arxiv.org/api/query?search_query=all%3Astopping&start=0&max_results=5',
            content={
                'query': 'stopping',
                'source': 'arxiv',
                'url': 'https://export.arxiv.org/api/query?search_query=all%3Astopping&start=0&max_results=5',
                'papers': [
                    {
                        'title': 'Sequential Stopping Rules for LLM Reasoning',
                        'url': 'https://arxiv.org/abs/2612.04034',
                        'abstract': 'Sequential stopping certificate...',
                    }
                ],
            },
            verification_level='captured',
        )
        web_search_rec = self.ledger.register_evidence(
            source_type='web',
            title='OpenAlex query',
            url='https://api.openalex.org/works?search=early+stopping&per-page=5',
            content={
                'query': 'early stopping',
                'source': 'openalex',
                'url': 'https://api.openalex.org/works?search=early+stopping&per-page=5',
                'papers': [
                    {
                        'title': 'Early Stopping via Confidence Dynamics',
                        'doi': 'https://doi.org/10.48550/arxiv.2604.04930',
                        'url': 'https://arxiv.org/abs/2604.04930',
                        'abstract': 'Temporal dynamics...',
                    },
                    {
                        'title': 'Trajectory Dynamics ACL',
                        'doi': 'https://doi.org/10.18653/v1/2026.acl-long.1239',
                        'url': 'https://aclanthology.org/2026.acl-long.1239/',
                        'abstract': 'ACL paper abstract...',
                    },
                ],
            },
            verification_level='captured',
        )

        # 1. Search snapshots back read_depth='abstract' both with explicit evidence_id and implicit lookup
        for use_explicit_id in (True, False):
            card = _make_card()
            card['previous_work'][2].pop('paper_id', None)
            card['previous_work'][2]['url'] = 'https://arxiv.org/abs/2601.00003'
            w_arx = {
                'title': 'Sequential Stopping Rules for LLM Reasoning',
                'url': 'https://arxiv.org/abs/2612.04034v2',
                'read_depth': 'abstract',
                'source_location': 'arXiv:2612.04034 abstract',
                'overlap': 'Related sequential stopping',
                'difference': 'Single trajectory vs i.i.d.',
            }
            w_oa = {
                'title': 'Early Stopping via Confidence Dynamics',
                'url': 'http://dx.doi.org/10.48550/arXiv.2604.04930',
                'read_depth': 'arxiv_abstract',
                'source_location': 'OpenAlex abstract',
                'overlap': 'Uses confidence dynamics',
                'difference': 'Adds perturbation test',
            }
            w_acl = {
                'title': 'Trajectory Dynamics ACL',
                'url': 'https://dx.doi.org/10.18653/v1/2026.acl-long.1239',
                'read_depth': 'abstract',
                'source_location': 'OpenAlex DOI record',
                'overlap': 'Tracks reasoning trajectory',
                'difference': 'Adaptive halting rule',
            }
            if use_explicit_id:
                w_arx['evidence_id'] = arxiv_search_rec['evidence_id']
                w_oa['evidence_id'] = web_search_rec['evidence_id']
                w_acl['evidence_id'] = web_search_rec['evidence_id']
            card['previous_work'].extend([w_arx, w_oa, w_acl])
            rep = validate_idea(self.tdir, card, require_web_crosscheck=True)
            self.assertTrue(rep['ok'], rep)
            self.assertEqual(rep['verification_status'], 'verified', rep)

        # 2. Search query URL itself CANNOT count as a captured paper (explicit or implicit)
        for q_url in (
            'https://export.arxiv.org/api/query?search_query=all%3Astopping&start=0&max_results=5',
            'https://api.openalex.org/works?search=early+stopping&per-page=5',
        ):
            q_explicit = _make_card()
            q_explicit['previous_work'][2] = {
                'title': 'Query URL Spoof',
                'url': q_url,
                'evidence_id': arxiv_search_rec['evidence_id'] if 'arxiv' in q_url else web_search_rec['evidence_id'],
                'read_depth': 'full_text',
                'source_location': 'Query',
                'overlap': 'o',
                'difference': 'd',
            }
            rep_qe = validate_idea(self.tdir, q_explicit, require_web_crosscheck=True)
            self.assertFalse(rep_qe['ok'])
            self.assertIn('EVIDENCE_WORK_MISMATCH', {e['code'] for e in rep_qe['errors']})

            q_implicit = _make_card()
            q_implicit['previous_work'][2] = {
                'title': 'Query URL Implicit Spoof',
                'url': q_url,
                'read_depth': 'full_text',
                'source_location': 'Query',
                'overlap': 'o',
                'difference': 'd',
            }
            rep_qi = validate_idea(self.tdir, q_implicit, require_web_crosscheck=True)
            self.assertTrue(rep_qi['ok'], rep_qi)
            self.assertEqual(rep_qi['verification_status'], 'partial')
            self.assertIn('CITED_ONLY_WORKS', {w['code'] for w in rep_qi['warnings']})

        # 3. Claiming full_text / methods excerpt / excerpt / unknown 'results' against a search snapshot fails
        for bad_depth in ('full_text', 'methods excerpt', 'excerpt', 'results'):
            bad_explicit = _make_card()
            bad_explicit['previous_work'][2] = {
                'title': 'Sequential Stopping Rules for LLM Reasoning',
                'url': 'https://arxiv.org/abs/2612.04034',
                'evidence_id': arxiv_search_rec['evidence_id'],
                'read_depth': bad_depth,
                'source_location': 'Section 3',
                'overlap': 'o',
                'difference': 'd',
            }
            rep_ex = validate_idea(self.tdir, bad_explicit, require_web_crosscheck=True)
            self.assertFalse(rep_ex['ok'], bad_depth)
            self.assertIn('EVIDENCE_WORK_MISMATCH', {e['code'] for e in rep_ex['errors']}, bad_depth)

            bad_implicit = _make_card()
            bad_implicit['previous_work'][2] = {
                'title': 'Sequential Stopping Rules for LLM Reasoning',
                'url': 'https://arxiv.org/abs/2612.04034',
                'read_depth': bad_depth,
                'source_location': 'Section 3',
                'overlap': 'o',
                'difference': 'd',
            }
            rep_im = validate_idea(self.tdir, bad_implicit, require_web_crosscheck=True)
            self.assertTrue(rep_im['ok'], rep_im)
            self.assertEqual(rep_im['verification_status'], 'partial', bad_depth)
            self.assertIn('CITED_ONLY_WORKS', {w['code'] for w in rep_im['warnings']}, bad_depth)

        # 4. Publisher URL + DOI from the SAME OpenAlex search row trigger DUPLICATE_PREVIOUS_WORK
        dup_row_card = _make_card()
        dup_row_card['previous_work'][2] = {
            'title': 'ACL Publisher Form',
            'url': 'https://aclanthology.org/2026.acl-long.1239/',
            'read_depth': 'abstract',
            'source_location': 'OpenAlex',
            'overlap': 'o',
            'difference': 'd',
        }
        dup_row_card['previous_work'].append(
            {
                'title': 'ACL DOI Form',
                'url': 'https://doi.org/10.18653/v1/2026.acl-long.1239',
                'read_depth': 'abstract',
                'source_location': 'OpenAlex',
                'overlap': 'o',
                'difference': 'd',
            }
        )
        rep_dup_row = validate_idea(self.tdir, dup_row_card)
        self.assertIn('DUPLICATE_PREVIOUS_WORK', {e['code'] for e in rep_dup_row['errors']})

        # 5. Absent paper URL in search snapshot fails with EVIDENCE_WORK_MISMATCH
        absent_card = _make_card()
        absent_card['previous_work'][2] = {
            'title': 'Unrelated Missing Paper',
            'url': 'https://arxiv.org/abs/2699.99999',
            'evidence_id': arxiv_search_rec['evidence_id'],
            'read_depth': 'abstract',
            'source_location': 'abstract',
            'overlap': 'o',
            'difference': 'd',
        }
        rep_abs = validate_idea(self.tdir, absent_card)
        self.assertIn('EVIDENCE_WORK_MISMATCH', {e['code'] for e in rep_abs['errors']})

        # 6. local_note with a fake papers list STILL fails with EVIDENCE_WORK_MISMATCH
        note_rec = self.ledger.register_evidence(
            source_type='local_note',
            title='Spoofed search JSON',
            content={'papers': [{'title': 'Fake', 'url': 'https://arxiv.org/abs/2612.04034'}]},
        )
        spoof_card = _make_card()
        spoof_card['previous_work'][2] = {
            'title': 'Sequential Stopping Rules for LLM Reasoning',
            'url': 'https://arxiv.org/abs/2612.04034',
            'evidence_id': note_rec['evidence_id'],
            'read_depth': 'abstract',
            'source_location': 'abstract',
            'overlap': 'o',
            'difference': 'd',
        }
        rep_spoof = validate_idea(self.tdir, spoof_card)
        self.assertIn('EVIDENCE_WORK_MISMATCH', {e['code'] for e in rep_spoof['errors']})

    def test_crossref_bare_doi_and_read_depth_boundaries_and_cli_register(self):
        self._seed_entries_and_papers(include_papers=False)
        api_rec = self.ledger.record_api_response(
            method='POST',
            url='https://insightpro-api.einsia.ai/api/v1/papers/batch',
            status=200,
            raw_bytes=json.dumps(
                {
                    'ok': True,
                    'data': {
                        'papers': [
                            {'paper_id': 101, 'title': 'Full API Card', 'arxiv': '2611.22778', 'source_card_available': True},
                            {'paper_id': 102, 'title': 'Meta Only Paper', 'source_card_available': False},
                        ]
                    },
                }
            ).encode('utf-8'),
        )
        trunc_rec = self.ledger.register_evidence(
            source_type='paper',
            title='Truncated HTML fetch',
            url='https://arxiv.org/html/2601.00003v1',
            content={'truncated': True, 'excerpt_text': 'Partial chunk'},
            verification_level='captured',
        )
        abs_fetch_rec = self.ledger.register_evidence(
            source_type='paper',
            title='arXiv abs page',
            url='https://arxiv.org/abs/2605.00005',
            content={'truncated': False, 'excerpt_text': 'Abstract text only'},
            verification_level='captured',
        )
        # Register Crossref JSON search file via CLI `register-evidence --content-file` (tests P2 #4!)
        import subprocess
        cli = ROOT / 'core' / 'insightpro_cli.py'
        crossref_file = self.root / 'crossref.json'
        crossref_file.write_text(
            json.dumps(
                {
                    'query': 'stopping',
                    'source': 'crossref',
                    'url': 'https://api.crossref.org/works?query.bibliographic=stopping',
                    'papers': [
                        {
                            'title': 'Crossref Stopping Paper',
                            'doi': '10.1145/3600001.3600002',
                            'url': 'https://dl.acm.org/doi/10.1145/3600001.3600002',
                        },
                        {
                            'title': 'Mismatched arXiv via DOI',
                            'doi': '10.5555/conflict-row',
                            'url': 'https://arxiv.org/abs/2699.88888',
                            'abstract': 'Actual abstract for 2699.88888',
                        },
                    ],
                }
            ),
            encoding='utf-8',
        )
        reg_proc = subprocess.run(
            [
                sys.executable,
                str(cli),
                '--task-dir',
                str(self.tdir),
                'register-evidence',
                '--source-type',
                'web',
                '--title',
                'Crossref via file',
                '--url',
                'https://api.crossref.org/works?query.bibliographic=stopping',
                '--content-file',
                str(crossref_file),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(reg_proc.returncode, 0, reg_proc.stderr + reg_proc.stdout)
        crossref_ev_id = json.loads(reg_proc.stdout)['evidence']['evidence_id']

        # 1. Crossref row WITHOUT abstract rejects 'abstract' (EVIDENCE_WORK_MISMATCH) and passes with 'metadata'
        good_meta_card = _make_card()
        good_meta_card['previous_work'][1] = {
            'title': 'Meta Only Paper',
            'paper_id': 102,
            'url': 'https://insightpro-api.einsia.ai/api/v1/papers/102',
            'read_depth': 'metadata',
            'source_location': 'InsightPro metadata',
            'overlap': 'Related baseline',
            'difference': 'Different rule',
        }
        good_meta_card['previous_work'][2] = {
            'title': 'Truncated HTML fetch',
            'url': 'https://arxiv.org/html/2601.00003v1',
            'evidence_id': trunc_rec['evidence_id'],
            'read_depth': 'excerpt',
            'source_location': 'Section 2',
            'overlap': 'Related',
            'difference': 'Novel',
        }
        good_meta_card['previous_work'].append(
            {
                'title': 'Crossref Stopping Paper',
                'url': 'https://doi.org/10.1145/3600001.3600002',
                'evidence_id': crossref_ev_id,
                'read_depth': 'metadata',
                'source_location': 'Crossref metadata record',
                'overlap': 'Related stopping study',
                'difference': 'Different signal',
            }
        )
        rep_ok = validate_idea(self.tdir, good_meta_card, require_web_crosscheck=True)
        self.assertTrue(rep_ok['ok'], rep_ok)
        self.assertEqual(rep_ok['verification_status'], 'verified', rep_ok)

        bad_cr_abs = json.loads(json.dumps(good_meta_card))
        bad_cr_abs['previous_work'][3]['read_depth'] = 'abstract'
        rep_cr_abs = validate_idea(self.tdir, bad_cr_abs)
        self.assertIn('EVIDENCE_WORK_MISMATCH', {e['code'] for e in rep_cr_abs['errors']})

        # 2. Overclaimed read_depths: API full_text, source_card_available=False structured_card, truncated full_text, /abs/ full_text
        for mut_fn, label in (
            (lambda c: c['previous_work'][0].update({'read_depth': 'full_text', 'evidence_id': api_rec['evidence_id']}), 'api_full_text'),
            (lambda c: c['previous_work'][1].update({'read_depth': 'structured_card', 'evidence_id': api_rec['evidence_id']}), 'meta_only_card'),
            (lambda c: c['previous_work'][2].update({'read_depth': 'full_text'}), 'truncated_full_text'),
            (
                lambda c: c['previous_work'][2].update(
                    {'url': 'https://arxiv.org/abs/2605.00005', 'evidence_id': abs_fetch_rec['evidence_id'], 'read_depth': 'full_text'}
                ),
                'abs_full_text',
            ),
        ):
            mut_card = json.loads(json.dumps(good_meta_card))
            mut_fn(mut_card)
            rep_m = validate_idea(self.tdir, mut_card)
            self.assertIn('EVIDENCE_WORK_MISMATCH', {e['code'] for e in rep_m['errors']}, label)

        # 3. Uncaptured paper_id=999 cannot be certified via Crossref/web search snapshot (explicit or implicit)
        uncap_exp = json.loads(json.dumps(good_meta_card))
        uncap_exp['previous_work'][3].update({'paper_id': 999})
        self.assertIn('EVIDENCE_WORK_MISMATCH', {e['code'] for e in validate_idea(self.tdir, uncap_exp)['errors']})

        uncap_imp = json.loads(json.dumps(good_meta_card))
        uncap_imp['previous_work'][3].pop('evidence_id', None)
        uncap_imp['previous_work'][3]['paper_id'] = 999
        rep_ui = validate_idea(self.tdir, uncap_imp, require_web_crosscheck=True)
        self.assertEqual(rep_ui['verification_status'], 'partial')

        # 4. API paper_id=101 (arxiv=2611.22778) + search DOI row carrying contradicting arXiv fails
        contra = json.loads(json.dumps(good_meta_card))
        contra['previous_work'][0] = {
            'title': 'Conflicting DOI+paper_id',
            'paper_id': 101,
            'url': 'https://doi.org/10.5555/conflict-row',
            'read_depth': 'abstract',
            'source_location': 'mismatch',
            'overlap': 'o',
            'difference': 'd',
        }
        rep_contra = validate_idea(self.tdir, contra)
        self.assertIn('INCONSISTENT_WORK_IDENTITY', {e['code'] for e in rep_contra['errors']})

        # 5. Malformed URLs never abort validation or CLI with exit code 2
        for bad_url in ('https://arxiv.org:abc/abs/2611.22778', 'https://[bad/api/v1/papers/1'):
            mal_card = json.loads(json.dumps(good_meta_card))
            mal_card['previous_work'][2] = {
                'title': 'Malformed URL work',
                'url': bad_url,
                'read_depth': 'abstract',
                'source_location': 'bad',
                'overlap': 'o',
                'difference': 'd',
            }
            rep_mal = validate_idea(self.tdir, mal_card)
            self.assertTrue(rep_mal['ok'], rep_mal)
            self.assertEqual(rep_mal['verification_status'], 'partial')


if __name__ == '__main__':
    unittest.main()
