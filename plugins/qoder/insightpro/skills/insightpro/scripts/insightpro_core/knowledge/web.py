"""Public scholarly search, forward-citation lookup, and bounded source reading with ledger integration."""
from html.parser import HTMLParser
import json
import math
import os
from pathlib import Path
import posixpath
import re
import subprocess
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen as _STDLIB_URLOPEN
import xml.etree.ElementTree as ET

urlopen = _STDLIB_URLOPEN

from .. import CORE_VERSION
from ..evidence.ledger import canonical_arxiv_id, canonical_doi
from ..utils import (
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    ensure_within,
    locked_file,
    read_json,
    redact_secrets,
    redact_value,
    sha256_bytes,
)

MAX_BYTES = 12_000_000
MAX_EXTRACTED_CHARS = 4_000_000
ATOM_NS = {'a': 'http://www.w3.org/2005/Atom', 'x': 'http://arxiv.org/schemas/atom'}


class UnsafeUrlError(ValueError):
    """Raised when a URL violates public HTTPS / origin policy."""


def _openalex_base():
    return os.environ.get('INSIGHTPRO_OPENALEX_BASE', 'https://api.openalex.org').rstrip('/')


def _s2_base():
    return os.environ.get('INSIGHTPRO_S2_BASE', 'https://api.semanticscholar.org/graph/v1/paper').rstrip('/')


def _arxiv_base():
    return os.environ.get('INSIGHTPRO_ARXIV_BASE', 'https://export.arxiv.org/api/query').rstrip('/')


def _crossref_base():
    return os.environ.get('INSIGHTPRO_CROSSREF_BASE', 'https://api.crossref.org/works').rstrip('/')


def _datacite_base():
    return os.environ.get('INSIGHTPRO_DATACITE_BASE', 'https://api.datacite.org/dois').rstrip('/')


_OVERRIDE_ENV_VARS = (
    'INSIGHTPRO_OPENALEX_BASE',
    'INSIGHTPRO_S2_BASE',
    'INSIGHTPRO_ARXIV_BASE',
    'INSIGHTPRO_CROSSREF_BASE',
    'INSIGHTPRO_DATACITE_BASE',
)


def _origin_key(parts):
    """Return normalized `(scheme, hostname, effective_port)` tuple for origin comparison, or None."""
    scheme = (parts.scheme or '').lower()
    host = (parts.hostname or '').strip().lower()
    if not scheme or not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == 'https' else (80 if scheme == 'http' else None)
    if port is None:
        return None
    return (scheme, host, int(port))


def _allowed_override_origins():
    """Return only explicitly configured INSIGHTPRO_*_BASE override origins as `(scheme, host, port)`."""
    out = set()
    for env_name in _OVERRIDE_ENV_VARS:
        raw = os.environ.get(env_name, '').strip()
        if not raw:
            continue
        key = _origin_key(urlsplit(raw))
        if key is not None:
            out.add(key)
    return out


def _throttle_dir():
    base = Path(os.environ.get('INSIGHTPRO_THROTTLE_DIR') or (Path(tempfile.gettempdir()) / 'insightpro-throttle'))
    base.mkdir(parents=True, exist_ok=True)
    return base


def _reading_cache_dir(task_dir=None, out_dir=None):
    if task_dir is not None:
        return ensure_within(Path(task_dir) / 'evidence' / 'reading_cache', Path(task_dir).resolve())
    if out_dir is not None:
        return Path(out_dir) / 'reading_cache'
    reading_out = os.environ.get('INSIGHTPRO_READING_OUT')
    if reading_out:
        return Path(reading_out) / 'reading_cache'
    return None


def https_upgrade(url):
    """Rewrite a plain ``http://`` URL to ``https://`` (scheme only, everything else unchanged).

    Scholarly indexes still hand out http links (arXiv Atom ids such as ``http://arxiv.org/abs/...``,
    Crossref ``http://dx.doi.org/...``, some OpenAlex landing pages). Fetching them over HTTPS keeps the
    HTTPS-only source policy while letting agents fetch result URLs exactly as returned. Override origins
    (local mirrors and tests configured through the ``INSIGHTPRO_*_BASE`` variables) are left untouched.
    """
    text = str(url or '').strip()
    parts = urlsplit(text)
    if parts.scheme.lower() != 'http' or not parts.netloc:
        return text
    origin = _origin_key(parts)
    if origin is not None and origin in _allowed_override_origins():
        return text
    return urlunsplit(('https', parts.netloc, parts.path, parts.query, parts.fragment))


def _https_paper(row):
    """Copy of a result row with its link fields upgraded by https_upgrade()."""
    if not isinstance(row, dict):
        return row
    out = dict(row)
    for key in ('url', 'pdf_url', 'landing_page_url'):
        if isinstance(out.get(key), str):
            out[key] = https_upgrade(out[key])
    return out


def _validate_public_url(url):
    """Match InsightPro/tools/web_search.py: require an HTTPS public URL (unless an explicit INSIGHTPRO_*_BASE override)."""
    parts = urlsplit(str(url or '').strip())
    if not parts.scheme or not parts.netloc or parts.username or parts.password:
        raise UnsafeUrlError(f'Unsafe or malformed public URL: {url}')
    origin = _origin_key(parts)
    if origin is not None and origin in _allowed_override_origins():
        return
    if parts.scheme.lower() != 'https':
        raise UnsafeUrlError(f'An HTTPS public source URL is required: {url}')


def _prepare_request_url(url):
    """Convert non-ASCII IDNA hostnames to ASCII punycode so HTTP Host headers never raise UnicodeEncodeError."""
    raw = str(url or '').strip()
    parts = urlsplit(raw)
    host = parts.hostname or ''
    if not host or host.isascii():
        return raw
    try:
        ascii_host = host.encode('idna').decode('ascii').lower()
    except UnicodeError as exc:
        raise UnsafeUrlError(f'Invalid internationalized hostname {host!r}: {exc}') from exc
    host_netloc = f'[{ascii_host}]' if ':' in ascii_host else ascii_host
    try:
        port = parts.port
    except ValueError as exc:
        raise UnsafeUrlError(f'Unsafe or malformed public URL: {url}') from exc
    netloc = f'{host_netloc}:{port}' if port is not None else host_netloc
    return urlunsplit((parts.scheme.lower(), netloc, parts.path, parts.query, parts.fragment))


def _should_skip_localhost_throttle(url):
    if os.environ.get('INSIGHTPRO_FORCE_ARXIV_THROTTLE') == '1':
        return False
    if not url:
        return False
    host = (urlsplit(str(url)).hostname or '').strip('[]').lower()
    return host in ('127.0.0.1', 'localhost', '::1')


def _parse_positive_finite(raw, default):
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val) or val < 0:
        return default
    return val


def _wait_arxiv_throttle(url=None, *, max_wait=120.0):
    """Reserve the next arXiv request slot under a tiny lock, then sleep outside the lock."""
    if _should_skip_localhost_throttle(url):
        return
    tdir = _throttle_dir()
    slot_file = ensure_within(tdir / 'arxiv_slot.next', tdir)
    lock = ensure_within(tdir / 'arxiv_slot.lock', tdir)
    gap = _parse_positive_finite(os.environ.get('INSIGHTPRO_ARXIV_GAP_SECONDS', '3.5'), 3.5)
    limit = _parse_positive_finite(max_wait, 120.0)
    deadline = time.monotonic() + limit
    waited = 0.0
    slot = None
    while True:
        with locked_file(lock):
            now = time.time()
            nxt = _parse_positive_finite(
                slot_file.read_text(encoding='utf-8').strip() if slot_file.is_file() else '0.0',
                0.0,
            )
            if nxt - now <= limit or waited >= limit or time.monotonic() >= deadline:
                slot = now if nxt - now > limit else max(now, nxt)
                atomic_write_text(slot_file, f'{slot + gap:.6f}\n')
                break
        step = min(1.0, max(0.05, limit - waited, deadline - time.monotonic()))
        time.sleep(step)
        waited += step
    wait = slot - time.time()
    if wait > 0:
        time.sleep(wait)


def _strip_api_key_param(url):
    parts = urlsplit(str(url or ''))
    if not parts.query:
        return str(url or '')
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() != 'api_key']
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))


def _attach_provider_auth(req_url):
    """Attach optional provider API credentials on the outbound wire URL only."""
    oa_key = os.environ.get('OPENALEX_API_KEY', '').strip()
    if not oa_key:
        return req_url, ''
    parts = urlsplit(req_url)
    oa_parts = urlsplit(_prepare_request_url(_openalex_base()))
    oa_origin = _origin_key(oa_parts)
    oa_norm_path = posixpath.normpath(oa_parts.path or '/')
    req_norm_path = posixpath.normpath(parts.path or '/')
    path_matches = (
        oa_norm_path in ('/', '')
        or req_norm_path == oa_norm_path
        or req_norm_path.startswith(oa_norm_path.rstrip('/') + '/')
    )
    if oa_origin is not None and _origin_key(parts) == oa_origin and path_matches:
        query_items = parse_qsl(parts.query, keep_blank_values=True)
        if not any(k.lower() == 'api_key' for k, _ in query_items):
            query_items.append(('api_key', oa_key))
            wire_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query_items), parts.fragment))
            return wire_url, oa_key
    return req_url, ''


def _scrub_secret_text(value, secrets=()):
    if value is None:
        return ''
    if isinstance(secrets, str):
        secrets = (secrets,) if secrets else ()
    cleaned = redact_secrets(str(value))
    for sec in secrets:
        if sec:
            cleaned = cleaned.replace(sec, '[REDACTED]')
    return cleaned


def _scrub_exception_secrets(exc, secrets=()):
    for attr in ('url', 'filename', 'msg'):
        val = getattr(exc, attr, None)
        if isinstance(val, str) and val:
            setattr(exc, attr, _scrub_secret_text(val, secrets))
    if isinstance(exc, URLError) and not isinstance(exc, HTTPError):
        reason = getattr(exc, 'reason', None)
        if isinstance(reason, str):
            exc.reason = _scrub_secret_text(reason, secrets)
    if getattr(exc, 'args', None):
        exc.args = tuple(_scrub_secret_text(a, secrets) if isinstance(a, str) else a for a in exc.args)


class _SafeRedirectHandler(HTTPRedirectHandler):
    """Validate redirects cleanly, contain provider credentials to their origin/path, and throttle redirected arXiv hits."""

    def __init__(self, *, arxiv_mode=False, throttled_urls=None, secrets=None):
        super().__init__()
        self.arxiv_mode = arxiv_mode
        self.throttled_urls = throttled_urls if throttled_urls is not None else set()
        self.secrets = secrets if secrets is not None else []

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        nxt = super().redirect_request(req, fp, code, msg, headers, newurl)
        if nxt is None:
            return None
        clean_target = _strip_api_key_param(nxt.full_url)
        _validate_public_url(clean_target)
        prep_target = _prepare_request_url(clean_target)
        wire_target, secret = _attach_provider_auth(prep_target)
        if secret and secret not in self.secrets:
            self.secrets.append(secret)
        if (self.arxiv_mode or _is_arxiv_url(prep_target)) and not _should_skip_localhost_throttle(prep_target):
            if prep_target not in self.throttled_urls:
                _wait_arxiv_throttle(url=wire_target)
                self.throttled_urls.add(prep_target)
        return Request(
            wire_target,
            data=nxt.data,
            headers=dict(nxt.header_items()),
            origin_req_host=nxt.origin_req_host,
            unverifiable=nxt.unverifiable,
            method=nxt.get_method(),
        )


def _is_arxiv_url(url):
    parts = urlsplit(str(url or ''))
    if 'arxiv' in parts.path.lower() or 'arxiv.org' in (parts.hostname or '').lower():
        return True
    arx_parts = urlsplit(_prepare_request_url(_arxiv_base()))
    return bool(arx_parts.netloc and _origin_key(parts) == _origin_key(arx_parts) and parts.path.startswith(arx_parts.path))


def download_source(url, *, ledger=None, source_type='web', title=None, timeout=60, is_arxiv=False):
    """Download an HTTPS source (<= 12 MB) enforcing HTTPS-or-override policy and per-provider throttling."""
    _validate_public_url(url)
    req_url = _prepare_request_url(url)
    wire_url, attached_secret = _attach_provider_auth(req_url)
    secrets = [attached_secret] if attached_secret else []
    ua = f'InsightPro-research/{CORE_VERSION} (source verification)'
    last_exc = None
    arxiv_mode = is_arxiv or source_type == 'arxiv' or _is_arxiv_url(url)

    for attempt in range(1, 4):
        throttled = set()
        if arxiv_mode:
            _wait_arxiv_throttle(url=wire_url)
            throttled.add(req_url)
        opener = build_opener(_SafeRedirectHandler(arxiv_mode=arxiv_mode, throttled_urls=throttled, secrets=secrets))
        try:
            req = Request(wire_url, headers={'User-Agent': ua})
            open_cm = opener.open(req, timeout=timeout) if urlopen is _STDLIB_URLOPEN else urlopen(req, timeout=timeout)
            with open_cm as resp:
                raw = resp.read(MAX_BYTES + 1)
                for sec in secrets:
                    if sec:
                        raw = raw.replace(sec.encode('utf-8'), b'[REDACTED]')
                meta = {
                    'url': _scrub_secret_text(url, secrets),
                    'status': getattr(resp, 'status', 200),
                    'bytes': len(raw),
                    'final_url': _scrub_secret_text(_strip_api_key_param(resp.geturl() or url), secrets),
                    'content_type': resp.headers.get('Content-Type', ''),
                }
            if len(raw) > MAX_BYTES:
                raise ValueError('Source exceeds 12 MB download cap; choose HTML or a smaller source')
            meta['sha256'] = sha256_bytes(raw)
            return raw, redact_value(meta)
        except Exception as exc:
            try:
                if hasattr(exc, 'close'):
                    exc.close()
            except Exception:
                pass
            _scrub_exception_secrets(exc, secrets)
            err_msg = _scrub_secret_text(f'{type(exc).__name__}: {exc}', secrets)
            last_exc = exc
            non_retryable = isinstance(exc, UnsafeUrlError) or (
                isinstance(exc, HTTPError) and exc.code not in (429, 500, 502, 503, 504)
            )
            if attempt == 3 or non_retryable:
                if ledger and ledger.enabled:
                    ledger.register_evidence(
                        source_type=source_type,
                        title=_scrub_secret_text(title or url, secrets),
                        url=_scrub_secret_text(url, secrets),
                        verification_level='unverifiable',
                        outcome='download_error',
                        metadata={'error': err_msg, 'attempts': attempt},
                    )
                if any(sec and sec in repr(exc) for sec in secrets):
                    raise OSError(err_msg) from None
                raise
            sleep_sec = max(3.5, attempt * 2) if arxiv_mode else (attempt * 2)
            time.sleep(sleep_sec)
    raise last_exc  # pragma: no cover


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.ignored = 0
        self.in_title = False
        self.title = []

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'noscript'):
            self.ignored += 1
        if tag == 'title':
            self.in_title = True
        if tag in ('p', 'div', 'section', 'h1', 'h2', 'h3', 'li', 'br', 'tr'):
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'noscript') and self.ignored:
            self.ignored -= 1
        if tag == 'title':
            self.in_title = False
        if tag in ('p', 'div', 'section', 'h1', 'h2', 'h3', 'li', 'tr'):
            self.parts.append('\n')

    def handle_data(self, text):
        if self.in_title:
            self.title.append(text)
        if not self.ignored:
            self.parts.append(text)


def _norm_title(title):
    return re.sub(r'[^a-z0-9]', '', (title or '').lower())


def _record_web_failure(ledger, *, source_type, title, url, err):
    if ledger and ledger.enabled:
        ledger.register_evidence(
            source_type=source_type,
            title=title or url,
            url=url,
            verification_level='unverifiable',
            outcome='parse_or_schema_error',
            metadata={'error': f'{type(err).__name__}: {err}'},
        )


def _arxiv_search(query, limit, sort, *, ledger=None, timeout=60):
    raw_query = bool(re.search(r'\b(ti|abs|au|all|cat):|\bAND\b|\bOR\b', query))
    q = query if raw_query else ' AND '.join(f'all:{t}' for t in re.findall(r'"[^"]+"|\S+', query))
    url = _arxiv_base() + '?' + urlencode(
        {
            'search_query': q,
            'start': 0,
            'max_results': limit,
            'sortBy': 'submittedDate' if sort == 'date' else 'relevance',
            'sortOrder': 'descending',
        }
    )
    raw, meta = download_source(url, ledger=ledger, source_type='arxiv', title=f'arXiv search: {query}', timeout=timeout, is_arxiv=True)
    try:
        root = ET.fromstring(raw)
        if not root.tag.endswith('feed'):
            raise ValueError('arXiv response is not an Atom feed')
        txt = lambda e, p: ' '.join((e.findtext(p, '', ATOM_NS) or '').split())
        rows = [
            {
                'title': txt(e, 'a:title'),
                'url': txt(e, 'a:id'),
                'published': txt(e, 'a:published')[:10],
                'updated': txt(e, 'a:updated')[:10],
                'authors': [txt(a, 'a:name') for a in e.findall('a:author', ATOM_NS)][:6],
                'comment': txt(e, 'x:comment'),
                'journal_ref': txt(e, 'x:journal_ref'),
                'abstract': txt(e, 'a:summary')[:1500],
            }
            for e in root.findall('a:entry', ATOM_NS)
        ]
        total = root.findtext('{http://a9.com/-/spec/opensearch/1.1/}totalResults')
    except Exception as exc:
        _record_web_failure(ledger, source_type='arxiv', title=f'arXiv search: {query}', url=url, err=exc)
        raise ValueError(f'Malformed arXiv response: {exc}') from exc
    if not rows:
        total = f'{total}: no paper contains every term. Use specific keywords or arXiv syntax such as abs:"..." AND abs:"...".'
    return url, rows, total, meta


def _reconstruct_abstract(inv):
    if not isinstance(inv, dict):
        return ''
    words = sorted((i, w) for w, idx in inv.items() for i in idx)
    return ' '.join(w for _, w in words)


def _openalex_search(query, limit, sort, *, ledger=None, timeout=60):
    params = {'search': query, 'per-page': limit}
    if sort == 'date':
        params['sort'] = 'publication_date:desc'
    url = _openalex_base() + '/works?' + urlencode(params)
    raw, meta = download_source(url, ledger=ledger, source_type='web', title=f'OpenAlex search: {query}', timeout=timeout)
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get('results'), list):
            raise ValueError('OpenAlex response missing list "results" field')
        rows = []
        for x in data['results']:
            if not isinstance(x, dict):
                raise ValueError('OpenAlex result item is not an object')
            loc = x.get('primary_location') or {}
            rows.append(
                {
                    'title': x.get('display_name'),
                    'doi': x.get('doi'),
                    'url': loc.get('landing_page_url') or x.get('id'),
                    'published': x.get('publication_date'),
                    'type': x.get('type'),
                    'venue': (loc.get('source') or {}).get('display_name'),
                    'abstract': _reconstruct_abstract(x.get('abstract_inverted_index'))[:1500],
                }
            )
    except Exception as exc:
        _record_web_failure(ledger, source_type='web', title=f'OpenAlex search: {query}', url=url, err=exc)
        raise ValueError(f'Malformed OpenAlex response: {exc}') from exc
    return url, rows, (data.get('meta') or {}).get('count'), meta


def search_web(query, source='arxiv', limit=8, sort='relevance', *, ledger=None, task_dir=None, out_dir=None, timeout=60):
    """Search public scholarly indexes (arXiv, OpenAlex, Crossref, DataCite) and log captured evidence."""
    del task_dir, out_dir  # throttle lives in provider-scoped temp dir; searches never pollute task dir when unlogged
    limit = max(1, min(12, int(limit)))

    if source == 'arxiv':
        url, rows, total, meta = _arxiv_search(query, limit, sort, ledger=ledger, timeout=timeout)
        out = {
            'query': query,
            'source': source,
            'sort': sort,
            'url': url,
            'final_url': meta.get('final_url'),
            'total': total,
            'papers': rows,
            'limitation': 'Index search, not exhaustive; read the abstract or full text of each candidate before judging overlap.',
        }
    elif source == 'openalex':
        url, rows, total, meta = _openalex_search(query, limit, sort, ledger=ledger, timeout=timeout)
        out = {
            'query': query,
            'source': source,
            'sort': sort,
            'url': url,
            'final_url': meta.get('final_url'),
            'total': total,
            'papers': rows,
            'limitation': 'Index search, not exhaustive; read the abstract or full text of each candidate before judging overlap.',
        }
    elif source == 'crossref':
        url = _crossref_base() + '?' + urlencode({'query.bibliographic': query, 'rows': limit})
        raw, meta = download_source(url, ledger=ledger, source_type='web', title=f'Crossref search: {query}', timeout=timeout)
        try:
            payload = json.loads(raw)
            msg = payload.get('message') if isinstance(payload, dict) else None
            if not isinstance(msg, dict) or not isinstance(msg.get('items'), list):
                raise ValueError('Crossref response missing message.items list')
            rows = [
                {
                    'title': ' / '.join(x.get('title', [])),
                    'doi': x.get('DOI'),
                    'url': x.get('URL'),
                    'published': x.get('published'),
                    'links': x.get('link', []),
                }
                for x in msg['items']
            ]
        except Exception as exc:
            _record_web_failure(ledger, source_type='web', title=f'Crossref search: {query}', url=url, err=exc)
            raise ValueError(f'Malformed Crossref response: {exc}') from exc
        out = {
            'query': query,
            'source': 'crossref',
            'url': url,
            'final_url': meta.get('final_url'),
            'total': msg.get('total-results'),
            'papers': rows,
            'limitation': 'Scholarly index search, not exhaustive web search; open original sources and use synonyms.',
        }
    elif source == 'datacite':
        url = _datacite_base() + '?' + urlencode({'query': query, 'page[size]': limit})
        raw, meta = download_source(url, ledger=ledger, source_type='web', title=f'DataCite search: {query}', timeout=timeout)
        try:
            data = json.loads(raw)
            if not isinstance(data, dict) or not isinstance(data.get('data'), list):
                raise ValueError('DataCite response missing list "data" field')
            rows = []
            for item in data['data']:
                attrs = item.get('attributes') or {}
                rows.append(
                    {
                        'title': ' / '.join(t.get('title', '') for t in attrs.get('titles', [])),
                        'doi': attrs.get('doi'),
                        'url': attrs.get('url'),
                        'year': attrs.get('publicationYear'),
                        'description': ' '.join(t.get('description', '') for t in attrs.get('descriptions', []))[:1500],
                    }
                )
        except Exception as exc:
            _record_web_failure(ledger, source_type='web', title=f'DataCite search: {query}', url=url, err=exc)
            raise ValueError(f'Malformed DataCite response: {exc}') from exc
        out = {
            'query': query,
            'source': 'datacite',
            'url': url,
            'final_url': meta.get('final_url'),
            'total': (data.get('meta') or {}).get('total'),
            'papers': rows,
            'limitation': 'Scholarly index search, not exhaustive web search; open original sources and use synonyms.',
        }
    else:
        raise ValueError(f'Unsupported scholarly search source: {source!r}')

    out['papers'] = [_https_paper(p) for p in out['papers']]
    if ledger and ledger.enabled:
        ev = ledger.register_evidence(
            source_type='arxiv' if source == 'arxiv' else 'web',
            title=f'{source} query: {query}',
            url=url,
            content=out,
            verification_level='captured',
            outcome='ok',
            metadata={'query': query, 'source': source, 'sort': sort, 'count': len(out['papers']), 'final_url': meta.get('final_url')},
        )
        out['_evidence'] = {'evidence_id': ev.get('evidence_id'), 'verification_level': ev.get('verification_level')}
    return out


def _citing_openalex(ref, limit, ledger=None, timeout=60):
    arx = canonical_arxiv_id(ref)
    doi = canonical_doi(ref)
    oa = _openalex_base()
    if arx or doi:
        resolved_doi = f'10.48550/arxiv.{arx}' if arx else doi
        work_url = oa + '/works/doi:' + resolved_doi
        work = json.loads(download_source(work_url, ledger=ledger, title=f'OpenAlex work: {ref}', timeout=timeout)[0])
    else:
        search_url = oa + '/works?' + urlencode({'search': ref, 'per-page': 5})
        hits = json.loads(download_source(search_url, ledger=ledger, title=f'OpenAlex match: {ref}', timeout=timeout)[0]).get('results', [])
        exact = [h for h in hits if _norm_title(h.get('display_name')) == _norm_title(ref)]
        if not exact:
            raise LookupError('No OpenAlex work with exactly this title; pass arXiv id or DOI instead')
        work = exact[0]
    url = oa + '/works?' + urlencode(
        {'filter': 'cites:' + work['id'].rsplit('/', 1)[-1], 'sort': 'publication_date:desc', 'per-page': limit}
    )
    data = json.loads(download_source(url, ledger=ledger, title=f'OpenAlex citations: {ref}', timeout=timeout)[0])
    if not isinstance(data, dict) or not isinstance(data.get('results'), list):
        raise ValueError('OpenAlex citations response missing list "results"')
    rows = []
    for x in data['results']:
        loc = x.get('primary_location') or {}
        rows.append(
            {
                'title': x.get('display_name'),
                'doi': x.get('doi'),
                'url': loc.get('landing_page_url') or x.get('id'),
                'published': x.get('publication_date'),
                'venue': (loc.get('source') or {}).get('display_name'),
                'abstract': _reconstruct_abstract(x.get('abstract_inverted_index'))[:1200],
            }
        )
    return (
        {
            'title': work.get('display_name'),
            'published': work.get('publication_date'),
            'cited_by_count': work.get('cited_by_count'),
        },
        url,
        (data.get('meta') or {}).get('count'),
        rows,
    )


def _citing_s2(ref, limit, ledger=None, timeout=60):
    arx = canonical_arxiv_id(ref)
    doi = canonical_doi(ref)
    base = _s2_base()
    if arx:
        key = 'arXiv:' + arx
    elif doi:
        key = 'DOI:' + doi
    else:
        search_url = base + '/search/match?' + urlencode({'query': ref, 'fields': 'title'})
        found = json.loads(download_source(search_url, ledger=ledger, title=f'S2 match: {ref}', timeout=timeout)[0]).get('data', [])
        if not found or _norm_title(found[0].get('title')) != _norm_title(ref):
            raise LookupError('No Semantic Scholar paper with exactly this title; pass arXiv id or DOI instead')
        key = found[0]['paperId']
    work_url = base + '/' + key + '?' + urlencode({'fields': 'title,publicationDate,citationCount'})
    work = json.loads(download_source(work_url, ledger=ledger, title=f'S2 work: {ref}', timeout=timeout)[0])
    url = base + '/' + key + '/citations?' + urlencode(
        {'fields': 'title,publicationDate,venue,externalIds,abstract', 'limit': 100}
    )
    cit_data = json.loads(download_source(url, ledger=ledger, title=f'S2 citations: {ref}', timeout=timeout)[0])
    if not isinstance(cit_data, dict) or not isinstance(cit_data.get('data'), list):
        raise ValueError('Semantic Scholar citations response missing list "data"')
    rows = []
    for c in cit_data['data']:
        x = c.get('citingPaper') or {}
        ids = x.get('externalIds') or {}
        paper_url = (
            'https://arxiv.org/abs/' + ids['ArXiv']
            if ids.get('ArXiv')
            else ('https://doi.org/' + ids['DOI'] if ids.get('DOI') else None)
        )
        rows.append(
            {
                'title': x.get('title'),
                'published': x.get('publicationDate'),
                'venue': x.get('venue'),
                'url': paper_url,
                'abstract': (x.get('abstract') or '')[:1200],
            }
        )
    rows.sort(key=lambda r: r['published'] or '', reverse=True)
    return (
        {
            'title': work.get('title'),
            'published': work.get('publicationDate'),
            'cited_by_count': work.get('citationCount'),
        },
        url,
        len(rows),
        rows[:limit],
    )


def citing_papers(ref, limit=12, *, ledger=None, timeout=60):
    """Return later papers citing `ref` (OpenAlex primary, Semantic Scholar fallback)."""
    limit = max(1, min(25, int(limit)))
    errors = []
    for name, fn in (('openalex', _citing_openalex), ('semanticscholar', _citing_s2)):
        try:
            work, url, total, rows = fn(ref.strip(), limit, ledger=ledger, timeout=timeout)
            work, rows = _https_paper(work), [_https_paper(r) for r in rows]
            out = {
                'cited_paper': work,
                'source': name,
                'url': url,
                'total_citing': total,
                'papers': rows,
                'errors_before': errors,
                'limitation': 'Citation indexes lag new preprints by weeks and miss uncited follow-ups; also search for the idea itself.',
            }
            if ledger and ledger.enabled:
                ev = ledger.register_evidence(
                    source_type='web',
                    title=f'Citing papers ({name}): {ref}',
                    url=url,
                    content=out,
                    verification_level='captured',
                    outcome='ok',
                    metadata={'ref': ref, 'source': name, 'count': len(rows)},
                )
                out['_evidence'] = {'evidence_id': ev.get('evidence_id'), 'verification_level': ev.get('verification_level')}
            return out
        except Exception as exc:
            errors.append(f'{name}: {type(exc).__name__}: {str(exc)[:160]}')
    raise RuntimeError('; '.join(errors))


def _load_cached_reading(cache_dir, url):
    url_hash = sha256_bytes(url)
    manifest_path = cache_dir / 'urls' / f'{url_hash}.json'
    try:
        if manifest_path.exists():
            manifest_abs = ensure_within(manifest_path, cache_dir)
            meta = read_json(manifest_abs)
            text_rel = meta.get('text_rel')
            if not text_rel:
                raise ValueError(f'Corrupt cache manifest for {url}: missing text_rel')
            text_abs = ensure_within(cache_dir / text_rel, cache_dir)
            text = text_abs.read_text(encoding='utf-8')
            if len(text) > MAX_EXTRACTED_CHARS:
                raise ValueError(f'Cached reading text exceeds {MAX_EXTRACTED_CHARS} character cap')
            if sha256_bytes(text) != meta.get('source_text_sha256'):
                raise ValueError(f'Cached reading text corrupted for {url}')
            return text, meta

        # Reject dangling/corrupted legacy pair if partial files exist
        legacy_txt = cache_dir / f'{url_hash}.txt'
        legacy_json = cache_dir / f'{url_hash}.json'
        if legacy_txt.exists() or legacy_json.exists():
            if not (legacy_txt.exists() and legacy_json.exists()):
                raise ValueError(f'Incomplete legacy reading cache entry for {url}')
            ensure_within(legacy_txt, cache_dir)
            ensure_within(legacy_json, cache_dir)
            text = legacy_txt.read_text(encoding='utf-8')
            meta = read_json(legacy_json)
            if len(text) > MAX_EXTRACTED_CHARS or sha256_bytes(text) != meta.get('source_text_sha256'):
                raise ValueError(f'Cached reading text corrupted for {url}')
            return text, meta
    except FileNotFoundError:
        return None, None
    return None, None


def _store_cached_reading(cache_dir, url, text, meta):
    text_bytes = text.encode('utf-8')
    text_sha = sha256_bytes(text_bytes)
    text_dir = ensure_within(cache_dir / 'text', cache_dir)
    urls_dir = ensure_within(cache_dir / 'urls', cache_dir)
    text_dir.mkdir(parents=True, exist_ok=True)
    urls_dir.mkdir(parents=True, exist_ok=True)

    text_rel = f'text/{text_sha}.txt'
    text_abs = ensure_within(cache_dir / text_rel, cache_dir)
    with locked_file(cache_dir / f'.{text_sha}.lock'):
        if not text_abs.exists():
            atomic_write_bytes(text_abs, text_bytes, mode=0o444)

    url_hash = sha256_bytes(url)
    manifest = redact_value(dict(meta, text_rel=text_rel, source_text_sha256=text_sha, total_chars=len(text)))
    atomic_write_json(ensure_within(urls_dir / f'{url_hash}.json', cache_dir), manifest, mode=0o644)
    return manifest


def fetch_url(
    url,
    start=0,
    chars=18000,
    find=None,
    *,
    ledger=None,
    task_dir=None,
    out_dir=None,
    timeout=60,
    persist_cache=None,
):
    """Fetch HTML or PDF text in bounded character ranges with atomic content cache and ledger recording.

    Plain http:// URLs are fetched over https:// (see https_upgrade); the result and the ledger carry the
    upgraded URL.
    """
    url = https_upgrade(url)
    _validate_public_url(url)
    should_persist_cache = True if persist_cache is None else bool(persist_cache)
    task_path = Path(task_dir).resolve() if task_dir is not None else None
    expected_gen = getattr(ledger, '_expected_generation', None) if (ledger is not None and ledger.enabled) else None
    expected_created_at = None
    expected_dir_id = None
    if should_persist_cache and ledger is not None and not ledger.enabled:
        should_persist_cache = False
    elif should_persist_cache and task_path is not None:
        meta_path = ensure_within(task_path / 'task.json', task_path)
        if not meta_path.is_file():
            should_persist_cache = False
        else:
            task_meta = read_json(meta_path, default=None)
            if not isinstance(task_meta, dict) or not task_meta.get('logging_enabled'):
                should_persist_cache = False
            else:
                if expected_gen is None:
                    expected_gen = task_meta.get('evidence_generation', 1)
                expected_created_at = task_meta.get('created_at')
                try:
                    dir_st = task_path.stat()
                    expected_dir_id = (dir_st.st_dev, dir_st.st_ino)
                except OSError:
                    should_persist_cache = False

    cache = _reading_cache_dir(task_dir=task_dir, out_dir=out_dir) if should_persist_cache else None

    text = None
    meta = None
    if cache is not None:
        text, meta = _load_cached_reading(cache, url)

    if text is None:
        raw, meta = download_source(url, ledger=ledger, source_type='paper', title=url, timeout=timeout)
        if raw.startswith(b'%PDF') or 'application/pdf' in str(meta.get('content_type', '')).lower():
            with tempfile.NamedTemporaryFile(suffix='.pdf') as stream:
                stream.write(raw)
                stream.flush()
                try:
                    proc = subprocess.run(['pdftotext', '-layout', stream.name, '-'], capture_output=True, timeout=timeout)
                except FileNotFoundError as exc:
                    msg = (
                        'PDF text extraction needs pdftotext (poppler-utils), which is not installed; '
                        'read the HTML page (e.g. arxiv.org/html/<id> or abstract page) instead.'
                    )
                    _record_web_failure(ledger, source_type='paper', title=url, url=url, err=ValueError(msg))
                    raise ValueError(msg) from exc
                except subprocess.TimeoutExpired as exc:
                    msg = 'PDF text extraction timed out'
                    _record_web_failure(ledger, source_type='paper', title=url, url=url, err=ValueError(msg))
                    raise ValueError(msg) from exc
                if proc.returncode != 0:
                    msg = 'PDF text extraction failed; do not claim fulltext'
                    _record_web_failure(ledger, source_type='paper', title=url, url=url, err=ValueError(msg))
                    raise ValueError(msg)
                text = proc.stdout.decode('utf-8', errors='replace')
            source_format, title = 'pdf_text', ''
        else:
            parser = _TextParser()
            parser.feed(raw.decode('utf-8', errors='replace'))
            text = '\n'.join(re.sub(r'[ \t]+', ' ', s).strip() for s in ''.join(parser.parts).splitlines() if s.strip())
            source_format, title = 'html_text', ''.join(parser.title).strip()

        if len(text) > MAX_EXTRACTED_CHARS:
            msg = f'Extracted text exceeds {MAX_EXTRACTED_CHARS} character limit'
            _record_web_failure(ledger, source_type='paper', title=title or url, url=url, err=ValueError(msg))
            raise ValueError(msg)
        if not text.strip():
            msg = 'Source has no readable text'
            _record_web_failure(ledger, source_type='paper', title=title or url, url=url, err=ValueError(msg))
            raise ValueError(msg)

        meta.update(
            source_format=source_format,
            title=title,
            source_text_sha256=sha256_bytes(text),
            total_chars=len(text),
        )
        meta = redact_value(meta)
        if cache is not None:
            if task_path is not None:
                meta_path = ensure_within(task_path / 'task.json', task_path)
                if task_path.is_dir() and meta_path.is_file():
                    gen_lock = ensure_within(task_path / '.generation.lock', task_path)
                    with locked_file(gen_lock):
                        live_meta = read_json(meta_path, default=None) if meta_path.is_file() else None
                        try:
                            cur_st = task_path.stat()
                            cur_dir_id = (cur_st.st_dev, cur_st.st_ino)
                        except OSError:
                            cur_dir_id = None
                        still_live = (
                            isinstance(live_meta, dict)
                            and bool(live_meta.get('logging_enabled'))
                            and live_meta.get('evidence_generation', 1) == expected_gen
                            and live_meta.get('created_at') == expected_created_at
                            and (expected_dir_id is None or cur_dir_id == expected_dir_id)
                        )
                        if still_live:
                            meta = _store_cached_reading(cache, url, text, meta)
            else:
                meta = _store_cached_reading(cache, url, text, meta)

    if find:
        matches = [m.start() for m in re.finditer(re.escape(find), text, flags=re.I)]
        if not matches:
            return {
                'url': url,
                'final_url': meta.get('final_url'),
                'find': find,
                'matches': [],
                'total_chars': len(text),
                'verification_level': 'unverifiable',
                'note': 'No exact case-insensitive text match; this is not evidence the paper lacks the concept.',
            }
        start = max(0, next((i for i in matches if i >= start), matches[0]) - 500)

    start = max(0, int(start))
    if start >= len(text):
        return {
            'url': url,
            'final_url': meta.get('final_url'),
            'out_of_range': True,
            'start_char': start,
            'end_char': len(text),
            'total_chars': len(text),
            'text': '',
            'verification_level': 'unverifiable',
            'note': 'Requested start_char is at or past end of extracted text.',
        }

    chars = max(1000, min(18000, int(chars)))
    end = min(len(text), start + chars)
    chunk = text[start:end]

    result = {k: meta.get(k) for k in ('url', 'final_url', 'content_type', 'source_format', 'title', 'source_text_sha256', 'total_chars')}
    result.update(
        text=chunk,
        start_char=start,
        end_char=end,
        next_start_char=end if end < len(text) else None,
        truncated=start > 0 or end < len(text),
        returned_text_sha256=sha256_bytes(chunk),
        reading_scope='This returned text range only; HTML may be abstract-only. Identify actual sections before claiming fulltext.',
    )

    if ledger and ledger.enabled:
        receipt_body = {k: v for k, v in result.items() if k != 'text'}
        receipt_body['excerpt_text'] = chunk
        receipt_body['excerpt_preview'] = chunk[:2000]
        ev = ledger.register_evidence(
            source_type='paper',
            title=meta.get('title') or url,
            url=url,
            content=receipt_body,
            verification_level='captured',
            outcome='ok',
            metadata={
                'final_url': meta.get('final_url'),
                'source_format': meta.get('source_format'),
                'start_char': start,
                'end_char': end,
                'source_text_sha256': meta.get('source_text_sha256'),
            },
        )
        result['_evidence'] = {'evidence_id': ev.get('evidence_id'), 'verification_level': ev.get('verification_level')}
    return result
