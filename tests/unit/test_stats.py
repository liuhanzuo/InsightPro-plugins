#!/usr/bin/env python3
"""Unit tests for scripts/collect_stats.py and generated README SVG charts."""
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request
import urllib.request
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts' / 'collect_stats.py'

spec = importlib.util.spec_from_file_location('collect_stats', str(SCRIPT))
collect_stats = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collect_stats)


class StatsCollectorTests(unittest.TestCase):
    def test_14d_rollover_preserves_history_and_monotonic_cumulative(self):
        repo_meta = {'created_at': '2026-12-03T04:20:17Z', 'stargazers_count': 5, 'forks_count': 1, 'subscribers_count': 2}
        clones_day1 = {
            'uniques': 51,
            'clones': [
                {'timestamp': '2026-12-01T00:00:00Z', 'count': 0, 'uniques': 0},
                {'timestamp': '2026-12-02T00:00:00Z', 'count': 0, 'uniques': 0},
                {'timestamp': '2026-12-03T00:00:00Z', 'count': 87, 'uniques': 44},
                {'timestamp': '2026-12-04T00:00:00Z', 'count': 20, 'uniques': 10},
            ]
        }
        views_day1 = {
            'uniques': 19,
            'views': [
                {'timestamp': '2026-12-03T00:00:00Z', 'count': 30, 'uniques': 12},
                {'timestamp': '2026-12-04T00:00:00Z', 'count': 10, 'uniques': 8},
            ]
        }
        doc1 = collect_stats.merge_daily_stats(
            None,
            repo_meta=repo_meta,
            clones_payload=clones_day1,
            views_payload=views_day1,
            today_utc='2026-12-04',
            traffic_available=True,
        )
        self.assertEqual(doc1['schema_version'], 2)
        self.assertEqual([r['date'] for r in doc1['daily']], ['2026-12-03', '2026-12-04'])
        self.assertEqual(doc1['totals']['cumulative_total'], 107)
        self.assertEqual(doc1['totals']['github_unique_cloners_14d'], 51)
        self.assertEqual(doc1['totals']['cumulative_daily_unique_cloners'], 54)
        self.assertEqual(doc1['totals']['github_unique_visitors_14d'], 19)
        self.assertEqual(doc1['totals']['cumulative_daily_unique_visitors'], 20)

        # Fallback preserves prior 14d uniques if a subsequent payload omits top-level `uniques`
        clones_day1_refined = {
            'clones': [
                {'timestamp': '2026-12-03T00:00:00Z', 'count': 87, 'uniques': 44},
                {'timestamp': '2026-12-04T00:00:00Z', 'count': 35, 'uniques': 18},
            ]
        }
        doc2 = collect_stats.merge_daily_stats(
            doc1,
            repo_meta=repo_meta,
            clones_payload=clones_day1_refined,
            today_utc='2026-12-04',
            traffic_available=True,
        )
        self.assertEqual(doc2['totals']['cumulative_total'], 122)
        self.assertEqual(doc2['totals']['github_unique_cloners_14d'], 51)
        self.assertEqual(doc2['totals']['github_unique_visitors_14d'], 19)

        clones_day20 = {
            'uniques': 32,
            'clones': [
                {'timestamp': '2026-12-18T00:00:00Z', 'count': 30, 'uniques': 15},
                {'timestamp': '2026-12-19T00:00:00Z', 'count': 40, 'uniques': 22},
            ]
        }
        doc3 = collect_stats.merge_daily_stats(
            doc2,
            repo_meta=repo_meta,
            clones_payload=clones_day20,
            today_utc='2026-12-19',
            traffic_available=True,
        )
        self.assertEqual([r['date'] for r in doc3['daily']], ['2026-12-03', '2026-12-04', '2026-12-18', '2026-12-19'])
        self.assertEqual(doc3['totals']['cumulative_total'], 192)
        self.assertEqual(doc3['totals']['last_7d_total'], 70)
        self.assertEqual(doc3['totals']['github_unique_cloners_14d'], 32)
        cums = [r['cumulative_total'] for r in doc3['daily']]
        self.assertEqual(cums, sorted(cums))

    def test_release_baseline_draft_filter_asset_id_npm_and_badges(self):
        # Draft release must be ignored; initial published release counts as baseline (not fake daily spike)
        releases = [
            {'id': 1, 'tag_name': 'v0.3.0', 'draft': False, 'assets': [{'id': 101, 'name': 'insightpro.zip', 'download_count': 12}, {'id': 102, 'name': 'other.tar.gz', 'download_count': 99}]},
            {'id': 9, 'tag_name': 'v9.9.9-draft', 'draft': True, 'assets': [{'id': 999, 'name': 'insightpro.zip', 'download_count': 777}]},
        ]
        npm = {'downloads': [{'day': '2026-12-05', 'downloads': 18}]}
        clones = {'clones': [{'timestamp': '2026-12-05T00:00:00Z', 'count': 50, 'uniques': 25}]}
        views = {'uniques': 14, 'views': [{'timestamp': '2026-12-05T00:00:00Z', 'count': 22, 'uniques': 14}]}
        doc1 = collect_stats.merge_daily_stats(
            None,
            repo_meta={'created_at': '2026-12-05T00:00:00Z'},
            clones_payload=clones,
            views_payload=views,
            releases_payload=releases,
            npm_payload=npm,
            today_utc='2026-12-05',
            npm_package='dsh-plugin-insightpro',
            traffic_available=True,
        )
        self.assertNotIn('999', doc1['channel_snapshots']['agy_release_assets'])
        self.assertEqual(doc1['totals']['agy_release_downloads'], 12)
        self.assertEqual(doc1['totals']['dsh_npm_downloads'], 18)
        self.assertEqual(doc1['totals']['github_clones'], 50)
        self.assertEqual(doc1['totals']['latest_daily_total'], 68)
        self.assertEqual(doc1['totals']['cumulative_total'], 80)
        self.assertIsNone(doc1['totals']['github_unique_cloners_14d'])

        # Phase 1 badges: absent 14d uniques => falls back to daily sum; api-usage shows unconfigured
        b1 = collect_stats.build_shields_badges(doc1)
        self.assertEqual(set(b1.keys()), {'total.json', 'clones.json', 'unique-cloners.json', 'views.json', 'api-usage.json'})
        self.assertEqual(b1['unique-cloners.json']['label'], 'unique cloners (daily sum)')
        self.assertEqual(b1['unique-cloners.json']['message'], '25')
        self.assertEqual(b1['views.json']['message'], '22')
        self.assertEqual(b1['api-usage.json']['message'], 'unconfigured')
        self.assertEqual(b1['api-usage.json']['color'], '656d76')

        # Next day: asset 101 replaced by new asset 103 with +5 observed downloads + 14d uniques + usage feed
        releases2 = [
            {'id': 2, 'tag_name': 'v0.3.1', 'draft': False, 'assets': [{'id': 103, 'name': 'insightpro.zip', 'download_count': 5}]}
        ]
        clones2 = {'uniques': 23, 'clones': [{'timestamp': '2026-12-05T00:00:00Z', 'count': 50, 'uniques': 25}]}
        usage2 = {
            'ok': True,
            'data': {
                'source': 'insightpro-api.einsia.ai',
                'daily': [
                    {'date': '2026-12-05', 'api_calls': 120, 'active_clients': 15, 'by_harness': {'AGY': 70, 'Qoder': 50}},
                    {'date': '2026-12-06', 'api_calls': 80, 'active_clients': 11, 'by_harness': {'AGY': 50, 'Codex': 30}},
                ],
            },
        }
        doc2 = collect_stats.merge_daily_stats(
            doc1,
            repo_meta={'created_at': '2026-12-05T00:00:00Z'},
            clones_payload=clones2,
            views_payload=views,
            releases_payload=releases2,
            npm_payload=npm,
            usage_payload=usage2,
            usage_feed_healthy=True,
            today_utc='2026-12-06',
            npm_package='dsh-plugin-insightpro',
            traffic_available=True,
        )
        self.assertEqual(doc2['totals']['agy_release_downloads'], 17)
        self.assertEqual(doc2['totals']['latest_daily_total'], 5)
        self.assertEqual(doc2['totals']['cumulative_total'], 85)
        self.assertEqual(doc2['totals']['api_calls'], 200)
        self.assertEqual(doc2['totals']['latest_daily_api_calls'], 80)
        self.assertEqual(doc2['totals']['latest_daily_active_clients'], 11)
        self.assertEqual(doc2['totals']['usage_days_tracked'], 2)
        self.assertEqual(doc2['channel_snapshots']['usage_by_harness'], {'AGY': 120, 'Codex': 30, 'Qoder': 50})
        self.assertTrue(doc2['usage_available'])
        self.assertTrue(doc2['usage_feed_healthy'])

        # Re-merging identical usage payload must be strictly idempotent (no double-counting)
        doc2_repeat = collect_stats.merge_daily_stats(
            doc2,
            repo_meta={'created_at': '2026-12-05T00:00:00Z'},
            clones_payload=clones2,
            views_payload=views,
            usage_payload=usage2,
            usage_feed_healthy=True,
            today_utc='2026-12-06',
            traffic_available=True,
        )
        self.assertEqual(doc2_repeat['totals']['api_calls'], 200)
        self.assertEqual(doc2_repeat['channel_snapshots']['usage_by_harness'], {'AGY': 120, 'Codex': 30, 'Qoder': 50})

        b2 = collect_stats.build_shields_badges(doc2)
        self.assertEqual(b2['total.json']['schemaVersion'], 1)
        self.assertEqual(b2['total.json']['message'], '85')
        self.assertEqual(b2['unique-cloners.json']['label'], 'unique cloners (14d)')
        self.assertEqual(b2['unique-cloners.json']['message'], '23')
        self.assertEqual(b2['api-usage.json']['label'], 'API calls')
        self.assertEqual(b2['api-usage.json']['message'], '200')
        self.assertEqual(b2['api-usage.json']['color'], 'bc4c00')

    def test_v1_release_migration_and_first_release_observation_after_failed_run(self):
        # Case A: v1 checkpoint had prior release cumulative=10 with no agy_release_assets map;
        # observed_total=5 (<10) must clamp delta to 0 (no double-count to 15).
        v1_doc = {
            'schema_version': 1,
            'repo_meta': {'created_at': '2026-12-03'},
            'channel_snapshots': {'agy_release_baseline': 10},
            'daily': [{'date': '2026-12-03', 'github_clones': 5, 'github_unique_cloners': 3, 'github_views': 2, 'github_unique_visitors': 2, 'dsh_npm_downloads': 0, 'agy_release_downloads': 0}],
        }
        migrated = collect_stats.merge_daily_stats(
            v1_doc,
            releases_payload=[{'id': 1, 'tag_name': 'v0.6.0', 'draft': False, 'assets': [{'id': 501, 'name': 'insightpro.zip', 'download_count': 5}]}],
            today_utc='2026-12-06',
            traffic_available=True,
        )
        self.assertEqual(migrated['totals']['agy_release_downloads'], 10)
        self.assertEqual(migrated['totals']['cumulative_total'], 15)

        # Case B: Run 1 failed /releases (releases_payload=None); Run 2 observes releases for the first time
        # and must record 12 as agy_release_baseline rather than a synthetic single-day spike.
        run1 = collect_stats.merge_daily_stats(
            None,
            repo_meta={'created_at': '2026-12-03T00:00:00Z'},
            clones_payload={'uniques': 4, 'clones': [{'timestamp': '2026-12-03T00:00:00Z', 'count': 6, 'uniques': 4}]},
            releases_payload=None,
            today_utc='2026-12-03',
            traffic_available=True,
        )
        run2 = collect_stats.merge_daily_stats(
            run1,
            releases_payload=[{'id': 1, 'tag_name': 'v0.6.0', 'draft': False, 'assets': [{'id': 601, 'name': 'insightpro.zip', 'download_count': 12}]}],
            today_utc='2026-12-04',
            traffic_available=True,
        )
        self.assertEqual(run2['channel_snapshots']['agy_release_baseline'], 12)
        self.assertEqual(run2['totals']['agy_release_downloads'], 12)
        self.assertEqual(run2['totals']['cumulative_total'], 18)
        self.assertEqual(run2['daily'][-1]['agy_release_downloads'], 0)

    def test_explicit_zero_14d_uniques_preserves_14d_label(self):
        doc = collect_stats.merge_daily_stats(
            None,
            repo_meta={'created_at': '2026-12-03T00:00:00Z'},
            clones_payload={'uniques': 0, 'clones': [{'timestamp': '2026-12-03T00:00:00Z', 'count': 10, 'uniques': 6}]},
            views_payload={'uniques': 0, 'views': [{'timestamp': '2026-12-03T00:00:00Z', 'count': 4, 'uniques': 3}]},
            today_utc='2026-12-20',
            traffic_available=True,
        )
        self.assertEqual(doc['totals']['github_unique_cloners_14d'], 0)
        self.assertEqual(doc['totals']['github_unique_visitors_14d'], 0)
        badges = collect_stats.build_shields_badges(doc)
        self.assertEqual(badges['unique-cloners.json']['label'], 'unique cloners (14d)')
        self.assertEqual(badges['unique-cloners.json']['message'], '0')
        svg = collect_stats.render_cumulative_svg(doc, theme='light')
        self.assertIn('repo clones in total', svg)
        self.assertIn('+10 today', svg)
        self.assertNotIn(f" v{doc['version']}", svg)
        self.assertIn('clones ', svg)
        self.assertIn('views ', svg)
        self.assertIn('1 day', svg)
        self.assertIn('source: github traffic', svg)
        self.assertNotIn('u/14d', svg)
        self.assertNotIn('u sum', svg)

    def test_transient_usage_outage_preserves_historical_chart_and_badge(self):
        prior = collect_stats.merge_daily_stats(
            None,
            repo_meta={'created_at': '2026-12-03T00:00:00Z'},
            clones_payload={'uniques': 5, 'clones': [{'timestamp': '2026-12-10T00:00:00Z', 'count': 8, 'uniques': 5}]},
            views_payload={'uniques': 3, 'views': [{'timestamp': '2026-12-10T00:00:00Z', 'count': 4, 'uniques': 3}]},
            usage_payload={'ok': True, 'data': {'source': 'api', 'daily': [{'date': '2026-12-10', 'api_calls': 95, 'active_clients': 12}]}},
            usage_feed_healthy=True,
            today_utc='2026-12-10',
            traffic_available=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            existing = Path(tmp) / 'stats.json'
            existing.write_text(json.dumps(prior), encoding='utf-8')
            out = Path(tmp) / 'out'

            def fake_fetch(repo, token='', traffic_token='', npm_package=None, usage_url=None, usage_token='', include_traffic_details=False, today_utc=None, timeout=20):
                return {
                    'repo': {'ok': True, 'data': {'created_at': '2026-12-03T00:00:00Z'}},
                    'clones': {'ok': True, 'data': {'uniques': 6, 'clones': [{'timestamp': '2026-12-11T00:00:00Z', 'count': 10, 'uniques': 6}]}},
                    'views': {'ok': True, 'data': {'uniques': 4, 'views': [{'timestamp': '2026-12-11T00:00:00Z', 'count': 5, 'uniques': 4}]}},
                    'releases': {'ok': True, 'data': []},
                    'usage': {'ok': False, 'error': 'HTTP 503', 'data': None},
                }

            with patch.object(collect_stats, 'fetch_all_sources', side_effect=fake_fetch):
                rc = collect_stats.main([
                    '--existing', str(existing),
                    '--usage-url', 'https://insightpro-api.einsia.ai/api/v1/usage',
                    '--out-dir', str(out),
                ])
            self.assertEqual(rc, 0)
            after = json.loads((out / 'data' / 'stats.json').read_text(encoding='utf-8'))
            self.assertTrue(after['usage_available'])
            self.assertFalse(after['usage_feed_healthy'])
            self.assertIn('HTTP 503', after['usage_error'])
            self.assertEqual(after['totals']['api_calls'], 95)
            usage_svg = (out / 'charts' / 'usage-light.svg').read_text(encoding='utf-8')
            self.assertNotIn('[unconfigured]', usage_svg)
            self.assertIn('cumulative api calls', usage_svg)
            api_badge = json.loads((out / 'badges' / 'api-usage.json').read_text(encoding='utf-8'))
            self.assertEqual(api_badge['label'], 'API calls')
            self.assertEqual(api_badge['message'], '95')

    def test_usage_boundary_validation_url_redaction_redirects_and_encoding(self):
        # Valid plain JSON payload with malformed rows filtered/coerced
        plain = collect_stats._parse_usage_payload({
            'source': ' custom-backend ',
            'daily': [
                {'day': '2026-12-10', 'api_calls': '42', 'active_clients': 7.9, 'by_harness': {'DSH': '5', '': 99}},
                {'date': '2026-02-31', 'api_calls': 999},
                'not-a-dict',
            ],
            'by_harness': {'AGY': 12, 'bad': 'NaN'},
        })
        self.assertEqual(plain['source'], 'custom-backend')
        self.assertEqual(len(plain['daily']), 1)
        self.assertEqual(plain['daily'][0]['date'], '2026-12-10')
        self.assertEqual(plain['daily'][0]['api_calls'], 42)
        self.assertEqual(plain['daily'][0]['active_clients'], 7)
        self.assertEqual(plain['daily'][0]['by_harness'], {'DSH': 5})
        self.assertEqual(plain['by_harness'], {'AGY': 12, 'bad': 0})

        # Envelope ok:false and missing daily list rejected
        with self.assertRaises(ValueError):
            collect_stats._parse_usage_payload({'ok': False, 'error': 'down'})
        with self.assertRaises(ValueError):
            collect_stats._parse_usage_payload({'ok': True, 'data': {'summary': 1}})
        with self.assertRaises(ValueError):
            collect_stats._parse_usage_payload(['not', 'an', 'object'])

        # URL validation enforces https without credentials, empty userinfo, ports, fragments, or control chars
        self.assertEqual(
            collect_stats._validate_https_url('https://InsightPro-API.einsia.ai/api/v1/usage?window=14d'),
            'https://insightpro-api.einsia.ai/api/v1/usage?window=14d',
        )
        for bad_url in (
            '',
            'http://insightpro-api.einsia.ai/api/v1/usage',
            'https://secret_user:super_secret_pw@insightpro-api.einsia.ai/api/v1/usage',
            'https://@insightpro-api.einsia.ai/api/v1/usage',
            'https://:@insightpro-api.einsia.ai/api/v1/usage',
            'https://:443/api/v1/usage',
            'https://insightpro-api.einsia.ai/api/v1/usage#',
            'https://insightpro-api.einsia.ai/api/v1/usage#frag',
            'https://insightpro-api.einsia.ai/api/v1/usage\nX-Injected: 1',
            'https://insightpro-api.einsia.ai/api/v1/usage with space',
            'not-a-url',
        ):
            with self.assertRaises(collect_stats.InvalidUsageUrlError, msg=bad_url) as ctx:
                collect_stats._validate_https_url(bad_url)
            self.assertNotIn('super_secret_pw', str(ctx.exception))
            self.assertNotIn('secret_user', str(ctx.exception))

        # Redirect handler: block HTTPS->HTTP downgrade, strip Authorization cross-origin, retain same-origin
        handler = collect_stats._SafeRedirectHandler()
        orig_req = Request('https://api.example.com/v1/usage', headers={'Authorization': 'Bearer topsecret'})
        with self.assertRaises(HTTPError):
            handler.redirect_request(orig_req, io.BytesIO(), 302, 'Found', {}, 'http://api.example.com/v1/usage')
        cross_req = handler.redirect_request(orig_req, io.BytesIO(), 302, 'Found', {}, 'https://other.example.net/usage')
        self.assertIsNotNone(cross_req)
        self.assertFalse(any(k.lower() == 'authorization' for k in cross_req.headers))
        self.assertFalse(any(k.lower() == 'authorization' for k in cross_req.unredirected_hdrs))
        same_req = handler.redirect_request(orig_req, io.BytesIO(), 302, 'Found', {}, '/v2/usage')
        self.assertIsNotNone(same_req)
        self.assertEqual(same_req.get_header('Authorization'), 'Bearer topsecret')

        # Non-UTF-8 response body returns ok=False rather than crashing
        class FakeResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'\xff\xfe\x80'

        class FakeOpener:
            def open(self, req, timeout=20):
                return FakeResp()

        with patch.object(collect_stats, 'build_opener', return_value=FakeOpener()):
            bad_enc = collect_stats._http_get_json('https://api.example.com/usage')
        self.assertFalse(bad_enc['ok'])
        self.assertEqual(bad_enc['error'], 'UnicodeDecodeError')

    def test_corrupt_or_missing_required_checkpoint_and_strict_flags(self):
        self.assertEqual(collect_stats._non_neg_int(1e309), 0)
        self.assertEqual(collect_stats._non_neg_int('NaN'), 0)
        self.assertEqual(collect_stats._iso_date('2026-02-31'), '')
        self.assertEqual(collect_stats._nice_max(10 ** 400), 4)

        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / 'stats.json'
            bad.write_text('{not-json', encoding='utf-8')
            self.assertEqual(collect_stats.main(['--existing', str(bad), '--out-dir', str(Path(tmp) / 'out')]), 3)

            missing = Path(tmp) / 'does_not_exist.json'
            self.assertEqual(collect_stats.main(['--existing', str(missing), '--require-existing', '--out-dir', str(Path(tmp) / 'out2')]), 3)

            rc_bad_url = collect_stats.main([
                '--usage-url', 'http://example.com/usage',
                '--out-dir', str(Path(tmp) / 'out_bad_url'),
            ])
            self.assertEqual(rc_bad_url, 4)

            seen_tokens = {}

            def fake_fetch(repo, token='', traffic_token='', npm_package=None, usage_url=None, usage_token='', include_traffic_details=False, today_utc=None, timeout=20):
                seen_tokens['token'] = token
                seen_tokens['traffic_token'] = traffic_token
                seen_tokens['usage_url'] = usage_url
                seen_tokens['usage_token'] = usage_token
                return {
                    'repo': {'ok': True, 'data': {'created_at': '2026-12-03T00:00:00Z'}},
                    'clones': {'ok': True, 'data': {'clones': []}},
                    'views': {'ok': False, 'error': 'HTTP 403', 'data': None},
                    'releases': {'ok': True, 'data': []},
                }

            with patch.dict(os.environ, {'TRAFFIC_PAT': 'pat_real_traffic', 'GITHUB_TOKEN': 'ghs_job_token'}, clear=False):
                with patch.object(collect_stats, 'fetch_all_sources', side_effect=fake_fetch):
                    out = Path(tmp) / 'out_pat'
                    rc_strict = collect_stats.main(['--out-dir', str(out), '--strict-traffic'])
                    rc_lenient = collect_stats.main(['--out-dir', str(out)])
            self.assertEqual(rc_strict, 2)
            self.assertEqual(rc_lenient, 0)
            self.assertEqual(seen_tokens['traffic_token'], 'pat_real_traffic')
            doc_out = json.loads((out / 'data' / 'stats.json').read_text(encoding='utf-8'))
            self.assertFalse(doc_out['traffic_available'])
            self.assertIn('views returned HTTP 403', doc_out['traffic_error'])
            self.assertFalse(doc_out['usage_available'])

            # Custom --token-env must NOT silently fall back to TRAFFIC_PAT
            with patch.dict(os.environ, {'TRAFFIC_PAT': 'should_not_use', 'CUSTOM_PAT': '', 'GITHUB_TOKEN': 'ghs_fallback'}, clear=False):
                with patch.object(collect_stats, 'fetch_all_sources', side_effect=fake_fetch):
                    collect_stats.main(['--token-env', 'CUSTOM_PAT', '--out-dir', str(Path(tmp) / 'out_custom_env')])
            self.assertEqual(seen_tokens['traffic_token'], 'ghs_fallback')

            def fake_fetch_usage_err(repo, token='', traffic_token='', npm_package=None, usage_url=None, usage_token='', include_traffic_details=False, today_utc=None, timeout=20):
                return {
                    'repo': {'ok': True, 'data': {'created_at': '2026-12-03T00:00:00Z'}},
                    'clones': {'ok': True, 'data': {'uniques': 5, 'clones': [{'timestamp': '2026-12-10T00:00:00Z', 'count': 8, 'uniques': 5}]}},
                    'views': {'ok': True, 'data': {'uniques': 3, 'views': [{'timestamp': '2026-12-10T00:00:00Z', 'count': 4, 'uniques': 3}]}},
                    'releases': {'ok': True, 'data': []},
                    'usage': {'ok': False, 'error': 'HTTP 503', 'data': None},
                }

            with patch.object(collect_stats, 'fetch_all_sources', side_effect=fake_fetch_usage_err):
                out_u = Path(tmp) / 'out_usage_err'
                rc_u_strict = collect_stats.main([
                    '--usage-url', 'https://insightpro-api.einsia.ai/api/v1/usage',
                    '--out-dir', str(out_u),
                    '--strict-usage',
                ])
                rc_u_lenient = collect_stats.main([
                    '--usage-url', 'https://insightpro-api.einsia.ai/api/v1/usage',
                    '--out-dir', str(out_u),
                ])
            self.assertEqual(rc_u_strict, 4)
            self.assertEqual(rc_u_lenient, 0)
            u_doc = json.loads((out_u / 'data' / 'stats.json').read_text(encoding='utf-8'))
            self.assertTrue(u_doc['traffic_available'])
            self.assertFalse(u_doc['usage_available'])
            self.assertFalse(u_doc['usage_feed_healthy'])
            self.assertIn('HTTP 503', u_doc['usage_error'])

    def test_svg_rendering_distinct_ticks_bar_geometry_unsorted_and_xml_safety(self):
        ns = {'s': 'http://www.w3.org/2000/svg'}
        small_doc = collect_stats.merge_daily_stats(
            None,
            repo_meta={'created_at': '2026-12-03T00:00:00Z'},
            clones_payload={'uniques': 1, 'clones': [{'timestamp': '2026-12-03T00:00:00Z', 'count': 1, 'uniques': 1}]},
            repo='owner/<bad>\x00&\x07"repo',
            today_utc='2026-12-03',
            traffic_available=True,
            usage_available=False,
        )
        one_day_doc = collect_stats.merge_daily_stats(
            None,
            repo_meta={'created_at': '2026-12-03T00:00:00Z'},
            clones_payload={'uniques': 44, 'clones': [{'timestamp': '2026-12-03T00:00:00Z', 'count': 87, 'uniques': 44}]},
            today_utc='2026-12-03',
            traffic_available=True,
            usage_available=False,
        )
        demo_doc = collect_stats.generate_demo_preview(one_day_doc)
        unsorted_doc = dict(demo_doc)
        unsorted_doc['daily'] = list(reversed(demo_doc['daily']))

        with tempfile.TemporaryDirectory() as tmp:
            for idx, doc in enumerate((small_doc, one_day_doc, demo_doc, unsorted_doc)):
                out = Path(tmp) / f'out_{idx}'
                collect_stats.write_outputs(out, doc)
                self.assertEqual(
                    sorted(p.name for p in (out / 'badges').glob('*.json')),
                    ['api-usage.json', 'clones.json', 'total.json', 'unique-cloners.json', 'views.json'],
                )
                for theme in ('light', 'dark'):
                    dl_svg = (out / 'charts' / f'downloads-{theme}.svg').read_text(encoding='utf-8')
                    usage_svg = (out / 'charts' / f'usage-{theme}.svg').read_text(encoding='utf-8')
                    for svg_text in (dl_svg, usage_svg):
                        self.assertNotIn('NaN', svg_text)
                        self.assertNotIn('<script', svg_text.lower())
                        self.assertNotIn('var(', svg_text)
                        root = ET.fromstring(svg_text)
                        self.assertTrue(root.tag.endswith('svg'))

                    dl_root = ET.fromstring(dl_svg)
                    if idx == 0:
                        self.assertIn('repo clone in total', dl_svg)
                        self.assertNotIn('repo clones in total', dl_svg)
                    else:
                        self.assertIn('repo clones in total', dl_svg)
                    left_ticks = [
                        t.text for t in dl_root.findall('s:text', ns)
                        if float(t.get('x', '0')) == 55.0 and t.get('text-anchor') == 'end'
                    ]
                    self.assertEqual(len(left_ticks), 5)
                    self.assertEqual(len(set(left_ticks)), 5, f'Duplicate left ticks: {left_ticks}')

                    # L-shaped axis spines present
                    lines = dl_root.findall('s:line', ns)
                    self.assertTrue(any(l.get('x1') == '64' and l.get('x2') == '64' and l.get('y1') == '74' and l.get('y2') == '260' for l in lines))
                    self.assertTrue(any(l.get('x1') == '64' and l.get('x2') == '784' and l.get('y1') == '260' and l.get('y2') == '260' for l in lines))

                    # Polyline and circle points strictly inside plot box x in [64..784], y in [74..260]
                    plines = dl_root.findall('s:polyline', ns)
                    self.assertEqual(len(plines), 1)
                    for pair in plines[0].get('points', '').split():
                        px_v, py_v = (float(v) for v in pair.split(','))
                        self.assertGreaterEqual(px_v, 64.0)
                        self.assertLessEqual(px_v, 784.0)
                        self.assertGreaterEqual(py_v, 74.0)
                        self.assertLessEqual(py_v, 260.0)
                    circles = dl_root.findall('s:circle', ns)
                    self.assertTrue(circles)
                    for circ in circles:
                        cx = float(circ.get('cx'))
                        cy = float(circ.get('cy'))
                        self.assertGreaterEqual(cx, 64.0)
                        self.assertLessEqual(cx, 784.0)
                        self.assertGreaterEqual(cy, 74.0)
                        self.assertLessEqual(cy, 260.0)
                        title_el = circ.find('s:title', ns)
                        self.assertIsNotNone(title_el)
                        self.assertIn('cumulative', title_el.text or '')

                    # Multi-day charts render multiple periodic cumulative labels inside plot bounds
                    if idx >= 2:
                        curve_labels = [
                            t for t in dl_root.findall('s:text', ns)
                            if float(t.get('x', '0')) >= 66.0
                            and float(t.get('x', '0')) <= 784.0
                            and 60.0 <= float(t.get('y', '0')) <= 252.0
                        ]
                        self.assertGreaterEqual(len(curve_labels), 3, [t.text for t in curve_labels])

                    if not doc['usage_available']:
                        self.assertIn('[unconfigured]', usage_svg)
                        self.assertIn('USAGE_STATS_URL', usage_svg)
                        self.assertIn('qoder', usage_svg.lower())
                    else:
                        u_root = ET.fromstring(usage_svg)
                        u_left_ticks = [
                            t.text for t in u_root.findall('s:text', ns)
                            if float(t.get('x', '0')) == 55.0 and t.get('text-anchor') == 'end'
                        ]
                        self.assertEqual(len(u_left_ticks), 5)
                        self.assertEqual(len(set(u_left_ticks)), 5)
                        u_lines = u_root.findall('s:line', ns)
                        self.assertTrue(any(l.get('x1') == '64' and l.get('x2') == '64' and l.get('y1') == '74' and l.get('y2') == '260' for l in u_lines))
                        u_plines = u_root.findall('s:polyline', ns)
                        self.assertEqual(len(u_plines), 1)
                        for pair in u_plines[0].get('points', '').split():
                            px_v, py_v = (float(v) for v in pair.split(','))
                            self.assertGreaterEqual(px_v, 64.0)
                            self.assertLessEqual(px_v, 784.0)
                            self.assertGreaterEqual(py_v, 74.0)
                            self.assertLessEqual(py_v, 260.0)
                        u_circles = u_root.findall('s:circle', ns)
                        self.assertTrue(u_circles)
                        for circ in u_circles:
                            cx = float(circ.get('cx'))
                            cy = float(circ.get('cy'))
                            self.assertGreaterEqual(cx, 64.0)
                            self.assertLessEqual(cx, 784.0)
                            self.assertGreaterEqual(cy, 74.0)
                            self.assertLessEqual(cy, 260.0)

    def test_private_real_downloads_isolation_and_path_classification(self):
        cases = {
            '/liuhanzuo/InsightPro-plugins/tree/main/plugins/agy/insightpro': 'agy',
            '/liuhanzuo/InsightPro-plugins/blob/main/.antigravity-plugin/marketplace.json': 'agy',
            '/liuhanzuo/InsightPro-plugins/tree/main/plugins/claude-code/insightpro': 'claude-code',
            '/liuhanzuo/InsightPro-plugins/blob/main/.claude-plugin/marketplace.json': 'claude-code',
            '/liuhanzuo/InsightPro-plugins/tree/main/plugins/codex/insightpro': 'codex',
            '/liuhanzuo/InsightPro-plugins/blob/main/.agents/plugins/marketplace.json': 'codex',
            '/liuhanzuo/InsightPro-plugins/tree/main/plugins/cursor/insightpro': 'cursor',
            '/liuhanzuo/InsightPro-plugins/blob/main/.cursor-plugin/marketplace.json': 'cursor',
            '/liuhanzuo/InsightPro-plugins/tree/main/plugins/cursor-other': 'other',
            '/liuhanzuo/InsightPro-plugins/blob/main/.cursorrules': 'other',
            '/liuhanzuo/InsightPro-plugins/tree/main/plugins/dsh/insightpro': 'dsh',
            '/liuhanzuo/InsightPro-plugins/blob/main/.dsh/plugin-market-index.json': 'dsh',
            '/liuhanzuo/InsightPro-plugins/tree/main/plugins/infinity/insightpro': 'infinity',
            '/liuhanzuo/InsightPro-plugins/tree/main/plugins/infinity-other': 'other',
            '/liuhanzuo/InsightPro-plugins/tree/main/.infinity-cache': 'other',
            '/liuhanzuo/InsightPro-plugins/tree/main/plugins/kimi-code/insightpro': 'kimi-code',
            '/liuhanzuo/InsightPro-plugins/blob/main/.kimi-code/marketplace.json': 'kimi-code',
            '/liuhanzuo/InsightPro-plugins/tree/main/plugins/opencode/insightpro': 'opencode',
            '/liuhanzuo/InsightPro-plugins/tree/main/plugins/pi/insightpro': 'pi',
            '/liuhanzuo/InsightPro-plugins/blob/main/package.json': 'pi',
            '/liuhanzuo/InsightPro-plugins/tree/main/plugins/pi-other': 'other',
            '/liuhanzuo/InsightPro-plugins/tree/main/.pip': 'other',
            '/liuhanzuo/InsightPro-plugins/blob/main/.pi-config.json': 'other',
            '/liuhanzuo/InsightPro-plugins/blob/main/docs/.pictures/a.png': 'docs_or_root',
            '/liuhanzuo/InsightPro-plugins/tree/main/plugins/qoder/insightpro': 'qoder',
            '/liuhanzuo/InsightPro-plugins/blob/main/.qoder-plugin/marketplace.json': 'qoder',
            '/liuhanzuo/InsightPro-plugins/tree/main/plugins/zcode/insightpro': 'zcode',
            '/liuhanzuo/InsightPro-plugins/blob/main/.zcode-plugin/marketplace.json': 'zcode',
            '/liuhanzuo/InsightPro-plugins/blob/main/.agents/plugins.json': 'marketplace_manifests',
            '/liuhanzuo/InsightPro-plugins/blob/main/core/insightpro_core/cli.py': 'core',
            '/liuhanzuo/InsightPro-plugins/tree/main/core': 'core',
            '/liuhanzuo/InsightPro-plugins': 'docs_or_root',
            '/liuhanzuo/InsightPro-plugins/blob/main/README.md': 'docs_or_root',
            '/liuhanzuo/InsightPro-plugins/tree/main': 'docs_or_root',
            '/liuhanzuo/InsightPro-plugins/tree/dev0.4.0': 'other',
        }
        for path, expected_cat in cases.items():
            self.assertEqual(collect_stats._classify_repo_path(path), expected_cat, path)

        with tempfile.TemporaryDirectory() as tmp:
            pub_dir = Path(tmp) / 'public'
            priv_inside = pub_dir / 'private'
            rc_inside = collect_stats.main([
                '--out-dir', str(pub_dir),
                '--private-out', str(priv_inside),
            ])
            self.assertEqual(rc_inside, 5)

            # Nesting public --out-dir inside --private-out must also fail with exit code 5
            rc_parent = collect_stats.main([
                '--out-dir', str(Path(tmp) / 'parent' / 'stats'),
                '--private-out', str(Path(tmp) / 'parent'),
            ])
            self.assertEqual(rc_parent, 5)

            # Duplicate asset IDs when prev_assets is empty must not double-count
            dup_rel = collect_stats._merge_release_assets(
                [{'id': 1, 'tag_name': 'v0.6.0', 'draft': False, 'assets': [
                    {'id': 701, 'name': 'insightpro.zip', 'download_count': 42},
                    {'id': 701, 'name': 'insightpro.zip', 'download_count': 42},
                ]}],
                {'baseline': 10, 'cumulative': 10, 'assets': {}, 'last_observed_date': '2026-12-19'},
                0,
                '2026-12-20',
                'insightpro.zip',
            )
            self.assertEqual(dup_rel['delta_today'], 32)
            self.assertEqual(dup_rel['cumulative'], 42)

            # Markdown cell escaping & count=None fallback
            self.assertEqual(collect_stats._md_cell('a`b|c\nd'), "a'b\\|c d")
            p_none = collect_stats.merge_private_download_report(
                None,
                clones_payload={'count': None, 'clones': [{'timestamp': '2026-12-20T00:00:00Z', 'count': 19, 'uniques': 11}]},
                today_utc='2026-12-20',
            )
            self.assertEqual(p_none['traffic_diagnostics']['latest_14d_clones'], 19)

            # --public-clones-only strips prior release/npm fields from an existing checkpoint
            mixed_existing = {
                'schema_version': 2,
                'channel_snapshots': {'agy_release_baseline': 9, 'agy_release_cumulative': 14, 'npm_package': 'dsh-plugin-insightpro'},
                'daily': [{'date': '2026-12-19', 'github_clones': 12, 'github_unique_cloners': 7, 'github_views': 3, 'github_unique_visitors': 2, 'dsh_npm_downloads': 8, 'agy_release_downloads': 5}],
            }
            stripped = collect_stats.merge_daily_stats(mixed_existing, today_utc='2026-12-20', public_clones_only=True, traffic_available=True)
            self.assertEqual(stripped['totals']['cumulative_total'], 12)
            self.assertEqual(stripped['totals']['agy_release_downloads'], 0)
            self.assertEqual(stripped['totals']['dsh_npm_downloads'], 0)
            self.assertIsNone(stripped['channel_snapshots']['npm_package'])

            priv_dir = Path(tmp) / 'private'
            def fake_fetch(repo, token='', traffic_token='', npm_package=None, usage_url=None, usage_token='', include_traffic_details=False, today_utc=None, timeout=20):
                self.assertTrue(include_traffic_details)
                return {
                    'repo': {'ok': True, 'data': {'created_at': '2026-12-03T00:00:00Z'}},
                    'clones': {'ok': True, 'data': {'count': 100, 'uniques': 60, 'clones': [{'timestamp': '2026-12-20T00:00:00Z', 'count': 100, 'uniques': 60}]}},
                    'views': {'ok': True, 'data': {'count': 25, 'uniques': 15, 'views': [{'timestamp': '2026-12-20T00:00:00Z', 'count': 25, 'uniques': 15}]}},
                    'releases': {'ok': True, 'data': [
                        {'id': 1, 'tag_name': 'v0.6.0', 'draft': False, 'assets': [{'id': 701, 'name': 'insightpro.zip', 'download_count': 42}]},
                        {'id': 2, 'tag_name': 'v0.7.0-draft', 'draft': True, 'assets': [{'id': 702, 'name': 'insightpro.zip', 'download_count': 999}]},
                    ]},
                    'npm': {'ok': True, 'data': {'downloads': [{'day': '2026-12-20', 'downloads': 17}]}},
                    'popular_paths': {'ok': True, 'data': [
                        {'path': '/liuhanzuo/InsightPro-plugins', 'count': 18, 'uniques': 12},
                        {'path': '/liuhanzuo/InsightPro-plugins/tree/main/plugins/agy/insightpro', 'count': 7, 'uniques': 5},
                    ]},
                    'popular_referrers': {'ok': True, 'data': [
                        {'referrer': 'github.com', 'count': 10, 'uniques': 8},
                    ]},
                    'usage': {'ok': True, 'data': {
                        'source': 'insightpro-api.einsia.ai',
                        'daily': [{'date': '2026-12-20', 'api_calls': 55, 'active_clients': 9, 'by_harness': {'agy': 30, 'codex': 25}}],
                    }},
                }

            with patch.object(collect_stats, 'fetch_all_sources', side_effect=fake_fetch):
                rc1 = collect_stats.main([
                    '--out-dir', str(pub_dir),
                    '--private-out', str(priv_dir),
                    '--public-clones-only',
                    '--npm-package', 'dsh-plugin-insightpro',
                    '--usage-url', 'https://insightpro-api.einsia.ai/api/v1/usage',
                    '--strict-traffic',
                ])
            self.assertEqual(rc1, 0)

            pub_doc = json.loads((pub_dir / 'data' / 'stats.json').read_text(encoding='utf-8'))
            self.assertEqual(pub_doc['totals']['cumulative_total'], 100)
            self.assertEqual(pub_doc['totals']['agy_release_downloads'], 0)
            self.assertEqual(pub_doc['totals']['dsh_npm_downloads'], 0)
            self.assertNotIn('popular_paths', pub_doc)
            self.assertNotIn('popular_referrers', pub_doc)
            pub_svg = (pub_dir / 'charts' / 'downloads-light.svg').read_text(encoding='utf-8')
            self.assertNotIn('rel+npm', pub_svg)

            priv_json = priv_dir / 'real-plugin-downloads.json'
            priv_md = priv_dir / 'real-plugin-downloads.md'
            self.assertTrue(priv_json.is_file())
            self.assertTrue(priv_md.is_file())
            pdoc = json.loads(priv_json.read_text(encoding='utf-8'))
            self.assertEqual(pdoc['channels']['agy_release']['cumulative'], 42)
            self.assertEqual(pdoc['channels']['agy_release']['by_tag'], {'v0.6.0': 42})
            self.assertEqual(pdoc['channels']['dsh_npm']['cumulative'], 17)
            self.assertEqual(pdoc['channels']['backend_api_usage']['cumulative_api_calls'], 55)
            self.assertEqual(pdoc['channels']['backend_api_usage']['by_harness'], {'agy': 30, 'codex': 25})
            self.assertEqual(pdoc['traffic_diagnostics']['latest_14d_clones_per_view'], 4.0)
            self.assertEqual(pdoc['popular_paths']['by_category']['agy']['count'], 7)
            self.assertEqual(pdoc['popular_referrers']['max_observed_by_referrer']['github.com']['count'], 10)
            md_text = priv_md.read_text(encoding='utf-8')
            self.assertIn('v0.6.0', md_text)
            self.assertIn('42', md_text)
            self.assertIn('github.com', md_text)

            # Re-running with --private-existing must be strictly idempotent (no double-counting)
            with patch.object(collect_stats, 'fetch_all_sources', side_effect=fake_fetch):
                rc2 = collect_stats.main([
                    '--existing', str(pub_dir / 'data' / 'stats.json'),
                    '--out-dir', str(pub_dir),
                    '--private-existing', str(priv_json),
                    '--private-out', str(priv_dir),
                    '--public-clones-only',
                    '--npm-package', 'dsh-plugin-insightpro',
                    '--usage-url', 'https://insightpro-api.einsia.ai/api/v1/usage',
                    '--strict-traffic',
                ])
            self.assertEqual(rc2, 0)
            pdoc2 = json.loads(priv_json.read_text(encoding='utf-8'))
            self.assertEqual(pdoc2['channels']['agy_release']['cumulative'], 42)
            self.assertEqual(pdoc2['channels']['dsh_npm']['cumulative'], 17)
            self.assertEqual(pdoc2['channels']['backend_api_usage']['cumulative_api_calls'], 55)
            self.assertEqual(pdoc2['popular_paths']['by_category']['agy']['count'], 7)

    def test_readme_and_workflow_use_github_pages_not_jsdelivr(self):
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        base = 'https://liuhanzuo.github.io/InsightPro-plugins/charts'
        for name in ('downloads-light.svg', 'downloads-dark.svg', 'usage-light.svg', 'usage-dark.svg'):
            self.assertIn(f'{base}/{name}', readme)
        self.assertNotIn('cdn.jsdelivr.net', readme)
        self.assertNotIn('purge.jsdelivr.net', readme)

        workflow = (ROOT / '.github' / 'workflows' / 'update-stats.yml').read_text(encoding='utf-8')
        self.assertIn(': > .nojekyll', workflow)
        self.assertIn('git add -f .nojekyll data charts badges', workflow)
        self.assertIn('CHARTS_CHANGED_FILES=', workflow)
        self.assertNotIn('jsdelivr', workflow.lower())

        blocks = re.findall(r"(?m)^([ \t]*)[^\n]*python3 - <<'PY'\n(.*?)\n\1PY[ \t]*$", workflow, flags=re.S)
        self.assertEqual(len(blocks), 3)
        compiled = []
        for idx, (_indent, body) in enumerate(blocks):
            compiled.append(compile(textwrap.dedent(body), f'<workflow:{idx}>', 'exec'))

        warmer_code = compiled[2]

        class FakeResp:
            def __init__(self, body, status=200, headers=None):
                self._body = body
                self.status = status
                self.headers = headers or {'Content-Type': 'image/svg+xml', 'Cache-Control': 'max-age=600'}

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        def run_warmer(env, *, cwd, fake_run, fake_urlopen, fake_monotonic=None):
            old_cwd = os.getcwd()
            os.chdir(cwd)
            try:
                with patch.dict(os.environ, env, clear=True), \
                        patch.object(subprocess, 'run', side_effect=fake_run), \
                        patch.object(urllib.request, 'urlopen', side_effect=fake_urlopen), \
                        patch.object(time, 'sleep', return_value=None), \
                        patch.object(time, 'monotonic', side_effect=fake_monotonic or (lambda: 0.0)):
                    try:
                        exec(warmer_code, {'__name__': '__main__'})
                    except SystemExit as exc:
                        self.assertEqual(exc.code, 0)
            finally:
                os.chdir(old_cwd)

        with tempfile.TemporaryDirectory() as tmp:
            charts_dir = Path(tmp) / '_stats' / 'charts'
            charts_dir.mkdir(parents=True)
            svgs = {
                'charts/downloads-light.svg': b'<svg>dl-light</svg>',
                'charts/downloads-dark.svg': b'<svg>dl-dark</svg>',
                'charts/usage-light.svg': b'<svg>usage-new</svg>',
                'charts/usage-dark.svg': b'<svg>usage-dark</svg>',
            }
            for rel, raw in svgs.items():
                (Path(tmp) / '_stats' / rel).write_bytes(raw)

            # 1. has_pages=false skips polling and Camo warming entirely
            calls = []
            run_warmer(
                {'GITHUB_REPOSITORY': 'liuhanzuo/InsightPro-plugins', 'CHARTS_CHANGED': 'true'},
                cwd=tmp,
                fake_run=lambda *a, **k: subprocess.CompletedProcess(a[0], 0, 'false\n', ''),
                fake_urlopen=lambda req, timeout=15: calls.append((req.get_method(), req.full_url)),
            )
            self.assertEqual(calls, [])

            # 2. Malformed STATS_PAGES_BASE_URL values are rejected safely
            for bad_url in ('https://@example.com/', 'https://example.com:99999/', 'https://example.com/a)b', 'http://example.com/'):
                calls = []
                run_warmer(
                    {'GITHUB_REPOSITORY': 'liuhanzuo/InsightPro-plugins', 'STATS_PAGES_BASE_URL': bad_url},
                    cwd=tmp,
                    fake_run=lambda *a, **k: (_ for _ in ()).throw(AssertionError('gh should not be called')),
                    fake_urlopen=lambda req, timeout=15: calls.append((req.get_method(), req.full_url)),
                )
                self.assertEqual(calls, [], bad_url)

            # 3. Changed usage-light.svg polls usage-light (not only downloads-light) and skips stale GET on timeout
            camo_methods = []
            now_vals = iter([0.0, 125.0, 125.0, 125.0])

            def fake_markdown_run(cmd, **_kwargs):
                if 'markdown' in cmd:
                    text_arg = next(x for x in cmd if x.startswith('text='))[5:]
                    rendered = ''.join(
                        f'<img src="https://camo.githubusercontent.com/{"a"*40}/{u.encode().hex()}">'
                        for u in re.findall(r'!\[\]\(([^)]+)\)', text_arg)
                    )
                    return subprocess.CompletedProcess(cmd, 0, rendered, '')
                return subprocess.CompletedProcess(cmd, 0, 'true\n', '')

            def fake_timeout_urlopen(req, timeout=15):
                if req.full_url.startswith('https://camo.githubusercontent.com/'):
                    target = bytes.fromhex(req.full_url.rsplit('/', 1)[-1]).decode('utf-8')
                    camo_methods.append((req.get_method(), target.rsplit('/', 1)[-1]))
                    return FakeResp(b'<svg>ok</svg>')
                if req.full_url.endswith('usage-light.svg'):
                    return FakeResp(b'<svg>usage-stale</svg>')
                raise AssertionError(f'Unexpected probe URL: {req.full_url}')

            run_warmer(
                {
                    'GITHUB_REPOSITORY': 'liuhanzuo/InsightPro-plugins',
                    'CHARTS_CHANGED': 'true',
                    'CHARTS_CHANGED_FILES': 'charts/usage-light.svg',
                },
                cwd=tmp,
                fake_run=fake_markdown_run,
                fake_urlopen=fake_timeout_urlopen,
                fake_monotonic=lambda: next(now_vals, 125.0),
            )
            self.assertIn(('PURGE', 'usage-light.svg'), camo_methods)
            self.assertNotIn(('GET', 'usage-light.svg'), camo_methods)
            self.assertIn(('GET', 'downloads-light.svg'), camo_methods)

            # 4. Uppercase STATS_PAGES_BASE_URL is lowercased and matches when all changed SVGs deploy
            camo_seen = []

            def fake_ok_urlopen(req, timeout=15):
                if req.full_url.startswith('https://camo.githubusercontent.com/'):
                    target = bytes.fromhex(req.full_url.rsplit('/', 1)[-1]).decode('utf-8')
                    camo_seen.append((req.get_method(), target))
                    return FakeResp(svgs['charts/' + target.rsplit('/', 1)[-1]])
                rel = 'charts/' + req.full_url.rsplit('/', 1)[-1]
                return FakeResp(svgs[rel])

            run_warmer(
                {
                    'GITHUB_REPOSITORY': 'liuhanzuo/InsightPro-plugins',
                    'STATS_PAGES_BASE_URL': 'HTTPS://EXAMPLE.COM/Charts',
                    'CHARTS_CHANGED': 'true',
                    'CHARTS_CHANGED_FILES': 'charts/usage-light.svg',
                },
                cwd=tmp,
                fake_run=fake_markdown_run,
                fake_urlopen=fake_ok_urlopen,
            )
            self.assertIn(('GET', 'https://example.com/Charts/charts/usage-light.svg'), camo_seen)


if __name__ == '__main__':
    unittest.main()
