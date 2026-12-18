"""Read-only localhost HTTP server exposing a LocalKBBackend or FederatedKBBackend on `/api/v1/*`."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import threading
from urllib.parse import parse_qs, unquote, urlsplit

from ..knowledge.client import APIError
from .store import KBNotFoundError

MAX_BATCH_BODY_BYTES = 65536
MAX_CONCURRENT_REQUESTS = 32
REQUEST_SOCKET_TIMEOUT = 15.0
_LOCAL_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})
_HOST_HEADER_RE = re.compile(r'^(?:\[[0-9a-fA-F:]+\]|[A-Za-z0-9.-]+)(?::([0-9]{1,5}))?$')


def make_kb_handler(backend, *, allowed_hosts=None):
    """Build HTTP request handler bound to `backend` with strict Host allowlist, concurrency cap, and read-only routes."""
    host_allow = frozenset(h.lower() for h in (allowed_hosts or _LOCAL_HOSTS))
    conc_sem = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)

    class KBHandler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            try:
                self.connection.settimeout(REQUEST_SOCKET_TIMEOUT)
            except OSError:
                pass

        def log_message(self, fmt, *args):
            pass

        def _send_json(self, code, payload):
            raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(raw)

        def _send_error(self, exc):
            if isinstance(exc, KBNotFoundError):
                self._send_json(404, {'ok': False, 'error': {'code': 'not_found', 'message': str(exc)}})
                return
            if isinstance(exc, APIError):
                status = exc.status if (exc.status is not None and 400 <= exc.status <= 599) else 502
                self._send_json(status, {'ok': False, 'error': {'code': 'upstream_error', 'message': str(exc)}})
                return
            self._send_json(400, {'ok': False, 'error': {'code': 'bad_request', 'message': str(exc)}})

        def _check_host(self):
            raw_list = self.headers.get_all('Host') or []
            if len(raw_list) > 1 or (self.request_version == 'HTTP/1.1' and len(raw_list) != 1):
                self._send_json(400, {'ok': False, 'error': {'code': 'bad_host', 'message': 'Invalid or missing Host header'}})
                return False
            if not raw_list:
                return True
            raw_host = raw_list[0].strip().lower()
            m = _HOST_HEADER_RE.fullmatch(raw_host)
            if not m:
                self._send_json(403, {'ok': False, 'error': {'code': 'forbidden_host', 'message': 'Invalid Host header'}})
                return False
            if m.group(1):
                port = int(m.group(1))
                if not 1 <= port <= 65535:
                    self._send_json(403, {'ok': False, 'error': {'code': 'forbidden_host', 'message': 'Invalid Host port'}})
                    return False
            hostname = raw_host[1:].split(']')[0] if raw_host.startswith('[') else raw_host.split(':')[0]
            if hostname in host_allow:
                return True
            self._send_json(403, {'ok': False, 'error': {'code': 'forbidden_host', 'message': 'Invalid Host header'}})
            return False

        def _qs(self, raw_query):
            parsed = parse_qs(raw_query, keep_blank_values=False)
            return {k: v[0] for k, v in parsed.items() if v}

        def do_GET(self):
            if not conc_sem.acquire(blocking=False):
                self._send_json(503, {'ok': False, 'error': {'code': 'busy', 'message': 'Too many concurrent requests'}})
                return
            try:
                if not self._check_host():
                    return
                parts = urlsplit(self.path)
                path = parts.path.rstrip('/') or '/'
                qs = self._qs(parts.query)
                if path == '/health':
                    self._send_json(200, {'ok': True, 'data': {'status': 'ok', 'origin': backend.origin_uri}})
                    return
                if path == '/api/v1/stats':
                    self._send_json(200, backend.stats())
                    return
                if path == '/api/v1/domains/search':
                    q = qs.get('q') or ''
                    if not q:
                        raise ValueError('Missing query parameter q')
                    res = backend.domains_search(
                        q,
                        limit=int(qs.get('limit', 10)),
                        evidence=int(qs.get('evidence', 3)),
                    )
                    self._send_json(200, res)
                    return
                if path in ('/api/v1/domains', '/api/v1/units'):
                    res = backend.domains_list(
                        q=qs.get('q'),
                        limit=int(qs.get('limit', 50)),
                        offset=int(qs.get('offset', 0)),
                    )
                    self._send_json(200, res)
                    return
                if path == '/api/v1/search':
                    q = qs.get('q') or ''
                    if not q:
                        raise ValueError('Missing query parameter q')
                    res = backend.lexical_search(
                        q,
                        kind=qs.get('kind'),
                        domain=qs.get('unit'),
                        mode=qs.get('mode', 'all'),
                        fields=qs.get('fields'),
                        limit=int(qs.get('limit', 20)),
                        offset=int(qs.get('offset', 0)),
                        sort=qs.get('sort'),
                    )
                    self._send_json(200, res)
                    return
                if path == '/api/v1/search/semantic':
                    q = qs.get('q') or ''
                    if not q:
                        raise ValueError('Missing query parameter q')
                    res = backend.semantic_search(
                        q,
                        kind=qs.get('kind'),
                        domain=qs.get('unit'),
                        limit=int(qs.get('limit', 20)),
                        sort=qs.get('sort', 'paper_count'),
                    )
                    self._send_json(200, res)
                    return
                if path == '/api/v1/papers/by-arxiv':
                    arx = qs.get('id') or ''
                    if not arx:
                        raise ValueError('Missing id parameter')
                    res, _ = backend.paper(arx)
                    self._send_json(200, res)
                    return
                if path.startswith('/api/v1/entries/'):
                    eid = unquote(path[len('/api/v1/entries/') :])
                    self._send_json(200, backend.entry(eid))
                    return
                if path.startswith('/api/v1/papers/'):
                    rest_paper = unquote(path[len('/api/v1/papers/') :]).strip('/')
                    if rest_paper.endswith('/text') and hasattr(backend, 'fetch_paper_text'):
                        pid = rest_paper[: -len('/text')].strip('/')
                        if not pid:
                            raise ValueError('Missing paper_id before /text')
                        res = backend.fetch_paper_text(
                            pid,
                            start=int(qs.get('start', 0)),
                            chars=int(qs.get('chars', 18000)),
                            find=qs.get('find'),
                        )
                        self._send_json(200, {'ok': True, 'data': res})
                        return
                    res, _ = backend.paper(rest_paper)
                    self._send_json(200, res)
                    return
                if path.startswith('/api/v1/domains/'):
                    rest = path[len('/api/v1/domains/') :].split('/')
                    did = unquote(rest[0])
                    if len(rest) == 1:
                        self._send_json(200, backend.domain_detail(did))
                        return
                    if len(rest) == 2 and rest[1] == 'overview':
                        self._send_json(200, backend.domain_overview(did, limit=int(qs.get('limit', 20))))
                        return
                    if len(rest) == 2 and rest[1] in ('insights', 'problems', 'papers'):
                        res = backend.domain_entries(
                            did,
                            rest[1],
                            q=qs.get('q'),
                            sort=qs.get('sort'),
                            mode=qs.get('mode', 'all'),
                            limit=int(qs.get('limit', 20)),
                            offset=int(qs['offset']) if 'offset' in qs else None,
                            after=qs.get('after'),
                        )
                        self._send_json(200, res)
                        return
                self._send_json(404, {'ok': False, 'error': {'code': 'not_found', 'message': 'Unknown route'}})
            except (KBNotFoundError, ValueError, APIError) as exc:
                self._send_error(exc)
            finally:
                conc_sem.release()

        def do_POST(self):
            if not conc_sem.acquire(blocking=False):
                self._send_json(503, {'ok': False, 'error': {'code': 'busy', 'message': 'Too many concurrent requests'}})
                return
            try:
                if not self._check_host():
                    return
                parts = urlsplit(self.path)
                if parts.path.rstrip('/') != '/api/v1/papers/batch':
                    self._send_json(404, {'ok': False, 'error': {'code': 'not_found', 'message': 'Only /api/v1/papers/batch supports POST'}})
                    return
                try:
                    length = int(self.headers.get('Content-Length') or '0')
                except ValueError:
                    self._send_json(400, {'ok': False, 'error': {'code': 'bad_request', 'message': 'Invalid Content-Length'}})
                    return
                if length <= 0:
                    self._send_json(400, {'ok': False, 'error': {'code': 'bad_request', 'message': 'Empty POST body'}})
                    return
                if length > MAX_BATCH_BODY_BYTES:
                    self._send_json(413, {'ok': False, 'error': {'code': 'payload_too_large', 'message': f'Body exceeds {MAX_BATCH_BODY_BYTES} bytes'}})
                    return
                body = json.loads(self.rfile.read(length).decode('utf-8'))
                ids = body.get('ids') if isinstance(body, dict) else None
                if not isinstance(ids, list) or not ids:
                    raise ValueError('JSON body must contain non-empty ids[]')
                self._send_json(200, backend.papers_batch(ids))
            except (KBNotFoundError, ValueError, APIError, UnicodeError) as exc:
                self._send_error(exc)
            finally:
                conc_sem.release()

    return KBHandler


def create_kb_server(backend, *, host='127.0.0.1', port=8765):
    """Create a `ThreadingHTTPServer` bound to `host:port` for the given `backend`."""
    allowed = _LOCAL_HOSTS | ({host} if host not in ('0.0.0.0', '::') else set())
    handler_cls = make_kb_handler(backend, allowed_hosts=allowed)
    return ThreadingHTTPServer((host, int(port)), handler_cls)


__all__ = ['create_kb_server', 'make_kb_handler']
