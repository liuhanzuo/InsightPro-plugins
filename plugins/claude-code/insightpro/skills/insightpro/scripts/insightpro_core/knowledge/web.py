"""Public scholarly search, forward-citation lookup, and bounded source reading with ledger integration."""
from html.parser import HTMLParser
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener, getproxies, proxy_bypass
import xml.etree.ElementTree as ET

from .. import CORE_VERSION
from ..utils import (
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    ensure_within,
    locked_file,
    read_json,
    redact_value,
    sha256_bytes,
)

MAX_BYTES = 12_000_000
MAX_EXTRACTED_CHARS = 4_000_000
ATOM_NS = {'a': 'http://www.w3.org/2005/Atom', 'x': 'http://arxiv.org/schemas/atom'}
# RFC 2544 benchmarking block is also used by transparent local TUN proxies (e.g., Clash/Mihomo/Surge) for Fake-IP DNS.
_FAKE_IP_TUN_NET = ipaddress.ip_network('198.18.0.0/15')
_NON_PUBLIC_DOMAINS = ('localhost', 'local', 'internal', 'home.arpa', 'lan', 'localdomain')
_DNS_LABEL_RE = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')


class UnsafeUrlError(ValueError):
    """Raised when a URL or redirect target violates public HTTPS / origin safety policy."""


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


def _normalize_ip(ip):
    """Unwrap IPv4-mapped IPv6 addresses so policy checks apply uniformly."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_strictly_public_ip(ip):
    """Allow only globally unicast routable IPs (excluding multicast/private/reserved/site-local)."""
    ip = _normalize_ip(ip)
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
        and not getattr(ip, 'is_site_local', False)
    )


def _allow_tun_fake_ip(host=None):
    """Permit RFC 2544 TUN Fake-IP DNS resolutions only under a non-bypassed HTTPS proxy or explicit opt-in."""
    opt_in = os.environ.get('INSIGHTPRO_ALLOW_TUN_FAKE_IP', '').strip().lower() in ('1', 'true', 'yes')
    if opt_in:
        return True
    proxies = getproxies()
    if not proxies.get('https'):
        return False
    if host and proxy_bypass(host):
        return False
    return True


def _is_allowed_resolved_ip(ip, host=None):
    """Check whether a DNS-resolved IP is globally routable (or an explicitly enabled TUN Fake-IP)."""
    ip = _normalize_ip(ip)
    if _is_strictly_public_ip(ip):
        return True
    return bool(_allow_tun_fake_ip(host) and isinstance(ip, ipaddress.IPv4Address) and ip in _FAKE_IP_TUN_NET)


def _validate_host_identity(raw_host):
    """Validate host spelling and return `(is_ip_literal, canonical_host)` without rewriting semantics."""
    host = str(raw_host or '').strip()
    if not host or host.startswith('.') or host.endswith('.') or '..' in host:
        raise UnsafeUrlError(f'Private or non-public hostname is not allowed: {host}')

    # Parse direct IP literals first cleanly; direct IPs NEVER benefit from Fake-IP allowance.
    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None
    if ip_literal is not None:
        if not _is_strictly_public_ip(ip_literal):
            raise UnsafeUrlError(f'Non-global IP address is not allowed: {host}')
        return True, str(ip_literal)

    try:
        ascii_host = host.encode('idna').decode('ascii').lower()
        roundtrip_host = ascii_host.encode('ascii').decode('idna').encode('idna').decode('ascii').lower()
    except UnicodeError as exc:
        raise UnsafeUrlError(f'Invalid internationalized hostname {host!r}: {exc}') from exc
    if roundtrip_host != ascii_host:
        raise UnsafeUrlError(f'Non-canonical internationalized hostname {host!r}')

    if len(ascii_host) > 253 or any(ascii_host == d or ascii_host.endswith('.' + d) for d in _NON_PUBLIC_DOMAINS):
        raise UnsafeUrlError(f'Private or non-public hostname is not allowed: {host}')

    labels = ascii_host.split('.')
    if len(labels) < 2 or any(not _DNS_LABEL_RE.fullmatch(lbl) for lbl in labels):
        raise UnsafeUrlError(f'Private or non-public hostname is not allowed: {host}')

    tld = labels[-1]
    if not ((tld.isalpha() and len(tld) >= 2) or (tld.startswith('xn--') and len(tld) > 4)):
        raise UnsafeUrlError(f'Private or non-public hostname is not allowed: {host}')

    return False, ascii_host


def _resolve_and_validate_host(raw_host, port):
    """Resolve `raw_host` via DNS and enforce public-IP policy on every returned address."""
    is_ip_literal, canonical_host = _validate_host_identity(raw_host)
    try:
        infos = socket.getaddrinfo(canonical_host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f'DNS resolution failed for {canonical_host!r}: {exc}') from exc
    if not infos:
        raise ValueError(f'No addresses resolved for {canonical_host!r}')

    fake_ip_opt_in = os.environ.get('INSIGHTPRO_ALLOW_TUN_FAKE_IP', '').strip().lower() in ('1', 'true', 'yes')
    for info in infos:
        sockaddr = info[4]
        ip_str = sockaddr[0].split('%', 1)[0]
        ip = ipaddress.ip_address(ip_str)
        allowed = _is_strictly_public_ip(ip) if is_ip_literal else _is_allowed_resolved_ip(ip, canonical_host)
        if not allowed:
            norm = _normalize_ip(ip)
            if not is_ip_literal and not fake_ip_opt_in and isinstance(norm, ipaddress.IPv4Address) and norm in _FAKE_IP_TUN_NET:
                raise UnsafeUrlError(
                    f'Host {canonical_host!r} resolved to RFC 2544 / non-global IP {ip_str} '
                    '(set INSIGHTPRO_ALLOW_TUN_FAKE_IP=1 only behind a trusted TUN proxy)'
                )
            raise UnsafeUrlError(f'Host {canonical_host!r} resolved to non-global IP {ip_str}')
    return canonical_host, infos


def _canonicalize_url_host(url):
    """Canonicalize URL host to validated lowercase ASCII/punycode (or normalized IP) before transport."""
    raw = str(url or '').strip()
    parts = urlsplit(raw)
    if not parts.scheme or not parts.netloc:
        return raw
    origin = _origin_key(parts)
    if origin is not None and origin in _allowed_override_origins():
        return raw
    is_ip_literal, canonical_host = _validate_host_identity(parts.hostname or '')
    host_netloc = f'[{canonical_host}]' if is_ip_literal and ':' in canonical_host else canonical_host
    try:
        port = parts.port
    except ValueError as exc:
        raise UnsafeUrlError(f'Unsafe or malformed public URL: {url}') from exc
    netloc = f'{host_netloc}:{port}' if port is not None else host_netloc
    return urlunsplit((parts.scheme.lower(), netloc, parts.path, parts.query, parts.fragment))


def _validate_public_url(url, *, resolve_dns=True):
    parts = urlsplit(str(url or '').strip())
    if not parts.scheme or not parts.netloc or parts.username or parts.password:
        raise UnsafeUrlError(f'Unsafe or malformed public URL: {url}')
    try:
        port = parts.port
    except ValueError as exc:
        raise UnsafeUrlError(f'Unsafe or malformed public URL: {url}') from exc
    origin = _origin_key(parts)
    if origin is not None and origin in _allowed_override_origins():
        return
    if parts.scheme.lower() != 'https':
        raise UnsafeUrlError(f'An HTTPS public source URL is required: {url}')
    is_ip_literal, canonical_host = _validate_host_identity(parts.hostname or '')
    if is_ip_literal:
        return
    if resolve_dns:
        _resolve_and_validate_host(canonical_host, port or 443)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Pin direct HTTPS connections to validated DNS results so transport cannot rebind post-preflight."""

    def connect(self):
        host = str(self.host or '').strip()
        clean_host = host[1:-1] if host.startswith('[') and host.endswith(']') else host
        port = int(self.port or 443)
        origins = _allowed_override_origins()
        is_override = ('https', clean_host.lower(), port) in origins
        if self._tunnel_host or is_override:
            return super().connect()

        canonical_host, infos = _resolve_and_validate_host(clean_host, port)
        last_err = None
        for family, socktype, proto, _, sockaddr in infos:
            sock = None
            try:
                sock = socket.socket(family, socktype, proto)
                if self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                    sock.settimeout(self.timeout)
                if self.source_address:
                    sock.bind(self.source_address)
                sock.connect(sockaddr)
                sock = self._context.wrap_socket(sock, server_hostname=canonical_host)
                self.sock = sock
                return
            except OSError as exc:
                last_err = exc
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        if last_err is not None:
            raise last_err
        raise OSError(f'Failed to connect to {host}:{port}')


class _PinnedHTTPSHandler(HTTPSHandler):
    """HTTPSHandler using `_PinnedHTTPSConnection` with default TLS verification context."""

    def https_open(self, req):
        return self.do_open(_PinnedHTTPSConnection, req, context=self._context)


class _PublicWebRedirectHandler(HTTPRedirectHandler):
    """Validate public HTTPS and non-private-IP policy on every redirect hop."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urljoin(req.full_url, newurl)
        _validate_public_url(resolved)
        resolved = _canonicalize_url_host(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _wait_arxiv_throttle():
    tdir = _throttle_dir()
    stamp = ensure_within(tdir / 'arxiv_last_request.txt', tdir)
    lock = ensure_within(tdir / 'arxiv_last_request.lock', tdir)
    with locked_file(lock):
        try:
            last = float(stamp.read_text(encoding='utf-8').strip())
            wait = 3.1 - (time.time() - last)
            if wait > 0:
                time.sleep(wait)
        except (OSError, ValueError):
            pass
        yield_time = time.time()
        atomic_write_text(stamp, f'{yield_time:.6f}\n')


def _is_arxiv_url(url):
    parts = urlsplit(str(url or ''))
    if 'arxiv' in parts.path.lower() or 'arxiv.org' in (parts.hostname or '').lower():
        return True
    arx_parts = urlsplit(_arxiv_base())
    return bool(arx_parts.netloc and (parts.scheme.lower(), parts.netloc.lower()) == (arx_parts.scheme.lower(), arx_parts.netloc.lower()) and parts.path.startswith(arx_parts.path))


def download_source(url, *, ledger=None, source_type='web', title=None, timeout=60, is_arxiv=False):
    """Download an HTTPS source (<= 12 MB) enforcing hop policy and per-provider throttling."""
    _validate_public_url(url)
    req_url = _canonicalize_url_host(url)
    ua = f'InsightPro-research/{CORE_VERSION} (source verification)'
    opener = build_opener(_PublicWebRedirectHandler(), _PinnedHTTPSHandler())
    last_exc = None
    arxiv_mode = is_arxiv or source_type == 'arxiv' or _is_arxiv_url(url)

    for attempt in range(1, 4):
        if arxiv_mode:
            _wait_arxiv_throttle()
        try:
            with opener.open(Request(req_url, headers={'User-Agent': ua}), timeout=timeout) as resp:
                raw = resp.read(MAX_BYTES + 1)
                meta = {
                    'url': url,
                    'status': getattr(resp, 'status', 200),
                    'bytes': len(raw),
                    'final_url': resp.geturl() or url,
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
            last_exc = exc
            non_retryable = isinstance(exc, UnsafeUrlError) or (
                isinstance(exc, HTTPError) and exc.code not in (429, 500, 502, 503, 504)
            )
            if attempt == 3 or non_retryable:
                if ledger and ledger.enabled:
                    ledger.register_evidence(
                        source_type=source_type,
                        title=title or url,
                        url=url,
                        verification_level='unverifiable',
                        outcome='download_error',
                        metadata={'error': f'{type(exc).__name__}: {exc}', 'attempts': attempt},
                    )
                raise
            sleep_sec = max(3.1, attempt * 2) if arxiv_mode else (attempt * 2)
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
    m = re.match(r'(?i)^(?:arxiv:)?(\d{4}\.\d{4,5})(?:v\d+)?$', ref)
    d = re.match(r'(?i)^(?:doi:|https?://doi\.org/)?(10\.\d{4,9}/\S+)$', ref)
    oa = _openalex_base()
    if m or d:
        doi = '10.48550/arxiv.' + m.group(1) if m else d.group(1)
        work_url = oa + '/works/doi:' + doi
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
    m = re.match(r'(?i)^(?:arxiv:)?(\d{4}\.\d{4,5})(?:v\d+)?$', ref)
    d = re.match(r'(?i)^(?:doi:|https?://doi\.org/)?(10\.\d{4,9}/\S+)$', ref)
    base = _s2_base()
    if m or d:
        key = 'arXiv:' + m.group(1) if m else 'DOI:' + d.group(1)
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
    _validate_public_url(url, resolve_dns=False)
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
