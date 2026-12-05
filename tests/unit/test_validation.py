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
from insightpro_core.validation.validator import (  # noqa: E402
    compute_collaboration_coverage,
    submit_blueprint,
    submit_review,
    titles_match,
    validate_blueprint,
    validate_idea,
    validate_review,
    validate_task,
)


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
                url='https://arxiv.org/html/2601.00003',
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
            url='https://arxiv.org/html/2611.22778',
            content={'text': 'Full paper excerpt'},
            verification_level='captured',
        )
        p_rec_v1 = self.ledger.register_evidence(
            source_type='paper',
            title='Legacy v1 Paper',
            url='https://arxiv.org/html/math/0601001v1',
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
                    'title': 'Prior Work 1',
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
        good_meta_card['previous_work'][0]['title'] = 'Full API Card'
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
            'title': 'Full API Card',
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

    def test_paper_id_title_consistency_and_min_fetched_works(self):
        self._seed_entries_and_papers(include_papers=False)
        self.ledger.record_api_response(
            method='POST',
            url='https://insightpro-api.einsia.ai/api/v1/papers/batch',
            status=200,
            raw_bytes=json.dumps(
                {
                    'ok': True,
                    'data': {
                        'papers': [
                            {'paper_id': 101, 'title': 'Exact Control of Gradient Flow', 'source_card_available': False},
                            {'paper_id': 102, 'title': 'Sparse Spectral Bounds', 'source_card_available': False},
                        ]
                    },
                }
            ).encode('utf-8'),
        )
        arxiv_rec = self.ledger.register_evidence(
            source_type='arxiv',
            title='arXiv index search',
            url='https://export.arxiv.org/api/query?search_query=all%3Agradient',
            content={
                'papers': [
                    {
                        'title': 'Convergence on Rough Landscapes',
                        'url': 'https://arxiv.org/abs/2603.00123',
                        'abstract': 'Shows convergence rate.',
                    }
                ]
            },
            verification_level='captured',
        )

        # Small-caps spacing & punctuation variants tolerated by titles_match
        self.assertTrue(titles_match('Exact Control of Gradient Flow', 'ExactControlofGradientFlow'))
        self.assertTrue(titles_match('Exact Control: Gradient-Flow!', 'Exact Control Gradient Flow'))
        self.assertFalse(titles_match('Exact Control of Gradient Flow', 'Completely Unrelated Method'))

        # Wrong title on captured paper_id -> L2 INCONSISTENT_WORK_IDENTITY
        mismatch_card = _make_card()
        mismatch_card['previous_work'][0] = {
            'title': 'Fabricated Unrelated Title',
            'paper_id': 101,
            'url': 'https://insightpro-api.einsia.ai/api/v1/papers/101',
            'read_depth': 'metadata',
            'source_location': 'metadata',
            'overlap': 'o',
            'difference': 'd',
        }
        mismatch_card['previous_work'][1]['title'] = 'Sparse Spectral Bounds'
        mismatch_card['previous_work'][1]['read_depth'] = 'metadata'
        mismatch_card['previous_work'][2] = {
            'title': 'Convergence on Rough Landscapes',
            'url': 'https://arxiv.org/abs/2603.00123',
            'evidence_id': arxiv_rec['evidence_id'],
            'read_depth': 'abstract',
            'source_location': 'abstract',
            'overlap': 'o',
            'difference': 'd',
        }
        rep_mis = validate_idea(self.tdir, mismatch_card)
        self.assertFalse(rep_mis['ok'])
        self.assertIn('INCONSISTENT_WORK_IDENTITY', {e['code'] for e in rep_mis['errors']})

        # Align title (with small-caps spacing) -> 3 index-only works trigger INDEX_ONLY_PREVIOUS_WORK warning and cap at partial
        index_only_card = json.loads(json.dumps(mismatch_card))
        index_only_card['previous_work'][0]['title'] = 'Exact Control   of Gradient Flow'
        rep_idx = validate_idea(self.tdir, index_only_card, require_web_crosscheck=True)
        self.assertTrue(rep_idx['ok'], rep_idx)
        self.assertEqual(rep_idx['verification_status'], 'partial')
        self.assertIn('INDEX_ONLY_PREVIOUS_WORK', {w['code'] for w in rep_idx['warnings']})
        self.assertEqual(rep_idx['evidence_summary']['index_only_previous_work'], 3)
        self.assertEqual(rep_idx['evidence_summary']['fetched_previous_work'], 0)

        # Enforcing --min-fetched-works=1 rejects index-only card with INSUFFICIENT_FETCHED_WORKS
        rep_min = validate_idea(self.tdir, index_only_card, require_web_crosscheck=True, min_fetched_works=1)
        self.assertFalse(rep_min['ok'])
        self.assertIn('INSUFFICIENT_FETCHED_WORKS', {e['code'] for e in rep_min['errors']})

        # Capturing one direct fetch satisfies min_fetched_works=1 cleanly
        self.ledger.register_evidence(
            source_type='paper',
            title='Convergence on Rough Landscapes',
            url='https://arxiv.org/html/2603.00123',
            content={'truncated': False, 'excerpt_text': 'Section 3 Method'},
            verification_level='captured',
        )
        index_only_card['previous_work'][2].pop('evidence_id', None)
        index_only_card['previous_work'][2]['url'] = 'https://arxiv.org/html/2603.00123'
        index_only_card['previous_work'][2]['read_depth'] = 'excerpt'
        index_only_card['previous_work'][2]['source_location'] = 'Section 3'
        rep_fetched = validate_idea(self.tdir, index_only_card, require_web_crosscheck=True, min_fetched_works=1)
        self.assertTrue(rep_fetched['ok'], rep_fetched)
        self.assertEqual(rep_fetched['verification_status'], 'verified')
        self.assertEqual(rep_fetched['evidence_summary']['fetched_previous_work'], 1)
        self.assertEqual(rep_fetched['evidence_summary']['index_only_previous_work'], 2)

    def test_collaborative_review_ownership_and_selector_independence(self):
        multi_dir, _ = self.store.init_task(question='Multi review invariants', mode='native_multi', primary_domain='dom')
        m_ledger = EvidenceLedger.for_task(multi_dir, actor='a1')
        m_ledger.record_api_response(
            method='GET',
            url='https://insightpro-api.einsia.ai/api/v1/domains/dom/overview',
            status=200,
            raw_bytes=json.dumps(
                {
                    'ok': True,
                    'data': {
                        'insights': [{'id': 'dom-I0001', 'kind': 'insight', 'unit': 'dom'}],
                        'problems': [{'id': 'dom-P0001', 'kind': 'problem', 'unit': 'dom'}],
                    },
                }
            ).encode('utf-8'),
        )
        m_ledger.record_api_response(
            method='POST',
            url='https://insightpro-api.einsia.ai/api/v1/papers/batch',
            status=200,
            raw_bytes=json.dumps(
                {
                    'ok': True,
                    'data': {
                        'papers': [
                            {'paper_id': 101, 'title': 'Prior Work 1'},
                            {'paper_id': 102, 'title': 'Prior Work 2'},
                            {'paper_id': 103, 'title': 'Prior Work 3'},
                        ]
                    },
                }
            ).encode('utf-8'),
        )
        m_ledger.register_evidence(
            source_type='web',
            title='OpenAlex frontier search',
            url='https://api.openalex.org/works?search=dom',
            content={'papers': []},
            verification_level='captured',
        )
        card1 = _make_card()
        card2 = dict(_make_card(), title='Second Independent Proposal')
        self.store.save_idea(multi_dir, card1, idea_id='m-idea-1', actor='a1')
        self.store.save_idea(multi_dir, card2, idea_id='m-idea-2', actor='a2')

        # 1. Wrong target_actor & self-critique both rejected cleanly in native_multi
        bad_crit = validate_review(
            multi_dir,
            {
                'kind': 'critique',
                'actor': 'a1',
                'notes': [
                    {'target_actor': 'a2', 'idea_ids': ['m-idea-1'], 'assessment': 'Wrong target + self', 'suggestion': 'Fix'},
                ],
            },
        )
        self.assertFalse(bad_crit['ok'])
        bad_codes = {e['code'] for e in bad_crit['errors']}
        self.assertIn('CRITIQUE_TARGET_MISMATCH', bad_codes)
        self.assertIn('SELF_CRITIQUE', bad_codes)

        # 2. Revision on another author's card rejected cleanly in native_multi
        bad_rev = validate_review(
            multi_dir,
            {
                'kind': 'revision_response',
                'actor': 'a1',
                'decisions': [{'idea_id': 'm-idea-2', 'action': 'retain', 'reason': 'Not mine', 'idea': card2}],
            },
        )
        self.assertFalse(bad_rev['ok'])
        self.assertIn('DECISION_ACTOR_MISMATCH', {e['code'] for e in bad_rev['errors']})

        # 3. Author acting as selector rejected in native_multi
        bad_sel = validate_review(
            multi_dir,
            {
                'kind': 'selection',
                'actor': 'a2',
                'selected': [{'rank': 1, 'idea_id': 'm-idea-1', 'reason': 'Self-interested selector'}],
            },
        )
        self.assertFalse(bad_sel['ok'])
        self.assertIn('SELECTOR_NOT_INDEPENDENT', {e['code'] for e in bad_sel['errors']})

        # 4. In solo native_research mode, self-selection & cross-actor notes degrade to warning (partial) rather than hard fail
        self._seed_entries_and_papers(include_papers=True)
        solo_card = _make_card()
        solo_card['previous_work'][2] = {
            'title': 'Prior Work 3',
            'url': 'https://arxiv.org/abs/2601.00003',
            'read_depth': 'excerpt',
            'source_location': 'Abstract',
            'overlap': 'o',
            'difference': 'd',
        }
        self.store.save_idea(self.tdir, solo_card, idea_id='solo-1', actor='main')
        solo_sel = validate_review(
            self.tdir,
            {'kind': 'selection', 'actor': 'main', 'selected': [{'rank': 1, 'idea_id': 'solo-1', 'reason': 'Solo'}]},
        )
        self.assertTrue(solo_sel['ok'])
        self.assertEqual(solo_sel['verification_status'], 'partial')
        self.assertIn('SELECTOR_NOT_INDEPENDENT', {w['code'] for w in solo_sel['warnings']})

        # 5. Valid peer critique + own revision + independent selector in native_multi passes
        _, _, ok_crit = submit_review(
            multi_dir,
            {
                'kind': 'critique',
                'actor': 'a1',
                'notes': [{'target_actor': 'a2', 'idea_ids': ['m-idea-2'], 'assessment': 'Clear mechanism', 'suggestion': 'Keep'}],
            },
        )
        self.assertTrue(ok_crit['ok'], ok_crit)
        _, _, ok_sel = submit_review(
            multi_dir,
            {
                'kind': 'selection',
                'actor': 'selector-1',
                'selected': [
                    {'rank': 1, 'idea_id': 'm-idea-1', 'reason': 'Highest novelty and cleanest formulation'},
                    {'rank': 2, 'idea_id': 'm-idea-2', 'reason': 'Strong backup'},
                ],
            },
        )
        self.assertTrue(ok_sel['ok'], ok_sel)
        self.assertEqual(ok_sel['verification_status'], 'verified')

    def _make_blueprint(self, source_idea_id='bp-src', source_version=1, sources=None, status='preserved'):
        prose = ' '.join(['Detailed technical derivation with explicit assumptions, update equations, and downstream consumer guarantees.'] * 2)
        return {
            'title': 'Research Blueprint: Calibrated Halting Rule',
            'source_idea_id': source_idea_id,
            'source_version': source_version,
            'sections': [{'number': i, 'heading': f'Section {i}', 'content': f'Section {i}: {prose}'} for i in range(1, 10)],
            'sources': sources
            or [
                {
                    'path': f'ideas/{source_idea_id}/v{source_version:03d}.json',
                    'reading_depth': 'structured_card',
                    'used_for': 'Frozen source card provenance',
                }
            ],
            'writer_additions': ['Writing-stage formalization of stopping bound in Section 4'],
            'unresolved': ['Finite-sample threshold sensitivity under distribution shift'],
            'core_mechanism_status': status,
        }

    def test_research_blueprint_lifecycle_validation_and_export(self):
        import subprocess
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
        _, saved_card = self.store.save_idea(self.tdir, card, idea_id='bp-src')
        rep_card = validate_idea(self.tdir, 'bp-src', require_web_crosscheck=True)
        self.assertEqual(rep_card['verification_status'], 'verified')

        from insightpro_core.evidence.ledger import extract_verified_evidence
        ev = extract_verified_evidence(self.tdir)
        paper_ev_id = next(eid for eid, rec in ev['verified_records_by_id'].items() if rec['source_type'] == 'paper')
        batch_ev_id = next(eid for eid, rec in ev['verified_records_by_id'].items() if 'papers/batch' in str(rec.get('url')))

        bp = self._make_blueprint(
            source_idea_id='bp-src',
            source_version=1,
            sources=[
                {'path': 'ideas/bp-src/v001.json', 'reading_depth': 'structured_card', 'used_for': 'Original claim & mechanism'},
                {'evidence_id': paper_ev_id, 'reading_depth': 'abstract', 'used_for': 'Exact baseline assumptions'},
            ],
        )
        bp_file = self.root / 'bp.json'
        bp_file.write_text(json.dumps(bp), encoding='utf-8')
        cli = ROOT / 'core' / 'insightpro_cli.py'

        # 1. CLI save-blueprint creates v001 verified + updates task-status
        p_save = subprocess.run(
            [
                sys.executable,
                str(cli),
                '--task-dir',
                str(self.tdir),
                '--actor',
                'writer-1',
                'save-blueprint',
                '--file',
                str(bp_file),
                '--blueprint-id',
                'bp-main',
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p_save.returncode, 0, p_save.stderr + p_save.stdout)
        save_res = json.loads(p_save.stdout)
        self.assertTrue(save_res['ok'])
        self.assertEqual(save_res['validation']['verification_status'], 'verified')

        p_stat = subprocess.run(
            [sys.executable, str(cli), '--task-dir', str(self.tdir), 'task-status', '--json'],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p_stat.returncode, 0)
        stat_data = json.loads(p_stat.stdout)
        self.assertEqual(len(stat_data['blueprints']), 1)
        self.assertEqual(stat_data['blueprints'][0]['verification_status'], 'verified')

        # 2. Monotonic save_blueprint v002 with parent_version=1
        bp_v2 = dict(bp, title='Research Blueprint v2')
        _, saved_v2 = self.store.save_blueprint(self.tdir, bp_v2, blueprint_id='bp-main', parent_version=1, actor='writer-1')
        self.assertEqual(saved_v2['version'], 2)
        self.assertEqual(validate_blueprint(self.tdir, 'bp-main', version=2)['verification_status'], 'verified')

        # 3. L1 failure cases: missing/short section, bad status, unredacted secret
        bad_sec = dict(bp)
        bad_sec['sections'] = bad_sec['sections'][:8]
        self.assertFalse(validate_blueprint(self.tdir, bad_sec)['ok'])

        short_sec = json.loads(json.dumps(bp))
        short_sec['sections'][0]['content'] = 'Too short'
        self.assertIn('INCOMPLETE_BLUEPRINT_SECTION', {e['code'] for e in validate_blueprint(self.tdir, short_sec)['errors']})

        secret_bp = json.loads(json.dumps(bp))
        secret_bp['unresolved'] = ['leaked key sk-abcdefghijklmnopqrstuvwxyz']
        self.assertIn('UNREDACTED_SECRET', {e['code'] for e in validate_blueprint(self.tdir, secret_bp)['errors']})

        # 4. L2 security & integrity failures: path traversal, symlink escape, source hash mismatch, overclaimed full_text, withdrawn card
        trav_bp = json.loads(json.dumps(bp))
        trav_bp['sources'].append({'path': '../../etc/passwd', 'reading_depth': 'metadata', 'used_for': 'escape'})
        self.assertIn('INVALID_SOURCE_PATH', {e['code'] for e in validate_blueprint(self.tdir, trav_bp)['errors']})

        outside = self.root / 'outside_note.txt'
        outside.write_text('secret', encoding='utf-8')
        sym_path = self.tdir / 'evidence' / 'sym_source.txt'
        sym_path.symlink_to(outside)
        sym_bp = json.loads(json.dumps(bp))
        sym_bp['sources'] = [{'path': 'evidence/sym_source.txt', 'reading_depth': 'excerpt', 'used_for': 'symlink'}]
        self.assertIn('INVALID_SOURCE_PATH', {e['code'] for e in validate_blueprint(self.tdir, sym_bp)['errors']})
        sym_path.unlink()

        bad_sha_bp = json.loads(json.dumps(bp))
        bad_sha_bp['source_content_sha256'] = '0' * 64
        self.assertIn('SOURCE_CARD_HASH_MISMATCH', {e['code'] for e in validate_blueprint(self.tdir, bad_sha_bp)['errors']})

        overclaim_bp = json.loads(json.dumps(bp))
        overclaim_bp['sources'] = [{'evidence_id': batch_ev_id, 'reading_depth': 'full_text', 'used_for': 'overclaim'}]
        self.assertIn('EVIDENCE_DEPTH_MISMATCH', {e['code'] for e in validate_blueprint(self.tdir, overclaim_bp)['errors']})

        # 5. needs_revision caps at partial cleanly
        rev_bp = json.loads(json.dumps(bp))
        rev_bp['core_mechanism_status'] = 'needs_revision'
        rep_nr = validate_blueprint(self.tdir, rev_bp)
        self.assertTrue(rep_nr['ok'])
        self.assertEqual(rep_nr['verification_status'], 'partial')
        self.assertIn('BLUEPRINT_NEEDS_REVISION', {w['code'] for w in rep_nr['warnings']})

        # 6. validate_task & export render outputs/blueprints/bp-main/* + SUMMARY.md
        task_rep = validate_task(self.tdir, require_web_crosscheck=True)
        self.assertTrue(task_rep['ok'], task_rep)
        self.assertEqual(task_rep['blueprints']['bp-main']['verification_status'], 'verified')

        exp = self.store.export_outputs(self.tdir)
        self.assertEqual(exp['blueprint_count'], 1)
        bp_files = exp['blueprints']['bp-main']
        for name in ('RESEARCH_BLUEPRINT.json', 'RESEARCH_BLUEPRINT.md', 'IDEA_CARD.json', 'research_record.json'):
            self.assertTrue(Path(bp_files[name]).is_file(), name)
        bp_md = Path(bp_files['RESEARCH_BLUEPRINT.md']).read_text(encoding='utf-8')
        self.assertIn('## 4. Full elaboration of the method', bp_md)
        self.assertIn('## 9. Additions relative to the original card', bp_md)
        rec_json = json.loads(Path(bp_files['research_record.json']).read_text(encoding='utf-8'))
        self.assertEqual(rec_json['source_idea_id'], 'bp-src')
        self.assertEqual(rec_json['source_version'], 1)
        self.assertIn('bp-main', Path(exp['files']['SUMMARY.md']).read_text(encoding='utf-8'))

        # 7. Withdrawing source card causes L2 SOURCE_CARD_WITHDRAWN on validate_blueprint
        submit_review(
            self.tdir,
            {
                'kind': 'revision_response',
                'actor': 'main',
                'decisions': [{'idea_id': 'bp-src', 'action': 'withdraw', 'reason': 'Replaced', 'idea': card}],
            },
        )
        rep_wd = validate_blueprint(self.tdir, 'bp-main')
        self.assertFalse(rep_wd['ok'])
        self.assertIn('SOURCE_CARD_WITHDRAWN', {e['code'] for e in rep_wd['errors']})

        # 8. clean_task(evidence_only=True) clears blueprint exports/receipts & downgrades to unverified
        self.store.clean_task(self.tdir, evidence_only=True)
        self.assertFalse((self.tdir / 'outputs' / 'blueprints').exists())
        self.assertFalse((self.tdir / 'validation' / 'blueprints').exists())
        self.assertEqual(self.store.load_blueprint(self.tdir, 'bp-main')['verification_status'], 'unverified')

    def test_audit_blueprint_depth_binding_and_lifecycle_regressions(self):
        import subprocess
        cli = ROOT / 'core' / 'insightpro_cli.py'
        self._seed_entries_and_papers(include_papers=True)

        # Seed domain overview + meta-only batch + full_context receipt with missing file
        meta_batch = self.ledger.record_api_response(
            method='POST',
            url='https://insightpro-api.einsia.ai/api/v1/papers/batch',
            status=200,
            raw_bytes=json.dumps(
                {'ok': True, 'data': {'papers': [{'paper_id': 201, 'title': 'M1', 'source_card_available': False}]}}
            ).encode('utf-8'),
        )
        dom_ev_id = next(
            eid
            for eid, rec in __import__('insightpro_core.evidence.ledger', fromlist=['extract_verified_evidence']).extract_verified_evidence(self.tdir)['verified_records_by_id'].items()
            if 'domains/dom/overview' in str(rec.get('url'))
        )

        card = _make_card()
        card['previous_work'][2] = {
            'title': 'Prior Work 3',
            'url': 'https://arxiv.org/html/2601.00003',
            'read_depth': 'excerpt',
            'source_location': 'Section 2',
            'overlap': 'Related framing',
            'difference': 'Novel bound',
        }
        _, saved_src = self.store.save_idea(self.tdir, card, idea_id='bp-src')
        src_sha = saved_src['content_sha256']
        self.assertEqual(validate_idea(self.tdir, 'bp-src', require_web_crosscheck=True)['verification_status'], 'verified')

        # 1. Non-artifact task-local Markdown file cannot claim full_text and cannot verify blueprint as path-only source (A-P1-1a)
        notes_dir = self.tdir / 'notes'
        notes_dir.mkdir(parents=True)
        (notes_dir / 'scratch.md').write_text('# Local unverified note\n', encoding='utf-8')
        bad_note_bp = self._make_blueprint(
            source_idea_id='bp-src',
            source_version=1,
            sources=[{'path': 'notes/scratch.md', 'reading_depth': 'full_text', 'used_for': 'fake depth'}],
        )
        bad_note_bp['source_content_sha256'] = src_sha
        self.assertIn('EVIDENCE_DEPTH_MISMATCH', {e['code'] for e in validate_blueprint(self.tdir, bad_note_bp)['errors']})

        abs_note_bp = dict(bad_note_bp)
        abs_note_bp['sources'] = [{'path': 'notes/scratch.md', 'reading_depth': 'abstract', 'used_for': 'note'}]
        rep_abs_note = validate_blueprint(self.tdir, abs_note_bp)
        self.assertTrue(rep_abs_note['ok'])
        self.assertEqual(rep_abs_note['verification_status'], 'partial')
        self.assertIn('UNVERIFIED_BLUEPRINT_SOURCES', {w['code'] for w in rep_abs_note['warnings']})

        # Overclaimed depth on real artifact file & API domain/meta batch without selector rejected (A-P1-1b)
        over_art = dict(bad_note_bp)
        over_art['sources'] = [{'path': 'ideas/bp-src/v001.json', 'reading_depth': 'full_text', 'used_for': 'card'}]
        self.assertIn('EVIDENCE_DEPTH_MISMATCH', {e['code'] for e in validate_blueprint(self.tdir, over_art)['errors']})

        over_dom = dict(bad_note_bp)
        over_dom['sources'] = [{'evidence_id': dom_ev_id, 'reading_depth': 'excerpt', 'used_for': 'entries'}]
        self.assertIn('EVIDENCE_DEPTH_MISMATCH', {e['code'] for e in validate_blueprint(self.tdir, over_dom)['errors']})

        over_batch = dict(bad_note_bp)
        over_batch['sources'] = [{'evidence_id': meta_batch['evidence_id'], 'reading_depth': 'excerpt', 'used_for': 'meta'}]
        self.assertIn('EVIDENCE_DEPTH_MISMATCH', {e['code'] for e in validate_blueprint(self.tdir, over_batch)['errors']})

        # full_context receipt with missing full_domain_context.jsonl CANNOT certify Blueprint source (A-P1-1c)
        fc_manifest = {'complete': True, 'sha256': '0' * 64, 'base_url': 'https://insightpro-api.einsia.ai'}
        fc_rec = self.ledger.register_evidence(
            source_type='full_context',
            title='Full context without file',
            content=fc_manifest,
            verification_level='captured',
        )
        fc_bp = dict(bad_note_bp)
        fc_bp['sources'] = [{'evidence_id': fc_rec['evidence_id'], 'reading_depth': 'structured_card', 'used_for': 'full ctx'}]
        rep_fc = validate_blueprint(self.tdir, fc_bp)
        self.assertTrue(rep_fc['ok'])
        self.assertEqual(rep_fc['verification_status'], 'partial')
        self.assertIn('UNVERIFIED_BLUEPRINT_SOURCES', {w['code'] for w in rep_fc['warnings']})

        # 2. Unsaved Blueprint without source_content_sha256 warns & caps at partial; bare source verification_status ignored (A-P1-2)
        no_sha_bp = self._make_blueprint(source_idea_id='bp-src', source_version=1)
        rep_no_sha = validate_blueprint(self.tdir, no_sha_bp)
        self.assertTrue(rep_no_sha['ok'])
        self.assertEqual(rep_no_sha['verification_status'], 'partial')
        self.assertIn('MISSING_SOURCE_CONTENT_SHA256', {w['code'] for w in rep_no_sha['warnings']})

        _, bare_card = self.store.save_idea(self.tdir, card, idea_id='bare-src', verification_status='verified')
        bare_bp = self._make_blueprint(source_idea_id='bare-src', source_version=1)
        bare_bp['source_content_sha256'] = bare_card['content_sha256']
        rep_bare_bp = validate_blueprint(self.tdir, bare_bp)
        self.assertEqual(rep_bare_bp['verification_status'], 'partial')
        self.assertIn('SOURCE_CARD_NOT_VERIFIED', {w['code'] for w in rep_bare_bp['warnings']})
        self.store.save_blueprint(self.tdir, bare_bp, blueprint_id='bp-bare', verification_status='verified')
        # Export refuses to publish bare-verified status without real receipt
        exp_bare = self.store.export_outputs(self.tdir)
        bare_exported = json.loads(Path(exp_bare['blueprints']['bp-bare']['RESEARCH_BLUEPRINT.json']).read_text(encoding='utf-8'))
        self.assertEqual(bare_exported['verification_status'], 'unverified')

        # 3. Malformed section numbers return clean L1 failure (no TypeError) and CLI save-blueprint persists NOTHING on fail (A-P2-2, B-P1-4)
        mal_bp = self._make_blueprint(source_idea_id='bp-src', source_version=1)
        mal_bp['sections'][0]['number'] = []
        rep_mal_bp = validate_blueprint(self.tdir, mal_bp)
        self.assertFalse(rep_mal_bp['ok'])
        self.assertTrue(any(e['code'] == 'SCHEMA_TYPE_ERROR' for e in rep_mal_bp['errors']))

        mal_file = self.root / 'mal_bp.json'
        mal_file.write_text(json.dumps(mal_bp), encoding='utf-8')
        p_mal = subprocess.run(
            [sys.executable, str(cli), '--task-dir', str(self.tdir), 'save-blueprint', '--file', str(mal_file), '--blueprint-id', 'bp-mal'],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p_mal.returncode, 1, p_mal.stderr + p_mal.stdout)
        mal_out = json.loads(p_mal.stdout)
        self.assertFalse(mal_out['saved'])
        self.assertFalse((self.tdir / 'blueprints' / 'bp-mal').exists())

        # Mixed string/int section numbers in a manual file on disk do NOT crash export_outputs
        mixed_bp = self._make_blueprint(source_idea_id='bp-src', source_version=1)
        mixed_bp['sections'][1]['number'] = '2'
        self.store.save_blueprint(self.tdir, mixed_bp, blueprint_id='bp-mixed')
        exp_mixed = self.store.export_outputs(self.tdir)
        self.assertIn('bp-mixed', exp_mixed['blueprints'])

        # 4. CLI validate rejects competing targets and Blueprint + Idea evidence flags with exit 2 (A-P2-3, B-P2-7)
        for bad_argv in (
            ['validate', '--idea-id', 'bp-src', '--blueprint-id', 'bp-bare'],
            ['validate', '--blueprint-id', 'bp-bare', '--min-fetched-works', '1'],
            ['validate', '--blueprint-id', 'bp-bare', '--require-web-crosscheck'],
            ['validate', '--kind', 'blueprint'],
        ):
            p_cli = subprocess.run(
                [sys.executable, str(cli), '--task-dir', str(self.tdir), *bad_argv],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(p_cli.returncode, 2, f'{bad_argv}: {p_cli.stdout} {p_cli.stderr}')

        # 5. Export clears stale bundles when filtering OR when source card is withdrawn (A-P1-3, B-P1-3)
        good_bp = self._make_blueprint(source_idea_id='bp-src', source_version=1)
        good_bp['source_content_sha256'] = src_sha
        good_file = self.root / 'good_bp.json'
        good_file.write_text(json.dumps(good_bp), encoding='utf-8')
        p_ok_bp = subprocess.run(
            [sys.executable, str(cli), '--task-dir', str(self.tdir), 'save-blueprint', '--file', str(good_file), '--blueprint-id', 'bp-active'],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p_ok_bp.returncode, 0, p_ok_bp.stderr + p_ok_bp.stdout)
        exp_all = self.store.export_outputs(self.tdir)
        self.assertIn('bp-active', exp_all['blueprints'])
        self.assertTrue((self.tdir / 'outputs' / 'blueprints' / 'bp-active').is_dir())

        # Filtered export removes unfiltered bp-active bundle from disk
        exp_filt = self.store.export_outputs(self.tdir, idea_ids=['bare-src'])
        self.assertNotIn('bp-active', exp_filt['blueprints'])
        self.assertFalse((self.tdir / 'outputs' / 'blueprints' / 'bp-active').exists())

        # Unfiltered export restores bp-active, then withdrawing bp-src removes ALL bp-src blueprints from export & disk
        self.store.export_outputs(self.tdir)
        self.assertTrue((self.tdir / 'outputs' / 'blueprints' / 'bp-active').is_dir())
        submit_review(
            self.tdir,
            {
                'kind': 'revision_response',
                'actor': 'main',
                'decisions': [{'idea_id': 'bp-src', 'action': 'withdraw', 'reason': 'Withdrawn', 'idea': card}],
            },
        )
        exp_wd = self.store.export_outputs(self.tdir)
        self.assertNotIn('bp-active', exp_wd['blueprints'])
        self.assertFalse((self.tdir / 'outputs' / 'blueprints' / 'bp-active').exists())

    def test_audit_idea_and_review_security_regressions(self):
        self._seed_entries_and_papers(include_papers=False)
        self.ledger.record_api_response(
            method='POST',
            url='https://insightpro-api.einsia.ai/api/v1/papers/batch',
            status=200,
            raw_bytes=json.dumps(
                {
                    'ok': True,
                    'data': {
                        'papers': [
                            {'paper_id': 101, 'title': 'Exact Control of Gradient Flow', 'source_card_available': False},
                            {'paper_id': 102, 'title': 'Sparse Spectral Bounds', 'source_card_available': False},
                        ]
                    },
                }
            ).encode('utf-8'),
        )
        abs_rec = self.ledger.register_evidence(
            source_type='paper',
            title='arXiv Abstract Only',
            url='https://arxiv.org/abs/2605.00005',
            content={'truncated': False, 'excerpt_text': 'Abstract only'},
            verification_level='captured',
        )

        # 1. API paper URL WITHOUT explicit paper_id must still fail on mismatched title (A-P1-6a)
        url_only_mis = _make_card()
        url_only_mis['previous_work'][0] = {
            'title': 'Completely Fabricated Title',
            'url': 'https://insightpro-api.einsia.ai/api/v1/papers/101',
            'read_depth': 'metadata',
            'source_location': 'metadata',
            'overlap': 'o',
            'difference': 'd',
        }
        url_only_mis['previous_work'][1].update({'title': 'Sparse Spectral Bounds', 'read_depth': 'metadata'})
        url_only_mis['previous_work'][2] = {
            'title': 'arXiv Abstract Only',
            'url': 'https://arxiv.org/abs/2605.00005',
            'evidence_id': abs_rec['evidence_id'],
            'read_depth': 'abstract',
            'source_location': 'abstract',
            'overlap': 'o',
            'difference': 'd',
        }
        self.assertIn('INCONSISTENT_WORK_IDENTITY', {e['code'] for e in validate_idea(self.tdir, url_only_mis)['errors']})

        # 2. arXiv /abs/ page labeled 'excerpt' fails EVIDENCE_WORK_MISMATCH, and 'abstract' counts as index_only not fetched (A-P1-6b)
        abs_excerpt = json.loads(json.dumps(url_only_mis))
        abs_excerpt['previous_work'][0]['title'] = 'Exact Control of Gradient Flow'
        abs_excerpt['previous_work'][2]['read_depth'] = 'excerpt'
        self.assertIn('EVIDENCE_WORK_MISMATCH', {e['code'] for e in validate_idea(self.tdir, abs_excerpt)['errors']})

        abs_honest = json.loads(json.dumps(abs_excerpt))
        abs_honest['previous_work'][2]['read_depth'] = 'abstract'
        rep_idx = validate_idea(self.tdir, abs_honest, require_web_crosscheck=True)
        self.assertTrue(rep_idx['ok'], rep_idx)
        self.assertEqual(rep_idx['verification_status'], 'partial')
        self.assertEqual(rep_idx['evidence_summary']['fetched_previous_work'], 0)
        self.assertIn('INDEX_ONLY_PREVIOUS_WORK', {w['code'] for w in rep_idx['warnings']})
        self.assertIn(
            'INSUFFICIENT_FETCHED_WORKS',
            {e['code'] for e in validate_idea(self.tdir, abs_honest, require_web_crosscheck=True, min_fetched_works=1)['errors']},
        )

        # 3. Stable card origin ownership & non-string actor safety (A-P1-4, B-P1-4, B-P1-5)
        multi_dir, _ = self.store.init_task(question='Ownership persistence', mode='native_multi', primary_domain='dom')
        ml = EvidenceLedger.for_task(multi_dir, actor='alice')
        ml.record_api_response(
            method='GET',
            url='https://insightpro-api.einsia.ai/api/v1/domains/dom/overview',
            status=200,
            raw_bytes=json.dumps(
                {'ok': True, 'data': {'insights': [{'id': 'dom-I0001', 'kind': 'insight', 'unit': 'dom'}], 'problems': [{'id': 'dom-P0001', 'kind': 'problem', 'unit': 'dom'}]}}
            ).encode('utf-8'),
        )
        ml.record_api_response(
            method='POST',
            url='https://insightpro-api.einsia.ai/api/v1/papers/batch',
            status=200,
            raw_bytes=json.dumps(
                {'ok': True, 'data': {'papers': [{'paper_id': 101, 'title': 'Prior Work 1'}, {'paper_id': 102, 'title': 'Prior Work 2'}, {'paper_id': 103, 'title': 'Prior Work 3'}]}}
            ).encode('utf-8'),
        )
        ml.register_evidence(
            source_type='web',
            title='Web frontier',
            url='https://api.openalex.org/works?search=x',
            content={'papers': []},
            verification_level='captured',
        )
        base_card = _make_card()
        self.store.save_idea(multi_dir, base_card, idea_id='owned-1', actor='alice')
        _, saved_crit, crit_rep = submit_review(
            multi_dir,
            {
                'kind': 'critique',
                'actor': 'critic',
                'notes': [{'target_actor': 'alice', 'idea_ids': ['owned-1'], 'assessment': 'Sound', 'suggestion': 'Clarify'}],
            },
        )
        self.assertTrue(crit_rep['ok'])
        # Critic (or another actor) saves v2: alice MUST remain owner, critique stays valid, AND alice CANNOT act as selector!
        self.store.save_idea(multi_dir, dict(base_card, title='Revised by Critic'), idea_id='owned-1', actor='critic', parent_version=1)
        self.assertTrue(validate_review(multi_dir, saved_crit['review_id'])['ok'])
        self.assertIn(
            'SELECTOR_NOT_INDEPENDENT',
            {
                e['code']
                for e in validate_review(
                    multi_dir, {'kind': 'selection', 'actor': 'alice', 'selected': [{'rank': 1, 'idea_id': 'owned-1', 'reason': 'x'}]}
                )['errors']
            },
        )
        # List-valued actor must fail cleanly without TypeError
        list_actor_rep = validate_review(
            multi_dir, {'kind': 'selection', 'actor': ['alice'], 'selected': [{'rank': 1, 'idea_id': 'owned-1', 'reason': 'x'}]}
        )
        self.assertFalse(list_actor_rep['ok'])
        self.assertIn('SCHEMA_TYPE_ERROR', {e['code'] for e in list_actor_rep['errors']})

        # 4. Spoofed caller seq=1 AND concurrent withdrawal before commit cannot bypass later withdrawal in submit_review (A-P1-5)
        wd_card = self.store.load_idea(multi_dir, 'owned-1')
        _, _, wd_rep = submit_review(
            multi_dir,
            {
                'kind': 'revision_response',
                'actor': 'alice',
                'decisions': [{'idea_id': 'owned-1', 'action': 'withdraw', 'reason': 'Withdrawn', 'idea': wd_card}],
            },
        )
        self.assertTrue(wd_rep['ok'], wd_rep)
        sel_path, _, sel_spoof_rep = submit_review(
            multi_dir,
            {
                'kind': 'selection',
                'actor': 'selector-indep',
                'seq': 1,
                'selected': [{'rank': 1, 'idea_id': 'owned-1', 'reason': 'Spoofed early seq'}],
            },
            review_id='spoof-seq-sel',
        )
        self.assertIsNone(sel_path)
        self.assertFalse(sel_spoof_rep['ok'])
        self.assertIn('SELECTED_WITHDRAWN_IDEA', {e['code'] for e in sel_spoof_rep['errors']})
        self.assertFalse((multi_dir / 'reviews' / 'spoof-seq-sel.json').exists())

        # Concurrent withdrawal landing between pre-validation and save_review lock acquisition aborts cleanly
        from unittest.mock import patch
        race_dir, _ = self.store.init_task(question='Race selection', mode='native_multi', primary_domain='dom')
        rl = EvidenceLedger.for_task(race_dir, actor='alice')
        rl.record_api_response(
            method='GET',
            url='https://insightpro-api.einsia.ai/api/v1/domains/dom/overview',
            status=200,
            raw_bytes=json.dumps({'ok': True, 'data': {'insights': [{'id': 'dom-I0001', 'kind': 'insight', 'unit': 'dom'}], 'problems': [{'id': 'dom-P0001', 'kind': 'problem', 'unit': 'dom'}]}}).encode('utf-8'),
        )
        rl.record_api_response(
            method='POST',
            url='https://insightpro-api.einsia.ai/api/v1/papers/batch',
            status=200,
            raw_bytes=json.dumps({'ok': True, 'data': {'papers': [{'paper_id': 101, 'title': 'Prior Work 1'}, {'paper_id': 102, 'title': 'Prior Work 2'}, {'paper_id': 103, 'title': 'Prior Work 3'}]}}).encode('utf-8'),
        )
        rl.register_evidence(source_type='web', title='w', url='https://api.openalex.org/works?search=r', content={'papers': []}, verification_level='captured')
        self.store.save_idea(race_dir, base_card, idea_id='race-1', actor='alice')
        orig_save_review = self.store.__class__.save_review

        def _racy_save_review(store_self, td, rev, **kw):
            if kw.get('review_id') == 'race-sel':
                orig_save_review(
                    store_self,
                    td,
                    {'kind': 'revision_response', 'actor': 'alice', 'decisions': [{'idea_id': 'race-1', 'action': 'withdraw', 'reason': 'Late withdraw', 'idea': base_card}]},
                    review_id='wd-race',
                )
            return orig_save_review(store_self, td, rev, **kw)

        with patch.object(self.store.__class__, 'save_review', _racy_save_review):
            r_path, _, r_rep = submit_review(
                race_dir,
                {'kind': 'selection', 'actor': 'selector-indep', 'selected': [{'rank': 1, 'idea_id': 'race-1', 'reason': 'Race pick'}]},
                review_id='race-sel',
            )
        self.assertIsNone(r_path)
        self.assertFalse(r_rep['ok'])
        self.assertIn('SELECTED_WITHDRAWN_IDEA', {e['code'] for e in r_rep['errors']})
        self.assertFalse((race_dir / 'reviews' / 'race-sel.json').exists())

    def test_p2_strict_collaboration_responses_and_cli(self):
        import os
        import subprocess
        cli = ROOT / 'core' / 'insightpro_cli.py'
        tdir, _ = self.store.init_task(question='Strict collaboration Q', mode='native_multi', primary_domain='dom')
        l1 = EvidenceLedger.for_task(tdir, actor='a1')
        l1.record_api_response(
            method='GET',
            url='https://insightpro-api.einsia.ai/api/v1/domains/dom/overview',
            status=200,
            raw_bytes=json.dumps({'ok': True, 'data': {'insights': [{'id': 'dom-I0001', 'kind': 'insight', 'unit': 'dom'}], 'problems': [{'id': 'dom-P0001', 'kind': 'problem', 'unit': 'dom'}]}}).encode('utf-8'),
        )
        l1.record_api_response(
            method='POST',
            url='https://insightpro-api.einsia.ai/api/v1/papers/batch',
            status=200,
            raw_bytes=json.dumps({'ok': True, 'data': {'papers': [{'paper_id': 101, 'title': 'Prior Work 1'}, {'paper_id': 102, 'title': 'Prior Work 2'}, {'paper_id': 103, 'title': 'Prior Work 3'}]}}).encode('utf-8'),
        )
        l1.register_evidence(source_type='web', title='w', url='https://api.openalex.org/works?search=collab', content={'papers': []}, verification_level='captured')

        card_a1 = _make_card()
        card_a2 = _make_card()
        card_b = _make_card()
        self.store.save_idea(tdir, card_a1, idea_id='idea-a1', actor='a1')
        self.store.save_idea(tdir, card_a2, idea_id='idea-a2', actor='a1')
        self.store.save_idea(tdir, card_b, idea_id='idea-b1', actor='a2')

        # worker-brief for revise mentions responses[]
        brief_res = self.store.build_worker_brief(tdir, actor='a1', role='revise')
        self.assertIn('responses', brief_res['brief'])
        ro_brief = self.store.build_worker_brief(tdir, actor='a1', role='revise', access_mode='return-only')
        self.assertIn('responses', ro_brief['brief'])

        # Mutual peer critiques
        _, _, c1 = submit_review(
            tdir,
            {
                'kind': 'critique',
                'actor': 'a2',
                'notes': [
                    {'target_actor': 'a1', 'idea_ids': ['idea-a1', 'idea-a2'], 'assessment': 'Check stability', 'suggestion': 'Clarify'}
                ],
            },
        )
        self.assertTrue(c1['ok'], c1)
        _, _, c2 = submit_review(
            tdir,
            {
                'kind': 'critique',
                'actor': 'c3',
                'notes': [{'target_actor': 'a1', 'idea_ids': ['idea-a1'], 'assessment': 'Check bound', 'suggestion': 'Prove'}],
            },
        )
        self.assertTrue(c2['ok'], c2)

        # Premature strict selection fails on missing peer critique / undecided cards / missing responses
        premature = validate_review(
            tdir,
            {'kind': 'selection', 'actor': 'selector-1', 'selected': [{'rank': 1, 'idea_id': 'idea-a1', 'reason': 'Early'}]},
            strict_collaboration=True,
        )
        self.assertFalse(premature['ok'])
        prem_codes = {e['code'] for e in premature['errors']}
        self.assertTrue({'MISSING_PEER_CRITIQUE', 'UNDECIDED_OWN_CARDS', 'MISSING_CRITIC_RESPONSES'}.issubset(prem_codes))

        # Cover idea-b1 with peer critique from a1
        _, _, c3 = submit_review(
            tdir,
            {
                'kind': 'critique',
                'actor': 'a1',
                'notes': [{'target_actor': 'a2', 'idea_ids': ['idea-b1'], 'assessment': 'Solid', 'suggestion': 'Clarify regime'}],
            },
        )
        self.assertTrue(c3['ok'], c3)

        # responses[] schema/logic error cases on validate_review
        bad_nonlist = validate_review(
            tdir,
            {'kind': 'revision_response', 'actor': 'a1', 'responses': 'bad', 'decisions': [{'idea_id': 'idea-a1', 'action': 'retain', 'reason': 'ok', 'idea': card_a1}]},
        )
        self.assertIn('INVALID_RESPONSE_ITEM', {e['code'] for e in bad_nonlist['errors']})

        bad_resp_items = validate_review(
            tdir,
            {
                'kind': 'revision_response',
                'actor': 'a1',
                'responses': [
                    'not-a-dict',
                    {'critic': 'a2', 'response': '   '},
                    {'critic': 'a2', 'response': 'Valid response to a2'},
                    {'critic': 'a2', 'response': 'Duplicate critic a2'},
                    {'critic': 'a1', 'response': 'Responding to myself'},
                ],
                'decisions': [{'idea_id': 'idea-a1', 'action': 'retain', 'reason': 'ok', 'idea': card_a1}],
            },
            strict_collaboration=True,
        )
        resp_codes = {e['code'] for e in bad_resp_items['errors']}
        self.assertTrue(
            {'INVALID_RESPONSE_ITEM', 'EMPTY_CRITIC_RESPONSE', 'DUPLICATE_CRITIC_RESPONSE', 'SELF_RESPONSE', 'MISSING_CRITIC_RESPONSES', 'UNDECIDED_OWN_CARDS'}.issubset(
                resp_codes
            ),
            resp_codes,
        )

        # Without strict_collaboration, missing critic responses warns rather than fails
        warn_only = validate_review(
            tdir,
            {
                'kind': 'revision_response',
                'actor': 'a1',
                'responses': [{'critic': 'a2', 'response': 'Addressed stability'}],
                'decisions': [{'idea_id': 'idea-a1', 'action': 'retain', 'reason': 'Kept', 'idea': card_a1}],
            },
            strict_collaboration=False,
        )
        self.assertTrue(warn_only['ok'])
        self.assertIn('MISSING_CRITIC_RESPONSES', {w['code'] for w in warn_only['warnings']})

        # Split revision_response records: rev1 decides idea-a1 + answers a2 (strict fails single-review; non-strict saves),
        # then rev2 decides idea-a2 + answers c3 WITH strict_collaboration=True!
        _, _, split1 = submit_review(
            tdir,
            {
                'kind': 'revision_response',
                'actor': 'a1',
                'responses': [{'critic': 'a2', 'response': 'Addressed stability'}],
                'decisions': [{'idea_id': 'idea-a1', 'action': 'retain', 'reason': 'Kept a1', 'idea': card_a1}],
            },
        )
        self.assertTrue(split1['ok'])
        rev2_path = tdir / 'rev2.json'
        rev2_path.write_text(
            json.dumps(
                {
                    'kind': 'revision_response',
                    'actor': 'a1',
                    'responses': [{'critic': 'c3', 'response': 'Addressed bound question'}],
                    'decisions': [{'idea_id': 'idea-a2', 'action': 'retain', 'reason': 'Kept a2', 'idea': card_a2}],
                }
            ),
            encoding='utf-8',
        )
        cli_env = dict(os.environ, NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost')
        save_strict = subprocess.run(
            [sys.executable, str(cli), '--task-dir', str(tdir), 'save-review', '--file', str(rev2_path), '--strict-collaboration'],
            capture_output=True,
            text=True,
            env=cli_env,
        )
        self.assertEqual(save_strict.returncode, 0, save_strict.stdout + save_strict.stderr)

        # Save a real blueprint in this task so the CLI strict flag guard test proves the guard triggers on an existing ID!
        real_bp = self._make_blueprint(source_idea_id='idea-a1', source_version=1, status='preserved')
        self.store.save_blueprint(tdir, real_bp, blueprint_id='bp-existing', source_idea_id='idea-a1', source_version=1, actor='writer')

        # CLI validate --strict-collaboration rejects single Idea / Blueprint / file targets AND empty flags with exit 2
        for bad_args in (
            ['validate', '--idea-id', 'idea-a1', '--strict-collaboration'],
            ['validate', '--file', str(rev2_path), '--kind', 'idea', '--strict-collaboration'],
            ['validate', '--blueprint-id', 'bp-existing', '--strict-collaboration'],
            ['validate', '--idea-id', '', '--strict-collaboration'],
        ):
            r_bad = subprocess.run(
                [sys.executable, str(cli), '--task-dir', str(tdir), *bad_args],
                capture_output=True,
                text=True,
                env=cli_env,
            )
            self.assertEqual(r_bad.returncode, 2, (bad_args, r_bad.stdout, r_bad.stderr))
            self.assertIn('strict-collaboration', r_bad.stdout + r_bad.stderr)

        # Task-wide strict validate currently fails because a2 has not responded to a1 / selection missing
        mid_task = validate_task(tdir, strict_collaboration=True)
        self.assertFalse(mid_task['ok'])
        mid_codes = {e['code'] for e in mid_task['errors']}
        self.assertIn('UNDECIDED_OWN_CARDS', mid_codes)
        self.assertIn('MISSING_CRITIC_RESPONSES', mid_codes)
        self.assertIn('MISSING_SELECTION', mid_codes)

        # Check CLI task-status returns collaboration_coverage
        ts_res = subprocess.run(
            [sys.executable, str(cli), '--task-dir', str(tdir), '--json', 'task-status'],
            capture_output=True,
            text=True,
            env=cli_env,
        )
        self.assertEqual(ts_res.returncode, 0, ts_res.stderr)
        ts_json = json.loads(ts_res.stdout)
        self.assertIn('collaboration_coverage', ts_json)
        self.assertFalse(ts_json['collaboration_coverage']['complete'])
        self.assertEqual(ts_json['collaboration_coverage']['missing_critic_responses'], {'a2': ['a1']})

        # Complete a2's revision_response (withdraw) + non-independent selector -> still fails strict
        _, _, a2_rev = submit_review(
            tdir,
            {
                'kind': 'revision_response',
                'actor': 'a2',
                'responses': [{'critic': 'a1', 'response': 'Withdrawn cleanly after overlap analysis'}],
                'decisions': [{'idea_id': 'idea-b1', 'action': 'withdraw', 'reason': 'Overlaps prior work', 'idea': card_b}],
            },
            strict_collaboration=True,
        )
        self.assertTrue(a2_rev['ok'], a2_rev)
        _, _, ind_sel = submit_review(
            tdir,
            {
                'kind': 'selection',
                'actor': 'selector-indep',
                'selected': [
                    {'rank': 1, 'idea_id': 'idea-a1', 'reason': 'Top ranked overall'},
                    {'rank': 2, 'idea_id': 'idea-a2', 'reason': 'Runner up'},
                ],
            },
            strict_collaboration=True,
        )
        self.assertTrue(ind_sel['ok'], ind_sel)

        # Full validate --task-dir --strict-collaboration now passes with complete collaboration_coverage (including split rev1+rev2!)
        final_val = subprocess.run(
            [sys.executable, str(cli), '--task-dir', str(tdir), 'validate', '--strict-collaboration'],
            capture_output=True,
            text=True,
            env=cli_env,
        )
        self.assertEqual(final_val.returncode, 0, final_val.stdout + final_val.stderr)
        final_rep = json.loads(final_val.stdout)
        self.assertTrue(final_rep['ok'])
        self.assertTrue(final_rep['collaboration_coverage']['complete'])
        self.assertTrue(final_rep['collaboration_coverage']['has_independent_selection'])

        # Follow-up critique arriving AFTER earlier response + selection invalidates complete until answered + re-selected
        submit_review(
            tdir,
            {'kind': 'critique', 'actor': 'c3', 'notes': [{'target_actor': 'a1', 'idea_ids': ['idea-a1'], 'assessment': 'Follow-up concern', 'suggestion': 'Check again'}]},
        )
        followup_task = validate_task(tdir, strict_collaboration=True)
        self.assertFalse(followup_task['ok'])
        self.assertIn('MISSING_CRITIC_RESPONSES', {e['code'] for e in followup_task['errors']})
        self.assertFalse(followup_task['collaboration_coverage']['complete'])
        self.assertFalse(followup_task['collaboration_coverage']['has_selection'])

        # native_research mode: non-independent selector warns cleanly without strict, FAILS with SELECTOR_NOT_INDEPENDENT under strict
        nr_dir, _ = self.store.init_task(question='Native research strict selector', mode='native_research', primary_domain='dom')
        nl = EvidenceLedger.for_task(nr_dir, actor='solo')
        nl.record_api_response(
            method='GET',
            url='https://insightpro-api.einsia.ai/api/v1/domains/dom/overview',
            status=200,
            raw_bytes=json.dumps({'ok': True, 'data': {'insights': [{'id': 'dom-I0001', 'kind': 'insight', 'unit': 'dom'}], 'problems': [{'id': 'dom-P0001', 'kind': 'problem', 'unit': 'dom'}]}}).encode('utf-8'),
        )
        nl.record_api_response(
            method='POST',
            url='https://insightpro-api.einsia.ai/api/v1/papers/batch',
            status=200,
            raw_bytes=json.dumps({'ok': True, 'data': {'papers': [{'paper_id': 101, 'title': 'Prior Work 1'}, {'paper_id': 102, 'title': 'Prior Work 2'}, {'paper_id': 103, 'title': 'Prior Work 3'}]}}).encode('utf-8'),
        )
        self.store.save_idea(nr_dir, card_a1, idea_id='nr-1', actor='solo')
        self.store.save_review(nr_dir, {'kind': 'critique', 'actor': 'peer-c', 'notes': [{'idea_ids': ['nr-1'], 'assessment': 'ok', 'suggestion': 'ok'}]})
        self.store.save_review(
            nr_dir,
            {
                'kind': 'revision_response',
                'actor': 'solo',
                'responses': [{'critic': 'peer-c', 'response': 'Done'}],
                'decisions': [{'idea_id': 'nr-1', 'action': 'retain', 'reason': 'ok', 'idea': card_a1}],
            },
        )
        _, _, nr_sel = submit_review(nr_dir, {'kind': 'selection', 'actor': 'solo', 'selected': [{'rank': 1, 'idea_id': 'nr-1', 'reason': 'pick'}]})
        self.assertTrue(nr_sel['ok'])
        self.assertIn('SELECTOR_NOT_INDEPENDENT', {w['code'] for w in nr_sel['warnings']})
        nr_strict = validate_task(nr_dir, strict_collaboration=True)
        self.assertFalse(nr_strict['ok'])
        self.assertIn('SELECTOR_NOT_INDEPENDENT', {e['code'] for e in nr_strict['errors']})

        # Non-owner spoofed withdrawal in a separate non_multi task cannot satisfy collaboration_coverage
        spoof_dir, _ = self.store.init_task(question='Spoof owner test', mode='native_research', primary_domain='dom')
        self.store.save_idea(spoof_dir, card_a1, idea_id='sp-1', actor='real-owner')
        self.store.save_review(
            spoof_dir,
            {'kind': 'revision_response', 'actor': 'impostor', 'decisions': [{'idea_id': 'sp-1', 'action': 'withdraw', 'reason': 'Fake', 'idea': card_a1}]},
        )
        cov_spoof = compute_collaboration_coverage(spoof_dir)
        self.assertEqual(cov_spoof['undecided_ideas'], ['sp-1'])
        self.assertEqual(cov_spoof['withdrawn_ideas_count'], 0)

    def test_p2_evidence_index_and_blueprint_mechanisms_export(self):
        self._seed_entries_and_papers(include_papers=True)
        card = _make_card()
        card['previous_work'][2] = {
            'title': 'Prior Work 3',
            'url': 'https://arxiv.org/abs/2601.00003',
            'read_depth': 'excerpt',
            'source_location': 'Section 2',
            'overlap': 'o',
            'difference': 'd',
        }
        self.store.save_idea(self.tdir, card, idea_id='exp-src', actor='main')
        self.assertEqual(validate_idea(self.tdir, 'exp-src')['verification_status'], 'verified')

        bp = self._make_blueprint(source_idea_id='exp-src', source_version=1, status='preserved')
        _, _, bp_rep = submit_blueprint(self.tdir, bp, blueprint_id='bp-exp', actor='writer')
        self.assertTrue(bp_rep['ok'], bp_rep)
        self.assertEqual(bp_rep['verification_status'], 'verified')

        # Verified full_domain_context.jsonl recorded via write_full_context
        from insightpro_core import PUBLIC_API
        from insightpro_core.utils import sha256_bytes, sha256_file
        raw_fc = '{"kind":"insight","id":"dom-I0001","statement":"Ins"}\n'
        self.ledger.write_full_context(
            'dom',
            raw_fc,
            {'domain_id': 'dom', 'complete': True, 'sha256': sha256_bytes(raw_fc.encode('utf-8')), 'base_url': PUBLIC_API},
        )
        fc_path = self.tdir / 'evidence' / 'full_domain_context.jsonl'

        exp = self.store.export_outputs(self.tdir)
        self.assertIn('evidence_index.json', exp['files'])
        ev_idx_path = Path(exp['files']['evidence_index.json'])
        self.assertTrue(ev_idx_path.is_file())
        ev_idx = json.loads(ev_idx_path.read_text(encoding='utf-8'))
        self.assertEqual(ev_idx['schema'], 'evidence-index-v1')
        self.assertTrue(ev_idx['shards'])
        self.assertTrue(ev_idx['responses'])
        self.assertEqual(ev_idx['ledger']['path'], 'evidence/ledger.jsonl')
        self.assertTrue(ev_idx['full_context']['verified'])
        self.assertEqual(ev_idx['exported_ideas'][0]['idea_id'], 'exp-src')
        self.assertEqual(set(ev_idx['outputs']), {'IDEAS.json', 'IDEA.md', 'SEARCH_LOG.md'})

        mech_path = Path(exp['blueprints']['bp-exp']['mechanisms.json'])
        self.assertTrue(mech_path.is_file())
        mech = json.loads(mech_path.read_text(encoding='utf-8'))
        self.assertEqual(mech['schema'], 'blueprint-mechanisms-v1')
        self.assertEqual(mech['blueprint_id'], 'bp-exp')
        self.assertEqual(mech['verification_status'], 'verified')
        self.assertEqual(mech['original_mechanism'], card['mechanism'])
        self.assertIn('Section 4:', mech['elaboration_section'])
        self.assertEqual(mech['evidence_index'], 'outputs/evidence_index.json')

        rec = json.loads(Path(exp['blueprints']['bp-exp']['research_record.json']).read_text(encoding='utf-8'))
        self.assertEqual(rec['evidence_index'], 'outputs/evidence_index.json')

        bp_idx_row = ev_idx['blueprints'][0]
        self.assertEqual(bp_idx_row['verification_status'], 'verified')
        self.assertIn('mechanisms.json', bp_idx_row['files'])
        self.assertEqual(bp_idx_row['files']['mechanisms.json']['sha256'], sha256_file(mech_path))

        # Tampered or syntactically corrupt full_context must NEVER set full_context.verified=True
        fc_path.write_text('{"tampered":true}\n', encoding='utf-8')
        exp2 = self.store.export_outputs(self.tdir)
        ev_idx2 = json.loads(Path(exp2['files']['evidence_index.json']).read_text(encoding='utf-8'))
        self.assertFalse(ev_idx2['full_context']['verified'])

        # Non-list `sections` draft exports safely without TypeError in mechanisms.json extraction
        self.store.save_blueprint(
            self.tdir,
            {'title': 'Bad sections draft', 'source_idea_id': 'exp-src', 'source_version': 1, 'sections': 'raw-text', 'sources': [], 'core_mechanism_status': 'uncertain'},
            blueprint_id='bp-nonlist',
            source_idea_id='exp-src',
            source_version=1,
            actor='writer',
        )
        exp3 = self.store.export_outputs(self.tdir)
        self.assertIn('bp-nonlist', exp3['blueprints'])
        mech_nonlist = json.loads(Path(exp3['blueprints']['bp-nonlist']['mechanisms.json']).read_text(encoding='utf-8'))
        self.assertIsNone(mech_nonlist['elaboration_section'])

        # clean_task(evidence_only=True) removes evidence_index.json too
        self.store.clean_task(self.tdir, evidence_only=True)
        self.assertFalse(ev_idx_path.exists())


if __name__ == '__main__':
    unittest.main()
