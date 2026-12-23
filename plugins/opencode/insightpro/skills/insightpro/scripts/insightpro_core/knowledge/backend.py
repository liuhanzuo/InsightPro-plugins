"""Unified read-only KnowledgeBackend abstraction across remote API, local SQLite KB, and federated mode."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
from urllib.parse import urlencode
import uuid

from .. import PUBLIC_API
from .client import APIError, InsightProClient, normalize_base, paper_id, parse_paper_key
from ..kb import LOCAL_PAPER_ID_BASE, resolve_kb_paths
from ..kb.store import KBNotFoundError, LocalKBStore


class LocalKBBackend:
    """Read-only `KnowledgeBackend` backed directly by local `kb.sqlite` with full ledger capture."""

    def __init__(self, kb_path, *, ledger=None):
        self.store = LocalKBStore(kb_path)
        self.ledger = ledger
        self.origin_uri = self.store.origin_uri
        self.base = self.origin_uri
        self.allowed_origins = [self.origin_uri]

    def _record_call(self, rel_path, params, fn, *, method='GET', body=None):
        query = {k: v for k, v in (params or {}).items() if v not in (None, '')}
        qs = f'?{urlencode(sorted(query.items()))}' if query else ''
        url = f'{self.origin_uri}/api/v1{rel_path}{qs}'
        req_id = uuid.uuid4().hex
        try:
            res = fn()
        except KBNotFoundError as exc:
            err_body = json.dumps({'ok': False, 'error': {'code': 'not_found', 'message': str(exc)}}).encode('utf-8')
            if self.ledger:
                self.ledger.record_api_response(
                    method=method,
                    url=url,
                    requested_url=url,
                    status=404,
                    raw_bytes=err_body,
                    request_id=req_id,
                    attempt=1,
                    max_attempts=1,
                    retrying=False,
                    outcome='http_error',
                    error=f'HTTP 404: {exc}',
                )
            raise APIError(f'Local KB 404 for {url}: {exc}', transient=False, status=404, outcome='http_error') from exc
        except ValueError as exc:
            raise APIError(str(exc), transient=False, status=400, outcome='error') from exc

        raw_bytes = json.dumps(res, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        if self.ledger:
            ev = self.ledger.record_api_response(
                method=method,
                url=url,
                requested_url=url,
                status=200,
                raw_bytes=raw_bytes,
                request_id=req_id,
                attempt=1,
                max_attempts=1,
                retrying=False,
                outcome='ok',
            )
            out = dict(res)
            out['_evidence'] = {
                'evidence_id': ev.get('evidence_id'),
                'verification_level': ev.get('verification_level'),
                'sha256': ev.get('sha256'),
            }
            return out
        return res

    def stats(self):
        return self._record_call('/stats', None, self.store.stats)

    def domains_search(self, query, limit=8, evidence=3):
        return self._record_call(
            '/domains/search',
            {'q': query, 'limit': limit, 'evidence': evidence},
            lambda: self.store.domains_search(query, limit=limit, evidence=evidence),
        )

    def domains_list(self, q=None, limit=20, offset=0):
        return self._record_call(
            '/domains',
            {'q': q, 'limit': limit, 'offset': offset},
            lambda: self.store.domains_list(q=q, limit=limit, offset=offset),
        )

    def domain_detail(self, domain_id):
        return self._record_call(
            f'/domains/{domain_id}',
            None,
            lambda: self.store.domain_detail(domain_id),
        )

    def domain_overview(self, domain_id, limit=8):
        return self._record_call(
            f'/domains/{domain_id}/overview',
            {'limit': limit},
            lambda: self.store.domain_overview(domain_id, limit=limit),
        )

    def domain_entries(self, domain_id, kind, *, q=None, sort=None, mode='all', limit=20, offset=None, after=None):
        resource = kind if kind.endswith('s') else kind + 's'
        params = {'q': q, 'sort': sort, 'limit': limit, 'offset': offset, 'after': after}
        if resource != 'papers':
            params['mode'] = mode
        return self._record_call(
            f'/domains/{domain_id}/{resource}',
            params,
            lambda: self.store.domain_entries(
                domain_id, kind, q=q, sort=sort, mode=mode, limit=limit, offset=offset, after=after
            ),
        )

    def semantic_search(self, query, *, kind=None, domain=None, limit=10, sort='relevance'):
        return self._record_call(
            '/search/semantic',
            {'q': query, 'kind': kind, 'unit': domain, 'limit': limit, 'sort': sort},
            lambda: self.store.semantic_search(query, kind=kind, domain=domain, limit=limit, sort=sort),
        )

    def lexical_search(self, query, *, kind=None, domain=None, mode='all', fields=None, limit=10, offset=0, sort=None):
        return self._record_call(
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
            lambda: self.store.lexical_search(
                query, kind=kind, domain=domain, mode=mode, fields=fields, limit=limit, offset=offset, sort=sort
            ),
        )

    def entry(self, entry_id):
        return self._record_call(f'/entries/{entry_id}', None, lambda: self.store.entry(entry_id))

    def paper(self, key):
        kind_or_kb = 'kb' if str(key).strip().startswith('kb://') else None
        if kind_or_kb == 'kb':
            res = self._record_call('/papers/lookup', {'id': str(key)}, lambda: self.store.paper(key)[0])
        else:
            kind, value = parse_paper_key(key)
            rel = f'/papers/{value}' if kind == 'numeric' else '/papers/by-arxiv'
            params = None if kind == 'numeric' else {'id': value}
            res = self._record_call(rel, params, lambda: self.store.paper(key)[0])
        data = res.get('data')
        papers = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
        return res, papers

    def papers_batch(self, ids):
        clean_ids = [paper_id(x) for x in ids]
        return self._record_call(
            '/papers/batch',
            None,
            lambda: self.store.papers_batch(clean_ids),
            method='POST',
            body={'ids': clean_ids},
        )

    def domain_context(self, domain_id):
        try:
            return self.store.domain_context(domain_id)
        except KBNotFoundError as exc:
            raise APIError(str(exc), transient=False, status=404, outcome='http_error') from exc

    def fetch_paper_text(self, key, *, start=0, chars=18000, find=None):
        """Read bounded local paper full text and capture verifiable `source_type='paper'` evidence."""
        try:
            res = self.store.get_paper_text(key, start=start, chars=chars, find=find)
        except KBNotFoundError as exc:
            raise APIError(str(exc), transient=False, status=404, outcome='http_error') from exc
        if (
            self.ledger
            and self.ledger.enabled
            and isinstance(res.get('text'), str)
            and res['text']
            and not res.get('out_of_range')
            and res.get('verification_level') != 'unverifiable'
        ):
            chunk = res['text']
            receipt = {k: v for k, v in res.items() if k != 'text'}
            receipt['excerpt_text'] = chunk
            receipt['excerpt_preview'] = chunk[:2000]
            ev = self.ledger.register_evidence(
                source_type='paper',
                title=res.get('title') or res['url'],
                url=res['url'],
                content=receipt,
                verification_level='captured',
                outcome='ok',
                metadata={
                    'paper_id': res.get('paper_id'),
                    'final_url': res.get('final_url'),
                    'source_format': res.get('source_format'),
                    'start_char': res.get('start_char'),
                    'end_char': res.get('end_char'),
                    'source_text_sha256': res.get('source_text_sha256'),
                    'returned_text_sha256': res.get('returned_text_sha256'),
                },
            )
            res['_evidence'] = {'evidence_id': ev.get('evidence_id'), 'verification_level': ev.get('verification_level')}
        return res


class FederatedKBBackend:
    """Combine a `LocalKBBackend` with a `RemoteInsightProBackend` via O(1) routing and RRF fusion."""

    def __init__(self, local_backend, remote_backend):
        self.local = local_backend
        self.remote = remote_backend
        self.origin_uri = local_backend.origin_uri
        self.base = self.origin_uri
        self.allowed_origins = [local_backend.origin_uri, remote_backend.base]

    def _has_local_domain(self, domain_id):
        with closing(self.local.store._connect()) as conn:
            return bool(conn.execute('SELECT 1 FROM domains WHERE id = ?', (domain_id,)).fetchone())

    def _has_local_entry(self, entry_id):
        with closing(self.local.store._connect()) as conn:
            return bool(conn.execute('SELECT 1 FROM entries WHERE id = ?', (entry_id,)).fetchone())

    def stats(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_loc = pool.submit(self.local.stats)
            f_rem = pool.submit(self.remote.stats)
            loc = f_loc.result()
            try:
                rem = f_rem.result()
            except APIError as exc:
                return {**loc, 'remote_warning': str(exc)}
        ld = loc['data']
        rd = rem['data']
        lby = ld.get('by_kind') or {}
        rby = rd.get('by_kind') or {}
        return {
            'ok': True,
            'data': {
                'entries': int(ld.get('entries', 0)) + int(rd.get('entries', 0)),
                'by_kind': {
                    'insight': int(lby.get('insight', 0)) + int(rby.get('insight', 0)),
                    'problem': int(lby.get('problem', 0)) + int(rby.get('problem', 0)),
                },
                'units': int(ld.get('units', 0)) + int(rd.get('units', 0)),
                'domains': int(ld.get('domains', 0)) + int(rd.get('domains', 0)),
                'papers': int(ld.get('papers', 0)) + int(rd.get('papers', 0)),
                'source_cards': int(ld.get('source_cards', 0)) + int(rd.get('source_cards', 0)),
                'local': ld,
                'remote': rd,
            },
        }

    def domains_search(self, query, limit=8, evidence=3):
        limit = max(1, min(50, int(limit)))
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_loc = pool.submit(self.local.domains_search, query, limit=limit, evidence=evidence)
            f_rem = pool.submit(self.remote.domains_search, query, limit=limit, evidence=evidence)
            loc = f_loc.result()
            rem_rows = []
            rem_err = None
            try:
                rem = f_rem.result()
                rem_rows = rem.get('data') or []
            except APIError as exc:
                rem_err = str(exc)

        loc_rows = loc.get('data') or []
        by_id = {}
        rrf = {}
        for rank, d in enumerate(loc_rows, 1):
            did = d['id']
            by_id[did] = dict(d)
            rrf[did] = rrf.get(did, 0.0) + 1.05 / (60.0 + rank)
        for rank, d in enumerate(rem_rows, 1):
            did = d['id']
            by_id.setdefault(did, dict(d))
            rrf[did] = rrf.get(did, 0.0) + 1.00 / (60.0 + rank)
        ordered = sorted(by_id.values(), key=lambda d: (-rrf[d['id']], d['id']))[:limit]
        for d in ordered:
            d['score'] = round(rrf[d['id']], 4)
        out = {'ok': True, 'data': ordered, 'page': {'count': len(ordered), 'limit': limit, 'method': 'federated-rrf'}}
        if rem_err:
            out['remote_warning'] = rem_err
        return out

    def domains_list(self, q=None, limit=20, offset=0):
        limit = max(1, min(100, int(limit)))
        offset = max(0, int(offset))
        loc = self.local.domains_list(q=q, limit=100, offset=0)
        loc_rows = loc.get('data') or []
        try:
            rem = self.remote.domains_list(q=q, limit=min(100, offset + limit), offset=0)
            rem_rows = rem.get('data') or []
            rem_err = None
        except APIError as exc:
            rem = {'data': [], 'page': {'has_more': False}}
            rem_rows = []
            rem_err = str(exc)
            if not loc_rows:
                raise exc
        merged = loc_rows + [r for r in rem_rows if r['id'] not in {x['id'] for x in loc_rows}]
        sliced = merged[offset : offset + limit]
        has_more = offset + len(sliced) < len(merged) or bool((rem.get('page') or {}).get('has_more'))
        out = {'ok': True, 'data': sliced, 'page': {'count': len(sliced), 'limit': limit, 'has_more': has_more}}
        if rem_err:
            out['remote_warning'] = rem_err
        return out

    def domain_detail(self, domain_id):
        if self._has_local_domain(domain_id):
            return self.local.domain_detail(domain_id)
        return self.remote.domain_detail(domain_id)

    def domain_overview(self, domain_id, limit=8):
        if self._has_local_domain(domain_id):
            return self.local.domain_overview(domain_id, limit=limit)
        return self.remote.domain_overview(domain_id, limit=limit)

    def domain_entries(self, domain_id, kind, *, q=None, sort=None, mode='all', limit=20, offset=None, after=None):
        if self._has_local_domain(domain_id):
            return self.local.domain_entries(
                domain_id, kind, q=q, sort=sort, mode=mode, limit=limit, offset=offset, after=after
            )
        return self.remote.domain_entries(
            domain_id, kind, q=q, sort=sort, mode=mode, limit=limit, offset=offset, after=after
        )

    def domain_context(self, domain_id):
        if self._has_local_domain(domain_id):
            return self.local.domain_context(domain_id)
        return self.remote.domain_context(domain_id)

    def semantic_search(self, query, *, kind=None, domain=None, limit=10, sort='relevance'):
        if domain:
            if self._has_local_domain(domain):
                return self.local.semantic_search(query, kind=kind, domain=domain, limit=limit, sort=sort)
            return self.remote.semantic_search(query, kind=kind, domain=domain, limit=limit, sort=sort)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_loc = pool.submit(self.local.semantic_search, query, kind=kind, limit=limit, sort=sort)
            f_rem = pool.submit(self.remote.semantic_search, query, kind=kind, limit=limit, sort=sort)
            loc_rows = f_loc.result().get('data') or []
            rem_rows = []
            rem_err = None
            try:
                rem_rows = f_rem.result().get('data') or []
            except APIError as exc:
                rem_err = str(exc)
        by_id = {}
        rrf = {}
        for rank, e in enumerate(loc_rows, 1):
            by_id[e['id']] = dict(e)
            rrf[e['id']] = rrf.get(e['id'], 0.0) + 1.05 / (60.0 + rank)
        for rank, e in enumerate(rem_rows, 1):
            by_id.setdefault(e['id'], dict(e))
            rrf[e['id']] = rrf.get(e['id'], 0.0) + 1.00 / (60.0 + rank)
        ordered = sorted(by_id.values(), key=lambda e: (-rrf[e['id']], e['id']))[:limit]
        for e in ordered:
            e['score'] = round(rrf[e['id']], 4)
        out = {'ok': True, 'data': ordered, 'page': {'count': len(ordered), 'limit': limit, 'method': 'federated-rrf'}}
        if rem_err:
            out['remote_warning'] = rem_err
        return out

    def lexical_search(self, query, *, kind=None, domain=None, mode='all', fields=None, limit=10, offset=0, sort=None):
        if domain:
            if self._has_local_domain(domain):
                return self.local.lexical_search(
                    query, kind=kind, domain=domain, mode=mode, fields=fields, limit=limit, offset=offset, sort=sort
                )
            return self.remote.lexical_search(
                query, kind=kind, domain=domain, mode=mode, fields=fields, limit=limit, offset=offset, sort=sort
            )
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_loc = pool.submit(
                self.local.lexical_search, query, kind=kind, mode=mode, fields=fields, limit=limit, offset=offset, sort=sort
            )
            f_rem = pool.submit(
                self.remote.lexical_search, query, kind=kind, mode=mode, fields=fields, limit=limit, offset=offset, sort=sort
            )
            loc_rows = f_loc.result().get('data') or []
            rem_rows = []
            rem_err = None
            try:
                rem_rows = f_rem.result().get('data') or []
            except APIError as exc:
                rem_err = str(exc)
        by_id = {}
        rrf = {}
        for rank, e in enumerate(loc_rows, 1):
            by_id[e['id']] = dict(e)
            rrf[e['id']] = rrf.get(e['id'], 0.0) + 1.05 / (60.0 + rank)
        for rank, e in enumerate(rem_rows, 1):
            by_id.setdefault(e['id'], dict(e))
            rrf[e['id']] = rrf.get(e['id'], 0.0) + 1.00 / (60.0 + rank)
        ordered = sorted(by_id.values(), key=lambda e: (-rrf[e['id']], e['id']))[:limit]
        out = {'ok': True, 'data': ordered, 'page': {'count': len(ordered), 'limit': limit, 'has_more': False}}
        if rem_err:
            out['remote_warning'] = rem_err
        return out

    def entry(self, entry_id):
        if self._has_local_entry(entry_id):
            return self.local.entry(entry_id)
        return self.remote.entry(entry_id)

    def paper(self, key):
        s = str(key).strip()
        if s.startswith('kb://'):
            res, papers = self.local.paper(key)
            for p in papers:
                if isinstance(p, dict):
                    p['_origin_uri'] = self.local.origin_uri
            return res, papers
        kind, value = parse_paper_key(key)
        if kind == 'numeric':
            if int(value) >= LOCAL_PAPER_ID_BASE:
                res, papers = self.local.paper(key)
                for p in papers:
                    if isinstance(p, dict):
                        p['_origin_uri'] = self.local.origin_uri
                return res, papers
            res, papers = self.remote.paper(key)
            for p in papers:
                if isinstance(p, dict):
                    p['_origin_uri'] = self.remote.base
            return res, papers
        res_loc, papers_loc = self.local.paper(key)
        if papers_loc:
            for p in papers_loc:
                if isinstance(p, dict):
                    p['_origin_uri'] = self.local.origin_uri
            return res_loc, papers_loc
        res_rem, papers_rem = self.remote.paper(key)
        for p in papers_rem:
            if isinstance(p, dict):
                p['_origin_uri'] = self.remote.base
        return res_rem, papers_rem

    def papers_batch(self, ids):
        clean_ids = [paper_id(x) for x in ids]
        if not 1 <= len(clean_ids) <= 50:
            raise ValueError('papers_batch accepts 1 to 50 numeric IDs')
        loc_ids = [pid for pid in clean_ids if pid >= LOCAL_PAPER_ID_BASE]
        rem_ids = [pid for pid in clean_ids if pid < LOCAL_PAPER_ID_BASE]
        loc_map = {}
        rem_map = {}
        missing = []
        unavailable = []
        rem_err = None
        if loc_ids:
            lres = self.local.papers_batch(loc_ids)['data']
            for p in lres.get('papers') or []:
                p['_origin_uri'] = self.local.origin_uri
                loc_map[int(p['paper_id'])] = p
            missing.extend(lres.get('missing_ids') or [])
        if rem_ids:
            try:
                rres = self.remote.papers_batch(rem_ids)['data']
                for p in rres.get('papers') or []:
                    p['_origin_uri'] = self.remote.base
                    rem_map[int(p['paper_id'])] = p
                missing.extend(rres.get('missing_ids') or [])
            except APIError as exc:
                if not loc_ids:
                    raise exc
                rem_err = str(exc)
                unavailable.extend(rem_ids)
        ordered_papers = []
        for pid in clean_ids:
            if pid in loc_map:
                ordered_papers.append(loc_map[pid])
            elif pid in rem_map:
                ordered_papers.append(rem_map[pid])
        data_out = {'papers': ordered_papers, 'missing_ids': missing}
        if unavailable:
            data_out['unavailable_ids'] = unavailable
        out = {'ok': True, 'data': data_out}
        if rem_err:
            out['remote_warning'] = rem_err
        return out

    def fetch_paper_text(self, key, *, start=0, chars=18000, find=None):
        return self.local.fetch_paper_text(key, start=start, chars=chars, find=find)


def resolve_backend(
    *,
    kb_path=None,
    federate=False,
    base_url=None,
    lang='en',
    timeout=60,
    ledger=None,
    task_meta=None,
):
    """Resolve the active `KnowledgeBackend` enforcing task-locked provenance invariants."""
    if isinstance(task_meta, dict):
        task_kb = task_meta.get('kb_path')
        task_mode = task_meta.get('kb_mode') or ('local' if task_kb else 'remote')
        if kb_path:
            req_kb_dir = str(resolve_kb_paths(kb_path)[0])
            if not task_kb or str(Path(task_kb).resolve()) != str(req_kb_dir):
                raise ValueError(
                    f'CLI --kb ({req_kb_dir}) contradicts task.json kb_path ({task_kb!r}); initialize a separate task.'
                )
        if federate and task_mode == 'local':
            raise ValueError('CLI --federate contradicts task.json kb_mode="local"; initialize a federated task.')
        task_api_base = task_meta.get('api_base_url') or PUBLIC_API
        if base_url and normalize_base(base_url) != normalize_base(task_api_base):
            raise ValueError(
                f'CLI --base ({normalize_base(base_url)}) contradicts task.json api_base_url ({normalize_base(task_api_base)}); '
                'initialize a separate task.'
            )
        eff_kb = kb_path or task_kb
        eff_federate = bool(federate or task_mode == 'federated')
        eff_base = task_api_base
    else:
        eff_kb = kb_path or os.environ.get('INSIGHTPRO_KB_PATH')
        eff_federate = bool(federate or os.environ.get('INSIGHTPRO_KB_FEDERATE') == '1')
        eff_base = base_url or os.environ.get('INSIGHTPRO_API_BASE_URL') or PUBLIC_API

    if not eff_kb:
        if eff_federate:
            raise ValueError('--federate requires --kb <path>')
        return InsightProClient(base_url=eff_base, lang=lang, timeout=timeout, ledger=ledger)

    local = LocalKBBackend(eff_kb, ledger=ledger)
    if isinstance(task_meta, dict) and task_meta.get('kb_origin') and local.origin_uri != task_meta['kb_origin']:
        raise ValueError(
            f'Local KB origin ({local.origin_uri}) contradicts task.json kb_origin ({task_meta["kb_origin"]}); initialize a separate task.'
        )
    if eff_federate:
        remote = InsightProClient(base_url=normalize_base(eff_base), lang=lang, timeout=timeout, ledger=ledger)
        return FederatedKBBackend(local, remote)
    return local


__all__ = [
    'FederatedKBBackend',
    'LocalKBBackend',
    'resolve_backend',
]
