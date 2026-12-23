#!/usr/bin/env python3
"""Out-of-band download, clone & plugin API usage aggregator and SVG chart generator.

Runs in GitHub Actions (publishing ONLY to the isolated `stats` branch) or
local preview directories. Never modifies `core/` or `plugins/`.
Python 3.9+ standard library only.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import html
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPO = 'liuhanzuo/InsightPro-plugins'
REPO_RE = re.compile(r'^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$')
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_XML_CTRL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')
GITHUB_API = 'https://api.github.com'
NPM_API = 'https://api.npmjs.org'
SUPPORTED_HARNESSES = ('AGY', 'Claude Code', 'Codex', 'Cursor', 'DSH', 'Infinity', 'Kimi Code', 'OpenCode', 'Pi', 'Qoder', 'ZCode')
HARNESS_SUMMARY = ' · '.join(SUPPORTED_HARNESSES)

_PATH_CATEGORY_RULES = (
    ('agy', ('/plugins/agy', '/.antigravity-plugin')),
    ('claude-code', ('/plugins/claude-code', '/.claude-plugin')),
    ('codex', ('/plugins/codex', '/.agents/plugins/marketplace.json')),
    ('cursor', ('/plugins/cursor', '/.cursor-plugin', '/.cursor')),
    ('dsh', ('/plugins/dsh', '/.dsh')),
    ('infinity', ('/plugins/infinity', '/.infinity')),
    ('kimi-code', ('/plugins/kimi-code', '/.kimi-code', '/.kimi-plugin')),
    ('opencode', ('/plugins/opencode', '/.opencode')),
    ('pi', ('/plugins/pi', '/.pi')),
    ('qoder', ('/plugins/qoder', '/.qoder-plugin')),
    ('zcode', ('/plugins/zcode', '/.zcode-plugin')),
    ('marketplace_manifests', ('/marketplace.json', '/plugin-market-index.json', '/.agents/plugins.json')),
    ('core', ('/core/',)),
)
_ROOT_REPO_PATH_RE = re.compile(r'^/[^/]+/[^/]+$')
_ROOT_PI_PACKAGE_RE = re.compile(r'^/[^/]+/[^/]+/(?:blob|raw)/[^/]+/package\.json$')


def _matches_path_segment(raw, needle):
    norm = needle.rstrip('/')
    return bool(norm) and (raw.endswith(norm) or f'{norm}/' in raw)


def _classify_repo_path(path):
    """Classify a GitHub popular/paths entry into a harness, manifest, core, docs, or other bucket."""
    raw = str(path or '').strip().lower().split('?', 1)[0].split('#', 1)[0].rstrip('/')
    if not raw:
        return 'other'
    for category, needles in _PATH_CATEGORY_RULES:
        if any(_matches_path_segment(raw, needle) for needle in needles):
            return category
    if _ROOT_PI_PACKAGE_RE.match(raw):
        return 'pi'
    if (
        _ROOT_REPO_PATH_RE.match(raw)
        or raw.endswith('/readme.md')
        or '/docs/' in raw
        or raw.endswith('/docs')
        or raw.endswith('/tree/main')
        or raw.endswith('/tree/master')
    ):
        return 'docs_or_root'
    if raw.endswith('/core'):
        return 'core'
    return 'other'


def _normalize_repo_path(path):
    raw = str(path or '').strip().split('?', 1)[0].split('#', 1)[0]
    if not raw:
        return ''
    return raw.rstrip('/') or '/'


def _md_cell(value):
    text = str(value if value is not None else '')
    return text.replace('\r', ' ').replace('\n', ' ').replace('`', "'").replace('|', '\\|')


def _merge_release_assets(releases_payload, prev_state, existing_rel_daily_sum, today, release_asset_name):
    """Single-source-of-truth monotonic release asset merger (draft-filtered, v1-safe)."""
    prev_assets = {}
    if isinstance(prev_state.get('assets'), dict):
        for aid, cnt in prev_state['assets'].items():
            prev_assets[str(aid)] = _non_neg_int(cnt)
    prev_tags = {}
    if isinstance(prev_state.get('asset_tags'), dict):
        for aid, tag in prev_state['asset_tags'].items():
            if isinstance(tag, str) and tag.strip():
                prev_tags[str(aid)] = tag.strip()

    new_assets = dict(prev_assets)
    new_tags = dict(prev_tags)
    rel_baseline = _non_neg_int(prev_state.get('baseline'))
    prev_rel_cum = max(_non_neg_int(prev_state.get('cumulative')), rel_baseline + existing_rel_daily_sum)
    new_rel_cum = prev_rel_cum
    last_rel_obs_day = _iso_date(prev_state.get('last_observed_date'))
    rel_interval_note = prev_state.get('last_delta_interval')
    delta_total = 0

    if isinstance(releases_payload, list):
        has_prior_snapshot = bool(prev_assets) or bool(last_rel_obs_day) or prev_rel_cum > 0
        seen_assets = {}
        for rel in releases_payload:
            if not isinstance(rel, dict) or rel.get('draft'):
                continue
            rel_tag = str(rel.get('tag_name') or rel.get('id') or 'release').strip()
            for idx, asset in enumerate(rel.get('assets') or []):
                if not isinstance(asset, dict):
                    continue
                aname = str(asset.get('name') or '')
                if release_asset_name and aname != release_asset_name:
                    continue
                aid = str(asset.get('id') or f'{rel_tag}:{aname}:{idx}')
                cnt = _non_neg_int(asset.get('download_count'))
                seen_assets[aid] = max(seen_assets.get(aid, 0), cnt)
                prev_cnt = new_assets.get(aid, 0)
                if has_prior_snapshot and cnt > prev_cnt:
                    delta_total += cnt - prev_cnt
                if cnt >= prev_cnt or aid not in new_tags:
                    new_tags[aid] = rel_tag
                new_assets[aid] = max(prev_cnt, cnt)
        observed_total = sum(seen_assets.values())
        if has_prior_snapshot:
            if not prev_assets:
                delta_total = max(0, observed_total - prev_rel_cum)
            if delta_total > 0:
                new_rel_cum = prev_rel_cum + delta_total
                rel_interval_note = f'{last_rel_obs_day or today}..{today}'
        elif observed_total > 0:
            rel_baseline = observed_total
            new_rel_cum = observed_total
        last_rel_obs_day = today

    by_tag = {}
    for aid, cnt in new_assets.items():
        tag = new_tags.get(aid, 'unknown')
        by_tag[tag] = by_tag.get(tag, 0) + cnt

    return {
        'baseline': rel_baseline,
        'cumulative': new_rel_cum,
        'assets': new_assets,
        'asset_tags': new_tags,
        'by_tag': dict(sorted(by_tag.items())),
        'last_observed_date': last_rel_obs_day or '',
        'last_delta_interval': rel_interval_note,
        'delta_today': delta_total,
    }

SVG_THEMES = {
    'light': {
        'bg': '#ffffff',
        'panel': '#f6f8fa',
        'border': '#d0d7de',
        'axis': '#8c959f',
        'grid': '#eaeef2',
        'ink': '#1f2328',
        'muted': '#656d76',
        'accent': '#1a7f37',
        'usage_accent': '#bc4c00',
        'demo_ink': '#9a6700',
    },
    'dark': {
        'bg': '#0d1117',
        'panel': '#161b22',
        'border': '#30363d',
        'axis': '#484f58',
        'grid': '#21262d',
        'ink': '#e6edf3',
        'muted': '#8b949e',
        'accent': '#3fb950',
        'usage_accent': '#f0883e',
        'demo_ink': '#d29922',
    },
}


class InvalidUsageUrlError(ValueError):
    """Raised when a configured usage stats endpoint URL fails safety validation."""


class _NormalizedUsage(dict):
    """Internal marker wrapper to avoid redundant re-parsing of validated usage payloads."""


def _non_neg_int(val):
    if isinstance(val, bool) or val is None:
        return 0
    if isinstance(val, float) and not math.isfinite(val):
        return 0
    try:
        if isinstance(val, str):
            text = val.strip()
            if not text:
                return 0
            fval = float(text)
            if not math.isfinite(fval):
                return 0
            num = int(fval)
        else:
            num = int(val)
    except (TypeError, ValueError, OverflowError):
        return 0
    return num if num > 0 else 0


def _iso_date(raw):
    text = str(raw or '').strip()
    if len(text) < 10 or not DATE_RE.match(text[:10]):
        return ''
    candidate = text[:10]
    try:
        date.fromisoformat(candidate)
    except ValueError:
        return ''
    return candidate


def _validate_https_url(url):
    """Validate an HTTPS endpoint URL without credentials, fragments, or control chars."""
    raw = str(url or '').strip()
    if not raw:
        raise InvalidUsageUrlError('Usage stats URL must be non-empty')
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in raw):
        raise InvalidUsageUrlError('Usage stats URL must not contain whitespace or control characters')
    if '#' in raw:
        raise InvalidUsageUrlError('Usage stats URL must not contain a fragment')
    parts = urlsplit(raw)
    if (
        parts.scheme.lower() != 'https'
        or not parts.hostname
        or '@' in parts.netloc
        or parts.username
        or parts.password
    ):
        raise InvalidUsageUrlError('Usage stats URL must be a valid https:// URL without credentials')
    try:
        _ = parts.port
    except ValueError as exc:
        raise InvalidUsageUrlError('Usage stats URL contains an invalid port') from exc
    return parts._replace(scheme='https', netloc=parts.netloc.lower()).geturl()


def _origin_key(url):
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or '').lower()
    try:
        port = parts.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == 'https' else 80 if scheme == 'http' else None
    if not scheme or not host:
        return None
    return (scheme, host, port)


class _SafeRedirectHandler(HTTPRedirectHandler):
    """Block HTTPS->non-HTTPS downgrades and strip Authorization across origin changes."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urljoin(req.full_url, newurl)
        old_origin = _origin_key(req.full_url)
        new_origin = _origin_key(resolved)
        if old_origin and old_origin[0] == 'https' and (new_origin is None or new_origin[0] != 'https'):
            raise HTTPError(req.full_url, code, 'Refused insecure HTTPS redirect downgrade', headers, fp)
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if new_req is None:
            return None
        if old_origin is None or new_origin is None or old_origin != new_origin:
            for hdr_map in (new_req.headers, new_req.unredirected_hdrs):
                for key in list(hdr_map.keys()):
                    if key.lower() == 'authorization':
                        hdr_map.pop(key, None)
        return new_req


def _normalize_harness_counts(raw):
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, val in raw.items():
        if not isinstance(key, str):
            continue
        name = key.strip()
        if not name:
            continue
        out[name] = max(out.get(name, 0), _non_neg_int(val))
    return out


def _parse_usage_payload(payload):
    """Validate and normalize a Phase 2 plugin API usage payload at a single boundary.

    Accepts either the InsightPro envelope (`{"ok": true, "data": {...}}`) or
    a plain JSON object (`{"source": ..., "daily": [...], "by_harness": {...}}`).
    Note: for monotonic multi-window accumulation of `usage_by_harness`, the
    backend feed should include per-day `by_harness` maps rather than only a
    rolling-window top-level aggregate.
    """
    if isinstance(payload, _NormalizedUsage):
        return payload
    if not isinstance(payload, dict):
        raise ValueError('usage payload must be a JSON object')
    data = payload
    if 'ok' in payload:
        if payload.get('ok') is not True:
            raise ValueError('usage payload reported ok=false')
        data = payload.get('data')
        if not isinstance(data, dict):
            raise ValueError('usage payload envelope missing data object')

    raw_daily = data.get('daily')
    if not isinstance(raw_daily, list):
        raise ValueError('usage payload missing daily list')

    source_raw = data.get('source')
    source = source_raw.strip() if isinstance(source_raw, str) and source_raw.strip() else None

    daily_rows = []
    for entry in raw_daily:
        if not isinstance(entry, dict):
            continue
        day = _iso_date(entry.get('date') or entry.get('day') or entry.get('timestamp'))
        if not day:
            continue
        daily_rows.append({
            'date': day,
            'api_calls': _non_neg_int(entry.get('api_calls')),
            'active_clients': _non_neg_int(entry.get('active_clients')),
            'by_harness': _normalize_harness_counts(entry.get('by_harness')),
        })

    return _NormalizedUsage(
        source=source,
        daily=daily_rows,
        by_harness=_normalize_harness_counts(data.get('by_harness')),
    )


def _read_core_version():
    vpath = ROOT / 'core' / 'VERSION'
    if vpath.is_file():
        text = vpath.read_text(encoding='utf-8').strip()
        if text:
            return text
    return 'unknown'


def atomic_write_text(path, text):
    """Write text atomically into `path` using a sibling temp file + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='.tmp_', dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _http_get_json(url, headers=None, timeout=20):
    req_headers = {'Accept': 'application/json', 'User-Agent': 'insightpro-stats-collector/1.0'}
    if headers:
        req_headers.update(headers)
    req = Request(url, headers=req_headers, method='GET')
    opener = build_opener(_SafeRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, 'status', 200)
            raw = resp.read().decode('utf-8')
            return {'ok': True, 'status': status, 'data': json.loads(raw)}
    except HTTPError as exc:
        return {'ok': False, 'status': exc.code, 'error': f'HTTP {exc.code}', 'data': None}
    except (URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError, OSError) as exc:
        return {'ok': False, 'status': 0, 'error': type(exc).__name__, 'data': None}


def _github_headers(token):
    hdrs = {
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
    }
    if token:
        hdrs['Authorization'] = f'Bearer {token}'
    return hdrs


def _fetch_releases(repo, headers, timeout=20):
    items = []
    for page in range(1, 11):
        url = f'{GITHUB_API}/repos/{repo}/releases?per_page=100&page={page}'
        res = _http_get_json(url, headers=headers, timeout=timeout)
        if not res['ok']:
            return res
        batch = res['data']
        if not isinstance(batch, list):
            return {'ok': False, 'status': res['status'], 'error': 'unexpected releases payload', 'data': None}
        items.extend(batch)
        if len(batch) < 100:
            break
    return {'ok': True, 'status': 200, 'data': items}


def fetch_all_sources(
    repo,
    token='',
    traffic_token='',
    npm_package=None,
    usage_url=None,
    usage_token='',
    include_traffic_details=False,
    today_utc=None,
    timeout=20,
):
    """Fetch GitHub metadata, traffic, releases, optional npm, optional API usage, and optional traffic details concurrently."""
    if not REPO_RE.match(repo):
        raise ValueError(f'Invalid GitHub repo slug: {repo!r}')
    validated_usage_url = _validate_https_url(usage_url) if (usage_url and str(usage_url).strip()) else None

    gh_hdrs = _github_headers(token)
    tr_hdrs = _github_headers(traffic_token or token)
    end_day = _iso_date(today_utc) or datetime.now(timezone.utc).strftime('%Y-%m-%d')
    npm_start = (date.fromisoformat(end_day) - timedelta(days=540)).isoformat()

    futures = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures['repo'] = pool.submit(_http_get_json, f'{GITHUB_API}/repos/{repo}', gh_hdrs, timeout)
        futures['clones'] = pool.submit(_http_get_json, f'{GITHUB_API}/repos/{repo}/traffic/clones', tr_hdrs, timeout)
        futures['views'] = pool.submit(_http_get_json, f'{GITHUB_API}/repos/{repo}/traffic/views', tr_hdrs, timeout)
        futures['releases'] = pool.submit(_fetch_releases, repo, gh_hdrs, timeout)
        if include_traffic_details:
            futures['popular_paths'] = pool.submit(
                _http_get_json, f'{GITHUB_API}/repos/{repo}/traffic/popular/paths', tr_hdrs, timeout
            )
            futures['popular_referrers'] = pool.submit(
                _http_get_json, f'{GITHUB_API}/repos/{repo}/traffic/popular/referrers', tr_hdrs, timeout
            )
        if npm_package:
            pkg_q = quote(npm_package.strip(), safe='')
            npm_url = f'{NPM_API}/downloads/range/{npm_start}:{end_day}/{pkg_q}'
            futures['npm'] = pool.submit(_http_get_json, npm_url, None, timeout)
        if validated_usage_url:
            usage_hdrs = {'Authorization': f'Bearer {usage_token}'} if usage_token else None
            futures['usage'] = pool.submit(_http_get_json, validated_usage_url, usage_hdrs, timeout)
        return {k: fut.result() for k, fut in futures.items()}


def merge_daily_stats(
    existing_doc,
    repo_meta=None,
    clones_payload=None,
    views_payload=None,
    releases_payload=None,
    npm_payload=None,
    *,
    repo=DEFAULT_REPO,
    today_utc=None,
    updated_at=None,
    traffic_available=None,
    traffic_error=None,
    usage_payload=None,
    usage_available=None,
    usage_feed_healthy=None,
    usage_error=None,
    usage_source=None,
    npm_package=None,
    release_asset_name='insightpro.zip',
    public_clones_only=False,
    core_version=None,
    is_demo=False,
):
    """Idempotently merge distribution and optional API usage counts into a monotonic ledger."""
    today = _iso_date(today_utc) or datetime.now(timezone.utc).strftime('%Y-%m-%d')
    now_iso = updated_at or datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    prev = existing_doc if isinstance(existing_doc, dict) else {}
    prev_meta = prev.get('repo_meta') if isinstance(prev.get('repo_meta'), dict) else {}
    prev_totals = prev.get('totals') if isinstance(prev.get('totals'), dict) else {}
    prev_snaps = prev.get('channel_snapshots') if isinstance(prev.get('channel_snapshots'), dict) else {}
    raw_meta = repo_meta if isinstance(repo_meta, dict) else {}

    created_at = _iso_date(raw_meta.get('created_at')) or _iso_date(prev_meta.get('created_at'))
    meta_out = {
        'created_at': created_at or prev_meta.get('created_at') or '',
        'stars': _non_neg_int(raw_meta['stargazers_count']) if 'stargazers_count' in raw_meta else _non_neg_int(prev_meta.get('stars')),
        'forks': _non_neg_int(raw_meta['forks_count']) if 'forks_count' in raw_meta else _non_neg_int(prev_meta.get('forks')),
        'watchers': _non_neg_int(raw_meta['subscribers_count']) if 'subscribers_count' in raw_meta else _non_neg_int(prev_meta.get('watchers')),
    }

    by_day = {}
    daily_harness = {}

    def ensure_day(day):
        if day not in by_day:
            by_day[day] = {
                'date': day,
                'github_clones': 0,
                'github_unique_cloners': 0,
                'github_views': 0,
                'github_unique_visitors': 0,
                'dsh_npm_downloads': 0,
                'agy_release_downloads': 0,
                'api_calls': 0,
                'active_clients': 0,
            }
        return by_day[day]

    def merge_day_harness(day, counts):
        norm = _normalize_harness_counts(counts)
        if not norm:
            return
        bucket = daily_harness.setdefault(day, {})
        for name, val in norm.items():
            bucket[name] = max(bucket.get(name, 0), val)

    for row in prev.get('daily') or []:
        if not isinstance(row, dict):
            continue
        day = _iso_date(row.get('date'))
        if not day:
            continue
        rec = ensure_day(day)
        rec['github_clones'] = max(rec['github_clones'], _non_neg_int(row.get('github_clones')))
        rec['github_unique_cloners'] = max(rec['github_unique_cloners'], _non_neg_int(row.get('github_unique_cloners')))
        rec['github_views'] = max(rec['github_views'], _non_neg_int(row.get('github_views')))
        rec['github_unique_visitors'] = max(rec['github_unique_visitors'], _non_neg_int(row.get('github_unique_visitors')))
        if not public_clones_only:
            rec['dsh_npm_downloads'] = max(rec['dsh_npm_downloads'], _non_neg_int(row.get('dsh_npm_downloads')))
            rec['agy_release_downloads'] = max(rec['agy_release_downloads'], _non_neg_int(row.get('agy_release_downloads')))
        rec['api_calls'] = max(rec['api_calls'], _non_neg_int(row.get('api_calls')))
        rec['active_clients'] = max(rec['active_clients'], _non_neg_int(row.get('active_clients')))
        merge_day_harness(day, row.get('by_harness'))

    clones_list = clones_payload.get('clones') if isinstance(clones_payload, dict) else None
    if isinstance(clones_list, list):
        for entry in clones_list:
            if not isinstance(entry, dict):
                continue
            day = _iso_date(entry.get('timestamp') or entry.get('date'))
            if not day:
                continue
            c = _non_neg_int(entry.get('count'))
            u = _non_neg_int(entry.get('uniques'))
            if created_at and day < created_at and c == 0 and u == 0 and day not in by_day:
                continue
            rec = ensure_day(day)
            rec['github_clones'] = max(rec['github_clones'], c)
            rec['github_unique_cloners'] = max(rec['github_unique_cloners'], u)

    views_list = views_payload.get('views') if isinstance(views_payload, dict) else None
    if isinstance(views_list, list):
        for entry in views_list:
            if not isinstance(entry, dict):
                continue
            day = _iso_date(entry.get('timestamp') or entry.get('date'))
            if not day:
                continue
            v = _non_neg_int(entry.get('count'))
            u = _non_neg_int(entry.get('uniques'))
            if created_at and day < created_at and v == 0 and u == 0 and day not in by_day:
                continue
            rec = ensure_day(day)
            rec['github_views'] = max(rec['github_views'], v)
            rec['github_unique_visitors'] = max(rec['github_unique_visitors'], u)

    # Preserve GitHub's deduplicated 14-day rolling uniques as int (incl. 0) vs None when absent.
    if isinstance(clones_payload, dict) and clones_payload.get('uniques') is not None:
        clones_u14 = _non_neg_int(clones_payload.get('uniques'))
    elif prev_totals.get('github_unique_cloners_14d') is not None:
        clones_u14 = _non_neg_int(prev_totals.get('github_unique_cloners_14d'))
    else:
        clones_u14 = None

    if isinstance(views_payload, dict) and views_payload.get('uniques') is not None:
        views_u14 = _non_neg_int(views_payload.get('uniques'))
    elif prev_totals.get('github_unique_visitors_14d') is not None:
        views_u14 = _non_neg_int(prev_totals.get('github_unique_visitors_14d'))
    else:
        views_u14 = None

    npm_list = npm_payload.get('downloads') if isinstance(npm_payload, dict) else None
    if isinstance(npm_list, list):
        for entry in npm_list:
            if not isinstance(entry, dict):
                continue
            day = _iso_date(entry.get('day') or entry.get('date'))
            if not day:
                continue
            d = _non_neg_int(entry.get('downloads'))
            if d == 0 and day not in by_day:
                continue
            rec = ensure_day(day)
            rec['dsh_npm_downloads'] = max(rec['dsh_npm_downloads'], d)

    # Merge optional Phase 2 API usage telemetry (kept strictly separate from distribution totals).
    parsed_usage = _parse_usage_payload(usage_payload) if usage_payload is not None else None
    merged_usage_by_harness = _normalize_harness_counts(prev_snaps.get('usage_by_harness'))
    if parsed_usage is not None:
        for entry in parsed_usage['daily']:
            day = entry['date']
            calls = entry['api_calls']
            clients = entry['active_clients']
            if created_at and day < created_at and calls == 0 and clients == 0 and not entry['by_harness'] and day not in by_day:
                continue
            rec = ensure_day(day)
            rec['api_calls'] = max(rec['api_calls'], calls)
            rec['active_clients'] = max(rec['active_clients'], clients)
            merge_day_harness(day, entry['by_harness'])
        for name, val in parsed_usage['by_harness'].items():
            merged_usage_by_harness[name] = max(merged_usage_by_harness.get(name, 0), val)

    daily_harness_sum = {}
    for bucket in daily_harness.values():
        for name, val in bucket.items():
            daily_harness_sum[name] = daily_harness_sum.get(name, 0) + val
    for name, val in daily_harness_sum.items():
        merged_usage_by_harness[name] = max(merged_usage_by_harness.get(name, 0), val)

    # Track published release assets by asset ID; ignore draft releases.
    if public_clones_only:
        rel_state = {
            'baseline': 0,
            'cumulative': 0,
            'assets': {},
            'asset_tags': {},
            'by_tag': {},
            'last_observed_date': '',
            'last_delta_interval': None,
            'delta_today': 0,
        }
        effective_npm_package = None
    else:
        existing_rel_daily_sum = sum(r['agy_release_downloads'] for r in by_day.values())
        rel_state = _merge_release_assets(
            releases_payload,
            {
                'baseline': prev_snaps.get('agy_release_baseline'),
                'cumulative': prev_snaps.get('agy_release_cumulative'),
                'assets': prev_snaps.get('agy_release_assets'),
                'asset_tags': prev_snaps.get('agy_release_asset_tags'),
                'last_observed_date': prev_snaps.get('agy_release_last_observed_date'),
                'last_delta_interval': prev_snaps.get('agy_release_last_delta_interval'),
            },
            existing_rel_daily_sum,
            today,
            release_asset_name,
        )
        effective_npm_package = npm_package or prev_snaps.get('npm_package')
    rel_baseline = rel_state['baseline']
    new_rel_cum = rel_state['cumulative']
    new_assets = rel_state['assets']
    last_rel_obs_day = rel_state['last_observed_date']
    rel_interval_note = rel_state['last_delta_interval']
    if rel_state['delta_today'] > 0:
        rec = ensure_day(today)
        rec['agy_release_downloads'] += rel_state['delta_today']

    if created_at:
        for d in sorted(list(by_day.keys())):
            rec = by_day[d]
            if d < created_at and (
                rec['github_clones'] == 0
                and rec['github_views'] == 0
                and rec['dsh_npm_downloads'] == 0
                and rec['agy_release_downloads'] == 0
                and rec['api_calls'] == 0
                and rec['active_clients'] == 0
                and not daily_harness.get(d)
            ):
                del by_day[d]

    if not by_day:
        ensure_day(created_at or today)

    daily_rows = []
    cum_total = rel_baseline
    cum_clones = 0
    cum_uniques = 0
    cum_views = 0
    cum_unique_visitors = 0
    cum_npm = 0
    cum_release = rel_baseline
    cum_api_calls = 0
    cum_active_clients = 0

    for day in sorted(by_day.keys()):
        rec = by_day[day]
        daily_total = (
            rec['github_clones']
            + rec['dsh_npm_downloads']
            + rec['agy_release_downloads']
        )
        cum_total += daily_total
        cum_clones += rec['github_clones']
        cum_uniques += rec['github_unique_cloners']
        cum_views += rec['github_views']
        cum_unique_visitors += rec['github_unique_visitors']
        cum_npm += rec['dsh_npm_downloads']
        cum_release += rec['agy_release_downloads']
        cum_api_calls += rec['api_calls']
        cum_active_clients += rec['active_clients']
        row_out = {
            **rec,
            'daily_total': daily_total,
            'cumulative_total': cum_total,
            'cumulative_github_clones': cum_clones,
            'cumulative_unique_cloners': cum_uniques,
            'cumulative_dsh_npm': cum_npm,
            'cumulative_agy_release': cum_release,
            'cumulative_api_calls': cum_api_calls,
        }
        if daily_harness.get(day):
            row_out['by_harness'] = dict(sorted(daily_harness[day].items()))
        daily_rows.append(row_out)

    anchor_date_str = max(today, daily_rows[-1]['date']) if daily_rows else today
    anchor_date = date.fromisoformat(anchor_date_str)
    cutoff_7d = (anchor_date - timedelta(days=6)).isoformat()
    cutoff_30d = (anchor_date - timedelta(days=29)).isoformat()

    latest_daily = daily_rows[-1]['daily_total'] if daily_rows else 0
    last_7d = sum(r['daily_total'] for r in daily_rows if r['date'] >= cutoff_7d)
    last_30d = sum(r['daily_total'] for r in daily_rows if r['date'] >= cutoff_30d)

    usage_active_rows = [r for r in daily_rows if r['api_calls'] > 0 or r['active_clients'] > 0]
    latest_daily_api_calls = usage_active_rows[-1]['api_calls'] if usage_active_rows else 0
    latest_daily_active_clients = usage_active_rows[-1]['active_clients'] if usage_active_rows else 0
    last_7d_api_calls = sum(r['api_calls'] for r in daily_rows if r['date'] >= cutoff_7d)
    last_30d_api_calls = sum(r['api_calls'] for r in daily_rows if r['date'] >= cutoff_30d)

    if traffic_available is None:
        traffic_available = isinstance(clones_list, list)
    feed_healthy = bool(usage_feed_healthy) if usage_feed_healthy is not None else (parsed_usage is not None)
    resolved_usage_available = bool(
        bool(usage_available)
        or feed_healthy
        or bool(usage_active_rows)
        or bool(prev.get('usage_available'))
    )
    resolved_usage_source = (
        usage_source
        or (parsed_usage['source'] if parsed_usage else None)
        or prev.get('usage_source')
    )

    return {
        'schema_version': 2,
        'repo': repo,
        'version': core_version or _read_core_version(),
        'updated_at': now_iso,
        'is_demo': bool(is_demo),
        'traffic_available': bool(traffic_available),
        'traffic_error': traffic_error if not traffic_available else None,
        'usage_available': resolved_usage_available,
        'usage_feed_healthy': feed_healthy,
        'usage_error': usage_error if not feed_healthy else None,
        'usage_source': resolved_usage_source,
        'repo_meta': meta_out,
        'channel_snapshots': {
            'agy_release_baseline': rel_baseline,
            'agy_release_cumulative': max(new_rel_cum, cum_release),
            'agy_release_assets': new_assets,
            'agy_release_asset_tags': rel_state['asset_tags'],
            'agy_release_last_observed_date': last_rel_obs_day or '',
            'agy_release_last_delta_interval': rel_interval_note,
            'release_asset_name': None if public_clones_only else (release_asset_name or None),
            'npm_package': effective_npm_package,
            'usage_by_harness': dict(sorted(merged_usage_by_harness.items())),
        },
        'totals': {
            'cumulative_total': cum_total,
            'latest_daily_total': latest_daily,
            'last_7d_total': last_7d,
            'last_30d_total': last_30d,
            'github_clones': cum_clones,
            'github_unique_cloners_14d': clones_u14,
            'cumulative_daily_unique_cloners': cum_uniques,
            'github_views': cum_views,
            'github_unique_visitors_14d': views_u14,
            'cumulative_daily_unique_visitors': cum_unique_visitors,
            'dsh_npm_downloads': cum_npm,
            'agy_release_downloads': cum_release,
            'api_calls': cum_api_calls,
            'latest_daily_api_calls': latest_daily_api_calls,
            'last_7d_api_calls': last_7d_api_calls,
            'last_30d_api_calls': last_30d_api_calls,
            'cumulative_daily_active_clients': cum_active_clients,
            'latest_daily_active_clients': latest_daily_active_clients,
            'usage_days_tracked': len(usage_active_rows),
            'days_tracked': len(daily_rows),
            'first_date': daily_rows[0]['date'] if daily_rows else today,
            'latest_date': daily_rows[-1]['date'] if daily_rows else today,
        },
        'daily': daily_rows,
    }


def _nice_max(val, *, minimum=4):
    """Round upper axis bound up to 1/2/5 * 10^k with a clean minimum divisible by 4."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return minimum
    try:
        if not math.isfinite(val) or val <= 0:
            return minimum
        if val <= minimum:
            return minimum
        exp = math.floor(math.log10(val))
    except OverflowError:
        return minimum
    base = 10 ** exp
    frac = val / base
    if frac <= 1:
        nice = 1
    elif frac <= 2:
        nice = 2
    elif frac <= 5:
        nice = 5
    else:
        nice = 10
    return max(minimum, int(nice * base))


def _esc(text):
    cleaned = _XML_CTRL_RE.sub('', str(text or ''))
    return html.escape(cleaned, quote=True)


def _build_chart_points(raw_daily, *, cum_key, daily_key):
    valid = sorted(
        (r for r in (raw_daily or []) if isinstance(r, dict) and _iso_date(r.get('date'))),
        key=lambda r: _iso_date(r.get('date')),
    )
    points = []
    if len(valid) == 1 and _non_neg_int(valid[0].get(cum_key)) == _non_neg_int(valid[0].get(daily_key)):
        d0 = valid[0]
        d0_date = date.fromisoformat(_iso_date(d0['date']))
        points.append({
            'label': 'Launch',
            'day': d0_date - timedelta(days=1),
            'cum': 0,
            'daily': 0,
            'synthetic': True,
        })
        points.append({
            'label': _iso_date(d0['date']),
            'day': d0_date,
            'cum': _non_neg_int(d0.get(cum_key)),
            'daily': _non_neg_int(d0.get(daily_key)),
            'synthetic': False,
        })
    elif valid:
        for r in valid:
            day_str = _iso_date(r['date'])
            points.append({
                'label': day_str,
                'day': date.fromisoformat(day_str),
                'cum': _non_neg_int(r.get(cum_key)),
                'daily': _non_neg_int(r.get(daily_key)),
                'synthetic': False,
            })
    else:
        today_d = date.today()
        points.append({'label': today_d.isoformat(), 'day': today_d, 'cum': 0, 'daily': 0, 'synthetic': False})
    return points


def _render_cumulative_svg(
    *,
    theme,
    grad_id,
    aria_label,
    repo,
    metric_label,
    version,
    is_demo,
    hero_total,
    latest_daily,
    meta_pairs,
    date_range,
    points,
    accent,
    footer_left,
    updated_day,
    total_unit='',
):
    """Minimalist pure-accumulative monospace engineering plot (820x320)."""
    if theme not in SVG_THEMES:
        raise ValueError(f'Unsupported SVG theme: {theme!r}')
    c = SVG_THEMES[theme]

    W, H = 820, 320
    px, py, pw, ph = 64, 74, 720, 186
    base_y = py + ph  # 260
    x_pad = 12.0
    inner_pw = pw - 2.0 * x_pad

    max_cum = _nice_max(max((p['cum'] for p in points), default=0), minimum=4)
    min_day = points[0]['day']
    max_day = points[-1]['day']
    span_days = max(1, (max_day - min_day).days)

    def x_at(p):
        if len(points) <= 1:
            return px + pw / 2.0
        return px + x_pad + (((p['day'] - min_day).days) / span_days) * inner_pw

    def y_cum(val):
        ratio = (val / max_cum) if max_cum > 0 else 0.0
        return base_y - ratio * ph

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-label="{_esc(aria_label)}">',
        '  <defs>',
        f'    <linearGradient id="{_esc(grad_id)}" x1="0" y1="0" x2="0" y2="1">',
        f'      <stop offset="0%" stop-color="{accent}" stop-opacity="0.12"/>',
        f'      <stop offset="100%" stop-color="{accent}" stop-opacity="0.00"/>',
        '    </linearGradient>',
        '    <style>',
        '      text { font-family: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace; font-variant-numeric: tabular-nums; }',
        '    </style>',
        '  </defs>',
        f'  <rect x="0.5" y="0.5" width="{W - 1}" height="{H - 1}" rx="6" fill="{c["bg"]}" stroke="{c["border"]}"/>',
    ]

    # Header line 1: repo · metric_label vX.Y.Z [demo]              total  +delta
    demo_span = f'<tspan font-size="11" fill="{c["demo_ink"]}"> [demo]</tspan>' if is_demo else ''
    parts.append(
        f'  <text x="20" y="26" font-size="13">'
        f'<tspan font-weight="700" fill="{c["ink"]}">{_esc(repo)}</tspan>'
        f'<tspan font-size="12" fill="{c["muted"]}"> · {_esc(metric_label)}</tspan>'
        f'{demo_span}</text>'
    )
    unit_span = (
        f'<tspan dx="5" font-size="11" font-weight="400" fill="{c["muted"]}">{_esc(total_unit)}</tspan>'
        if total_unit else ''
    )
    parts.append(
        f'  <text x="{W - 20}" y="26" text-anchor="end">'
        f'<tspan font-size="16" font-weight="700" fill="{c["ink"]}">{_esc(f"{hero_total:,}")}</tspan>'
        f'{unit_span}'
        f'<tspan dx="8" font-size="12" font-weight="700" fill="{accent}">+{_esc(f"{latest_daily:,}")} today</tspan></text>'
    )

    # Header line 2: key value metadata strip                      first..latest
    meta_spans = []
    for idx, (label, val) in enumerate(meta_pairs):
        sep = f'<tspan fill="{c["axis"]}"> · </tspan>' if idx > 0 else ''
        if label:
            meta_spans.append(f'{sep}<tspan fill="{c["muted"]}">{_esc(label)} </tspan><tspan font-weight="600" fill="{c["ink"]}">{_esc(val)}</tspan>')
        else:
            meta_spans.append(f'{sep}<tspan fill="{c["muted"]}">{_esc(val)}</tspan>')
    parts.append(f'  <text x="20" y="45" font-size="10.5">{"".join(meta_spans)}</text>')
    parts.append(f'  <text x="{W - 20}" y="45" text-anchor="end" font-size="10.5" fill="{c["muted"]}">{_esc(date_range)}</text>')
    parts.append(f'  <line x1="20" y1="56" x2="{W - 20}" y2="56" stroke="{c["border"]}" stroke-width="1"/>')

    # Y-axis: 5 distinct integer ticks at x=55, 4px ticks, subtle dashed horizontal gridlines
    seen_left_ticks = set()
    for step_idx in range(5):
        frac = step_idx / 4.0
        yv = base_y - frac * ph
        tick_val = int(round(max_cum * frac))
        if step_idx > 0:
            parts.append(
                f'  <line x1="{px}" y1="{yv:.2f}" x2="{px + pw}" y2="{yv:.2f}" stroke="{c["grid"]}" stroke-width="1" stroke-dasharray="2,4"/>'
            )
        parts.append(
            f'  <line x1="{px - 4}" y1="{yv:.2f}" x2="{px}" y2="{yv:.2f}" stroke="{c["axis"]}" stroke-width="1"/>'
        )
        if tick_val not in seen_left_ticks:
            seen_left_ticks.add(tick_val)
            parts.append(
                f'  <text x="{px - 9}" y="{yv + 3.5:.2f}" text-anchor="end" font-size="10.5" fill="{c["muted"]}">{_esc(f"{tick_val:,}")}</text>'
            )

    # Crisp L-shaped axis spines
    parts.append(f'  <line x1="{px}" y1="{py}" x2="{px}" y2="{base_y}" stroke="{c["axis"]}" stroke-width="1"/>')
    parts.append(f'  <line x1="{px}" y1="{base_y}" x2="{px + pw}" y2="{base_y}" stroke="{c["axis"]}" stroke-width="1"/>')

    # Pure accumulative wash + polyline
    line_coords = [(x_at(p), y_cum(p['cum'])) for p in points]
    line_str = ' '.join(f'{x:.2f},{y:.2f}' for x, y in line_coords)
    area_pts = list(line_coords) + [(line_coords[-1][0], float(base_y)), (line_coords[0][0], float(base_y))]
    area_str = ' '.join(f'{x:.2f},{y:.2f}' for x, y in area_pts)

    parts.append(f'  <polygon points="{area_str}" fill="url(#{_esc(grad_id)})"/>')
    parts.append(
        f'  <polyline points="{line_str}" fill="none" stroke="{accent}" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>'
    )

    # Precompute non-overlapping X-axis tick positions so curve labels align cleanly
    x_ticks = []
    last_label_x = -1e9
    for idx, p in enumerate(points):
        lx = x_at(p)
        is_first = idx == 0
        is_last = idx == len(points) - 1
        if is_first:
            anchor = 'start'
        elif is_last:
            anchor = 'end'
            if lx - last_label_x < 78:
                continue
        else:
            if lx - last_label_x < 94 or (line_coords[-1][0] - lx) < 90:
                continue
            anchor = 'middle'
        last_label_x = lx
        x_ticks.append((idx, lx, anchor, p['label']))

    # Restrained data points with zero-JS <title> hover tooltips
    real_indices = [i for i, p in enumerate(points) if not p['synthetic']]
    first_real_idx = real_indices[0] if real_indices else None
    last_real_idx = real_indices[-1] if real_indices else None
    for idx, (p, (cx, cy)) in enumerate(zip(points, line_coords)):
        tip = _esc(f'{p["label"]}: {p["cum"]:,} cumulative (+{p["daily"]:,})')
        if p['synthetic']:
            parts.append(
                f'  <circle cx="{cx:.2f}" cy="{cy:.2f}" r="2.5" fill="{c["bg"]}" stroke="{accent}" stroke-width="1.5"><title>{tip}</title></circle>'
            )
        elif idx == last_real_idx:
            parts.append(
                f'  <circle cx="{cx:.2f}" cy="{cy:.2f}" r="3.8" fill="{c["bg"]}" stroke="{accent}" stroke-width="2"><title>{tip}</title></circle>'
            )
        else:
            parts.append(f'  <circle cx="{cx:.2f}" cy="{cy:.2f}" r="2.3" fill="{accent}"><title>{tip}</title></circle>')

    # Geometry-aware non-overlapping cumulative value labels (endpoint, start, X-tick milestones, top jump days)
    x_tick_indices = {idx for idx, _, _, _ in x_ticks}
    candidate_order = []
    seen_candidates = set()
    for idx in (
        ([last_real_idx] if last_real_idx is not None else [])
        + ([first_real_idx] if first_real_idx is not None and first_real_idx != last_real_idx else [])
        + sorted(i for i in x_tick_indices if i in real_indices and i not in (first_real_idx, last_real_idx))
        + sorted((i for i in real_indices if i not in (first_real_idx, last_real_idx) and i not in x_tick_indices), key=lambda i: (-points[i]['daily'], i))
    ):
        if idx not in seen_candidates:
            seen_candidates.add(idx)
            candidate_order.append(idx)

    placed_boxes = []
    placed_labels = []
    pad_x, pad_y = 10.0, 4.0
    for idx in candidate_order:
        p = points[idx]
        cx, cy = line_coords[idx]
        text_str = f'{p["cum"]:,}'
        if idx == last_real_idx:
            font_size, font_weight, fill = 11.0, '700', accent
            anchor, tx, ty = 'end', cx, max(py - 5.0, cy - 10.0)
        elif idx == first_real_idx:
            font_size, font_weight, fill = 9.5, '400', c['muted']
            anchor, tx, ty = 'start', cx, max(py - 4.0, cy - 8.0)
        else:
            font_size, font_weight, fill = 9.5, '400', c['muted']
            slope_up = 0.0
            if idx + 1 < len(points):
                nx, ny = line_coords[idx + 1]
                slope_up = (cy - ny) / max(1.0, nx - cx)
            if slope_up > 0.30:
                anchor, tx, ty = 'end', cx - 5.0, max(py - 4.0, cy - 6.0)
            else:
                anchor, tx, ty = 'middle', cx, max(py - 4.0, cy - 8.0)

        w = len(text_str) * font_size * 0.62
        h = font_size + 2.0
        if anchor == 'start':
            x0, x1 = tx, tx + w
        elif anchor == 'end':
            x0, x1 = tx - w, tx
        else:
            x0, x1 = tx - w / 2.0, tx + w / 2.0
        y0, y1 = ty - h, ty

        if x0 < px + 2.0 or x1 > px + pw or ty < py - 5.0 or ty > base_y - 8.0:
            continue
        if any(not (x1 + pad_x < bx0 or x0 - pad_x > bx1 or y1 + pad_y < by0 or y0 - pad_y > by1) for bx0, by0, bx1, by1 in placed_boxes):
            continue
        placed_boxes.append((x0, y0, x1, y1))
        placed_labels.append((idx, tx, ty, anchor, font_size, font_weight, fill, text_str))

    for _, tx, ty, anchor, font_size, font_weight, fill, text_str in sorted(placed_labels, key=lambda item: item[0]):
        fw_attr = f' font-weight="{font_weight}"' if font_weight != '400' else ''
        parts.append(
            f'  <text x="{tx:.2f}" y="{ty:.2f}" text-anchor="{anchor}" font-size="{font_size:g}"{fw_attr} fill="{fill}">{_esc(text_str)}</text>'
        )

    # X-axis 4px ticks and non-overlapping UTC date labels
    for _, lx, anchor, lbl in x_ticks:
        parts.append(f'  <line x1="{lx:.2f}" y1="{base_y}" x2="{lx:.2f}" y2="{base_y + 4}" stroke="{c["axis"]}" stroke-width="1"/>')
        parts.append(
            f'  <text x="{lx:.2f}" y="{base_y + 18}" text-anchor="{anchor}" font-size="10" fill="{c["muted"]}">{_esc(lbl)}</text>'
        )

    # Terse factual footer
    parts.append(f'  <text x="20" y="304" font-size="9.5" fill="{c["muted"]}">{_esc(footer_left)}</text>')
    parts.append(
        f'  <text x="{W - 20}" y="304" text-anchor="end" font-size="9.5" fill="{c["muted"]}">updated {_esc(updated_day)} utc</text>'
    )
    parts.append('</svg>\n')
    return '\n'.join(parts)


def render_cumulative_svg(stats_doc, theme='light'):
    """Render a self-contained pure-accumulative downloads/clones SVG (light or dark)."""
    if theme not in SVG_THEMES:
        raise ValueError(f'Unsupported SVG theme: {theme!r}')
    c = SVG_THEMES[theme]
    totals = stats_doc.get('totals') if isinstance(stats_doc.get('totals'), dict) else {}

    cum_total = _non_neg_int(totals.get('cumulative_total'))
    latest_daily = _non_neg_int(totals.get('latest_daily_total'))
    gh_clones = _non_neg_int(totals.get('github_clones'))
    gh_views = _non_neg_int(totals.get('github_views'))
    rel_npm_total = _non_neg_int(totals.get('agy_release_downloads')) + _non_neg_int(totals.get('dsh_npm_downloads'))
    days_tracked = _non_neg_int(totals.get('days_tracked'))
    first_date = str(totals.get('first_date') or '')
    latest_date = str(totals.get('latest_date') or '')
    updated_day = str(stats_doc.get('updated_at') or '')[:10] or latest_date or 'utc'
    version = str(stats_doc.get('version') or _read_core_version())
    repo = str(stats_doc.get('repo') or DEFAULT_REPO)
    is_demo = bool(stats_doc.get('is_demo', False))
    usage_available = bool(stats_doc.get('usage_available', False))
    api_calls = _non_neg_int(totals.get('api_calls'))

    meta_pairs = [
        ('clones', f'{gh_clones:,}'),
        ('views', f'{gh_views:,}'),
    ]
    if rel_npm_total > 0:
        meta_pairs.append(('rel+npm', f'{rel_npm_total:,}'))
    meta_pairs.append(('', f'{days_tracked} day{"s" if days_tracked != 1 else ""}'))
    if usage_available:
        meta_pairs.append(('api', f'{api_calls:,}'))

    metric_label = 'cumulative'
    total_unit = f'repo clone{"s" if cum_total != 1 else ""} in total'
    date_range = f'{first_date}..{latest_date}' if (first_date and latest_date) else (latest_date or updated_day)
    points = _build_chart_points(stats_doc.get('daily'), cum_key='cumulative_total', daily_key='daily_total')

    return _render_cumulative_svg(
        theme=theme,
        grad_id=f'cumGrad_{theme}',
        aria_label=f'{repo} cumulative repo clones chart',
        repo=repo,
        metric_label=metric_label,
        version=version,
        is_demo=is_demo,
        hero_total=cum_total,
        total_unit=total_unit,
        latest_daily=latest_daily,
        meta_pairs=meta_pairs,
        date_range=date_range,
        points=points,
        accent=c['accent'],
        footer_left='source: github traffic',
        updated_day=updated_day,
    )


def render_usage_svg(stats_doc, theme='light'):
    """Render either an active Phase 2 API usage accumulative SVG or a compact terminal stub card."""
    if theme not in SVG_THEMES:
        raise ValueError(f'Unsupported SVG theme: {theme!r}')
    c = SVG_THEMES[theme]
    totals = stats_doc.get('totals') if isinstance(stats_doc.get('totals'), dict) else {}
    snaps = stats_doc.get('channel_snapshots') if isinstance(stats_doc.get('channel_snapshots'), dict) else {}
    version = str(stats_doc.get('version') or _read_core_version())
    repo = str(stats_doc.get('repo') or DEFAULT_REPO)
    is_demo = bool(stats_doc.get('is_demo', False))
    first_date = str(totals.get('first_date') or '')
    latest_date = str(totals.get('latest_date') or '')
    updated_day = str(stats_doc.get('updated_at') or '')[:10] or latest_date or 'utc'
    usage_available = bool(stats_doc.get('usage_available', False))

    if not usage_available:
        W, H = 820, 118
        harness_list = ' / '.join(h.lower().replace(' ', '-') for h in SUPPORTED_HARNESSES)
        parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-label="{_esc(repo)} api usage feed status">',
            '  <defs>',
            '    <style>',
            '      text { font-family: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace; }',
            '    </style>',
            '  </defs>',
            f'  <rect x="0.5" y="0.5" width="{W - 1}" height="{H - 1}" rx="6" fill="{c["bg"]}" stroke="{c["border"]}"/>',
            f'  <text x="20" y="26" font-size="13"><tspan font-weight="700" fill="{c["ink"]}">{_esc(repo)}</tspan><tspan font-size="12" fill="{c["muted"]}"> · cumulative api calls</tspan></text>',
            f'  <text x="{W - 20}" y="26" text-anchor="end" font-size="11" fill="{c["muted"]}">[unconfigured]</text>',
            f'  <line x1="20" y1="38" x2="{W - 20}" y2="38" stroke="{c["border"]}" stroke-width="1"/>',
            f'  <rect x="20" y="46" width="{W - 40}" height="46" rx="4" fill="{c["panel"]}" stroke="{c["grid"]}"/>',
            f'  <text x="32" y="64" font-size="10.5"><tspan fill="{c["usage_accent"]}">$</tspan><tspan fill="{c["ink"]}"> export USAGE_STATS_URL="https://insightpro-api.einsia.ai/api/v1/..."</tspan></text>',
            f'  <text x="32" y="82" font-size="10.5" fill="{c["muted"]}"># server-side count by User-Agent: insightpro-core/* (no client telemetry; --kb stays local)</text>',
            f'  <text x="20" y="107" font-size="9.5" fill="{c["muted"]}">harnesses: {_esc(harness_list)}</text>',
            f'  <text x="{W - 20}" y="107" text-anchor="end" font-size="9.5" fill="{c["muted"]}">updated {_esc(updated_day)} utc</text>',
            '</svg>\n',
        ]
        return '\n'.join(parts)

    api_calls = _non_neg_int(totals.get('api_calls'))
    latest_api_calls = _non_neg_int(totals.get('latest_daily_api_calls'))
    last_7d_calls = _non_neg_int(totals.get('last_7d_api_calls'))
    latest_clients = _non_neg_int(totals.get('latest_daily_active_clients'))
    usage_days = _non_neg_int(totals.get('usage_days_tracked'))
    by_harness = _normalize_harness_counts(snaps.get('usage_by_harness'))

    meta_pairs = [
        ('calls', f'{api_calls:,}'),
        ('7d', f'{last_7d_calls:,}'),
        ('clients', f'{latest_clients:,}/d'),
    ]
    if by_harness:
        top_names = [k for k, _ in sorted(by_harness.items(), key=lambda kv: (-kv[1], kv[0]))[:3]]
        meta_pairs.append(('top', '/'.join(top_names)))

    usage_rows = [
        r for r in (stats_doc.get('daily') or [])
        if isinstance(r, dict) and _iso_date(r.get('date')) and (
            _non_neg_int(r.get('api_calls')) > 0 or _non_neg_int(r.get('active_clients')) > 0 or usage_days == 0
        )
    ]
    first_usage_date = min((_iso_date(r['date']) for r in usage_rows), default=first_date)
    latest_usage_date = max((_iso_date(r['date']) for r in usage_rows), default=latest_date)
    date_range = f'{first_usage_date}..{latest_usage_date}' if (first_usage_date and latest_usage_date) else (latest_usage_date or updated_day)
    points = _build_chart_points(usage_rows, cum_key='cumulative_api_calls', daily_key='api_calls')
    source_note = str(stats_doc.get('usage_source') or 'insightpro-api.einsia.ai')

    return _render_cumulative_svg(
        theme=theme,
        grad_id=f'usageGrad_{theme}',
        aria_label=f'{repo} cumulative api calls chart',
        repo=repo,
        metric_label='cumulative api calls',
        version=version,
        is_demo=is_demo,
        hero_total=api_calls,
        latest_daily=latest_api_calls,
        meta_pairs=meta_pairs,
        date_range=date_range,
        points=points,
        accent=c['usage_accent'],
        footer_left=f'source: {source_note} · UA insightpro-core/* · local --kb excluded',
        updated_day=updated_day,
    )


def generate_demo_preview(stats_doc):
    """Create a clearly marked 14-day synthetic growth + API usage preview anchored on live day 1."""
    base_totals = stats_doc.get('totals') or {}
    daily = stats_doc.get('daily') or []
    start_str = daily[0]['date'] if daily else _iso_date(base_totals.get('first_date')) or '2026-12-07'
    start_day = date.fromisoformat(start_str)
    first_clones = max(_non_neg_int(daily[0]['github_clones']) if daily else 0, 20)
    first_uniques = max(_non_neg_int(daily[0]['github_unique_cloners']) if daily else 0, 17)
    first_views = max(_non_neg_int(daily[0]['github_views']) if daily else 0, 4)

    sample_increments = [
        (first_clones, first_uniques, first_views, 64, 9),
        (35, 21, 29, 88, 12),
        (28, 19, 18, 112, 16),
        (42, 27, 24, 146, 21),
        (39, 25, 22, 175, 24),
        (56, 38, 35, 210, 29),
        (64, 44, 41, 264, 34),
        (58, 39, 36, 238, 31),
        (72, 48, 49, 312, 40),
        (96, 65, 62, 390, 49),
        (134, 88, 84, 468, 58),
        (148, 94, 91, 520, 64),
        (122, 79, 68, 495, 60),
        (141, 91, 77, 560, 68),
    ]
    sim_clones = []
    sim_views = []
    sim_usage_daily = []
    harness_totals = {'AGY': 0, 'Claude Code': 0, 'Codex': 0, 'DSH': 0, 'Qoder': 0}
    for offset, (c, u, v, calls, clients) in enumerate(sample_increments):
        day_str = (start_day + timedelta(days=offset)).isoformat()
        sim_clones.append({'timestamp': f'{day_str}T00:00:00Z', 'count': c, 'uniques': u})
        sim_views.append({'timestamp': f'{day_str}T00:00:00Z', 'count': v, 'uniques': max(1, (v * 2) // 3)})
        day_split = {
            'AGY': calls // 3,
            'Claude Code': calls // 4,
            'Codex': calls // 5,
            'DSH': calls // 8,
            'Qoder': calls - (calls // 3) - (calls // 4) - (calls // 5) - (calls // 8),
        }
        for k, val in day_split.items():
            harness_totals[k] += val
        sim_usage_daily.append({
            'date': day_str,
            'api_calls': calls,
            'active_clients': clients,
            'by_harness': day_split,
        })

    last_day = (start_day + timedelta(days=len(sample_increments) - 1)).isoformat()
    raw_meta = stats_doc.get('repo_meta') or {}
    repo_meta_arg = {
        'created_at': raw_meta.get('created_at') or start_str,
        'stargazers_count': max(_non_neg_int(raw_meta.get('stars')), 6),
        'forks_count': max(_non_neg_int(raw_meta.get('forks')), 0),
        'subscribers_count': max(_non_neg_int(raw_meta.get('watchers')), 0),
    }
    return merge_daily_stats(
        None,
        repo_meta=repo_meta_arg,
        clones_payload={
            'uniques': sum(x['uniques'] for x in sim_clones) * 9 // 10,
            'clones': sim_clones,
        },
        views_payload={
            'uniques': sum(x['uniques'] for x in sim_views) * 9 // 10,
            'views': sim_views,
        },
        usage_payload={
            'ok': True,
            'data': {
                'source': 'demo-synthetic',
                'daily': sim_usage_daily,
                'by_harness': harness_totals,
            },
        },
        repo=stats_doc.get('repo', DEFAULT_REPO),
        today_utc=last_day,
        updated_at=f'{last_day}T01:15:00Z',
        traffic_available=True,
        usage_available=True,
        usage_feed_healthy=True,
        usage_source='demo-synthetic',
        core_version=stats_doc.get('version'),
        is_demo=True,
    )


def build_shields_badges(stats_doc):
    """Build Shields.io v1 endpoint JSON documents for README badges."""
    totals = stats_doc.get('totals') or {}
    total_val = _non_neg_int(totals.get('cumulative_total'))
    clones_val = _non_neg_int(totals.get('github_clones'))
    clones_u14_raw = totals.get('github_unique_cloners_14d')
    clones_u14 = _non_neg_int(clones_u14_raw) if clones_u14_raw is not None else None
    uniques_sum = _non_neg_int(totals.get('cumulative_daily_unique_cloners'))
    views_val = _non_neg_int(totals.get('github_views'))
    usage_available = bool(stats_doc.get('usage_available', False))
    api_calls = _non_neg_int(totals.get('api_calls'))

    unique_badge = (
        {
            'schemaVersion': 1,
            'label': 'unique cloners (14d)',
            'message': f'{clones_u14:,}',
            'color': '6366f1',
        }
        if clones_u14 is not None
        else {
            'schemaVersion': 1,
            'label': 'unique cloners (daily sum)',
            'message': f'{uniques_sum:,}',
            'color': '6366f1',
        }
    )
    api_badge = (
        {
            'schemaVersion': 1,
            'label': 'API calls',
            'message': f'{api_calls:,}',
            'color': 'bc4c00',
        }
        if usage_available
        else {
            'schemaVersion': 1,
            'label': 'API usage',
            'message': 'unconfigured',
            'color': '656d76',
        }
    )
    return {
        'total.json': {
            'schemaVersion': 1,
            'label': 'InsightPro downloads',
            'message': f'{total_val:,}',
            'color': '10b981',
        },
        'clones.json': {
            'schemaVersion': 1,
            'label': 'GitHub clones',
            'message': f'{clones_val:,}',
            'color': '2563eb',
        },
        'unique-cloners.json': unique_badge,
        'views.json': {
            'schemaVersion': 1,
            'label': 'repo views',
            'message': f'{views_val:,}',
            'color': '0891b2',
        },
        'api-usage.json': api_badge,
    }


def _ensure_not_symlink_dir(path, label):
    if path.is_symlink():
        raise ValueError(f'Symlinked {label} directory is not allowed: {path}')


def write_outputs(out_dir, stats_doc):
    """Persist stats.json, light/dark SVG charts (downloads + usage), and Shields.io badges atomically."""
    out = Path(out_dir)
    _ensure_not_symlink_dir(out, 'output')
    for sub in ('data', 'charts', 'badges'):
        _ensure_not_symlink_dir(out / sub, sub)
    out.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out / 'data' / 'stats.json', json.dumps(stats_doc, indent=2, ensure_ascii=False) + '\n')
    atomic_write_text(out / 'charts' / 'downloads-light.svg', render_cumulative_svg(stats_doc, theme='light'))
    atomic_write_text(out / 'charts' / 'downloads-dark.svg', render_cumulative_svg(stats_doc, theme='dark'))
    atomic_write_text(out / 'charts' / 'usage-light.svg', render_usage_svg(stats_doc, theme='light'))
    atomic_write_text(out / 'charts' / 'usage-dark.svg', render_usage_svg(stats_doc, theme='dark'))
    for name, badge in build_shields_badges(stats_doc).items():
        atomic_write_text(out / 'badges' / name, json.dumps(badge, indent=2, ensure_ascii=False) + '\n')


def load_existing_private_report(path):
    """Load an optional prior private real-downloads ledger strictly if present."""
    ep = Path(path)
    if not ep.is_file():
        return None
    raw = ep.read_text(encoding='utf-8')
    if not raw.strip():
        raise ValueError(f'Existing private report is empty: {ep}')
    doc = json.loads(raw)
    if not isinstance(doc, dict) or not isinstance(doc.get('channels'), dict):
        raise ValueError(f'Existing private report has invalid schema: {ep}')
    return doc


def merge_private_download_report(
    existing_private,
    *,
    repo=DEFAULT_REPO,
    today_utc=None,
    updated_at=None,
    clones_payload=None,
    views_payload=None,
    releases_payload=None,
    npm_payload=None,
    popular_paths_payload=None,
    popular_referrers_payload=None,
    usage_payload=None,
    usage_source=None,
    release_asset_name='insightpro.zip',
    npm_package=None,
    core_version=None,
):
    """Build/update the internal real plugin downloads & traffic diagnostics ledger."""
    today = _iso_date(today_utc) or datetime.now(timezone.utc).strftime('%Y-%m-%d')
    now_iso = updated_at or datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    prev = existing_private if isinstance(existing_private, dict) else {}
    prev_ch = prev.get('channels') if isinstance(prev.get('channels'), dict) else {}
    prev_rel = prev_ch.get('agy_release') if isinstance(prev_ch.get('agy_release'), dict) else {}
    prev_npm = prev_ch.get('dsh_npm') if isinstance(prev_ch.get('dsh_npm'), dict) else {}
    prev_api = prev_ch.get('backend_api_usage') if isinstance(prev_ch.get('backend_api_usage'), dict) else {}
    prev_diag = prev.get('traffic_diagnostics') if isinstance(prev.get('traffic_diagnostics'), dict) else {}
    prev_paths = prev.get('popular_paths') if isinstance(prev.get('popular_paths'), dict) else {}
    prev_refs = prev.get('popular_referrers') if isinstance(prev.get('popular_referrers'), dict) else {}

    # 1. Release asset downloads (shared single-source-of-truth helper)
    rel_daily_deltas = {}
    if isinstance(prev.get('release_daily_deltas'), dict):
        for k, v in prev['release_daily_deltas'].items():
            day = _iso_date(k)
            if day:
                rel_daily_deltas[day] = _non_neg_int(v)
    existing_rel_daily_sum = sum(rel_daily_deltas.values())
    rel_state = _merge_release_assets(
        releases_payload,
        prev_rel,
        existing_rel_daily_sum,
        today,
        release_asset_name,
    )
    if rel_state['delta_today'] > 0:
        rel_daily_deltas[today] = rel_daily_deltas.get(today, 0) + rel_state['delta_today']

    # 2. DSH npm downloads
    npm_daily = {}
    if isinstance(prev_npm.get('daily'), dict):
        for k, v in prev_npm['daily'].items():
            day = _iso_date(k)
            if day:
                npm_daily[day] = _non_neg_int(v)
    npm_list = npm_payload.get('downloads') if isinstance(npm_payload, dict) else None
    if isinstance(npm_list, list):
        for entry in npm_list:
            if not isinstance(entry, dict):
                continue
            day = _iso_date(entry.get('day') or entry.get('date'))
            if not day:
                continue
            d_cnt = _non_neg_int(entry.get('downloads'))
            if d_cnt == 0 and day not in npm_daily:
                continue
            npm_daily[day] = max(npm_daily.get(day, 0), d_cnt)
    npm_cum = max(_non_neg_int(prev_npm.get('cumulative')), sum(npm_daily.values()))

    # 3. Backend API usage breakdown (private harness distribution when available)
    api_daily = {}
    if isinstance(prev_api.get('daily'), dict):
        for k, v in prev_api['daily'].items():
            day = _iso_date(k)
            if day and isinstance(v, dict):
                api_daily[day] = {
                    'api_calls': _non_neg_int(v.get('api_calls')),
                    'active_clients': _non_neg_int(v.get('active_clients')),
                    'by_harness': _normalize_harness_counts(v.get('by_harness')),
                }
    api_by_harness = _normalize_harness_counts(prev_api.get('by_harness'))
    parsed_usage = _parse_usage_payload(usage_payload) if usage_payload is not None else None
    if parsed_usage is not None:
        for entry in parsed_usage['daily']:
            day = entry['date']
            cur = api_daily.setdefault(day, {'api_calls': 0, 'active_clients': 0, 'by_harness': {}})
            cur['api_calls'] = max(cur['api_calls'], entry['api_calls'])
            cur['active_clients'] = max(cur['active_clients'], entry['active_clients'])
            for h_name, h_val in entry['by_harness'].items():
                cur['by_harness'][h_name] = max(cur['by_harness'].get(h_name, 0), h_val)
        for h_name, h_val in parsed_usage['by_harness'].items():
            api_by_harness[h_name] = max(api_by_harness.get(h_name, 0), h_val)
    daily_h_sum = {}
    for row in api_daily.values():
        for h_name, h_val in row['by_harness'].items():
            daily_h_sum[h_name] = daily_h_sum.get(h_name, 0) + h_val
    for h_name, h_val in daily_h_sum.items():
        api_by_harness[h_name] = max(api_by_harness.get(h_name, 0), h_val)
    api_active_days = [d for d in sorted(api_daily.keys()) if api_daily[d]['api_calls'] > 0 or api_daily[d]['active_clients'] > 0]
    api_cum = max(_non_neg_int(prev_api.get('cumulative_api_calls')), sum(v['api_calls'] for v in api_daily.values()))
    api_latest_clients = api_daily[api_active_days[-1]]['active_clients'] if api_active_days else _non_neg_int(prev_api.get('latest_daily_active_clients'))
    api_available = bool(parsed_usage is not None or api_active_days or prev_api.get('available'))
    api_source = usage_source or (parsed_usage['source'] if parsed_usage else None) or prev_api.get('source')

    # 4. Repo traffic diagnostics (clones/views ratios to spot scanner spikes)
    diag_daily = {}
    if isinstance(prev_diag.get('daily'), dict):
        for k, v in prev_diag['daily'].items():
            day = _iso_date(k)
            if day and isinstance(v, dict):
                diag_daily[day] = {
                    'clones': _non_neg_int(v.get('clones')),
                    'unique_cloners': _non_neg_int(v.get('unique_cloners')),
                    'views': _non_neg_int(v.get('views')),
                    'unique_visitors': _non_neg_int(v.get('unique_visitors')),
                    'clones_per_view_ratio': None,
                }
    if isinstance(clones_payload, dict) and isinstance(clones_payload.get('clones'), list):
        for entry in clones_payload['clones']:
            if not isinstance(entry, dict):
                continue
            day = _iso_date(entry.get('timestamp') or entry.get('date'))
            if not day:
                continue
            cur = diag_daily.setdefault(day, {'clones': 0, 'unique_cloners': 0, 'views': 0, 'unique_visitors': 0, 'clones_per_view_ratio': None})
            cur['clones'] = max(cur['clones'], _non_neg_int(entry.get('count')))
            cur['unique_cloners'] = max(cur['unique_cloners'], _non_neg_int(entry.get('uniques')))
    if isinstance(views_payload, dict) and isinstance(views_payload.get('views'), list):
        for entry in views_payload['views']:
            if not isinstance(entry, dict):
                continue
            day = _iso_date(entry.get('timestamp') or entry.get('date'))
            if not day:
                continue
            cur = diag_daily.setdefault(day, {'clones': 0, 'unique_cloners': 0, 'views': 0, 'unique_visitors': 0, 'clones_per_view_ratio': None})
            cur['views'] = max(cur['views'], _non_neg_int(entry.get('count')))
            cur['unique_visitors'] = max(cur['unique_visitors'], _non_neg_int(entry.get('uniques')))
    for cur in diag_daily.values():
        cur['clones_per_view_ratio'] = round(cur['clones'] / cur['views'], 2) if cur['views'] > 0 else None

    if isinstance(clones_payload, dict) and clones_payload.get('count') is not None:
        latest_14d_clones = _non_neg_int(clones_payload.get('count'))
    elif isinstance(clones_payload, dict) and isinstance(clones_payload.get('clones'), list):
        latest_14d_clones = sum(_non_neg_int(e.get('count')) for e in clones_payload['clones'] if isinstance(e, dict))
    else:
        latest_14d_clones = _non_neg_int(prev_diag.get('latest_14d_clones'))
    if isinstance(clones_payload, dict) and clones_payload.get('uniques') is not None:
        latest_14d_u_cloners = _non_neg_int(clones_payload.get('uniques'))
    elif prev_diag.get('latest_14d_unique_cloners') is not None:
        latest_14d_u_cloners = _non_neg_int(prev_diag.get('latest_14d_unique_cloners'))
    else:
        latest_14d_u_cloners = None

    if isinstance(views_payload, dict) and views_payload.get('count') is not None:
        latest_14d_views = _non_neg_int(views_payload.get('count'))
    elif isinstance(views_payload, dict) and isinstance(views_payload.get('views'), list):
        latest_14d_views = sum(_non_neg_int(e.get('count')) for e in views_payload['views'] if isinstance(e, dict))
    else:
        latest_14d_views = _non_neg_int(prev_diag.get('latest_14d_views'))
    if isinstance(views_payload, dict) and views_payload.get('uniques') is not None:
        latest_14d_u_visitors = _non_neg_int(views_payload.get('uniques'))
    elif prev_diag.get('latest_14d_unique_visitors') is not None:
        latest_14d_u_visitors = _non_neg_int(prev_diag.get('latest_14d_unique_visitors'))
    else:
        latest_14d_u_visitors = None
    latest_cpv = round(latest_14d_clones / latest_14d_views, 2) if latest_14d_views > 0 else None

    # 5. Popular paths snapshots (idempotent max merge by path)
    path_snapshots = {}
    if isinstance(prev_paths.get('snapshots'), dict):
        for day_k, entries in prev_paths['snapshots'].items():
            d = _iso_date(day_k)
            if d and isinstance(entries, list):
                path_snapshots[d] = entries
    max_by_path = {}
    if isinstance(prev_paths.get('max_observed_by_path'), dict):
        for p_key, val in prev_paths['max_observed_by_path'].items():
            if isinstance(p_key, str) and p_key.strip() and isinstance(val, dict):
                max_by_path[p_key] = {
                    'category': str(val.get('category') or _classify_repo_path(p_key)),
                    'count': _non_neg_int(val.get('count')),
                    'uniques': _non_neg_int(val.get('uniques')),
                }
    if isinstance(popular_paths_payload, list):
        snap_rows = []
        for entry in popular_paths_payload:
            if not isinstance(entry, dict):
                continue
            p_norm = _normalize_repo_path(entry.get('path'))
            if not p_norm:
                continue
            cat = _classify_repo_path(p_norm)
            cnt = _non_neg_int(entry.get('count'))
            uniq = _non_neg_int(entry.get('uniques'))
            snap_rows.append({'path': p_norm, 'category': cat, 'count': cnt, 'uniques': uniq})
            cur = max_by_path.get(p_norm, {'category': cat, 'count': 0, 'uniques': 0})
            max_by_path[p_norm] = {
                'category': cat,
                'count': max(cur['count'], cnt),
                'uniques': max(cur['uniques'], uniq),
            }
        snap_rows.sort(key=lambda r: (-r['count'], r['path']))
        path_snapshots[today] = snap_rows
    by_category = {}
    for info in max_by_path.values():
        cat = info['category']
        cb = by_category.setdefault(cat, {'count': 0, 'uniques_sum': 0, 'paths': 0})
        cb['count'] += info['count']
        cb['uniques_sum'] += info['uniques']
        cb['paths'] += 1

    # 6. Popular referrers snapshots (idempotent max merge by referrer)
    ref_snapshots = {}
    if isinstance(prev_refs.get('snapshots'), dict):
        for day_k, entries in prev_refs['snapshots'].items():
            d = _iso_date(day_k)
            if d and isinstance(entries, list):
                ref_snapshots[d] = entries
    max_by_ref = {}
    if isinstance(prev_refs.get('max_observed_by_referrer'), dict):
        for r_key, val in prev_refs['max_observed_by_referrer'].items():
            if isinstance(r_key, str) and r_key.strip() and isinstance(val, dict):
                max_by_ref[r_key] = {
                    'count': _non_neg_int(val.get('count')),
                    'uniques': _non_neg_int(val.get('uniques')),
                }
    if isinstance(popular_referrers_payload, list):
        snap_refs = []
        for entry in popular_referrers_payload:
            if not isinstance(entry, dict):
                continue
            r_raw = str(entry.get('referrer') or '').strip()
            if not r_raw:
                continue
            cnt = _non_neg_int(entry.get('count'))
            uniq = _non_neg_int(entry.get('uniques'))
            snap_refs.append({'referrer': r_raw, 'count': cnt, 'uniques': uniq})
            cur = max_by_ref.get(r_raw, {'count': 0, 'uniques': 0})
            max_by_ref[r_raw] = {'count': max(cur['count'], cnt), 'uniques': max(cur['uniques'], uniq)}
        snap_refs.sort(key=lambda r: (-r['count'], r['referrer']))
        ref_snapshots[today] = snap_refs

    return {
        'schema_version': 1,
        'repo': repo,
        'version': core_version or _read_core_version(),
        'updated_at': now_iso,
        'channels': {
            'agy_release': {
                'baseline': rel_state['baseline'],
                'cumulative': rel_state['cumulative'],
                'last_observed_date': rel_state['last_observed_date'],
                'last_delta_interval': rel_state['last_delta_interval'],
                'asset_name': release_asset_name or 'insightpro.zip',
                'assets': rel_state['assets'],
                'asset_tags': rel_state['asset_tags'],
                'by_tag': rel_state['by_tag'],
            },
            'dsh_npm': {
                'package': npm_package or prev_npm.get('package'),
                'cumulative': npm_cum,
                'daily': dict(sorted(npm_daily.items())),
            },
            'backend_api_usage': {
                'available': api_available,
                'source': api_source,
                'cumulative_api_calls': api_cum,
                'latest_daily_active_clients': api_latest_clients,
                'by_harness': dict(sorted(api_by_harness.items())),
                'daily': dict(sorted(api_daily.items())),
            },
        },
        'traffic_diagnostics': {
            'latest_14d_clones': latest_14d_clones,
            'latest_14d_unique_cloners': latest_14d_u_cloners,
            'latest_14d_views': latest_14d_views,
            'latest_14d_unique_visitors': latest_14d_u_visitors,
            'latest_14d_clones_per_view': latest_cpv,
            'daily': dict(sorted(diag_daily.items())),
        },
        'popular_paths': {
            'snapshots': dict(sorted(path_snapshots.items())),
            'max_observed_by_path': dict(sorted(max_by_path.items())),
            'by_category': dict(sorted(by_category.items())),
        },
        'popular_referrers': {
            'snapshots': dict(sorted(ref_snapshots.items())),
            'max_observed_by_referrer': dict(sorted(max_by_ref.items())),
        },
        'release_daily_deltas': dict(sorted(rel_daily_deltas.items())),
    }


def render_private_report_markdown(private_doc):
    """Render a terse internal Markdown summary of real plugin downloads & traffic."""
    ch = private_doc.get('channels') or {}
    rel = ch.get('agy_release') or {}
    npm = ch.get('dsh_npm') or {}
    api = ch.get('backend_api_usage') or {}
    diag = private_doc.get('traffic_diagnostics') or {}
    paths = private_doc.get('popular_paths') or {}
    refs = private_doc.get('popular_referrers') or {}

    lines = [
        f"# Real Plugin Downloads (Unlisted) — {private_doc.get('repo', DEFAULT_REPO)}",
        '',
        "- **Visibility**: Actions Artifact — NOT published to `stats` branch or `README.md` (note: on public repos, GitHub Actions artifacts are readable by signed-in GitHub users, not anonymous visitors)",
        f"- **Version**: `v{private_doc.get('version') or _read_core_version()}`",
        f"- **Updated**: `{private_doc.get('updated_at', '')}`",
        '',
        '## Real Tracked Channels',
        '',
        '| Channel | Cumulative | Notes |',
        '| :--- | ---: | :--- |',
        f"| AGY Release (`{_md_cell(rel.get('asset_name', 'insightpro.zip'))}`) | {_non_neg_int(rel.get('cumulative')):,} | Published releases only (excludes drafts) |",
        f"| DSH npm (`{_md_cell(npm.get('package') or 'unset')}`) | {_non_neg_int(npm.get('cumulative')):,} | Optional public npm package |",
        f"| Backend API Usage (`insightpro-core/*`) | {_non_neg_int(api.get('cumulative_api_calls')):,} | {'Active feed' if api.get('available') else 'Unconfigured (set USAGE_STATS_URL)'} |",
        '',
    ]

    by_tag = rel.get('by_tag') or {}
    if by_tag:
        lines.extend(['### AGY Release Downloads by Tag', '', '| Tag | Downloads |', '| :--- | ---: |'])
        for tag, cnt in sorted(by_tag.items()):
            lines.append(f'| `{_md_cell(tag)}` | {_non_neg_int(cnt):,} |')
        lines.append('')

    by_h = api.get('by_harness') or {}
    if by_h:
        lines.extend(['### Backend API Calls by Harness', '', '| Harness | Calls |', '| :--- | ---: |'])
        for h_name, cnt in sorted(by_h.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f'| `{_md_cell(h_name)}` | {_non_neg_int(cnt):,} |')
        lines.append('')

    u_cloners = diag.get('latest_14d_unique_cloners')
    u_visitors = diag.get('latest_14d_unique_visitors')
    cpv = diag.get('latest_14d_clones_per_view')
    lines.extend([
        '## Repo Traffic Diagnostics (14d Window)',
        '',
        f"- Clones: **{_non_neg_int(diag.get('latest_14d_clones')):,}** (unique: `{u_cloners if u_cloners is not None else 'n/a'}`)",
        f"- Views: **{_non_neg_int(diag.get('latest_14d_views')):,}** (unique: `{u_visitors if u_visitors is not None else 'n/a'}`)",
        f"- Clones / View ratio: `{cpv if cpv is not None else 'n/a'}` (elevated spikes often indicate scanner/bot sweeps)",
        '',
    ])

    by_cat = paths.get('by_category') or {}
    if by_cat:
        lines.extend(['## Popular Paths by Category (max observed per path)', '', '| Category | Views | Unique sum | Distinct paths |', '| :--- | ---: | ---: | ---: |'])
        for cat, info in sorted(by_cat.items(), key=lambda kv: (-kv[1].get('count', 0), kv[0])):
            lines.append(f"| `{_md_cell(cat)}` | {_non_neg_int(info.get('count')):,} | {_non_neg_int(info.get('uniques_sum')):,} | {_non_neg_int(info.get('paths'))} |")
        lines.append('')

    max_paths = paths.get('max_observed_by_path') or {}
    if max_paths:
        lines.extend(['### Top 10 Paths', '', '| Path | Category | Views | Uniques |', '| :--- | :--- | ---: | ---: |'])
        for p_key, info in sorted(max_paths.items(), key=lambda kv: (-kv[1].get('count', 0), kv[0]))[:10]:
            lines.append(f"| `{_md_cell(p_key)}` | `{_md_cell(info.get('category', 'other'))}` | {_non_neg_int(info.get('count')):,} | {_non_neg_int(info.get('uniques')):,} |")
        lines.append('')

    max_refs = refs.get('max_observed_by_referrer') or {}
    if max_refs:
        lines.extend(['## Top Referrers', '', '| Referrer | Views | Uniques |', '| :--- | ---: | ---: |'])
        for r_key, info in sorted(max_refs.items(), key=lambda kv: (-kv[1].get('count', 0), kv[0]))[:10]:
            lines.append(f"| `{_md_cell(r_key)}` | {_non_neg_int(info.get('count')):,} | {_non_neg_int(info.get('uniques')):,} |")
        lines.append('')

    return '\n'.join(lines).rstrip() + '\n'


def write_private_outputs(private_out_dir, private_doc):
    """Persist unlisted real-downloads JSON and Markdown report atomically."""
    out = Path(private_out_dir)
    _ensure_not_symlink_dir(out, 'private output')
    out.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out / 'real-plugin-downloads.json', json.dumps(private_doc, indent=2, ensure_ascii=False) + '\n')
    atomic_write_text(out / 'real-plugin-downloads.md', render_private_report_markdown(private_doc))


def load_existing_checkpoint(path, *, required=False):
    """Load an existing checkpoint strictly so corruption or unexpected absence never wipes history."""
    ep = Path(path)
    if not ep.is_file():
        if required:
            raise FileNotFoundError(f'Required stats checkpoint is missing on existing stats branch: {ep}')
        return None
    raw = ep.read_text(encoding='utf-8')
    if not raw.strip():
        raise ValueError(f'Existing stats checkpoint is empty: {ep}')
    doc = json.loads(raw)
    if not isinstance(doc, dict) or not isinstance(doc.get('daily'), list):
        raise ValueError(f'Existing stats checkpoint has invalid schema: {ep}')
    return doc


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--repo', default=DEFAULT_REPO, help='GitHub owner/repo')
    ap.add_argument('--existing', default='', help='Optional existing data/stats.json to merge incrementally')
    ap.add_argument('--require-existing', action='store_true', help='Fail non-zero if --existing file does not exist')
    ap.add_argument('--out-dir', required=True, help='Output directory for stats branch or local preview')
    ap.add_argument('--npm-package', default='', help='Optional npm package name (Phase 2 DSH)')
    ap.add_argument('--release-asset-name', default='insightpro.zip', help='Release asset filename to count')
    ap.add_argument('--token-env', default='TRAFFIC_PAT', help='Primary env var for GitHub Traffic PAT')
    ap.add_argument('--usage-url', default=None, help='Optional HTTPS URL for Phase 2 API usage aggregate JSON')
    ap.add_argument('--usage-token-env', default='USAGE_STATS_TOKEN', help='Optional env var for usage feed bearer token')
    ap.add_argument('--strict-traffic', action='store_true', help='Fail non-zero if GitHub Traffic API clones or views fail')
    ap.add_argument('--strict-usage', action='store_true', help='Fail non-zero if configured --usage-url fails or is invalid')
    ap.add_argument('--public-clones-only', action='store_true', help='Exclude release/npm counts from public stats/SVG outputs')
    ap.add_argument('--private-out', default='', help='Optional directory outside --out-dir for collaborator-only real-download report')
    ap.add_argument('--private-existing', default='', help='Optional prior real-plugin-downloads.json to merge incrementally')
    ap.add_argument('--demo-preview', action='store_true', help='Local preview only: synthesize a 14-day growth + usage curve')
    args = ap.parse_args(argv)

    private_out = args.private_out.strip()
    if private_out:
        pub_root = Path(args.out_dir).resolve()
        priv_root = Path(private_out).resolve()
        if priv_root == pub_root or pub_root in priv_root.parents or priv_root in pub_root.parents:
            print(
                f'Error: --private-out ({priv_root}) and public --out-dir ({pub_root}) must be disjoint directories',
                file=sys.stderr,
            )
            return 5

    existing_doc = None
    if args.existing:
        try:
            existing_doc = load_existing_checkpoint(args.existing, required=args.require_existing)
        except (ValueError, json.JSONDecodeError, OSError) as exc:
            print(f'Error: {exc}', file=sys.stderr)
            return 3

    existing_private = None
    if args.private_existing:
        try:
            existing_private = load_existing_private_report(args.private_existing)
        except (ValueError, json.JSONDecodeError, OSError) as exc:
            print(f'Error: {exc}', file=sys.stderr)
            return 3

    traffic_token = os.environ.get(args.token_env) or ''
    if not traffic_token and args.token_env == 'TRAFFIC_PAT':
        traffic_token = os.environ.get('TRAFFIC_PAT') or ''
    public_token = traffic_token or os.environ.get('GITHUB_TOKEN') or ''
    if not traffic_token and os.environ.get('GITHUB_TOKEN'):
        traffic_token = os.environ['GITHUB_TOKEN']

    usage_url_raw = args.usage_url if args.usage_url is not None else os.environ.get('USAGE_STATS_URL', '')
    usage_url = str(usage_url_raw).strip() or None
    usage_token = os.environ.get(args.usage_token_env) or ''

    npm_pkg = args.npm_package.strip() or None
    try:
        fetched = fetch_all_sources(
            args.repo,
            token=public_token,
            traffic_token=traffic_token,
            npm_package=npm_pkg,
            usage_url=usage_url,
            usage_token=usage_token,
            include_traffic_details=bool(private_out),
        )
    except InvalidUsageUrlError as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 4
    except ValueError as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 2

    repo_res = fetched['repo']
    clones_res = fetched['clones']
    views_res = fetched['views']
    rel_res = fetched['releases']
    npm_res = fetched.get('npm') or {}
    usage_res = fetched.get('usage')
    paths_res = fetched.get('popular_paths') or {}
    refs_res = fetched.get('popular_referrers') or {}

    if not repo_res['ok']:
        print(f"Warning: repo metadata fetch failed ({repo_res.get('error')})", file=sys.stderr)
    if not rel_res['ok']:
        print(f"Warning: releases fetch failed ({rel_res.get('error') or 'error'})", file=sys.stderr)
    if npm_pkg and not npm_res.get('ok'):
        print(f"Warning: npm downloads fetch failed ({npm_res.get('error') or 'error'})", file=sys.stderr)
    if private_out and not paths_res.get('ok'):
        print(f"Warning: traffic/popular/paths fetch failed ({paths_res.get('error') or 'error'})", file=sys.stderr)
    if private_out and not refs_res.get('ok'):
        print(f"Warning: traffic/popular/referrers fetch failed ({refs_res.get('error') or 'error'})", file=sys.stderr)
    traffic_ok = bool(clones_res['ok'] and views_res['ok'])
    traffic_err = None
    if not clones_res['ok']:
        traffic_err = f"traffic/clones returned {clones_res.get('error') or 'error'}"
    elif not views_res['ok']:
        traffic_err = f"traffic/views returned {views_res.get('error') or 'error'}"
    if not traffic_ok:
        print(f'Warning: {traffic_err}', file=sys.stderr)
        if args.strict_traffic:
            return 2

    usage_payload = None
    usage_feed_healthy = False
    usage_err = None
    if usage_url:
        if not usage_res or not usage_res['ok']:
            usage_err = f"usage endpoint returned {(usage_res or {}).get('error') or 'error'}"
            print(f'Warning: {usage_err}', file=sys.stderr)
            if args.strict_usage:
                return 4
        else:
            try:
                usage_payload = _parse_usage_payload(usage_res.get('data'))
                usage_feed_healthy = True
            except ValueError as exc:
                usage_err = f'usage payload invalid: {exc}'
                print(f'Warning: {usage_err}', file=sys.stderr)
                if args.strict_usage:
                    return 4

    stats_doc = merge_daily_stats(
        existing_doc,
        repo_meta=repo_res.get('data'),
        clones_payload=clones_res.get('data'),
        views_payload=views_res.get('data'),
        releases_payload=None if args.public_clones_only else rel_res.get('data'),
        npm_payload=None if args.public_clones_only else npm_res.get('data'),
        repo=args.repo,
        traffic_available=traffic_ok,
        traffic_error=traffic_err,
        usage_payload=usage_payload,
        usage_feed_healthy=usage_feed_healthy,
        usage_error=usage_err,
        npm_package=None if args.public_clones_only else npm_pkg,
        release_asset_name=args.release_asset_name.strip(),
        public_clones_only=args.public_clones_only,
    )

    if args.demo_preview:
        stats_doc = generate_demo_preview(stats_doc)

    write_outputs(args.out_dir, stats_doc)
    if private_out:
        private_doc = merge_private_download_report(
            existing_private,
            repo=args.repo,
            clones_payload=clones_res.get('data'),
            views_payload=views_res.get('data'),
            releases_payload=rel_res.get('data'),
            npm_payload=npm_res.get('data'),
            popular_paths_payload=paths_res.get('data'),
            popular_referrers_payload=refs_res.get('data'),
            usage_payload=usage_payload,
            release_asset_name=args.release_asset_name.strip(),
            npm_package=npm_pkg,
        )
        write_private_outputs(private_out, private_doc)
    totals = stats_doc['totals']
    mode_tag = 'DEMO PREVIEW' if stats_doc['is_demo'] else 'LIVE'
    u14 = totals['github_unique_cloners_14d']
    u14_str = 'none' if u14 is None else str(u14)
    print(
        f"[{mode_tag}] repo={stats_doc['repo']} days={totals['days_tracked']} "
        f"cumulative_total={totals['cumulative_total']} unique_cloners_14d={u14_str} "
        f"unique_cloners_sum={totals['cumulative_daily_unique_cloners']} "
        f"api_calls={totals['api_calls']} usage_available={stats_doc['usage_available']}"
    )
    return 0


if __name__ == '__main__':
    sys.exit(main())
