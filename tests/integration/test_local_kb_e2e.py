#!/usr/bin/env python3
"""End-to-end integration tests for local KB autoresearch, validation, federation, and security regressions."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / 'core'
CLI = CORE / 'insightpro_cli.py'
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from insightpro_core.artifacts.store import TaskStore  # noqa: E402
from insightpro_core.evidence.ledger import EvidenceLedger, extract_verified_evidence  # noqa: E402
from insightpro_core.kb import LOCAL_PAPER_ID_BASE  # noqa: E402
from insightpro_core.kb.pipeline import kb_build, kb_init  # noqa: E402
from insightpro_core.knowledge.backend import resolve_backend  # noqa: E402
from insightpro_core.validation.validator import (  # noqa: E402
    ENTRY_ID_RE,
    submit_blueprint,
    submit_review,
    validate_blueprint,
    validate_idea,
    validate_task,
)


def _run_cli(args, *, env=None):
    merged_env = dict(os.environ)
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, str(CLI)] + list(args),
        capture_output=True,
        text=True,
        env=merged_env,
        timeout=60,
    )


def _make_public_web_handler():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code, ctype, raw):
            buf = raw.encode('utf-8') if isinstance(raw, str) else raw
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(buf)))
            self.end_headers()
            self.wfile.write(buf)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == '/works':
                payload = {
                    'results': [
                        {
                            'id': 'https://openalex.org/W101',
                            'title': 'LightGCN: Simplifying Graph Convolution for Recommendation',
                            'publication_year': 2020,
                            'doi': 'https://doi.org/10.1145/3397271.3401063',
                            'primary_location': {'landing_page_url': 'https://arxiv.org/abs/2002.02126'},
                        },
                        {
                            'id': 'https://openalex.org/W102',
                            'title': 'Self-Attentive Sequential Recommendation',
                            'publication_year': 2018,
                            'primary_location': {'landing_page_url': 'https://arxiv.org/abs/1808.09781'},
                        },
                    ]
                }
                self._send(200, 'application/json', json.dumps(payload))
                return
            if path == '/html/2002.02126v1':
                self._send(200, 'text/html; charset=utf-8', '<html><body><h1>LightGCN</h1><p>Linear graph propagation improves collaborative filtering over NGCF without feature transform.</p></body></html>')
                return
            if path == '/html/1808.09781v1':
                self._send(200, 'text/html; charset=utf-8', '<html><body><h1>SASRec</h1><p>Self-attention captures long-range user sequence dynamics cleanly.</p></body></html>')
                return
            self._send(404, 'text/plain', 'not found')

    return Handler


class LocalKBEndToEndTests(unittest.TestCase):
    def _make_sample_recsys_corpus(self, pdir):
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / 'lightgcn.tex').write_text(
            '\\documentclass{article}\n'
            '\\title{LightGCN: Simplifying Graph Convolution for Recommendation}\n'
            '\\begin{document}\n'
            'arXiv:2002.02126 DOI:10.1145/3397271.3401063\n'
            '\\begin{abstract}Removing feature transformation matrices and nonlinearities makes GCN collaborative filtering stronger.\\end{abstract}\n'
            '\\section{Introduction}Over-parameterized GCN layers hurt collaborative filtering accuracy.\\end{document}\n',
            encoding='utf-8',
        )
        (pdir / 'sasrec.tex').write_text(
            '\\documentclass{article}\n'
            '\\title{Self-Attentive Sequential Recommendation}\n'
            '\\begin{document}\n'
            'arXiv:1808.09781\n'
            '\\begin{abstract}Causal self-attention balances Markov locality and long-range memory in sequential recommendation.\\end{abstract}\n'
            '\\section{Method}Stacked transformer decoder blocks over item ID embeddings.\\end{document}\n',
            encoding='utf-8',
        )
        (pdir / 'local_debias_note.txt').write_text(
            '# Propensity-Stabilized Slate Debiasing\n\n'
            'Local technical manuscript investigating variance spikes in slate propensity weighting for cold-start slates.',
            encoding='utf-8',
        )

    def test_full_local_kb_ideation_collaboration_blueprint_validate_and_export(self):
        srv = ThreadingHTTPServer(('127.0.0.1', 0), _make_public_web_handler())
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                pdir = work / 'papers'
                kb_dir = work / 'kb'
                tasks_root = work / 'tasks'
                self._make_sample_recsys_corpus(pdir)

                r_build = _run_cli(
                    ['kb', 'build', str(kb_dir), '--input', str(pdir), '--domain', 'recsys', '--name', 'Recommender Systems', '--mode', 'heuristic', '--cpu-workers', '1']
                )
                self.assertEqual(r_build.returncode, 0, r_build.stderr)
                r_insp = _run_cli(['kb', 'inspect', str(kb_dir), '--check', '--json'])
                self.assertEqual(r_insp.returncode, 0, r_insp.stderr)
                self.assertTrue(json.loads(r_insp.stdout)['ok'])

                # Verify lookup commands work zero-daemon with --kb
                self.assertEqual(_run_cli(['--kb', str(kb_dir), 'stats', '--json']).returncode, 0)
                self.assertEqual(_run_cli(['--kb', str(kb_dir), 'search', 'LightGCN', '--json']).returncode, 0)

                # Init task bound to local KB
                r_init = _run_cli(
                    [
                        'init-task',
                        '--question', 'How to stabilize sequential graph debiasing?',
                        '--domain', 'recsys',
                        '--kb', str(kb_dir),
                        '--tasks-root', str(tasks_root),
                        '--json',
                    ]
                )
                self.assertEqual(r_init.returncode, 0, r_init.stderr)
                init_obj = json.loads(r_init.stdout)
                task_dir = Path(init_obj['task_dir'])
                task_meta = init_obj['task']
                self.assertEqual(task_meta['kb_mode'], 'local')
                self.assertEqual(task_meta['kb_origin'], f'kb://{json.loads((kb_dir / "kb.json").read_text())["kb_uid"]}')

                # Capture KB evidence + full local domain-context + kb-fetch + public web evidence
                self.assertEqual(_run_cli(['domain', 'recsys', '--task-dir', str(task_dir), '--actor', 'explorer-1']).returncode, 0)
                dc_res = _run_cli(['domain-context', 'recsys', '--task-dir', str(task_dir), '--actor', 'explorer-1', '--json'])
                self.assertEqual(dc_res.returncode, 0, dc_res.stderr)

                ins_list = json.loads(_run_cli(['entries', 'recsys', '--kind', 'insight', '--task-dir', str(task_dir), '--actor', 'explorer-1', '--json']).stdout)['data']
                prob_list = json.loads(_run_cli(['entries', 'recsys', '--kind', 'problem', '--task-dir', str(task_dir), '--actor', 'explorer-1', '--json']).stdout)['data']
                eid_i = ins_list[0]['id']
                eid_p = prob_list[0]['id']
                self.assertEqual(_run_cli(['entry', eid_i, '--task-dir', str(task_dir), '--actor', 'explorer-1']).returncode, 0)

                papers_data = json.loads(_run_cli(['entries', 'recsys', '--kind', 'paper', '--task-dir', str(task_dir), '--actor', 'explorer-1', '--json']).stdout)['data']
                pids = [int(p['paper_id']) for p in papers_data]
                self.assertEqual(len(pids), 3)
                self.assertEqual(_run_cli(['papers'] + [str(pid) for pid in pids] + ['--task-dir', str(task_dir), '--actor', 'explorer-1']).returncode, 0)
                draft_paper = next(p for p in papers_data if not p.get('arxiv'))
                self.assertEqual(_run_cli(['kb-fetch', str(draft_paper['paper_id']), '--task-dir', str(task_dir), '--actor', 'explorer-1']).returncode, 0)

                # Run public scholarly search + web fetches against mock HTTP server (with override env vars)
                web_env = {
                    'INSIGHTPRO_OPENALEX_BASE': f'http://127.0.0.1:{port}',
                    'INSIGHTPRO_ARXIV_BASE': f'http://127.0.0.1:{port}',
                }
                self.assertEqual(_run_cli(['web-search', 'LightGCN recommendation', '--source', 'openalex', '--task-dir', str(task_dir), '--actor', 'explorer-1'], env=web_env).returncode, 0)
                self.assertEqual(_run_cli(['web-fetch', f'http://127.0.0.1:{port}/html/2002.02126v1', '--task-dir', str(task_dir), '--actor', 'explorer-1'], env=web_env).returncode, 0)
                self.assertEqual(_run_cli(['web-fetch', f'http://127.0.0.1:{port}/html/1808.09781v1', '--task-dir', str(task_dir), '--actor', 'explorer-1'], env=web_env).returncode, 0)

                # Multi-agent idea v1 -> critique -> revise v2 -> independent select -> blueprint -> validate --require-web-crosscheck
                lgcn_p = next(p for p in papers_data if p.get('arxiv') == '2002.02126')
                sas_p = next(p for p in papers_data if p.get('arxiv') == '1808.09781')
                origin = task_meta['kb_origin']
                store = TaskStore(tasks_root)

                idea_v1 = {
                    'idea_id': 'prop-light-seq',
                    'title': 'Propensity-Regularized Linear Attention for Sequential Recommendation',
                    'problem': f'Grounded in {eid_p}, propensity variance destabilizes sequential tail items.',
                    'mechanism': f'Combines {eid_i} with bounded propensity clipping across user sequences.',
                    'previous_work': [
                        {
                            'title': lgcn_p['title'],
                            'paper_id': lgcn_p['paper_id'],
                            'url': f'http://127.0.0.1:{port}/html/2002.02126v1',
                            'read_depth': 'fetched',
                            'source_location': 'Local KB LightGCN entry + fetched HTML Method section',
                            'overlap': 'Uses linear neighborhood propagation without feature projection.',
                            'difference': 'Does not model ordered sequential attention or propensity shifts.',
                        },
                        {
                            'title': sas_p['title'],
                            'paper_id': sas_p['paper_id'],
                            'url': f'http://127.0.0.1:{port}/html/1808.09781v1',
                            'read_depth': 'fetched',
                            'source_location': 'Local KB SASRec entry + fetched HTML Method section',
                            'overlap': 'Uses causal self-attention over item sequences.',
                            'difference': 'Lacks structural debiasing on sparse long-tail items.',
                        },
                        {
                            'title': draft_paper['title'],
                            'paper_id': draft_paper['paper_id'],
                            'url': f'{origin}/api/v1/papers/{draft_paper["paper_id"]}/text',
                            'read_depth': 'fetched',
                            'source_location': f'Local KB paper {draft_paper["paper_id"]} bounded excerpt',
                            'overlap': 'Analyzes variance spikes in slate propensity estimation.',
                            'difference': 'Focuses on offline evaluation rather than trainable attention architecture.',
                        },
                    ],
                    'novelty_check': {
                        'search_queries': ['LightGCN recommendation', 'SASRec debiasing'],
                        'closest_work': ['LightGCN (2002.02126)', 'SASRec (1808.09781)'],
                        'already_done_test': 'No prior paper couples clipped linear graph residuals inside causal sequential attention.',
                        'remaining_contribution': 'Propensity-regularized linear attention module stabilizing tail Recall@20.',
                        'unresolved_risks': ['Aggressive clipping may under-correct extreme head skew.'],
                        'final_search': 'Verified OpenAlex & arXiv mock hits cleanly distinct after reading fetched texts.',
                        'closest_outside_library': 'LightGCN (2002.02126) via OpenAlex',
                        'library_web_crosscheck': f'Cross-checked {eid_p} and {eid_i} against public literature.',
                    },
                    'experiment': 'Evaluate Recall@20 and tail NDCG@10 on Beauty and ML-1M against SASRec and LightGCN.',
                    'failure_conditions': 'Ultra-short sessions (<3 clicks) where neighborhood smoothing collapses distinctiveness.',
                    'scientific_potential': 'High potential to unify graph collaborative smoothing with unbiased sequence decoding.',
                }
                _, saved_v1 = store.save_idea(task_dir, idea_v1, actor='explorer-1')
                rev_c, _, rep_c = submit_review(
                    task_dir,
                    {
                        'review_id': 'rev-crit-1',
                        'kind': 'critique',
                        'notes': [
                            {
                                'target_actor': 'explorer-1',
                                'idea_ids': ['prop-light-seq'],
                                'assessment': 'Grounded in local graph and sequential baselines with strong mechanism.',
                                'suggestion': 'Specify explicit propensity clipping bound tau sweep in experiment.',
                            }
                        ],
                    },
                    actor='critic-1',
                    require_web_crosscheck=True,
                )
                self.assertIsNotNone(rev_c, rep_c)

                idea_v2 = dict(idea_v1)
                idea_v2['experiment'] = 'Evaluate Recall@20 across Beauty/ML-1M sweeping tau in {5, 10, 20}.'
                rev_r, saved_rev, rep_r = submit_review(
                    task_dir,
                    {
                        'review_id': 'rev-revise-1',
                        'kind': 'revision_response',
                        'responses': [
                            {
                                'critic': 'critic-1',
                                'response': 'Added explicit clipping tau sweep {5, 10, 20} to validation_plan.',
                            }
                        ],
                        'decisions': [
                            {
                                'idea_id': 'prop-light-seq',
                                'action': 'revise',
                                'reason': 'Addressed critic-1 propensity clipping sweep suggestion.',
                                'target_version': saved_v1['version'],
                                'idea': idea_v2,
                            }
                        ],
                    },
                    actor='explorer-1',
                    require_web_crosscheck=True,
                )
                self.assertIsNotNone(rev_r, rep_r)
                saved_v2 = store.load_idea(task_dir, 'prop-light-seq')
                self.assertEqual(saved_v2['version'], 2)

                rev_s, _, rep_s = submit_review(
                    task_dir,
                    {
                        'review_id': 'rev-select-1',
                        'kind': 'selection',
                        'selected': [
                            {
                                'rank': 1,
                                'idea_id': 'prop-light-seq',
                                'reason': 'Best grounded, revised, and cross-checked candidate.',
                            }
                        ],
                    },
                    actor='selector-1',
                    strict_collaboration=True,
                )
                self.assertIsNotNone(rev_s, rep_s)
                pre_val_idea = validate_idea(
                    task_dir,
                    'prop-light-seq',
                    version=saved_v2['version'],
                    require_web_crosscheck=True,
                    min_fetched_works=3,
                )
                self.assertEqual(pre_val_idea['verification_status'], 'verified', pre_val_idea)

                headings = [
                    'Executive Thesis',
                    'Problem & Bottleneck',
                    'Proposed Architecture',
                    'Mathematical Formulation',
                    'Experimental Protocol',
                    'Baselines & Metrics',
                    'Expected Evidence & Ablations',
                    'Failure Modes & Boundaries',
                    'Open Risks & Verification',
                ]
                bp_sections = [
                    {
                        'number': idx,
                        'heading': h,
                        'content': (
                            f'{h} anchored on {eid_p} and {eid_i}: combines linear bipartite neighborhood propagation '
                            f'with clipped inverse propensity weighted sequential self-attention evaluated across ML-1M and Amazon Beauty.'
                        ),
                    }
                    for idx, h in enumerate(headings, 1)
                ]
                ev_chk = extract_verified_evidence(task_dir, allowed_origins=[origin])
                ev_id_draft = ev_chk['kb_fetched_by_pid'][str(draft_paper['paper_id'])][0]['evidence_id']
                ev_id_lgcn = next(
                    r['evidence_id'] for r in ev_chk['records'] if r.get('source_type') in ('paper', 'web', 'arxiv') and '2002.02126' in str(r.get('url', ''))
                )
                ev_id_sas = next(
                    r['evidence_id'] for r in ev_chk['records'] if r.get('source_type') in ('paper', 'web', 'arxiv') and '1808.09781' in str(r.get('url', ''))
                )
                bp_payload = {
                    'blueprint_id': 'bp-prop-light-seq',
                    'title': 'Blueprint: Propensity-Regularized Linear Attention',
                    'source_idea_id': 'prop-light-seq',
                    'source_version': saved_v2['version'],
                    'source_content_sha256': saved_v2['content_sha256'],
                    'core_mechanism_status': 'preserved',
                    'sections': bp_sections,
                    'writer_additions': ['Explicit tau sweep protocol derived directly from revised validation_plan.'],
                    'unresolved': ['Transfer to ultra-short 2-click sessions remains open for ablation.'],
                    'sources': [
                        {
                            'evidence_id': ev_id_draft,
                            'url': f'{origin}/api/v1/papers/{draft_paper["paper_id"]}/text',
                            'title': draft_paper['title'],
                            'reading_depth': 'fetched',
                            'used_for': 'Local debiasing manuscript establishes slate propensity variance spike.',
                        },
                        {
                            'evidence_id': ev_id_lgcn,
                            'url': f'http://127.0.0.1:{port}/html/2002.02126v1',
                            'title': lgcn_p['title'],
                            'reading_depth': 'fetched',
                            'used_for': 'LightGCN linear propagation baseline and analysis.',
                        },
                        {
                            'evidence_id': ev_id_sas,
                            'url': f'http://127.0.0.1:{port}/html/1808.09781v1',
                            'title': sas_p['title'],
                            'reading_depth': 'fetched',
                            'used_for': 'SASRec sequential attention backbone.',
                        },
                        {
                            'path': f'ideas/prop-light-seq/v{saved_v2["version"]:03d}.json',
                            'reading_depth': 'structured_card',
                            'used_for': 'Frozen validated source idea card.',
                        },
                    ],
                }
                bp_path, saved_bp, bp_pre = submit_blueprint(task_dir, bp_payload, actor='architect-1')
                self.assertIsNotNone(bp_path, bp_pre)

                val_rep = validate_task(
                    task_dir,
                    require_web_crosscheck=True,
                    min_fetched_works=3,
                    strict_collaboration=True,
                )
                self.assertEqual(val_rep['verification_status'], 'verified', val_rep)
                bp_rep = validate_blueprint(task_dir, 'bp-prop-light-seq')
                self.assertEqual(bp_rep['verification_status'], 'verified', bp_rep)

                exp = store.export_outputs(task_dir)
                out_dir = Path(exp['outputs_dir'])
                self.assertTrue((out_dir / 'IDEAS.json').is_file())
                self.assertTrue((out_dir / 'IDEA.md').is_file())
                self.assertTrue((out_dir / 'blueprints' / 'bp-prop-light-seq' / 'RESEARCH_BLUEPRINT.json').is_file())
                self.assertTrue((out_dir / 'blueprints' / 'bp-prop-light-seq' / 'IDEA_CARD.json').is_file())

                # Verify full_domain_context.jsonl tampering fails UNVERIFIED_FULL_CONTEXT / digest mismatch
                ctx_file = task_dir / 'evidence' / 'full_domain_context.jsonl'
                ctx_file.write_text(ctx_file.read_text(encoding='utf-8') + '{"tamper":1}\n', encoding='utf-8')
                ev_after = extract_verified_evidence(task_dir, allowed_origins=[origin])
                self.assertTrue(any('UNVERIFIED_FULL_CONTEXT' in e or 'FULL_CONTEXT' in e for e in ev_after['integrity_errors']))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_negative_security_provenance_cjk_regex_doi_alias_and_worker_brief_regressions(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            pdir = work / 'papers'
            kb_dir = work / 'kb_a'
            kb_b_dir = work / 'kb_b'
            tasks_root = work / 'tasks'
            self._make_sample_recsys_corpus(pdir)
            kb_build(kb_dir, inputs=[pdir], domain_id='recsys', name='RecSys A', mode='heuristic', cpu_workers=1)
            kb_build(kb_b_dir, inputs=[pdir], domain_id='recsys', name='RecSys B', mode='heuristic', cpu_workers=1)

            store = TaskStore(tasks_root)
            kb_a_meta = json.loads((kb_dir / 'kb.json').read_text(encoding='utf-8'))
            tdir, tmeta = store.init_task(
                question='Local KB negative checks',
                primary_domain='recsys',
                kb_path=str(kb_dir),
                kb_origin=kb_a_meta['origin_uri'],
            )
            # 1) Dotted domain ID rejected
            with self.assertRaises(ValueError):
                kb_init(work / 'bad_dom_kb', domain_id='bad.domain')

            # 2) ENTRY_ID_RE boundary handles Chinese prose cleanly while rejecting dotted prefixes / trailing alnum
            cjk_text = '参考recsys-I0001和recsys-P0001进行优化，忽略v1.recsys-I9999和recsys-I8888x。'
            self.assertEqual(ENTRY_ID_RE.findall(cjk_text), ['recsys-I0001', 'recsys-P0001'])

            # 3) CLI register-evidence refuses forged kb:// URIs and manual full_context receipts
            r_forge = _run_cli(
                [
                    'register-evidence',
                    '--task-dir', str(tdir),
                    '--actor', 'main',
                    '--source-type', 'paper',
                    '--title', 'Forged',
                    '--url', f'{kb_a_meta["origin_uri"]}/api/v1/papers/{LOCAL_PAPER_ID_BASE}/text',
                    '--content', 'forged text',
                ]
            )
            self.assertNotEqual(r_forge.returncode, 0)
            r_fc = _run_cli(
                [
                    'register-evidence',
                    '--task-dir', str(tdir),
                    '--actor', 'main',
                    '--source-type', 'full_context',
                    '--title', 'Forged Full Context',
                    '--content', '{"complete": true}',
                ]
            )
            self.assertNotEqual(r_fc.returncode, 0)

            # 4) resolve_backend refuses swapped KB directory AND contradicting --base before HTTP I/O
            with self.assertRaises(ValueError):
                resolve_backend(kb_path=str(kb_b_dir), task_meta=tmeta)
            with self.assertRaises(ValueError):
                resolve_backend(kb_path=str(kb_dir), base_url='https://wrong-remote.example', task_meta=tmeta)

            # 5) worker-brief propagates --kb and --federate and documents kb-fetch cleanly
            tdir_fed, _ = store.init_task(
                question='Federated check',
                primary_domain='recsys',
                kb_path=str(kb_dir),
                kb_origin=kb_a_meta['origin_uri'],
                federate=True,
            )
            brief_res = store.build_worker_brief(
                tdir_fed,
                actor='worker-r1',
                role='explore',
                access_mode='return-only',
                cli_path=CLI,
                references_dir=CORE / 'skills' / 'insightpro' / 'references',
            )
            brief_txt = brief_res['brief']
            self.assertIn(f'--kb {kb_dir.resolve()}', brief_txt)
            self.assertIn('--federate', brief_txt)
            self.assertIn('kb-fetch', brief_txt)

            # 6) kb-fetch does NOT spoof captured_web_evidence & rogue kb:// triggers ORIGIN_MISMATCH & DOI alias deduplication
            be = resolve_backend(kb_path=str(kb_dir), ledger=EvidenceLedger.for_task(tdir, actor='main'), task_meta=tmeta)
            be.domain_detail('recsys')
            ins = be.domain_entries('recsys', 'insight')['data'][0]
            prob = be.domain_entries('recsys', 'problem')['data'][0]
            p_rows = be.domain_entries('recsys', 'paper')['data']
            p0, p1, p2 = p_rows[0], p_rows[1], p_rows[2]
            be.papers_batch([p0['paper_id'], p1['paper_id'], p2['paper_id']])
            be.fetch_paper_text(p0['paper_id'])
            be.fetch_paper_text(p1['paper_id'])
            be.fetch_paper_text(p2['paper_id'])

            idea_only_local = {
                'idea_id': 'no-web-check',
                'title': 'Idea Without Public Web Cross-Check',
                'problem': f'Uses {prob["id"]}.',
                'mechanism': f'Combines {ins["id"]} locally.',
                'previous_work': [
                    {'title': p0['title'], 'paper_id': p0['paper_id'], 'url': 'https://doi.org/10.1145/3397271.3401063', 'read_depth': 'fetched', 'source_location': 'Local KB', 'overlap': 'O1', 'difference': 'D1'},
                    {'title': p0['title'], 'url': 'https://dx.doi.org/10.1145/3397271.3401063', 'read_depth': 'cited_only', 'source_location': 'Local KB', 'overlap': 'O2', 'difference': 'D2'},
                    {'title': p1['title'], 'paper_id': p1['paper_id'], 'url': f'{tmeta["kb_origin"]}/api/v1/papers/{p1["paper_id"]}/text', 'read_depth': 'fetched', 'source_location': 'Local KB', 'overlap': 'O3', 'difference': 'D3'},
                ],
                'novelty_check': {
                    'search_queries': ['local only'],
                    'closest_work': ['LightGCN'],
                    'already_done_test': 'No public web check performed.',
                    'remaining_contribution': 'Local test only.',
                    'unresolved_risks': ['No public web cross-check.'],
                },
                'experiment': 'Benchmark on ML-1M.',
                'failure_conditions': 'Cold-start failure.',
                'scientific_potential': 'Moderate.',
            }
            store.save_idea(tdir, idea_only_local, actor='main')
            rep = validate_idea(tdir, 'no-web-check', require_web_crosscheck=True)
            codes = {e['code'] for e in rep['errors']}
            self.assertIn('DUPLICATE_PREVIOUS_WORK', codes)
            self.assertNotEqual(rep['verification_status'], 'verified')

            # Append rogue kb:// API record into actor shard -> ORIGIN_MISMATCH
            shard_p = tdir / 'evidence' / 'shards' / 'main.jsonl'
            rogue_row = {
                'evidence_id': 'ev-rogue-1',
                'at': '2026-01-01T00:00:00Z',
                'actor': 'main',
                'source_type': 'insightpro_api',
                'verification_level': 'captured',
                'outcome': 'ok',
                'request_id': 'req1',
                'attempt': 1,
                'url': 'kb://evil-kb-00000000/api/v1/stats',
                'sha256': '0' * 64,
            }
            with open(shard_p, 'a', encoding='utf-8') as f:
                f.write(json.dumps(rogue_row) + '\n')
            ev_rogue = extract_verified_evidence(tdir, allowed_origins=[tmeta['kb_origin']])
            self.assertTrue(any('ORIGIN_MISMATCH' in e for e in ev_rogue['integrity_errors']))


if __name__ == '__main__':
    unittest.main()
