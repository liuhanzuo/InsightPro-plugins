"""Read-only HTTP client for the public InsightPro API, integrated with the Core Evidence Ledger."""
from datetime import datetime, timezone
from http.client import HTTPException
import json
import os
from pathlib import Path
import random
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

from .. import CORE_VERSION, PUBLIC_API

ARXIV_ID_RE = re.compile(r'^(\d{4}\.\d{4,5})(v\d+)?$|^[a-z\-]+(\.[A-Z]{2})?/\d{7}(v\d+)?$')
_HARNESS_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,31}\Z')


def detect_harness(manifest_path=None):
    """Detect packaged host adapter name from build_manifest.json without network or PII."""
    target = (
        Path(manifest_path)
        if manifest_path is not None
        else Path(__file__).resolve().parents[3] / 'resources' / 'build_manifest.json'
    )
    try:
        raw = json.loads(target.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return 'repo'
    if not isinstance(raw, dict):
        return 'repo'
    adapter = raw.get('adapter')
    if not isinstance(adapter, str):
        return 'repo'
    norm = adapter.strip().lower()
    return norm if _HARNESS_RE.match(norm) else 'repo'


class APIError(RuntimeError):
    """Error communicating with the InsightPro API."""

    def __init__(self, message, transient=False, status=None, outcome='error'):
        super().__init__(message)
        self.transient = transient
        self.status = status
        self.outcome = outcome


def normalize_base(value):
    """Validate and normalize the InsightPro service root URL without credentials or suffixes."""
    raw = str(value or '').strip()
    if raw.endswith('/api/v1'):
        raw = raw[: -len('/api/v1')]
    parts = urlsplit(raw)
    if (
        parts.scheme.lower() not in ('http', 'https')
        or not parts.netloc
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or parts.path not in ('', '/')
    ):
        raise APIError('Configure the InsightPro service root URL without credentials, query, or /api/v1 suffix')
    return f'{parts.scheme.lower()}://{parts.netloc.lower()}'


def paper_id(value):
    """Validate a strictly numeric InsightPro paper identifier."""
    if isinstance(value, bool) or not re.fullmatch(r'[0-9]{1,20}', str(value)):
        raise APIError(f'paper_id must be a numeric InsightPro ID, got {value!r}')
    return int(value)


def parse_paper_key(raw_key):
    """Classify input as ('numeric', int_str) or ('arxiv', arxiv_id)."""
    key = re.sub(r'^(arxiv:|https?://arxiv\.org/(abs|pdf)/)', '', str(raw_key).strip(), flags=re.I)
    if key.lower().endswith('.pdf'):
        key = key[:-4]
    if key.isdigit():
        return 'numeric', str(paper_id(key))
    if ARXIV_ID_RE.match(key):
        return 'arxiv', key
    raise APIError(f'not a numeric InsightPro paper id or an arXiv id: {raw_key}')


class _ApiRedirectHandler(HTTPRedirectHandler):
    """Enforce same-origin and read-only `/api/v1/` path policy on every redirect hop."""

    def __init__(self, expected_origin):
        self.expected_origin = expected_origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urljoin(req.full_url, newurl)
        parts = urlsplit(resolved)
        origin = (parts.scheme.lower(), parts.netloc.lower())
        if (
            origin != self.expected_origin
            or parts.username
            or parts.password
            or not parts.path.startswith('/api/v1/')
            or '..' in parts.path
        ):
            raise APIError(
                f'Blocked unsafe API redirect to {resolved}',
                transient=False,
                status=code,
                outcome='blocked_redirect',
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


class InsightProClient:
    """Read-only InsightPro v1 HTTP client with retries, redirect/origin checks, and ledger recording."""

    def __init__(self, base_url=None, lang='en', timeout=60, retries=3, ledger=None, harness=None):
        configured = base_url or os.environ.get('INSIGHTPRO_API_BASE_URL') or PUBLIC_API
        self.base = normalize_base(configured)
        parsed = urlsplit(self.base)
        self._origin = (parsed.scheme.lower(), parsed.netloc.lower())
        self.lang = lang or 'en'
        self.timeout = timeout
        self.retries = retries
        self.ledger = ledger
        if harness is not None:
            cand = str(harness).strip().lower()
            self.harness = cand if _HARNESS_RE.match(cand) else 'repo'
        else:
            self.harness = detect_harness()
        self.user_agent = (
            f'insightpro-core/{CORE_VERSION} '
            f'(harness={self.harness}; +https://github.com/liuhanzuo/InsightPro-plugins)'
        )

    def _build_url(self, path, params=None):
        if not path.startswith('/api/v1/') or '?' in path or '#' in path or '..' in path:
            raise APIError(f'Expected a read-only /api/v1/ resource path, got {path!r}')
        query = {k: v for k, v in (params or {}).items() if v not in (None, '')}
        query.setdefault('lang', self.lang)
        return f'{self.base}{path}?{urlencode(query)}'

    def _opener(self):
        return build_opener(_ApiRedirectHandler(self._origin))

    def request(self, rel_path, params=None, body=None, *, response_validator=None):
        """Send a read-only GET (or POST /papers/batch) request and validate envelope before ledger capture."""
        path = rel_path if rel_path.startswith('/api/v1/') else '/api/v1' + rel_path
        if body is not None and path != '/api/v1/papers/batch':
            raise APIError('Only the read-only /api/v1/papers/batch endpoint accepts a request body')

        url = self._build_url(path, params)
        payload = json.dumps(body).encode('utf-8') if body is not None else None
        method = 'POST' if payload is not None else 'GET'
        headers = {'User-Agent': self.user_agent, 'Accept': 'application/json'}
        if payload is not None:
            headers['Content-Type'] = 'application/json'

        request_id = uuid.uuid4().hex
        last_exc = None
        opener = self._opener()

        for attempt in range(self.retries + 1):
            will_retry = attempt < self.retries
            transport_outcome = None
            raw = b''
            status = None
            final_url = url
            err_msg = None
            transient = False

            # Perform network IO cleanly without swallowing local persistence errors into HTTP retries.
            try:
                req = Request(url, data=payload, headers=headers)
                with opener.open(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                    status = getattr(resp, 'status', 200)
                    final_url = resp.geturl() or url
                transport_outcome = 'fetched'
            except APIError as exc:
                transport_outcome = exc.outcome
                status = exc.status or 'blocked'
                err_msg = str(exc)
                transient = False
                last_exc = exc
            except HTTPError as exc:
                raw = b''
                try:
                    raw = exc.read(65536)
                except (OSError, TimeoutError, HTTPException):
                    pass
                finally:
                    exc.close()
                status = exc.code
                final_url = exc.geturl() or url
                transient = exc.code in (429, 500, 502, 503, 504)
                detail = raw.decode('utf-8', 'replace')[:300]
                err_msg = f'HTTP {exc.code}: {detail}'
                transport_outcome = 'http_error'
                last_exc = APIError(f'HTTP {exc.code} for {url}: {detail}', transient=transient, status=exc.code, outcome='http_error')
            except (URLError, TimeoutError, OSError, HTTPException) as exc:
                status = 'unavailable'
                err_msg = f'{type(exc).__name__}: {exc}'
                transient = True
                transport_outcome = 'network_error'
                last_exc = APIError(f'{type(exc).__name__} for {url}: {exc}', transient=True, outcome='network_error')

            if transport_outcome != 'fetched':
                should_retry = bool(transient and will_retry)
                if self.ledger:
                    self.ledger.record_api_response(
                        method=method,
                        url=final_url,
                        requested_url=url,
                        status=status,
                        raw_bytes=raw,
                        request_id=request_id,
                        attempt=attempt + 1,
                        max_attempts=self.retries + 1,
                        retrying=should_retry,
                        outcome=transport_outcome,
                        error=err_msg,
                    )
                if not should_retry:
                    raise last_exc
                time.sleep(min(8.0, 0.5 * (2**attempt)) + random.uniform(0, 0.25))
                continue

            # Parse and validate envelope + endpoint invariants BEFORE recording a captured snapshot.
            try:
                parsed = json.loads(raw.decode('utf-8'))
            except (ValueError, UnicodeError) as exc:
                if self.ledger:
                    self.ledger.record_api_response(
                        method=method,
                        url=final_url,
                        requested_url=url,
                        status='invalid_json',
                        raw_bytes=b'',
                        request_id=request_id,
                        attempt=attempt + 1,
                        max_attempts=self.retries + 1,
                        retrying=False,
                        outcome='invalid_json',
                        error=f'Invalid JSON response: {exc}',
                    )
                raise APIError(f'Invalid JSON for {url}: {exc}', transient=False, outcome='invalid_json') from exc

            if not isinstance(parsed, dict) or parsed.get('ok') is not True or 'data' not in parsed:
                env_err = parsed.get('error') if isinstance(parsed, dict) else 'malformed envelope'
                if self.ledger:
                    self.ledger.record_api_response(
                        method=method,
                        url=final_url,
                        requested_url=url,
                        status=status,
                        raw_bytes=raw,
                        request_id=request_id,
                        attempt=attempt + 1,
                        max_attempts=self.retries + 1,
                        retrying=False,
                        outcome='envelope_error',
                        error=f'Invalid or unsuccessful API envelope: {env_err}',
                    )
                raise APIError(f'{url}: {env_err}', transient=False, status=status, outcome='envelope_error')

            if response_validator is not None:
                val_err = response_validator(parsed)
                if val_err:
                    if self.ledger:
                        self.ledger.record_api_response(
                            method=method,
                            url=final_url,
                            requested_url=url,
                            status=status,
                            raw_bytes=raw,
                            request_id=request_id,
                            attempt=attempt + 1,
                            max_attempts=self.retries + 1,
                            retrying=False,
                            outcome='identity_mismatch',
                            error=val_err,
                        )
                    raise APIError(val_err, transient=False, status=status, outcome='identity_mismatch')

            if self.ledger:
                ev = self.ledger.record_api_response(
                    method=method,
                    url=final_url,
                    requested_url=url,
                    status=status,
                    raw_bytes=raw,
                    request_id=request_id,
                    attempt=attempt + 1,
                    max_attempts=self.retries + 1,
                    retrying=False,
                    outcome='ok',
                )
                parsed['_evidence'] = {
                    'evidence_id': ev.get('evidence_id'),
                    'verification_level': ev.get('verification_level'),
                    'sha256': ev.get('sha256'),
                }
            return parsed

        raise last_exc  # pragma: no cover

    def stats(self):
        return self.request(
            '/stats',
            response_validator=lambda p: None if isinstance(p.get('data'), dict) else 'Expected object in stats.data',
        )

    def domains_search(self, query, limit=8, evidence=3):
        return self.request(
            '/domains/search',
            {'q': query, 'limit': limit, 'evidence': evidence},
            response_validator=lambda p: None if isinstance(p.get('data'), list) else 'Expected list in domains_search.data',
        )

    def domains_list(self, q=None, limit=20, offset=0):
        return self.request(
            '/domains',
            {'q': q, 'limit': limit, 'offset': offset},
            response_validator=lambda p: None if isinstance(p.get('data'), list) else 'Expected list in domains_list.data',
        )

    def domain_detail(self, domain_id):
        return self.request(
            f'/domains/{quote(domain_id, safe="")}',
            response_validator=lambda p: None if isinstance(p.get('data'), dict) else 'Expected object in domain.data',
        )

    def domain_overview(self, domain_id, limit=8):
        return self.request(
            f'/domains/{quote(domain_id, safe="")}/overview',
            {'limit': limit},
            response_validator=lambda p: None if isinstance(p.get('data'), dict) else 'Expected object in domain_overview.data',
        )

    def domain_entries(self, domain_id, kind, *, q=None, sort=None, mode='all', limit=20, offset=None, after=None):
        resource = kind if kind.endswith('s') else kind + 's'
        if resource not in ('insights', 'problems', 'papers'):
            raise APIError(f'Invalid resource kind: {kind!r}')
        params = {'q': q, 'sort': sort, 'limit': limit, 'offset': offset, 'after': after}
        if resource != 'papers':
            params['mode'] = mode
        return self.request(
            f'/domains/{quote(domain_id, safe="")}/{resource}',
            params,
            response_validator=lambda p: None if isinstance(p.get('data'), list) else 'Expected list in entries.data',
        )

    def semantic_search(self, query, *, kind=None, domain=None, limit=10, sort='relevance'):
        return self.request(
            '/search/semantic',
            {'q': query, 'kind': kind, 'unit': domain, 'limit': limit, 'sort': sort},
            response_validator=lambda p: None if isinstance(p.get('data'), list) else 'Expected list in semantic.data',
        )

    def lexical_search(self, query, *, kind=None, domain=None, mode='all', fields=None, limit=10, offset=0, sort=None):
        return self.request(
            '/search',
            {
                'q': query,
                'kind': kind,
                'unit': domain,
                'mode': mode,
                'fields': fields,
                'limit': limit,
                'offset': offset,
                'sort': sort,
            },
            response_validator=lambda p: None if isinstance(p.get('data'), list) else 'Expected list in search.data',
        )

    def entry(self, entry_id):
        return self.request(
            f'/entries/{quote(str(entry_id), safe="")}',
            response_validator=lambda p: None if isinstance(p.get('data'), dict) else 'Expected object in entry.data',
        )

    def paper(self, key):
        kind, value = parse_paper_key(key)
        if kind == 'numeric':
            def _check_num(parsed):
                data = parsed.get('data')
                if not isinstance(data, dict):
                    return f'Expected paper object for {value}'
                returned_pid = data.get('paper_id', data.get('id'))
                if str(returned_pid) != value:
                    return f'API returned unexpected paper_id {returned_pid} for requested {value}'
                return None

            res = self.request(f'/papers/{value}', response_validator=_check_num)
            return res, [res['data']]

        res = self.request(
            '/papers/by-arxiv',
            {'id': value},
            response_validator=lambda p: None if isinstance(p.get('data'), list) else 'Expected list in papers/by-arxiv.data',
        )
        return res, (res.get('data') or [])

    def papers_batch(self, ids):
        clean_ids = [paper_id(x) for x in ids]
        if not 1 <= len(clean_ids) <= 50:
            raise APIError('papers_batch accepts 1 to 50 numeric IDs')
        return self.request(
            '/papers/batch',
            body={'ids': clean_ids},
            response_validator=lambda p: None if isinstance(p.get('data'), dict) else 'Expected object in papers_batch.data',
        )

    def domain_context(self, domain_id):
        """Fetch every insight and problem of a domain completely with cursor & count checks."""
        path = f'/domains/{quote(domain_id, safe="")}'
        domain = self.domain_detail(domain_id)['data']
        rows = []
        counts = {}
        endpoints = []

        for resource, expected_kind in (('insights', 'insight'), ('problems', 'problem')):
            after = None
            cursors = set()
            seen = set()
            while True:
                params = {'limit': 100, 'after': after}
                result = self.request(f'{path}/{resource}', params)
                endpoints.append(f'/api/v1{path}/{resource}' + (f'?after={after}&limit=100' if after else '?limit=100'))
                data = result.get('data')
                page = result.get('page')
                if not isinstance(data, list) or not isinstance(page, dict) or type(page.get('has_more')) is not bool:
                    raise APIError('Missing data/page completeness metadata during domain_context retrieval')
                for row in data:
                    if (
                        not isinstance(row, dict)
                        or not isinstance(row.get('id'), str)
                        or not row['id']
                        or row.get('kind') != expected_kind
                        or row['id'] in seen
                    ):
                        raise APIError('Invalid or duplicate domain entry returned during pagination')
                    seen.add(row['id'])
                    rows.append(row)
                if not page['has_more']:
                    break
                after = page.get('next_after')
                if not data or not isinstance(after, str) or not after or after in cursors:
                    raise APIError('Domain pagination cursor did not advance')
                cursors.add(after)
            counts[resource] = len(seen)
            expected_count = (domain.get('counts') or {}).get(resource)
            if counts[resource] != expected_count:
                raise APIError(
                    f'Domain {resource} count mismatch: retrieved {counts[resource]}, expected {expected_count}'
                )

        current = self.domain_detail(domain_id)['data']
        if any((current.get('counts') or {}).get(k) != v for k, v in counts.items()):
            raise APIError('Domain statistics changed during full-context retrieval')

        manifest = {
            'domain_id': domain_id,
            'domain': domain,
            'counts': counts,
            'entries': len(rows),
            'complete': True,
            'endpoints': endpoints,
            'base_url': self.base,
            'retrieved_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'scope': 'Complete paginated live listing; not a transactional snapshot or proof of reading.',
        }
        return rows, manifest


# ---------- Human-readable formatters ----------

def clip(text, width):
    text = ' '.join(str(text or '').split())
    if width and len(text) > width:
        return text[: width - 1].rstrip() + '…'
    return text


def counts_line(c):
    c = c or {}
    return f'{c.get("insights", 0)} insights · {c.get("problems", 0)} problems · {c.get("papers", 0)} papers'


def domain_name(d):
    return d.get('name_en') or d.get('name') or d.get('id')


def fmt_entry(e, width, indent='   '):
    kind = 'insight' if e.get('kind') == 'insight' else 'problem'
    head = f'[{kind}] {e.get("id")}  ({e.get("paper_count", 0)} supporting papers)'
    if e.get('unit') and e.get('unit') not in str(e.get('id')):
        head += f'  domain: {e.get("unit")}'
    if e.get('score') is not None and isinstance(e['score'], (int, float)):
        head += f'  score {e["score"]:.3f}'
    lines = [head, f'{indent}{clip(e.get("statement"), width)}']
    if e.get('mechanism'):
        lines.append(f'{indent}mechanism: {clip(e["mechanism"], width)}')
    if e.get('scope'):
        lines.append(f'{indent}scope: {clip(e["scope"], width)}')
    techs = [t.get('name') for t in (e.get('techniques') or []) if isinstance(t, dict) and t.get('name')]
    if techs:
        lines.append(f'{indent}techniques: {clip(", ".join(techs[:8]), width)}')
    return '\n'.join(lines)


def fmt_paper(p, base, width):
    pid = p.get('paper_id') or p.get('id')
    lines = [f'[{pid}] {p.get("title")}']
    meta = [str(x) for x in (p.get('year'), p.get('venue')) if x]
    if p.get('arxiv'):
        meta.append(f'arXiv:{p["arxiv"]}')
    if meta:
        lines.append('   ' + ' · '.join(meta))
    arxiv_part = f'   arXiv: https://arxiv.org/abs/{p["arxiv"]}' if p.get('arxiv') else ''
    lines.append(f'   record: {base}/api/v1/papers/{pid}{arxiv_part}')
    if p.get('thesis'):
        lines.append(f'   thesis: {clip(p["thesis"], width)}')
    prob = p.get('problem') or {}
    if isinstance(prob, dict) and prob.get('statement'):
        lines.append(f'   problem: {clip(prob["statement"], width)}')
    ins = p.get('insight') or {}
    if isinstance(ins, dict):
        if ins.get('statement'):
            lines.append(f'   insight: {clip(ins["statement"], width)}')
        for key in ('works_when', 'fails_when'):
            if ins.get(key):
                lines.append(f'   {key.replace("_", " ")}: {clip(ins[key], width)}')
    ev = p.get('evaluation') or {}
    if isinstance(ev, dict) and ev.get('headline_result'):
        lines.append(f'   headline result: {clip(ev["headline_result"], width)}')
    doms = p.get('domains') or []
    if doms:
        names = [d.get('id', d) if isinstance(d, dict) else d for d in doms]
        lines.append(f'   domains: {", ".join(map(str, names[:8]))}')
    if not p.get('source_card_available', True):
        lines.append('   (no structured source card; metadata only)')
    return '\n'.join(lines)


def page_note(page, noun='results'):
    if page and page.get('has_more'):
        return f'(more {noun} available: rerun with --offset {page.get("next_offset")})'
    return ''


def fmt_domains_search(res, width):
    out = []
    for i, d in enumerate(res.get('data') or [], 1):
        out.append(f'{i}. {d["id"]} — {domain_name(d)}  (score {d.get("score", 0):.3f})')
        out.append(f'   {counts_line(d.get("counts"))}')
        for m in d.get('matches') or []:
            out.append(f'   · [{m.get("kind")}] {m.get("id")}: {clip(m.get("statement"), width)}')
    out.append('Ranked by meaning (embeddings + lexical). Open a domain with: domain <id>')
    return '\n'.join(out)


def fmt_domain_overview(res, width):
    d = res['data']
    out = [f'{d["id"]} — {domain_name(d)}', f'{counts_line(d.get("counts"))}']
    if d.get('description') or d.get('description_en'):
        out.append(clip(d.get('description_en') or d.get('description'), 0))
    for kind in ('insights', 'problems'):
        items = d.get(kind) or []
        out.append(f'\nTop {len(items)} {kind} (by supporting papers):')
        out.extend(fmt_entry(e, width) for e in items)
        nxt = d.get(f'{kind}_next_offset')
        if nxt:
            out.append(f'(more: entries {d["id"]} --kind {kind[:-1]} --offset {nxt})')
    return '\n'.join(out)
