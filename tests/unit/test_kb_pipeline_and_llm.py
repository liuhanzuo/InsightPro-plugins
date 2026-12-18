#!/usr/bin/env python3
"""Unit tests for KB LLM clients, $0 checkpoint resume, incremental --add, host batch mode, and kb serve."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / 'core'
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from insightpro_core.kb.llm import LLMError, StdlibLLMClient  # noqa: E402
from insightpro_core.kb.pipeline import kb_build, kb_ingest_batch, kb_init, kb_prepare_batch, kb_status  # noqa: E402
from insightpro_core.kb.server import create_kb_server  # noqa: E402
from insightpro_core.kb.store import LocalKBStore, inspect_kb  # noqa: E402
from insightpro_core.knowledge.backend import LocalKBBackend  # noqa: E402


class _MockLLMState:
    def __init__(self):
        self.calls = []
        self.fail_sequence = []


def _valid_paper_card(title_hint='Paper'):
    return {
        'thesis': f'{title_hint} balances representation smoothness with ranking diversity.',
        'claim_type': 'empirical',
        'research_object': 'sequential recommendation',
        'problem': {
            'statement': 'Popularity bias skews sequential top-K recommendations toward head items.',
            'why_hard': 'Inverse propensity weights amplify gradient variance on sparse tail sequences.',
            'why_it_matters': 'Long-tail item discovery collapses without stable debiasing.',
            'prior_attempts': [
                {'approach': 'Static IPS clipping', 'why_insufficient': 'Drops unbiasedness when propensities shift.'},
                {'approach': 'Temperature softmax', 'why_insufficient': 'Does not model position-level exposure skew.'},
            ],
            'scope': 'Implicit feedback sequential sessions',
        },
        'insight': {
            'statement': f'Contrastive sequence augmentation ({title_hint}) regularizes sparse user states.',
            'mechanism': 'Dual-view InfoNCE pulls perturbed user representations together while repelling batch negatives.',
            'works_when': 'User histories have >= 5 interactions and skewed item exposure.',
            'fails_when': 'Sessions are ultra-short (< 3 clicks) where cropping destroys intent.',
            'transferable_to': 'Session-based retrieval',
            'novelty_relative': 'Stabilizes representation geometry without explicit propensity estimation.',
        },
        'technique': {'name': 'Self-Attentive Contrastive Alignment', 'role': 'primary', 'depends_on': ['Transformer']},
        'observations': [
            {
                'kind': 'measured',
                'what': 'Tail Recall@20 improvement over SASRec',
                'value': '+11%',
                'setting': 'Amazon Beauty',
            }
        ],
        'assumptions': [
            {'text': 'Random cropping preserves dominant transition intent.', 'explicit': True}
        ],
        'evaluation': {
            'setting': 'Beauty and Sports sparse sequential splits',
            'baselines': ['SASRec', 'BERT4Rec'],
            'metrics': ['NDCG@10', 'Recall@20'],
            'headline_result': '+11% tail Recall@20 on Beauty',
            'ablations': ['Crop vs mask perturbation comparison'],
        },
        'boundaries': ['Assumes stationary item catalog during evaluation.'],
        'evidence': [{'field': 'evaluation.headline_result', 'quote': 'Tail Recall@20 increases across sparse datasets.'}],
        'relations': {'builds_on': ['SASRec'], 'compares_against': ['BERT4Rec'], 'claims_to_contradict': []},
        'keywords': ['sequential recommendation', 'contrastive learning', 'SASRec'],
    }


def _valid_synthesis_cluster(kind, cluster_id='c1', existing_id=None, paper_ids=None):
    pids = paper_ids or [1000000000000001]
    return {
        'families': [
            {
                'existing_entry_id': existing_id,
                'statement': (
                    'Exposure skewness degrades sequential tail recall under naive cross-entropy.'
                    if kind == 'problem'
                    else 'Contrastive sequence regularization stabilizes sparse user representations across RecSys.'
                ),
                'mechanism': 'InfoNCE variance-controlled alignment suppresses head-item gradient dominance.',
                'scope': 'Sequential implicit feedback recommenders',
                'techniques': [{'name': 'Self-Attentive Contrastive Alignment', 'papers': pids}],
                'member_paper_ids': pids,
                'conditional_pairs': [
                    {'a': 'long sessions', 'b': 'ultra-short sessions', 'why': 'Cropping hurts <3 click sessions.'}
                ],
            }
        ]
    }


def _make_llm_handler(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, code, payload):
            raw = json.dumps(payload).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            length = int(self.headers.get('Content-Length') or '0')
            body = json.loads(self.rfile.read(length).decode('utf-8'))
            state.calls.append((self.path, body))
            if state.fail_sequence:
                code, msg = state.fail_sequence.pop(0)
                self._send_json(code, {'error': {'message': msg}})
                return

            if self.path == '/v1/embeddings':
                inp = body.get('input') or []
                data = [{'index': i, 'embedding': [1.0 if (i % 2 == 0) else 0.0, 0.0 if (i % 2 == 0) else 1.0, 0.25]} for i, _ in enumerate(inp)]
                self._send_json(200, {'data': data})
                return

            prompt_txt = ''
            if self.path == '/v1/responses':
                prompt_txt = body.get('input', '')
            elif self.path == '/v1/chat/completions':
                prompt_txt = (body.get('messages') or [{}])[-1].get('content', '')
            elif self.path == '/v1/messages':
                prompt_txt = (body.get('messages') or [{}])[-1].get('content', '')

            import re

            is_reduce = 'existing_entry_id' in prompt_txt or 'cluster' in prompt_txt.lower() and '"paper_id"' in prompt_txt and 'member_paper_ids' not in prompt_txt[:80]
            if '"paper_id":' in prompt_txt and 'PRE-CLUSTERED' in prompt_txt.upper():
                is_reduce = True
            if self.path == '/v1/responses':
                schema_name = (body.get('text') or {}).get('format', {}).get('name', '')
                is_reduce = schema_name == 'kb_synthesis_cluster'
            elif self.path == '/v1/chat/completions':
                schema_name = (body.get('response_format') or {}).get('json_schema', {}).get('name', '')
                is_reduce = schema_name == 'kb_synthesis_cluster'
            elif self.path == '/v1/messages':
                sys_p = body.get('system', '')
                is_reduce = 'domain knowledge synthesizer' in sys_p

            if is_reduce:
                pids = [int(x) for x in re.findall(r'"paper_id":\s*(\d+)', prompt_txt)] or [1000000000000001]
                kind = 'problem' if 'kind=problem' in prompt_txt else 'insight'
                ex_m = re.search(r'preserve existing_entry_id=\'([^\']+)\'', prompt_txt)
                ex_id = ex_m.group(1) if ex_m else None
                out_obj = _valid_synthesis_cluster(kind, existing_id=ex_id, paper_ids=pids)
            else:
                out_obj = _valid_paper_card('ContrastiveRec')

            if self.path == '/v1/responses':
                self._send_json(200, {'status': 'completed', 'output_text': json.dumps(out_obj), 'usage': {'total_tokens': 120}})
            elif self.path == '/v1/chat/completions':
                self._send_json(200, {'choices': [{'message': {'content': json.dumps(out_obj)}}], 'usage': {'total_tokens': 110}})
            elif self.path == '/v1/messages':
                self._send_json(200, {'content': [{'type': 'tool_use', 'id': 'tu_1', 'name': 'emit_structured_output', 'input': out_obj}], 'usage': {'output_tokens': 90}})
            else:
                self._send_json(404, {'error': 'unknown endpoint'})

    return Handler


class KBPipelineAndLLMTests(unittest.TestCase):
    def setUp(self):
        self.state = _MockLLMState()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), _make_llm_handler(self.state))
        self.port = self.server.server_address[1]
        self.base_url = f'http://127.0.0.1:{self.port}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_llm_providers_zero_retries_circuit_breaker_and_secret_scrubbing(self):
        secret = 'sk-testsecretkey1234567890ABCDEFGH'
        old_env = os.environ.get('TEST_KB_API_KEY')
        os.environ['TEST_KB_API_KEY'] = secret
        try:
            with tempfile.TemporaryDirectory() as tmp:
                err_dir = Path(tmp) / 'errors'
                for prov in ('openai-responses', 'openai-chat', 'anthropic'):
                    client = StdlibLLMClient(
                        provider=prov,
                        base_url=self.base_url,
                        model='test-mini',
                        api_key_env='TEST_KB_API_KEY',
                        errors_dir=err_dir,
                    )
                    res, usage = client.complete_json(
                        system_prompt='You are a distiller.',
                        user_prompt='Paper text',
                        schema_name='kb_paper_card',
                        item_id=f'item-{prov}',
                    )
                    self.assertIn('thesis', res)
                    self.assertTrue(isinstance(usage, dict))

                # Zero automatic paid retries on 503 + secret scrubbing + 429 trips circuit breaker immediately
                self.state.calls.clear()
                self.state.fail_sequence = [(503, f'Upstream error echoing {secret}')]
                c503 = StdlibLLMClient(
                    provider='openai-responses',
                    base_url=self.base_url,
                    model='test-mini',
                    api_key_env='TEST_KB_API_KEY',
                    errors_dir=err_dir,
                )
                with self.assertRaises(LLMError) as ctx503:
                    c503.complete_json(
                        system_prompt='sys',
                        user_prompt='usr',
                        schema_name='kb_paper_card',
                        item_id='fail503',
                    )
                self.assertEqual(len(self.state.calls), 1)  # strictly automatic_paid_retries == 0
                self.assertNotIn(secret, str(ctx503.exception))
                err_dump = (err_dir / 'fail503.json').read_text(encoding='utf-8')
                self.assertNotIn(secret, err_dump)

                self.state.calls.clear()
                self.state.fail_sequence = [(429, 'rate limit hit')]
                with self.assertRaises(LLMError):
                    c503.complete_json(system_prompt='sys', user_prompt='usr', schema_name='kb_paper_card', item_id='fail429')
                self.assertEqual(len(self.state.calls), 1)
                # Next call short-circuits locally without hitting HTTP
                with self.assertRaises(LLMError) as ctx_open:
                    c503.complete_json(system_prompt='sys', user_prompt='usr', schema_name='kb_paper_card', item_id='blocked')
                self.assertTrue(ctx_open.exception.circuit_open)
                self.assertEqual(len(self.state.calls), 1)
        finally:
            if old_env is None:
                os.environ.pop('TEST_KB_API_KEY', None)
            else:
                os.environ['TEST_KB_API_KEY'] = old_env

    def test_llm_build_with_embeddings_and_zero_dollar_resume(self):
        old_env = os.environ.get('TEST_KB_API_KEY')
        os.environ['TEST_KB_API_KEY'] = 'sk-mockresume1234567890abcdef'
        try:
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                pdir = work / 'papers'
                pdir.mkdir()
                (pdir / 'p1.tex').write_text(
                    '\\documentclass{article}\\title{Paper One}\\begin{document}\\section{Method}Graph alignment for RecSys.\\end{document}',
                    encoding='utf-8',
                )
                (pdir / 'p2.tex').write_text(
                    '\\documentclass{article}\\title{Paper Two}\\begin{document}\\section{Method}Contrastive ranking for RecSys.\\end{document}',
                    encoding='utf-8',
                )
                kb_dir = work / 'kb'
                res = kb_build(
                    kb_dir,
                    inputs=[pdir],
                    domain_id='recsys',
                    name='Recommender Systems',
                    mode='llm',
                    llm_provider='openai-responses',
                    llm_base_url=self.base_url,
                    llm_model='mini-test',
                    llm_api_key_env='TEST_KB_API_KEY',
                    llm_workers=2,
                    cpu_workers=1,
                    embed=True,
                )
                self.assertTrue(res['ok'])
                self.assertEqual(res['total_papers'], 2)
                self.assertIsNotNone(res['manifest']['embedding_dim'])
                first_calls = len(self.state.calls)
                self.assertGreater(first_calls, 0)

                # Re-running same build skips Map & Reduce LLM calls ($0 resume), only running embeddings if --embed
                self.state.calls.clear()
                res2 = kb_build(
                    kb_dir,
                    inputs=[pdir],
                    domain_id='recsys',
                    mode='llm',
                    llm_provider='openai-responses',
                    llm_base_url=self.base_url,
                    llm_model='mini-test',
                    llm_api_key_env='TEST_KB_API_KEY',
                    llm_workers=2,
                    cpu_workers=1,
                    embed=False,
                )
                self.assertEqual(res2['card_cache_hits'], 2)
                self.assertEqual(len(self.state.calls), 0)
        finally:
            if old_env is None:
                os.environ.pop('TEST_KB_API_KEY', None)
            else:
                os.environ['TEST_KB_API_KEY'] = old_env

    def test_heuristic_add_multi_domain_isolation_and_batch_mode_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            dom_a = work / 'dom_a'
            dom_b = work / 'dom_b'
            dom_a.mkdir()
            dom_b.mkdir()
            (dom_a / 'a1.tex').write_text(
                '\\documentclass{article}\\title{Graph Collaborative Filtering}\\begin{document}'
                '\\begin{abstract}Bipartite graph smoothing improves collaborative filtering accuracy.\\end{abstract}'
                '\\section{Method}We remove feature transformation matrices in LightGCN.\\end{document}',
                encoding='utf-8',
            )
            (dom_b / 'b1.tex').write_text(
                '\\documentclass{article}\\title{Slate Off-Policy Evaluation}\\begin{document}'
                '\\begin{abstract}Propensity factorization reduces slate estimator variance.\\end{abstract}'
                '\\section{Method}Item-level reward decomposition avoids combinatorial importance weights.\\end{document}',
                encoding='utf-8',
            )

            kb_dir = work / 'heuristic_kb'
            kb_init(kb_dir, domain_id='graph-cf', name='Graph CF', description='GNN recommenders')
            r1 = kb_build(kb_dir, inputs=[dom_a], domain_id='graph-cf', mode='heuristic', cpu_workers=1)
            self.assertEqual(r1['total_papers'], 1)
            store1 = LocalKBStore(kb_dir)
            a_entries_before = store1.domain_entries('graph-cf', 'insight')['data']
            self.assertEqual(len(a_entries_before), 1)

            # Adding into a different domain preserves graph-cf entries completely untouched
            r2 = kb_build(kb_dir, inputs=[dom_b], domain_id='slate-ope', name='Slate OPE', add=True, mode='heuristic', cpu_workers=1)
            self.assertEqual(r2['total_papers'], 2)
            store2 = LocalKBStore(kb_dir)
            a_entries_after = store2.domain_entries('graph-cf', 'insight')['data']
            self.assertEqual(a_entries_before[0]['id'], a_entries_after[0]['id'])
            b_entries = store2.domain_entries('slate-ope', 'insight')['data']
            self.assertEqual(len(b_entries), 1)
            rep = inspect_kb(kb_dir, check=True, show_papers=True, show_entries=True)
            self.assertTrue(rep['ok'], rep['errors'])

            # Provider-free Host-Agent Batch Mode across TWO rounds (initial + --add)
            batch_kb = work / 'batch_kb'
            prep1 = kb_prepare_batch(batch_kb, inputs=[dom_a], domain_id='recsys', name='RecSys', shard_size=5, cpu_workers=1)
            self.assertEqual(prep1['stage'], 'map')
            self.assertEqual(len(prep1['shards']), 1)

            # Fulfill map shard
            in_map = json.loads(Path(prep1['shards'][0]).read_text(encoding='utf-8'))
            map_out = {
                'shard_id': in_map['shard_id'],
                'batch_type': 'map_paper_cards',
                'results': [
                    {
                        'paper_id': it['paper_id'],
                        'source_sha256': it['source_sha256'],
                        'card': _valid_paper_card(it['title']),
                    }
                    for it in in_map['items']
                ],
            }
            Path(in_map['expected_output_file']).write_text(json.dumps(map_out), encoding='utf-8')
            ing_map = kb_ingest_batch(batch_kb)
            self.assertEqual(ing_map['cards_saved'], 1)
            self.assertFalse(ing_map['compiled'])

            prep_red = kb_prepare_batch(batch_kb, stage='reduce')
            self.assertEqual(prep_red['stage'], 'reduce')
            in_red = json.loads(Path(prep_red['shards'][0]).read_text(encoding='utf-8'))
            pids = [
                json.loads(p.read_text(encoding='utf-8'))['paper_id']
                for p in sorted((batch_kb / 'build' / 'sources').glob('*.json'))
            ]
            red_out = {
                'shard_id': in_red['shard_id'],
                'batch_type': 'reduce_synthesis',
                'results': [
                    {
                        'cluster_id': it['cluster_id'],
                        'synthesis': _valid_synthesis_cluster(it['kind'], paper_ids=pids),
                    }
                    for it in in_red['items']
                ],
            }
            Path(in_red['expected_output_file']).write_text(json.dumps(red_out), encoding='utf-8')
            ing_red = kb_ingest_batch(batch_kb)
            self.assertTrue(ing_red['compiled'])

            # Second --add batch round verifies clean stale-plan / stale-output cleanup
            prep_add = kb_prepare_batch(batch_kb, inputs=[dom_b], add=True, cpu_workers=1)
            self.assertEqual(prep_add['stage'], 'map')
            in_map2 = json.loads(Path(prep_add['shards'][0]).read_text(encoding='utf-8'))
            map_out2 = {
                'shard_id': in_map2['shard_id'],
                'batch_type': 'map_paper_cards',
                'results': [
                    {'paper_id': it['paper_id'], 'source_sha256': it['source_sha256'], 'card': _valid_paper_card(it['title'])}
                    for it in in_map2['items']
                ],
            }
            Path(in_map2['expected_output_file']).write_text(json.dumps(map_out2), encoding='utf-8')
            ing_m2 = kb_ingest_batch(batch_kb)
            self.assertFalse(ing_m2['compiled'])

            prep_red2 = kb_prepare_batch(batch_kb, stage='reduce', add=True)
            self.assertEqual(prep_red2['stage'], 'reduce')
            in_red2 = json.loads(Path(prep_red2['shards'][0]).read_text(encoding='utf-8'))
            new_pid = in_map2['items'][0]['paper_id']
            red_out2 = {
                'shard_id': in_red2['shard_id'],
                'batch_type': 'reduce_synthesis',
                'results': [
                    {
                        'cluster_id': it['cluster_id'],
                        'synthesis': _valid_synthesis_cluster(
                            it['kind'],
                            existing_id=it.get('existing_entry_id'),
                            paper_ids=[new_pid],
                        ),
                    }
                    for it in in_red2['items']
                ],
            }
            Path(in_red2['expected_output_file']).write_text(json.dumps(red_out2), encoding='utf-8')
            ing_r2 = kb_ingest_batch(batch_kb)
            self.assertTrue(ing_r2['compiled'])
            self.assertEqual(ing_r2['manifest']['counts']['papers'], 2)
            st = kb_status(batch_kb)
            self.assertTrue(st['compiled'])

    def test_kb_serve_routes_and_host_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            pdir = work / 'docs'
            pdir.mkdir()
            (pdir / 'sample.tex').write_text(
                '\\documentclass{article}\\title{Serve Test RecSys}\\begin{document}'
                'arXiv:2002.02126\n'
                '\\begin{abstract}LightGCN simplifies graph convolution for collaborative filtering.\\end{abstract}'
                '\\section{Method}Linear neighborhood aggregation avoids nonlinear activation collapse.\\end{document}',
                encoding='utf-8',
            )
            kb_dir = work / 'serve_kb'
            kb_build(kb_dir, inputs=[pdir], domain_id='recsys', name='RecSys', mode='heuristic', cpu_workers=1)
            backend = LocalKBBackend(kb_dir)
            srv = create_kb_server(backend, host='127.0.0.1', port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f'http://127.0.0.1:{port}'
                for path in (
                    '/health',
                    '/api/v1/stats',
                    '/api/v1/domains',
                    '/api/v1/domains/search?q=LightGCN',
                    '/api/v1/domains/recsys',
                    '/api/v1/domains/recsys/overview',
                    '/api/v1/domains/recsys/insights',
                    '/api/v1/search?q=LightGCN',
                    '/api/v1/search/semantic?q=graph+filtering',
                    '/api/v1/papers/by-arxiv?id=2002.02126',
                ):
                    with urlopen(base + path, timeout=5) as resp:
                        self.assertEqual(resp.status, 200, path)
                        data = json.loads(resp.read().decode('utf-8'))
                        self.assertTrue(data['ok'], path)

                # Entry, paper numeric ID, paper /text excerpt, and POST /papers/batch
                ins_list = json.loads(urlopen(base + '/api/v1/domains/recsys/insights', timeout=5).read().decode('utf-8'))['data']
                eid = ins_list[0]['id']
                pid = ins_list[0]['supporting_papers'][0]
                self.assertTrue(json.loads(urlopen(f'{base}/api/v1/entries/{eid}', timeout=5).read().decode('utf-8'))['ok'])
                self.assertTrue(json.loads(urlopen(f'{base}/api/v1/papers/{pid}', timeout=5).read().decode('utf-8'))['ok'])
                txt_res = json.loads(urlopen(f'{base}/api/v1/papers/{pid}/text?start=0&chars=500', timeout=5).read().decode('utf-8'))
                self.assertTrue(txt_res['ok'])
                self.assertIn('LightGCN', txt_res['data']['text'])

                req_batch = Request(
                    base + '/api/v1/papers/batch',
                    data=json.dumps({'ids': [pid]}).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='POST',
                )
                with urlopen(req_batch, timeout=5) as resp:
                    bres = json.loads(resp.read().decode('utf-8'))
                    self.assertEqual(len(bres['data']['papers']), 1)

                # Oversized POST returns 413 payload_too_large
                big_req = Request(
                    base + '/api/v1/papers/batch',
                    data=b'x' * 70000,
                    headers={'Content-Type': 'application/json', 'Content-Length': '70000'},
                    method='POST',
                )
                with self.assertRaises(HTTPError) as herr413:
                    urlopen(big_req, timeout=5)
                self.assertEqual(herr413.exception.code, 413)

                # Non-incremental rebuild with 0 parseable inputs fails without wiping existing healthy KB
                bad_dir = work / 'bad_only'
                bad_dir.mkdir()
                (bad_dir / 'corrupt.tar.gz').write_bytes(b'not an archive at all')
                with self.assertRaises(ValueError):
                    kb_build(kb_dir, inputs=[bad_dir], domain_id='recsys', mode='heuristic', cpu_workers=1)
                self.assertEqual(LocalKBStore(kb_dir).stats()['data']['papers'], 1)

                # Host header allowlist rejects non-local Host (DNS rebinding guard)
                evil_req = Request(base + '/api/v1/stats', headers={'Host': 'evil.example'})
                with self.assertRaises(HTTPError) as herr:
                    urlopen(evil_req, timeout=5)
                self.assertEqual(herr.exception.code, 403)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == '__main__':
    unittest.main()
