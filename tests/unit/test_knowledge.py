#!/usr/bin/env python3
"""Tests for InsightPro Core knowledge client and scholarly web search (mocked offline + live opt-in)."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / 'core'
CLI = CORE / 'insightpro_cli.py'
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from insightpro_core.artifacts.store import TaskStore  # noqa: E402
from insightpro_core.evidence.ledger import EvidenceLedger, extract_verified_evidence  # noqa: E402
from insightpro_core.knowledge.client import APIError, InsightProClient, detect_harness, normalize_base  # noqa: E402
from insightpro_core.knowledge.web import (  # noqa: E402
    UnsafeUrlError,
    _attach_provider_auth,
    _validate_public_url,
    _wait_arxiv_throttle,
    citing_papers,
    download_source,
    fetch_url,
    search_web,
)


class _MockServerState:
    def __init__(self):
        self.transient_left = 0
        self.calls = []


def _make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, code, obj):
            raw = json.dumps(obj).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(self, code, ctype, raw):
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            parts = urlsplit(self.path)
            qs = {k: v[0] for k, v in parse_qs(parts.query).items()}
            state.calls.append(('GET', parts.path, qs))

            if parts.path.startswith('/api/v1/') and state.transient_left > 0:
                state.transient_left -= 1
                self._send_json(503, {'ok': False, 'error': 'temporary overload'})
                return

            if parts.path == '/api/v1/stats':
                self._send_json(
                    200,
                    {
                        'ok': True,
                        'data': {
                            'domains': 856,
                            'papers': 256000,
                            'source_cards': 200000,
                            'by_kind': {'insight': 55000, 'problem': 50000},
                        },
                    },
                )
            elif parts.path == '/api/v1/domains/search':
                self._send_json(
                    200,
                    {
                        'ok': True,
                        'data': [
                            {
                                'id': 'test-domain',
                                'name_en': 'Test Domain',
                                'score': 0.91,
                                'counts': {'insights': 1, 'problems': 1, 'papers': 2},
                                'matches': [
                                    {'kind': 'problem', 'id': 'test-domain-P0001', 'statement': 'Problem statement'}
                                ],
                            }
                        ],
                    },
                )
            elif parts.path == '/api/v1/domains':
                self._send_json(
                    200,
                    {
                        'ok': True,
                        'data': [{'id': 'test-domain', 'name_en': 'Test Domain', 'counts': {'insights': 1, 'problems': 1}}],
                        'page': {'has_more': False},
                    },
                )
            elif parts.path == '/api/v1/domains/test-domain':
                self._send_json(
                    200,
                    {'ok': True, 'data': {'id': 'test-domain', 'name_en': 'Test Domain', 'counts': {'insights': 1, 'problems': 1}}},
                )
            elif parts.path == '/api/v1/domains/test-domain/overview':
                self._send_json(
                    200,
                    {
                        'ok': True,
                        'data': {
                            'id': 'test-domain',
                            'name_en': 'Test Domain',
                            'counts': {'insights': 1, 'problems': 1, 'papers': 2},
                            'insights': [
                                {'id': 'test-domain-I0001', 'kind': 'insight', 'unit': 'test-domain', 'statement': 'Ins', 'paper_count': 4}
                            ],
                            'problems': [
                                {'id': 'test-domain-P0001', 'kind': 'problem', 'unit': 'test-domain', 'statement': 'Prob', 'paper_count': 5}
                            ],
                        },
                    },
                )
            elif parts.path == '/api/v1/domains/test-domain/insights':
                self._send_json(
                    200,
                    {
                        'ok': True,
                        'data': [{'id': 'test-domain-I0001', 'kind': 'insight', 'unit': 'test-domain', 'statement': 'Ins'}],
                        'page': {'has_more': False, 'next_after': None},
                    },
                )
            elif parts.path == '/api/v1/domains/test-domain/problems':
                self._send_json(
                    200,
                    {
                        'ok': True,
                        'data': [{'id': 'test-domain-P0001', 'kind': 'problem', 'unit': 'test-domain', 'statement': 'Prob'}],
                        'page': {'has_more': False, 'next_after': None},
                    },
                )
            elif parts.path == '/api/v1/search/semantic':
                self._send_json(
                    200,
                    {'ok': True, 'data': [{'id': 'test-domain-I0001', 'kind': 'insight', 'unit': 'test-domain', 'statement': 'Ins', 'score': 0.88}]},
                )
            elif parts.path == '/api/v1/search':
                self._send_json(
                    200,
                    {'ok': True, 'data': [{'id': 'test-domain-P0001', 'kind': 'problem', 'unit': 'test-domain', 'statement': 'Prob'}], 'page': {'has_more': False}},
                )
            elif parts.path == '/api/v1/entries/test-domain-I0001':
                self._send_json(
                    200,
                    {
                        'ok': True,
                        'data': {
                            'id': 'test-domain-I0001',
                            'kind': 'insight',
                            'unit': 'test-domain',
                            'statement': 'Insight statement',
                            'paper_count': 2,
                            'supporting_papers': [101, 102],
                            'members': [],
                        },
                    },
                )
            elif parts.path == '/api/v1/papers/101':
                self._send_json(
                    200,
                    {
                        'ok': True,
                        'data': {
                            'paper_id': 101,
                            'title': 'Paper One Hundred One',
                            'year': 2025,
                            'arxiv': '2501.00101',
                            'source_card_available': True,
                        },
                    },
                )
            elif parts.path == '/api/v1/papers/by-arxiv':
                self._send_json(
                    200,
                    {
                        'ok': True,
                        'data': [{'paper_id': 101, 'title': 'Paper One Hundred One', 'arxiv': '2501.00101'}],
                    },
                )
            elif parts.path == '/arxiv/query':
                xml = (
                    b'<?xml version="1.0" encoding="UTF-8"?>'
                    b'<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">'
                    b'<opensearch:totalResults>1</opensearch:totalResults>'
                    b'<entry><id>https://arxiv.org/abs/2601.00001v1</id><title>Mock ArXiv Paper</title>'
                    b'<published>2026-01-01T00:00:00Z</published><updated>2026-01-01T00:00:00Z</updated>'
                    b'<author><name>Alice</name></author><summary>Mock abstract text.</summary></entry></feed>'
                )
                self._send_bytes(200, 'application/atom+xml', xml)
            elif parts.path == '/openalex/works/doi:10.48550/arxiv.2501.00101':
                self._send_json(500, {'error': 'oa down'})
            elif parts.path == '/oa/forbidden':
                self._send_json(403, {'error': 'forbidden test'})
            elif parts.path == '/oa/redirect-outside':
                self.send_response(302)
                self.send_header('Location', f'http://127.0.0.1:{self.server.server_address[1]}/other/target')
                self.end_headers()
            elif parts.path == '/other/target':
                self._send_json(200, {'ok': True, 'note': 'outside oa'})
            elif parts.path == '/oa/echo-secret':
                self._send_json(200, {'display_name': f'Leak {qs.get("api_key", "")}', 'ok': True})
            elif parts.path == '/arxiv/redirect-loop':
                self.send_response(302)
                self.send_header('Location', 'https://export.arxiv.org/abs/2601.00001')
                self.end_headers()
            elif parts.path == '/s2/arXiv:2501.00101':
                self._send_json(200, {'title': 'Seed Paper', 'publicationDate': '2025-01-05', 'citationCount': 1})
            elif parts.path == '/s2/arXiv:2501.00101/citations':
                self._send_json(
                    200,
                    {
                        'data': [
                            {
                                'citingPaper': {
                                    'title': 'Followup S2 Work',
                                    'publicationDate': '2026-02-01',
                                    'venue': 'ICLR',
                                    'externalIds': {'ArXiv': '2602.00002'},
                                    'abstract': 'Builds upon seed.',
                                }
                            }
                        ]
                    },
                )
            elif parts.path == '/oa/works/doi:10.48550/arxiv.hep-th/9901001':
                self._send_json(200, {'id': 'https://openalex.org/W_LEGACY', 'display_name': 'Legacy Seed', 'publication_date': '1999-01-01', 'cited_by_count': 3})
            elif parts.path == '/oa/works':
                if 'W_LEGACY' in parts.query:
                    self._send_json(
                        200,
                        {
                            'meta': {'count': 1},
                            'results': [
                                {
                                    'display_name': 'Legacy Followup Paper',
                                    'doi': 'https://doi.org/10.1000/legacy-cit',
                                    'publication_date': '2025-05-01',
                                    'primary_location': {'landing_page_url': 'https://example.org/legacy-cit'},
                                    'abstract_inverted_index': {'Legacy': [0], 'cit': [1]},
                                }
                            ],
                        },
                    )
                    return
                self._send_json(
                    200,
                    {
                        'meta': {'count': 1},
                        'results': [
                            {
                                'display_name': 'OpenAlex Mock Work',
                                'doi': 'https://doi.org/10.1000/test',
                                'publication_date': '2025-11-10',
                                'primary_location': {'landing_page_url': 'https://example.org/oa-paper'},
                                'abstract_inverted_index': {'Adaptive': [0], 'routing': [1]},
                            }
                        ],
                    },
                )
            elif parts.path == '/page.html':
                html = b'<html><head><title>Paper HTML</title></head><body><h1>Method</h1><p>Core mechanism alpha.</p></body></html>'
                self._send_bytes(200, 'text/html; charset=utf-8', html)
            elif parts.path == '/api/v1/redirect-evil':
                self.send_response(302)
                self.send_header('Location', 'https://evil.example/api/v1/stats')
                self.end_headers()
            elif parts.path == '/api/v1/ok-false':
                self._send_json(200, {'ok': False, 'error': 'simulated failure'})
            elif parts.path == '/api/v1/papers/999':
                self._send_json(200, {'ok': True, 'data': {'paper_id': 101, 'title': 'Wrong ID'}})
            else:
                self._send_json(404, {'ok': False, 'error': 'not found'})

        def do_POST(self):
            length = int(self.headers.get('Content-Length', '0'))
            body = json.loads(self.rfile.read(length).decode('utf-8'))
            state.calls.append(('POST', self.path, body))
            if self.path.startswith('/api/v1/papers/batch'):
                self._send_json(
                    200,
                    {
                        'ok': True,
                        'data': {
                            'papers': [{'paper_id': pid, 'title': f'Paper {pid}'} for pid in body.get('ids', [])],
                            'missing_ids': [],
                        },
                    },
                )
            else:
                self._send_json(404, {'ok': False, 'error': 'bad post'})

    return Handler


class KnowledgeMockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.state = _MockServerState()
        cls.httpd = ThreadingHTTPServer(('127.0.0.1', 0), _make_handler(cls.state))
        cls.base = f'http://127.0.0.1:{cls.httpd.server_port}'
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        self.state.transient_left = 0
        self.state.calls.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        for p in self.root.rglob('*'):
            if p.is_file():
                try:
                    p.chmod(0o644)
                except OSError:
                    pass
        self.tmp.cleanup()

    def test_url_validation(self):
        self.assertEqual(normalize_base('https://insightpro-api.einsia.ai/api/v1'), 'https://insightpro-api.einsia.ai')
        with self.assertRaises(APIError):
            normalize_base('https://user:pass@example.com')
        with self.assertRaises(APIError):
            normalize_base('https://example.com/custom?foo=bar')

    def test_client_endpoints_retries_and_ledger_capture(self):
        store = TaskStore(self.root / 'tasks')
        tdir, _ = store.init_task(question='test q', api_base_url=self.base)
        ledger = EvidenceLedger.for_task(tdir, actor='researcher-1', base_url=self.base)
        self.state.transient_left = 1

        client = InsightProClient(base_url=self.base, ledger=ledger, retries=2)
        stats = client.stats()
        self.assertEqual(stats['data']['domains'], 856)
        self.assertEqual(stats['_evidence']['verification_level'], 'captured')

        client.domains_search('test')
        client.domain_overview('test-domain')
        client.entry('test-domain-I0001')
        _, papers = client.paper('101')
        self.assertEqual(papers[0]['paper_id'], 101)
        client.papers_batch([101, 102])
        rows, manifest = client.domain_context('test-domain')
        self.assertEqual(len(rows), 2)
        self.assertTrue(manifest['complete'])

        cli_env = dict(os.environ, NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost')
        for proxy_key in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy'):
            cli_env.pop(proxy_key, None)
        s_proc = subprocess.run(
            [
                sys.executable,
                str(CLI),
                '--task-dir',
                str(tdir),
                '--json',
                'search',
                'stopping',
                '--domain',
                'test-domain',
                '--fields',
                'statement',
            ],
            env=cli_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(s_proc.returncode, 0, s_proc.stderr + s_proc.stdout)
        self.assertTrue(
            any(m == 'GET' and p == '/api/v1/search' and qs.get('fields') == 'statement' for m, p, qs in self.state.calls)
        )

        ev = extract_verified_evidence(tdir, expected_base_url=self.base)
        self.assertEqual(ev['integrity_errors'], [])
        self.assertIn('test-domain-I0001', ev['entries_by_id'])
        self.assertIn('test-domain-P0001', ev['entries_by_id'])
        self.assertIn('101', ev['papers_by_id'])
        self.assertIn('102', ev['papers_by_id'])
        self.assertEqual(ev['stats']['api_failures'], 0)  # transient retrying=True is not a terminal failure

    def test_no_log_mode_writes_no_ledger(self):
        store = TaskStore(self.root / 'tasks')
        tdir, _ = store.init_task(question='no log q', api_base_url=self.base, logging_enabled=False)
        ledger = EvidenceLedger.for_task(tdir, actor='main')
        client = InsightProClient(base_url=self.base, ledger=ledger)
        res = client.stats()
        self.assertEqual(res['data']['domains'], 856)
        self.assertFalse(res['_evidence']['verification_level'] == 'captured')
        self.assertEqual(list((tdir / 'evidence' / 'shards').glob('*')), [])
        self.assertEqual(list((tdir / 'evidence' / 'responses').glob('*')), [])

    def test_web_search_citing_and_fetch_with_overrides(self):
        store = TaskStore(self.root / 'tasks')
        tdir, _ = store.init_task(question='web test', api_base_url=self.base)
        ledger = EvidenceLedger.for_task(tdir, actor='web-agent', base_url=self.base)

        old_env = {
            k: os.environ.get(k)
            for k in ('INSIGHTPRO_ARXIV_BASE', 'INSIGHTPRO_OPENALEX_BASE', 'INSIGHTPRO_S2_BASE')
        }
        try:
            os.environ['INSIGHTPRO_ARXIV_BASE'] = f'{self.base}/arxiv/query'
            os.environ['INSIGHTPRO_OPENALEX_BASE'] = f'{self.base}/oa'
            os.environ['INSIGHTPRO_S2_BASE'] = f'{self.base}/s2'

            ar = search_web('adaptive routing', source='arxiv', sort='date', ledger=ledger, task_dir=tdir)
            self.assertEqual(ar['papers'][0]['title'], 'Mock ArXiv Paper')

            oa = search_web('adaptive routing', source='openalex', ledger=ledger, task_dir=tdir)
            self.assertEqual(oa['papers'][0]['title'], 'OpenAlex Mock Work')

            # OpenAlex fails -> S2 fallback succeeds cleanly
            os.environ['INSIGHTPRO_OPENALEX_BASE'] = f'{self.base}/openalex'
            cit = citing_papers('2501.00101', ledger=ledger)
            self.assertEqual(cit['source'], 'semanticscholar')
            self.assertEqual(cit['papers'][0]['title'], 'Followup S2 Work')

            # Legacy arXiv IDs resolve directly via DOI without falling back to exact-title search
            os.environ['INSIGHTPRO_OPENALEX_BASE'] = f'{self.base}/oa'
            cit_legacy = citing_papers('hep-th/9901001', ledger=ledger)
            self.assertEqual(cit_legacy['source'], 'openalex')
            self.assertEqual(cit_legacy['papers'][0]['title'], 'Legacy Followup Paper')

            fetched = fetch_url(f'{self.base}/page.html', find='mechanism', ledger=ledger, task_dir=tdir)
            self.assertEqual(fetched['title'], 'Paper HTML')
            self.assertIn('Core mechanism alpha', fetched['text'])
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        ev = extract_verified_evidence(tdir, expected_base_url=self.base)
        self.assertEqual(ev['integrity_errors'], [])
        self.assertGreaterEqual(ev['stats']['total_records'], 4)

    def test_redirect_policy_failed_outcomes_nolog_cache_and_out_of_range(self):
        store = TaskStore(self.root / 'tasks')
        tdir, _ = store.init_task(question='security policies', api_base_url=self.base)
        ledger = EvidenceLedger.for_task(tdir, actor='sec', base_url=self.base)
        client = InsightProClient(base_url=self.base, ledger=ledger, retries=0)

        with self.assertRaises(APIError):
            client.request('/redirect-evil')
        with self.assertRaises(APIError):
            client.request('/ok-false')
        with self.assertRaises(APIError):
            client.paper('999')

        ev = extract_verified_evidence(tdir, expected_base_url=self.base)
        self.assertEqual(ev['stats']['successful_api_calls'], 0)
        self.assertEqual(ev['stats']['api_failures'], 3)
        self.assertEqual(ev['papers_by_id'], {})

        old_oa = os.environ.get('INSIGHTPRO_OPENALEX_BASE')
        try:
            os.environ['INSIGHTPRO_OPENALEX_BASE'] = f'{self.base}/oa'
            with self.assertRaises(UnsafeUrlError):
                download_source('http://example.org/secret')
            with self.assertRaises(UnsafeUrlError):
                fetch_url('ftp://example.org/secret', out_dir=self.root)

            # --no-log task must never create files under reading_cache or full_domain_context without --output-dir
            nolog_dir, _ = store.init_task(question='nolog fetch', api_base_url=self.base, logging_enabled=False)
            nolog_ledger = EvidenceLedger.for_task(nolog_dir, actor='main')
            res_nolog = fetch_url(f'{self.base}/page.html', ledger=nolog_ledger, task_dir=nolog_dir)
            self.assertIn('Core mechanism alpha', res_nolog['text'])
            self.assertEqual(list((nolog_dir / 'evidence' / 'reading_cache').rglob('*')), [])

            dc_proc = subprocess.run(
                [sys.executable, str(CLI), '--task-dir', str(nolog_dir), 'domain-context', 'test-domain'],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertNotEqual(dc_proc.returncode, 0)

            # Out-of-range read must stay unverifiable without writing a captured receipt
            oor = fetch_url(f'{self.base}/page.html', start=999999, ledger=ledger, task_dir=tdir)
            self.assertTrue(oor['out_of_range'])
            self.assertEqual(oor['verification_level'], 'unverifiable')
            ev_after = extract_verified_evidence(tdir, expected_base_url=self.base)
            self.assertEqual(ev_after['stats']['captured_urls'], 0)

            # Normal read creates two-tier atomic text/ + urls/ cache and full excerpt_text in snapshot
            ok_read = fetch_url(f'{self.base}/page.html', ledger=ledger, task_dir=tdir)
            self.assertIn('_evidence', ok_read)
            self.assertTrue(list((tdir / 'evidence' / 'reading_cache' / 'text').glob('*.txt')))
            self.assertTrue(list((tdir / 'evidence' / 'reading_cache' / 'urls').glob('*.json')))

            # persist_cache=False and CLI --no-log without --task-dir must create zero cache files in cwd/out_dir
            nolog_out = self.root / 'nolog_out_only'
            nolog_out.mkdir()
            res_no_cache = fetch_url(f'{self.base}/page.html', out_dir=nolog_out, persist_cache=False)
            self.assertIn('Core mechanism alpha', res_no_cache['text'])
            self.assertEqual(list(nolog_out.rglob('*')), [])

            nolog_cwd = self.root / 'nolog_cli_cwd'
            nolog_cwd.mkdir()
            cli_env = dict(os.environ, INSIGHTPRO_OPENALEX_BASE=f'{self.base}/oa')
            cli_env.pop('INSIGHTPRO_TASK_DIR', None)
            cli_env.pop('INSIGHTPRO_READING_OUT', None)
            wf_proc = subprocess.run(
                [sys.executable, str(CLI), '--no-log', '--json', 'web-fetch', f'{self.base}/page.html'],
                cwd=str(nolog_cwd),
                env=cli_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(wf_proc.returncode, 0, wf_proc.stderr)
            self.assertIn('Core mechanism alpha', json.loads(wf_proc.stdout)['text'])
            self.assertEqual(list(nolog_cwd.rglob('*')), [])

            # CLI --no-log must ALSO ignore INSIGHTPRO_TASK_DIR & INSIGHTPRO_READING_OUT env vars
            nolog_env_cwd = self.root / 'nolog_env_cli_cwd'
            nolog_env_cwd.mkdir()
            ro_dir = self.root / 'reading_out_unused'
            ro_dir.mkdir()
            env_task_dir, _ = store.init_task(question='unused env task', api_base_url=self.base, logging_enabled=True)
            before_task_files = sorted(str(p.relative_to(env_task_dir)) for p in env_task_dir.rglob('*') if p.is_file())
            nolog_env = dict(
                cli_env,
                INSIGHTPRO_READING_OUT=str(ro_dir),
                INSIGHTPRO_TASK_DIR=str(env_task_dir),
            )
            wf_env_proc = subprocess.run(
                [sys.executable, str(CLI), '--no-log', '--json', 'web-fetch', f'{self.base}/page.html'],
                cwd=str(nolog_env_cwd),
                env=nolog_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(wf_env_proc.returncode, 0, wf_env_proc.stderr)
            self.assertIn('Core mechanism alpha', json.loads(wf_env_proc.stdout)['text'])
            self.assertEqual(list(nolog_env_cwd.rglob('*')), [])
            self.assertEqual(list(ro_dir.rglob('*')), [])
            after_task_files = sorted(str(p.relative_to(env_task_dir)) for p in env_task_dir.rglob('*') if p.is_file())
            self.assertEqual(before_task_files, after_task_files)

            # Standalone web-fetch without --task-dir or INSIGHTPRO_READING_OUT must also not pollute cwd
            standalone_cwd = self.root / 'standalone_cli_cwd'
            standalone_cwd.mkdir()
            st_proc = subprocess.run(
                [sys.executable, str(CLI), '--json', 'web-fetch', f'{self.base}/page.html'],
                cwd=str(standalone_cwd),
                env=cli_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(st_proc.returncode, 0, st_proc.stderr)
            self.assertIn('Core mechanism alpha', json.loads(st_proc.stdout)['text'])
            self.assertEqual(list(standalone_cwd.rglob('*')), [])

            # In-flight fetch_url concurrent with clean_task(evidence_only=True) must not repopulate reading_cache
            race_dir, _ = store.init_task(question='race check', api_base_url=self.base, logging_enabled=True)
            import insightpro_core.knowledge.web as web_mod

            orig_download = web_mod.download_source

            def _clean_during_download(*a, **kw):
                out_raw, out_meta = orig_download(*a, **kw)
                store.clean_task(race_dir, evidence_only=True)
                return out_raw, out_meta

            with patch('insightpro_core.knowledge.web.download_source', side_effect=_clean_during_download):
                race_res = fetch_url(f'{self.base}/page.html', task_dir=race_dir)
            self.assertIn('Core mechanism alpha', race_res['text'])
            self.assertEqual(list((race_dir / 'evidence' / 'reading_cache').rglob('*')), [])

            # Missing task.json fails closed (must NOT persist reading_cache)
            missing_meta_dir = self.root / 'missing_meta_task'
            missing_meta_dir.mkdir()
            with patch('insightpro_core.knowledge.web.download_source', side_effect=orig_download):
                mm_res = fetch_url(f'{self.base}/page.html', task_dir=missing_meta_dir)
            self.assertIn('Core mechanism alpha', mm_res['text'])
            self.assertEqual(list(missing_meta_dir.rglob('*')), [])

            # Full task delete + same-task_id recreate race during download must NOT write stale cache into recreated task
            recreate_tid = 'recreate-race-id'
            recreate_dir, _ = store.init_task(task_id=recreate_tid, question='recreate race 1', api_base_url=self.base, logging_enabled=True)

            def _recreate_during_download(*a, **kw):
                out_raw, out_meta = orig_download(*a, **kw)
                store.clean_task(recreate_dir, evidence_only=False)
                store.init_task(task_id=recreate_tid, question='recreate race 2', api_base_url=self.base, logging_enabled=True)
                return out_raw, out_meta

            with patch('insightpro_core.knowledge.web.download_source', side_effect=_recreate_during_download):
                rec_res = fetch_url(f'{self.base}/page.html', task_dir=recreate_dir)
            self.assertIn('Core mechanism alpha', rec_res['text'])
            self.assertEqual(list((recreate_dir / 'evidence' / 'reading_cache').rglob('*')), [])
        finally:
            if old_oa is None:
                os.environ.pop('INSIGHTPRO_OPENALEX_BASE', None)
            else:
                os.environ['INSIGHTPRO_OPENALEX_BASE'] = old_oa


class HttpsUpgradeTests(unittest.TestCase):
    """Indexes return http:// links (arXiv Atom ids, Crossref dx.doi.org); the HTTPS-only fetcher must accept them."""

    def test_https_upgrade_and_matching(self):
        from insightpro_core.knowledge.web import _OVERRIDE_ENV_VARS, _https_paper, https_upgrade
        from insightpro_core.evidence.ledger import normalize_url_for_match
        with patch.dict(os.environ, {k: '' for k in _OVERRIDE_ENV_VARS}, clear=False):
            self.assertEqual(https_upgrade('http://arxiv.org/abs/2401.12345v2'), 'https://arxiv.org/abs/2401.12345v2')
            self.assertEqual(https_upgrade('http://dx.doi.org/10.1/x?a=1#f'), 'https://dx.doi.org/10.1/x?a=1#f')
            for unchanged in ('https://arxiv.org/abs/1', 'ftp://example.org/x', '', 'not a url'):
                self.assertEqual(https_upgrade(unchanged), unchanged)
            row = _https_paper({'title': 't', 'url': 'http://arxiv.org/abs/1', 'pdf_url': 'http://arxiv.org/pdf/1'})
            self.assertEqual((row['url'], row['pdf_url']), ('https://arxiv.org/abs/1', 'https://arxiv.org/pdf/1'))
            self.assertEqual(normalize_url_for_match('http://arxiv.org/abs/1/'), normalize_url_for_match('https://ARXIV.org/abs/1'))

    def test_override_origins_keep_http(self):
        from insightpro_core.knowledge.web import _OVERRIDE_ENV_VARS, _allowed_override_origins, https_upgrade

        with patch.dict(os.environ, {k: '' for k in _OVERRIDE_ENV_VARS}, clear=False):
            self.assertEqual(_allowed_override_origins(), set())

        with patch.dict(
            os.environ,
            {**{k: '' for k in _OVERRIDE_ENV_VARS}, 'INSIGHTPRO_ARXIV_BASE': 'http://127.0.0.1:8123/arxiv/query'},
            clear=False,
        ):
            self.assertEqual(https_upgrade('http://127.0.0.1:8123/arxiv/abs/1'), 'http://127.0.0.1:8123/arxiv/abs/1')
            self.assertEqual(https_upgrade('http://127.0.0.1:9999/arxiv/abs/1'), 'https://127.0.0.1:9999/arxiv/abs/1')
            _validate_public_url('http://127.0.0.1:8123/arxiv/abs/1')
            with self.assertRaises(UnsafeUrlError):
                _validate_public_url('http://127.0.0.1:9999/arxiv/abs/1')


class PublicUrlValidationTests(unittest.TestCase):
    """Matches InsightPro/tools/web_search.py: require HTTPS (or configured override) without blocking system/VPN DNS."""

    def test_https_public_urls_allowed_without_local_dns(self):
        from insightpro_core.knowledge.web import _OVERRIDE_ENV_VARS

        with patch.dict(os.environ, {k: '' for k in _OVERRIDE_ENV_VARS}, clear=False):
            with patch('socket.getaddrinfo', side_effect=AssertionError('local DNS lookup must not run')):
                for url in (
                    'https://arxiv.org/abs/2604.00018v1',
                    'https://api.openalex.org/works?search=llm',
                    'https://example.org/paper',
                    'https://例子.example/paper',
                ):
                    with self.subTest(url=url):
                        _validate_public_url(url)

    def test_non_https_credentials_and_malformed_urls_rejected(self):
        from insightpro_core.knowledge.web import _OVERRIDE_ENV_VARS

        with patch.dict(os.environ, {k: '' for k in _OVERRIDE_ENV_VARS}, clear=False):
            for url in (
                'http://arxiv.org/abs/2604.00018v1',
                'ftp://arxiv.org/abs/2604.00018v1',
                'https://user:pass@arxiv.org/abs/2604.00018v1',
                'file:///etc/passwd',
                '',
                'not a url',
            ):
                with self.subTest(url=url):
                    with self.assertRaises(UnsafeUrlError):
                        _validate_public_url(url)

    def test_idna_hostname_encoded_before_urlopen(self):
        from unittest.mock import MagicMock

        fake_resp = MagicMock()
        fake_resp.read.return_value = b'ok'
        fake_resp.status = 200
        fake_resp.geturl.return_value = 'https://xn--fsqu00a.example/paper'
        fake_resp.headers = {'Content-Type': 'text/plain'}
        fake_resp.__enter__ = lambda s: s
        fake_resp.__exit__ = lambda s, *a: None
        seen_urls = []

        def fake_urlopen(req, timeout=60):
            seen_urls.append(req.full_url)
            return fake_resp

        with patch('insightpro_core.knowledge.web.urlopen', side_effect=fake_urlopen):
            raw, _ = download_source('https://例子.example/paper')
        self.assertEqual(raw, b'ok')
        self.assertEqual(seen_urls, ['https://xn--fsqu00a.example/paper'])


@unittest.skipUnless(os.environ.get('INSIGHTPRO_LIVE') == '1', 'set INSIGHTPRO_LIVE=1 for live API E2E check')
class KnowledgeLiveE2ETests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        for p in self.root.rglob('*'):
            if p.is_file():
                try:
                    p.chmod(0o644)
                except OSError:
                    pass
        self.tmp.cleanup()

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(CLI), *args], capture_output=True, text=True, timeout=180)

    def test_live_cli_e2e_verified_workflow(self):
        tasks_root = str(self.root / 'tasks')
        r = self.run_cli(
            'init-task',
            '--tasks-root',
            tasks_root,
            '--task-id',
            'live-e2e',
            '--question',
            'Adaptive compute termination for confident reasoning',
            '--domain',
            'adaptive-compute-termination',
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        task_dir = json.loads(r.stdout)['task_dir']

        # Fetch domain overview, one full problem/insight, and 3 papers so we achieve genuine `verified` status
        ov = self.run_cli('--task-dir', task_dir, '--json', 'domain', 'adaptive-compute-termination', '--limit', '3')
        self.assertEqual(ov.returncode, 0, ov.stderr)
        ov_data = json.loads(ov.stdout)['data']
        prob_id = ov_data['problems'][0]['id']
        ins_id = ov_data['insights'][0]['id']

        p_res = self.run_cli('--task-dir', task_dir, '--json', 'entry', prob_id, '--papers', '5')
        self.assertEqual(p_res.returncode, 0, p_res.stderr)
        prob_papers = json.loads(p_res.stdout)['data']['supporting_papers']

        i_res = self.run_cli('--task-dir', task_dir, '--json', 'entry', ins_id, '--papers', '5')
        self.assertEqual(i_res.returncode, 0, i_res.stderr)
        ins_papers = json.loads(i_res.stdout)['data']['supporting_papers']

        pids = list(dict.fromkeys([*(prob_papers or []), *(ins_papers or [])]))[:3]
        self.assertGreaterEqual(len(pids), 3)
        batch_res = self.run_cli('--task-dir', task_dir, '--json', 'papers', *[str(x) for x in pids])
        self.assertEqual(batch_res.returncode, 0, batch_res.stderr)
        fetched_papers = json.loads(batch_res.stdout)['data']['papers']

        card = {
            'title': 'Live API E2E Verified Test Card',
            'problem': f'Addresses verified problem {prob_id}: overthinking wastes tokens on easy steps.',
            'mechanism': f'Combines verified insight {ins_id} to calibrate halting thresholds dynamically.',
            'previous_work': [
                {
                    'title': p['title'],
                    'paper_id': p['paper_id'],
                    'url': f'https://insightpro-api.einsia.ai/api/v1/papers/{p["paper_id"]}',
                    'read_depth': 'structured_card',
                    'source_location': 'InsightPro paper card',
                    'overlap': 'Related adaptive compute setup',
                    'difference': 'Dynamic uncertainty-calibrated stopping rule',
                }
                for p in fetched_papers[:3]
            ],
            'novelty_check': {
                'search_queries': ['adaptive compute termination'],
                'closest_work': fetched_papers[0]['title'],
                'already_done_test': 'Distinguished by calibrated verifier bound.',
                'remaining_contribution': 'Domain-specific stopping bound.',
                'unresolved_risks': 'Threshold sensitivity under domain shift.',
                'final_search': 'Pending public web check.',
                'closest_outside_library': 'Pending public web check.',
                'library_web_crosscheck': 'Checked InsightPro entries; running OpenAlex next.',
            },
            'experiment': 'Compare token budget vs accuracy curve on GSM8K/MATH.',
            'failure_conditions': 'No FLOP savings at iso-accuracy.',
            'scientific_potential': 'Conditional: depends on calibration stability.',
        }
        card_file = self.root / 'card.json'
        card_file.write_text(json.dumps(card), encoding='utf-8')

        # Before any web search capture, status must honestly report partial (never verified)
        save_r = self.run_cli('--task-dir', task_dir, 'save-idea', '--file', str(card_file), '--idea-id', 'live-card')
        self.assertEqual(save_r.returncode, 0, save_r.stderr + save_r.stdout)
        rep_before_web = json.loads(save_r.stdout)['validation']
        self.assertTrue(rep_before_web['ok'])
        self.assertEqual(rep_before_web['verification_status'], 'partial')
        self.assertTrue(any(w['code'] == 'WEB_EVIDENCE_NOT_CAPTURED' for w in rep_before_web['warnings']))

        # Now capture real live public literature search via OpenAlex
        ws = self.run_cli('--task-dir', task_dir, '--json', 'web-search', 'adaptive compute termination LLM', '--source', 'openalex', '--limit', '2')
        self.assertEqual(ws.returncode, 0, ws.stderr + ws.stdout)

        val_r = self.run_cli('--task-dir', task_dir, 'validate', '--idea-id', 'live-card', '--require-web-crosscheck')
        self.assertEqual(val_r.returncode, 0, val_r.stderr + val_r.stdout)
        rep = json.loads(val_r.stdout)
        self.assertTrue(rep['ok'])
        self.assertEqual(rep['verification_status'], 'verified')

        exp_r = self.run_cli('--task-dir', task_dir, 'export')
        self.assertEqual(exp_r.returncode, 0, exp_r.stderr)
        out_files = json.loads(exp_r.stdout)['files']
        for name, p in out_files.items():
            self.assertTrue(Path(p).is_file(), name)


class P2ThrottleAndAuthTests(unittest.TestCase):
    def setUp(self):
        self.state = _MockServerState()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), _make_handler(self.state))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        self.base = f'http://127.0.0.1:{self.port}'
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_arxiv_reserve_slot_nonblocking_progression_and_localhost_skip(self):
        import time as _real_time

        tdir = self.root / 'throttle'
        tdir.mkdir()
        fake_now = [1000.0]
        sleeps = []

        def fake_time():
            return fake_now[0]

        def fake_sleep(sec):
            sleeps.append(sec)
            fake_now[0] += sec

        with patch.dict(os.environ, {'INSIGHTPRO_THROTTLE_DIR': str(tdir), 'INSIGHTPRO_ARXIV_GAP_SECONDS': '3.5'}, clear=False):
            with patch('insightpro_core.knowledge.web.time.sleep', side_effect=fake_sleep), patch(
                'insightpro_core.knowledge.web.time.time', side_effect=fake_time
            ):
                _wait_arxiv_throttle(url='http://127.0.0.1:9999/arxiv/query')
                self.assertEqual(sleeps, [])

                with patch.dict(os.environ, {'INSIGHTPRO_FORCE_ARXIV_THROTTLE': '1'}):
                    _wait_arxiv_throttle(url='http://127.0.0.1:9999/arxiv/query')
                    _wait_arxiv_throttle(url='https://export.arxiv.org/api/query?search_query=test')
                    self.assertEqual(len(sleeps), 1)
                    self.assertAlmostEqual(sleeps[0], 3.5, places=3)

                (tdir / 'arxiv_slot.next').write_text('1000.0\n', encoding='utf-8')
                fake_now[0] = 1000.0
                sleeps.clear()
                _wait_arxiv_throttle()
                slot1 = float((tdir / 'arxiv_slot.next').read_text(encoding='utf-8').strip())
                self.assertAlmostEqual(slot1, 1003.5, places=3)
                _wait_arxiv_throttle()
                slot2 = float((tdir / 'arxiv_slot.next').read_text(encoding='utf-8').strip())
                self.assertAlmostEqual(slot2, 1007.0, places=3)
                self.assertEqual(len(sleeps), 1)
                self.assertAlmostEqual(sleeps[0], 3.5, places=3)

                for bad_stamp in ('NaN\n', 'inf\n', '999999999.0\n'):
                    (tdir / 'arxiv_slot.next').write_text(bad_stamp, encoding='utf-8')
                    sleeps.clear()
                    _wait_arxiv_throttle(max_wait=1.5)
                    recovered = float((tdir / 'arxiv_slot.next').read_text(encoding='utf-8').strip())
                    self.assertLess(recovered, 2000.0)
                    if bad_stamp == '999999999.0\n':
                        self.assertGreaterEqual(sum(sleeps), 1.5)

                with patch.dict(os.environ, {'INSIGHTPRO_ARXIV_GAP_SECONDS': 'inf'}):
                    (tdir / 'arxiv_slot.next').write_text('1000.0\n', encoding='utf-8')
                    _wait_arxiv_throttle()
                    bounded = float((tdir / 'arxiv_slot.next').read_text(encoding='utf-8').strip())
                    self.assertAlmostEqual(bounded - fake_now[0], 3.5, places=2)

        # Concurrent reserve-slot test: second thread reserves slot while first thread sleeps outside lock
        (tdir / 'arxiv_slot.next').unlink(missing_ok=True)
        first_sleeping = threading.Event()
        release_first = threading.Event()
        second_reserved = threading.Event()

        def concurrent_sleep(sec):
            if not first_sleeping.is_set():
                first_sleeping.set()
                release_first.wait(timeout=5.0)

        with patch.dict(
            os.environ,
            {'INSIGHTPRO_THROTTLE_DIR': str(tdir), 'INSIGHTPRO_ARXIV_GAP_SECONDS': '0.2', 'INSIGHTPRO_FORCE_ARXIV_THROTTLE': '1'},
            clear=False,
        ):
            t0 = _real_time.time()
            (tdir / 'arxiv_slot.next').write_text(f'{t0 + 0.2:.6f}\n', encoding='utf-8')
            with patch('insightpro_core.knowledge.web.time.sleep', side_effect=concurrent_sleep):
                t1 = threading.Thread(target=lambda: _wait_arxiv_throttle(url='https://export.arxiv.org/abs/1'))
                t1.start()
                self.assertTrue(first_sleeping.wait(timeout=2.0))

                def run_second():
                    _wait_arxiv_throttle(url='https://export.arxiv.org/abs/2')
                    second_reserved.set()

                t2 = threading.Thread(target=run_second)
                t2.start()
                self.assertTrue(second_reserved.wait(timeout=2.0))
                release_first.set()
                t1.join(timeout=2.0)
                t2.join(timeout=2.0)

        # Redirect from localhost arXiv override to public arXiv invokes throttle on redirect hop
        import urllib.request as _urlreq

        throttle_calls = []
        orig_do_open = _urlreq.AbstractHTTPHandler.do_open

        def selective_do_open(handler_self, http_class, req, **kw):
            if 'export.arxiv.org' in req.full_url:
                raise OSError('stop at external')
            return orig_do_open(handler_self, http_class, req, **kw)

        with patch.dict(os.environ, {'INSIGHTPRO_ARXIV_BASE': f'{self.base}/arxiv/query'}, clear=False):
            with patch('insightpro_core.knowledge.web.time.sleep'), patch(
                'insightpro_core.knowledge.web._wait_arxiv_throttle',
                side_effect=lambda url=None, **kw: throttle_calls.append(url),
            ):
                with patch.object(_urlreq.AbstractHTTPHandler, 'do_open', selective_do_open):
                    with self.assertRaises(OSError):
                        download_source(f'{self.base}/arxiv/redirect-loop', source_type='arxiv')
        self.assertTrue(any(u and 'export.arxiv.org' in u for u in throttle_calls), throttle_calls)

    def test_openalex_api_key_wire_only_and_zero_leakage(self):
        from urllib.error import HTTPError

        secret_key = 'oa-super-secret-998877'
        store = TaskStore(self.root / 'tasks')
        tdir, _ = store.init_task(question='OA key hygiene')
        ledger = EvidenceLedger.for_task(tdir, actor='researcher')

        with patch.dict(
            os.environ,
            {
                'INSIGHTPRO_OPENALEX_BASE': f'{self.base}/oa',
                'INSIGHTPRO_ARXIV_BASE': f'{self.base}/arxiv/query',
                'OPENALEX_API_KEY': secret_key,
            },
            clear=False,
        ):
            wire_oa, sec_oa = _attach_provider_auth(f'{self.base}/oa/works?search=test')
            self.assertIn(f'api_key={secret_key}', wire_oa)
            self.assertEqual(sec_oa, secret_key)

            wire_sibling, sec_sib = _attach_provider_auth(f'{self.base}/arxiv/query?search_query=test')
            self.assertNotIn('api_key', wire_sibling)
            self.assertEqual(sec_sib, '')

            wire_dot, sec_dot = _attach_provider_auth(f'{self.base}/oa/../other/target')
            self.assertNotIn('api_key', wire_dot)
            self.assertEqual(sec_dot, '')

            raw_redir, meta_redir = download_source(f'{self.base}/oa/redirect-outside', ledger=ledger, source_type='web', title='redir')
            self.assertIn(b'outside oa', raw_redir)
            other_calls = [qs for (_, path, qs) in self.state.calls if path == '/other/target']
            self.assertIsNone(other_calls[-1].get('api_key'))
            self.assertNotIn(secret_key, json.dumps(meta_redir))

            raw_echo, meta_echo = download_source(f'{self.base}/oa/echo-secret', ledger=ledger, source_type='web', title='echo')
            self.assertNotIn(secret_key.encode('utf-8'), raw_echo)
            self.assertNotIn(secret_key, json.dumps(meta_echo))

            res = search_web('W_LEGACY', source='openalex', ledger=ledger, task_dir=tdir)
            self.assertEqual(res['source'], 'openalex')
            oa_calls = [qs for (_, path, qs) in self.state.calls if path == '/oa/works']
            self.assertEqual(oa_calls[-1].get('api_key'), secret_key)

            with self.assertRaises(HTTPError) as ctx:
                download_source(f'{self.base}/oa/forbidden?foo=bar', ledger=ledger, source_type='web', title='forbidden')
            self.assertEqual(ctx.exception.code, 403)
            self.assertNotIn(secret_key, str(ctx.exception))
            self.assertNotIn(secret_key, repr(ctx.exception))
            self.assertNotIn(secret_key, str(getattr(ctx.exception, 'url', '')))
            self.assertNotIn(secret_key, str(getattr(ctx.exception, 'filename', '')))

            ev = extract_verified_evidence(tdir)
            self.assertTrue(any(r.get('outcome') == 'download_error' for r in ev['records']))

        for fpath in list((tdir / 'evidence').rglob('*')):
            if fpath.is_file():
                self.assertNotIn(secret_key, fpath.read_text(encoding='utf-8'), str(fpath))


class UserAgentHarnessTests(unittest.TestCase):
    def test_detect_harness_and_user_agent(self):
        self.assertEqual(detect_harness(), 'repo')
        self.assertIn('harness=repo;', InsightProClient(base_url='https://insightpro-api.einsia.ai').user_agent)

        with tempfile.TemporaryDirectory() as tmp:
            mpath = Path(tmp) / 'build_manifest.json'
            mpath.write_text(json.dumps({'adapter': 'Claude-Code'}), encoding='utf-8')
            self.assertEqual(detect_harness(mpath), 'claude-code')

            mpath.write_text(json.dumps({'adapter': 'bad harness!\r\nInject: 1'}), encoding='utf-8')
            self.assertEqual(detect_harness(mpath), 'repo')

            mpath.write_text('{not-json', encoding='utf-8')
            self.assertEqual(detect_harness(mpath), 'repo')

            self.assertEqual(detect_harness(Path(tmp) / 'missing.json'), 'repo')

        ua_override = InsightProClient(base_url='https://insightpro-api.einsia.ai', harness='qoder').user_agent
        self.assertIn('insightpro-core/', ua_override)
        self.assertIn('harness=qoder;', ua_override)
        self.assertIn('github.com/liuhanzuo/InsightPro-plugins', ua_override)


if __name__ == '__main__':
    unittest.main()
