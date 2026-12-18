#!/usr/bin/env python3
"""Unit tests for KB retrieval (CJK, CamelCase, acronyms, FTS5 escaping, RRF, pagination, speed) and Federation."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / 'core'
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from insightpro_core.artifacts.store import TaskStore  # noqa: E402
from insightpro_core.evidence.ledger import EvidenceLedger, extract_verified_evidence  # noqa: E402
from insightpro_core.kb import LOCAL_PAPER_ID_BASE, make_kb_uid  # noqa: E402
from insightpro_core.kb.pipeline import _empty_manifest  # noqa: E402
from insightpro_core.kb.store import LocalKBStore, compile_kb_sqlite  # noqa: E402
from insightpro_core.kb.tokenize import sanitize_fts_query  # noqa: E402
from insightpro_core.knowledge.backend import FederatedKBBackend, LocalKBBackend  # noqa: E402
from insightpro_core.knowledge.client import InsightProClient  # noqa: E402
from insightpro_core.validation.validator import _match_previous_work  # noqa: E402


def _build_300_entry_kb(kb_dir):
    kb_uid = make_kb_uid('recsys')
    manifest = _empty_manifest(
        kb_id='recsys',
        kb_uid=kb_uid,
        domain_id='recsys',
        domain_name='Recommender Systems',
        description='Sequential, graph, contrastive, and unbiased recommendation.',
    )
    domains = manifest['domains']
    papers = [
        {
            'paper_id': LOCAL_PAPER_ID_BASE + 1,
            'source_sha256': 'a' * 64,
            'text_sha256': 'b' * 64,
            'title': 'LightGCN: Simplifying and Powering Graph Convolution Network for Recommendation',
            'abstract': 'We introduce LightGCN using Linear Neighborhood Aggregation for Collaborative Filtering (CF).',
            'year': 2020,
            'venue': 'SIGIR',
            'arxiv': '2002.02126',
            'arxiv_version': 4,
            'doi': '10.1145/3397271.3401063',
            'source_format': 'tex+pdf',
            'reading_basis': 'tex_source',
            'external_url': 'https://arxiv.org/abs/2002.02126',
            'source_card_available': True,
            'domains': ['recsys'],
            'sections': [{'heading': 'Method', 'role': 'method', 'text': 'Drop nonlinearities in GCN.'}],
            'full_text': 'LightGCN full text describing bipartite user-item smoothing in Recommender Systems.',
            'char_count': 75,
            'card': {'thesis': 'Remove feature transform and nonlinearity in GCN.'},
        },
        {
            'paper_id': LOCAL_PAPER_ID_BASE + 2,
            'source_sha256': 'c' * 64,
            'text_sha256': 'd' * 64,
            'title': 'BERT4Rec and SASRec for 序列推荐与曝光偏差去偏 (C++ engine foo:bar)',
            'abstract': 'Inverse Propensity Scoring (IPS) mitigates exposure bias in 序列推荐 and CTR ranking.',
            'year': 2019,
            'venue': 'CIKM',
            'arxiv': '1904.06690',
            'arxiv_version': 2,
            'doi': None,
            'source_format': 'pdf',
            'reading_basis': 'pdf_fulltext',
            'external_url': 'https://arxiv.org/abs/1904.06690',
            'source_card_available': True,
            'domains': ['recsys'],
            'sections': [{'heading': 'Method', 'role': 'method', 'text': 'IPS weighting and bidirectional self-attention.'}],
            'full_text': 'BERT4Rec and SASRec use Transformer self-attention and IPS debiasing for 序列推荐.',
            'char_count': 83,
            'card': {'thesis': 'Bidirectional cloze self-attention for sequence modeling.'},
        },
    ]

    entries = []
    vectors = {}
    special_specs = [
        (
            'recsys-I0001',
            'insight',
            'LightGCN removes feature transformation matrices in collaborative filtering graph convolution.',
            'Linear neighborhood propagation avoids over-smoothing variance on sparse user-item bipartite graphs.',
            'LightGCN',
            LOCAL_PAPER_ID_BASE + 1,
            [1.0, 0.0, 0.0, 0.0],
        ),
        (
            'recsys-I0002',
            'insight',
            '序列推荐中双向自注意力 (BERT4Rec) 与单向自注意力 (SASRec) 结合对比学习提升长尾召回。',
            '利用 Inverse Propensity Scoring (IPS) 与曝光去偏消除流行度偏差。',
            'BERT4Rec / SASRec',
            LOCAL_PAPER_ID_BASE + 2,
            [0.0, 1.0, 0.0, 0.0],
        ),
        (
            'recsys-P0001',
            'problem',
            '曝光偏差与流行度偏差导致序列推荐在冷启动场景下长尾召回急剧下降。',
            'IPS 高方差与 C++ 线上检索特征 foo:bar 漂移放大尾部误差。',
            'Inverse Propensity Scoring (IPS)',
            LOCAL_PAPER_ID_BASE + 2,
            [0.0, 0.0, 1.0, 0.0],
        ),
        (
            'recsys-I0003',
            'insight',
            'Semantic ID generative retrieval quantizes item embeddings via RQ-VAE for autoregressive recommendation.',
            'Coarse-to-fine residual quantization aligns generative decoding with candidate scoring.',
            'TIGER RQ-VAE',
            LOCAL_PAPER_ID_BASE + 1,
            [0.0, 0.0, 0.0, 1.0],
        ),
    ]
    for eid, kind, stmt, mech, tname, pid, vec in special_specs:
        entries.append(
            {
                'id': eid,
                'kind': kind,
                'unit': 'recsys',
                'unit_name': 'Recommender Systems',
                'tier': 'domain',
                'statement': stmt,
                'mechanism': mech,
                'scope': 'RecSys benchmarks',
                'techniques': [{'name': tname, 'papers': [pid]}],
                'supporting_papers': [pid],
                'paper_count': 1,
                'first_seen': {'paper': pid, 'year': 2020},
                'members': [{'id': f'm{pid}', 'statement': stmt, 'mechanism': mech, 'supporting_papers': [pid]}],
                'conditional_pairs': [],
                'status': 'local',
            }
        )
        vectors[('entry', eid)] = vec

    # Pad up to 300 entries to benchmark retrieval latency and multi-page cursor pagination
    idx_ins = 4
    idx_prob = 2
    for i in range(296):
        is_ins = (i % 2 == 0)
        kind = 'insight' if is_ins else 'problem'
        if is_ins:
            eid = f'recsys-I{idx_ins:04d}'
            idx_ins += 1
        else:
            eid = f'recsys-P{idx_prob:04d}'
            idx_prob += 1
        pid = LOCAL_PAPER_ID_BASE + (1 if i % 2 == 0 else 2)
        entries.append(
            {
                'id': eid,
                'kind': kind,
                'unit': 'recsys',
                'unit_name': 'Recommender Systems',
                'tier': 'tail',
                'statement': f'Synthetic RecSys {kind} #{i} optimizing embedding calibration bucket {i % 17}.',
                'mechanism': f'Adaptive margin regularization #{i} stabilizes gradient norm under sparse interactions.',
                'scope': 'Synthetic RecSys corpus',
                'techniques': [{'name': f'RegTech{i % 13}', 'papers': [pid]}],
                'supporting_papers': [pid],
                'paper_count': 1,
                'first_seen': {'paper': pid, 'year': 2020},
                'members': [{'id': f'm{pid}_{i}', 'statement': f'Synthetic {i}', 'supporting_papers': [pid]}],
                'conditional_pairs': [],
                'status': 'local',
            }
        )
        vectors[('entry', eid)] = [0.1, 0.1, 0.1, 0.1]

    manifest['embedding_model'] = 'mock-4d'
    manifest['embedding_dim'] = 4
    compile_kb_sqlite(kb_dir, manifest=manifest, domains=domains, papers=papers, entries=entries, vectors=vectors)
    return LocalKBStore(kb_dir), manifest


class _FakeRemoteState:
    def __init__(self):
        self.fail_mode = False


def _make_remote_handler(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code, obj):
            raw = json.dumps(obj).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if state.fail_mode:
                self._send(503, {'ok': False, 'error': 'upstream down'})
                return
            parts = urlsplit(self.path)
            path = parts.path.rstrip('/')
            qs = parse_qs(parts.query)
            if path == '/api/v1/stats':
                self._send(200, {'ok': True, 'data': {'entries': 2, 'by_kind': {'insight': 1, 'problem': 1}, 'units': 1, 'domains': 1, 'papers': 1, 'source_cards': 1}})
                return
            if path == '/api/v1/domains':
                self._send(200, {'ok': True, 'data': [{'id': 'reinforcement-learning', 'name': 'Reinforcement Learning'}], 'page': {'has_more': False}})
                return
            if path == '/api/v1/domains/search':
                self._send(200, {'ok': True, 'data': [{'id': 'reinforcement-learning', 'name': 'Reinforcement Learning', 'score': 0.8}]})
                return
            if path == '/api/v1/domains/reinforcement-learning':
                self._send(200, {'ok': True, 'data': {'id': 'reinforcement-learning', 'name': 'Reinforcement Learning'}})
                return
            if path == '/api/v1/domains/reinforcement-learning/overview':
                self._send(200, {'ok': True, 'data': {'id': 'reinforcement-learning', 'insights': [], 'problems': []}})
                return
            if path == '/api/v1/search/semantic':
                self._send(200, {'ok': True, 'data': [{'id': 'reinforcement-learning-I0001', 'kind': 'insight', 'unit': 'reinforcement-learning', 'statement': 'Remote RL insight on off-policy correction.', 'paper_count': 5, 'score': 0.9}]})
                return
            if path == '/api/v1/search':
                self._send(200, {'ok': True, 'data': [{'id': 'reinforcement-learning-I0001', 'kind': 'insight', 'unit': 'reinforcement-learning', 'statement': 'Remote RL lexical hit.', 'paper_count': 5}]})
                return
            if path == '/api/v1/entries/reinforcement-learning-I0001':
                self._send(200, {'ok': True, 'data': {'id': 'reinforcement-learning-I0001', 'kind': 'insight', 'unit': 'reinforcement-learning', 'statement': 'Remote RL entry.'}})
                return
            if path == '/api/v1/papers/42':
                self._send(200, {'ok': True, 'data': {'paper_id': 42, 'title': 'Remote Paper 42', 'arxiv': '2101.00042', 'source_card_available': True}})
                return
            self._send(404, {'ok': False, 'error': 'not found'})

        def do_POST(self):
            if state.fail_mode:
                self._send(503, {'ok': False, 'error': 'upstream down'})
                return
            if urlsplit(self.path).path.rstrip('/') == '/api/v1/papers/batch':
                length = int(self.headers.get('Content-Length') or '0')
                body = json.loads(self.rfile.read(length).decode('utf-8'))
                pids = body.get('ids') or []
                papers = [{'paper_id': int(p), 'title': f'Remote Paper {p}'} for p in pids if int(p) == 42]
                missing = [int(p) for p in pids if int(p) != 42]
                self._send(200, {'ok': True, 'data': {'papers': papers, 'missing_ids': missing}})
                return
            self._send(404, {'ok': False})

    return Handler


class KBRetrievalAndFederationTests(unittest.TestCase):
    def test_multilingual_cjk_camelcase_acronyms_fts_escape_vectors_pagination_and_speed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, _ = _build_300_entry_kb(Path(tmp) / 'kb300')

            # CamelCase & acronym retrieval
            lgcn = store.lexical_search('LightGCN', domain='recsys')['data']
            self.assertEqual(lgcn[0]['id'], 'recsys-I0001')

            bert_sem = store.semantic_search('BERT4Rec SASRec', domain='recsys')['data']
            self.assertEqual(bert_sem[0]['id'], 'recsys-I0002')

            # CJK 2-char and 4-char retrieval
            cjk2 = store.semantic_search('推荐', domain='recsys')['data']
            self.assertTrue(any(r['id'] in ('recsys-I0002', 'recsys-P0001') for r in cjk2[:5]))
            debias = store.lexical_search('去偏', domain='recsys')['data']
            self.assertTrue(any(r['id'] in ('recsys-I0002', 'recsys-P0001') for r in debias))
            seq4 = store.semantic_search('序列推荐', domain='recsys')['data']
            self.assertTrue(seq4[0]['id'] in ('recsys-I0002', 'recsys-P0001'))

            # Acronym expansion (`IPS` -> `Inverse Propensity Scoring`)
            ips_hits = store.semantic_search('IPS exposure bias', domain='recsys')['data']
            self.assertTrue(any(r['id'] in ('recsys-I0002', 'recsys-P0001') for r in ips_hits[:3]))

            # FTS5 special chars never raise OperationalError; field-filtered AND order invariant holds
            self.assertTrue(isinstance(sanitize_fts_query('C++ "unclosed foo:bar NEAR/3'), str))
            cpp_res = store.lexical_search('C++ foo:bar "unclosed', domain='recsys')
            self.assertTrue(cpp_res['ok'])
            t_ab = [e['id'] for e in store.lexical_search('LightGCN Recommendation', fields='title', domain='recsys')['data']]
            t_ba = [e['id'] for e in store.lexical_search('Recommendation LightGCN', fields='title', domain='recsys')['data']]
            self.assertEqual(t_ab, t_ba)
            self.assertTrue(len(t_ab) > 0)
            s_ab = [e['id'] for e in store.lexical_search('LightGCN Collaborative', fields='statement', domain='recsys')['data']]
            s_ba = [e['id'] for e in store.lexical_search('Collaborative LightGCN', fields='statement', domain='recsys')['data']]
            self.assertEqual(s_ab, s_ba)
            self.assertEqual(s_ab, ['recsys-I0001'])

            # Foreign kb:// authority rejected cleanly even when numeric paper_id matches local paper
            from insightpro_core.kb.store import KBNotFoundError

            with self.assertRaises(KBNotFoundError):
                store.paper(f'kb://other-kb-deadbeef/api/v1/papers/{LOCAL_PAPER_ID_BASE + 1}')

            # Dense float32 vector RRF elevates vector-aligned entry
            vec_res = store.semantic_search(
                'unrelated query',
                domain='recsys',
                query_vec=[0.0, 0.0, 0.0, 1.0],
                limit=5,
            )['data']
            self.assertEqual(vec_res[0]['id'], 'recsys-I0003')

            # Multi-page cursor pagination over 300 entries matches domain_context count cleanly
            dc_rows, dc_manifest = store.domain_context('recsys')
            self.assertTrue(dc_manifest['complete'])
            self.assertEqual(len(dc_rows), 300)
            seen_ids = set()
            for kind in ('insight', 'problem'):
                after = None
                while True:
                    pg = store.domain_entries('recsys', kind, limit=25, after=after)
                    for row in pg['data']:
                        self.assertNotIn(row['id'], seen_ids)
                        seen_ids.add(row['id'])
                    if not pg['page']['has_more']:
                        break
                    after = pg['page']['next_after']
            self.assertEqual(len(seen_ids), 300)

            # Query speed benchmark on 300-entry fixture (< 50 ms per query after warm connection)
            store.semantic_search('LightGCN', domain='recsys')
            times_ms = []
            for q in ('LightGCN graph filtering', '序列推荐 去偏', 'BERT4Rec SASRec', 'IPS propensity'):
                t0 = time.perf_counter()
                store.semantic_search(q, domain='recsys', limit=10)
                times_ms.append((time.perf_counter() - t0) * 1000.0)
            self.assertLess(max(times_ms), 50.0, f'Expected <50ms semantic search, got {times_ms}')

    def test_federated_kb_backend_routing_batch_split_rrf_and_degraded_remote(self):
        state = _FakeRemoteState()
        srv = ThreadingHTTPServer(('127.0.0.1', 0), _make_remote_handler(state))
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                store, _ = _build_300_entry_kb(Path(tmp) / 'fed_kb')
                local_be = LocalKBBackend(store.kb_dir)
                remote_client = InsightProClient(base_url=f'http://127.0.0.1:{port}')
                fed = FederatedKBBackend(local_be, remote_client)

                # Combined stats sum local + remote
                st = fed.stats()['data']
                self.assertEqual(st['entries'], 302)
                self.assertEqual(st['domains'], 2)

                # O(1) domain & entry routing
                self.assertEqual(fed.domain_detail('recsys')['data']['id'], 'recsys')
                self.assertEqual(fed.domain_detail('reinforcement-learning')['data']['id'], 'reinforcement-learning')
                self.assertEqual(fed.entry('recsys-I0001')['data']['id'], 'recsys-I0001')
                self.assertEqual(fed.entry('reinforcement-learning-I0001')['data']['id'], 'reinforcement-learning-I0001')

                # papers_batch splits <10^15 (remote) and >=10^15 (local) while preserving input order
                loc_pid = LOCAL_PAPER_ID_BASE + 1
                bres = fed.papers_batch([42, loc_pid, 999])['data']
                self.assertEqual([p['paper_id'] for p in bres['papers']], [42, loc_pid])
                self.assertEqual(bres['missing_ids'], [999])

                # Cross-domain semantic search fuses local + remote via Weighted RRF
                sem = fed.semantic_search('LightGCN off-policy correction', limit=10)
                ids = [e['id'] for e in sem['data']]
                self.assertIn('recsys-I0001', ids)
                self.assertIn('reinforcement-learning-I0001', ids)

                # Graceful degradation if remote fails
                state.fail_mode = True
                deg_sem = fed.semantic_search('LightGCN', limit=5)
                self.assertIn('remote_warning', deg_sem)
                self.assertTrue(any(e['id'] == 'recsys-I0001' for e in deg_sem['data']))
        finally:
            srv.shutdown()
            srv.server_close()


class TestMultiChunkFulltextValidation(unittest.TestCase):
    def _build_long_text_kb(self, kb_dir, *, body_len=24000):
        kb_uid = make_kb_uid('recsys')
        manifest = _empty_manifest(
            kb_id='recsys',
            kb_uid=kb_uid,
            domain_id='recsys',
            domain_name='Recommender Systems',
            description='Test domain',
        )
        pid = LOCAL_PAPER_ID_BASE + 7
        full_text = ('Sequential recommendation debiasing study. ' * 900)[:body_len]
        text_sha = hashlib.sha256(full_text.encode('utf-8')).hexdigest()
        papers = [
            {
                'paper_id': pid,
                'source_sha256': hashlib.sha256(b'long-study').hexdigest(),
                'text_sha256': text_sha,
                'title': 'Long Sequential Recommendation Study',
                'abstract': 'Full study on debiasing.',
                'year': 2024,
                'venue': 'RecSys',
                'arxiv': None,
                'arxiv_version': None,
                'doi': None,
                'source_format': 'pdf',
                'reading_basis': 'pdf_fulltext',
                'external_url': None,
                'source_card_available': True,
                'domains': ['recsys'],
                'sections': [{'heading': 'Method', 'role': 'method', 'text': full_text[:200]}],
                'full_text': full_text,
                'char_count': len(full_text),
                'card': {'thesis': 'Debiasing sequential slates.'},
            }
        ]
        entries = [
            {
                'id': 'recsys-P0001',
                'kind': 'problem',
                'unit': 'recsys',
                'unit_name': 'Recommender Systems',
                'tier': 'tail',
                'statement': 'Exposure bias in sequential recommendation.',
                'mechanism': 'Click skew compounds over time.',
                'scope': 'Sequential recommenders',
                'techniques': [{'name': 'SASRec', 'papers': [pid]}],
                'supporting_papers': [pid],
                'paper_count': 1,
                'first_seen': {'paper': pid, 'year': 2024},
                'members': [
                    {
                        'id': f'm{pid}',
                        'statement': 'Exposure bias in sequential recommendation.',
                        'mechanism': 'Click skew compounds over time.',
                        'supporting_papers': [pid],
                    }
                ],
                'conditional_pairs': [],
                'status': 'local',
            }
        ]
        compile_kb_sqlite(kb_dir, manifest=manifest, domains=manifest['domains'], entries=entries, papers=papers)
        return LocalKBStore(kb_dir), pid, full_text

    def test_kb_fetch_multi_chunk_explicit_evidence_id_fulltext_and_gap_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store, pid, full_text = self._build_long_text_kb(tmp_path / 'kb')
            task_dir, _ = TaskStore(tasks_root=tmp_path / 'tasks').init_task(
                question='How to mitigate bias?',
                kb_path=str(store.kb_dir),
                kb_origin=store.origin_uri,
            )
            ledger = EvidenceLedger(task_dir, actor='main')
            backend = LocalKBBackend(store.kb_dir, ledger=ledger)
            backend.papers_batch([pid])

            c1 = backend.fetch_paper_text(pid, start=0, chars=12000)
            ev_id_1 = c1['_evidence']['evidence_id']
            work = {
                'title': 'Long Sequential Recommendation Study',
                'url': f'{store.origin_uri}/api/v1/papers/{pid}/text',
                'paper_id': pid,
                'evidence_id': ev_id_1,
                'read_depth': 'fulltext',
                'source_location': '0..24000',
                'overlap': 'Sequential study',
                'difference': 'Different estimator',
            }

            # Incomplete coverage (only [0, 12000] out of 24000) must reject read_depth='fulltext'.
            ev_incomplete = extract_verified_evidence(task_dir)
            lvl, _, reason, _, _ = _match_previous_work(
                work, ev_incomplete, allowed_origins=[store.origin_uri]
            )
            self.assertEqual(lvl, 'inconsistent_ev')
            self.assertIn('truncated', reason)

            # Adding contiguous second chunk [12000, 24000] makes explicit chunk-1 evidence_id pass as fulltext.
            backend.fetch_paper_text(pid, start=12000, chars=12000)
            ev_complete = extract_verified_evidence(task_dir)
            lvl2, ref2, reason2, _, tier2 = _match_previous_work(
                work, ev_complete, allowed_origins=[store.origin_uri]
            )
            self.assertEqual(lvl2, 'captured', msg=reason2)
            self.assertEqual(ref2, ev_id_1)
            self.assertEqual(tier2, 'fetched')
            self.assertEqual(len(ev_complete['kb_fetched_by_pid'].get(str(pid), [])), 2)

            # Cross-source guard: local kb:// chunks sharing source_text_sha256 must NOT back an HTTP URL.
            http_url = 'https://example.org/long-paper.html'
            chunk1_text = full_text[:12000]
            web_rec1 = ledger.register_evidence(
                source_type='paper',
                title='Long Paper HTML',
                url=http_url,
                content={
                    'url': http_url,
                    'final_url': http_url,
                    'source_format': 'html_text',
                    'source_text_sha256': hashlib.sha256(full_text.encode('utf-8')).hexdigest(),
                    'returned_text_sha256': hashlib.sha256(chunk1_text.encode('utf-8')).hexdigest(),
                    'start_char': 0,
                    'end_char': 12000,
                    'total_chars': len(full_text),
                    'truncated': True,
                    'excerpt_text': chunk1_text,
                },
                verification_level='captured',
                outcome='ok',
                metadata={'final_url': http_url},
            )
            web_work = {
                'title': 'Long Paper HTML',
                'url': http_url,
                'evidence_id': web_rec1['evidence_id'],
                'read_depth': 'fulltext',
                'source_location': '0..24000',
                'overlap': 'HTML copy',
                'difference': 'Same',
            }
            ev_cross = extract_verified_evidence(task_dir)
            w_lvl, _, w_reason, _, _ = _match_previous_work(
                web_work, ev_cross, allowed_origins=[store.origin_uri]
            )
            self.assertEqual(w_lvl, 'inconsistent_ev')
            self.assertIn('truncated', w_reason)

            # Adding contiguous HTTP chunk 2 makes HTTP multi-chunk fulltext pass.
            chunk2_text = full_text[12000:]
            ledger.register_evidence(
                source_type='paper',
                title='Long Paper HTML',
                url=http_url,
                content={
                    'url': http_url,
                    'final_url': http_url,
                    'source_format': 'html_text',
                    'source_text_sha256': hashlib.sha256(full_text.encode('utf-8')).hexdigest(),
                    'returned_text_sha256': hashlib.sha256(chunk2_text.encode('utf-8')).hexdigest(),
                    'start_char': 12000,
                    'end_char': len(full_text),
                    'total_chars': len(full_text),
                    'truncated': True,
                    'excerpt_text': chunk2_text,
                },
                verification_level='captured',
                outcome='ok',
                metadata={'final_url': http_url},
            )
            ev_web_ok = extract_verified_evidence(task_dir)
            w_lvl2, _, w_reason2, _, w_tier2 = _match_previous_work(
                web_work, ev_web_ok, allowed_origins=[store.origin_uri]
            )
            self.assertEqual(w_lvl2, 'captured', msg=w_reason2)
            self.assertEqual(w_tier2, 'fetched')


if __name__ == '__main__':
    unittest.main()
