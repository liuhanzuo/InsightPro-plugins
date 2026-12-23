"""Sharded, content-addressed, concurrency-safe Evidence Ledger."""
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit
import uuid

from .. import PUBLIC_API
from ..utils import (
    append_jsonl_locked,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    ensure_within,
    locked_file,
    read_json,
    redact_bytes,
    redact_secrets,
    redact_value,
    sha256_bytes,
    sha256_file,
    utc_now,
    validate_identifier,
)

SOURCE_TYPES = ('insightpro_api', 'web', 'arxiv', 'paper', 'local_note', 'full_context')
VERIFICATION_LEVELS = ('captured', 'cited_only', 'unverifiable')


class EvidenceIntegrityError(ValueError):
    """Raised when ledger records or response snapshots fail integrity verification."""


ARXIV_HOSTS = frozenset({'arxiv.org', 'www.arxiv.org', 'export.arxiv.org'})
DOI_HOSTS = frozenset({'doi.org', 'www.doi.org', 'dx.doi.org'})
KB_UID_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,47}$')
_ARXIV_MODERN_RE = re.compile(r'^(?P<base>\d{4}\.\d{4,5})(?:v(?P<ver>\d+))?$', re.I)
_ARXIV_LEGACY_RE = re.compile(r'^(?P<archive>[a-z-]+)(?:\.[a-z]{2})?/(?P<num>\d{7})(?:v(?P<ver>\d+))?$', re.I)
DOI_RE = re.compile(r'^10\.\d{4,9}/\S+$')


def parse_knowledge_origin(raw):
    """Parse an HTTP(S) base URL or `kb://<kb_uid>` origin into `(scheme, netloc)`, or return None."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    scheme = (parts.scheme or '').lower()
    if scheme in ('http', 'https'):
        http_parts = _safe_http_urlsplit(text)
        if http_parts is None:
            return None
        return (http_parts.scheme.lower(), http_parts.netloc.lower())
    if scheme == 'kb':
        netloc = (parts.netloc or '').lower()
        if (
            not netloc
            or ':' in netloc
            or parts.username
            or parts.password
            or parts.fragment
            or '..' in (parts.path or '')
            or not KB_UID_RE.fullmatch(netloc)
        ):
            return None
        return ('kb', netloc)
    return None


def expected_origins_for_task(meta):
    """Return deduplicated allowed knowledge origin strings from a `task.json` metadata dict."""
    if not isinstance(meta, dict):
        return []
    raw_list = []
    explicit = meta.get('allowed_api_origins')
    clean_explicit = [x.strip() for x in explicit if isinstance(x, str) and x.strip()] if isinstance(explicit, list) else []
    if clean_explicit:
        raw_list.extend(clean_explicit)
    else:
        kb_origin = meta.get('kb_origin')
        api_base = meta.get('api_base_url')
        kb_mode = meta.get('kb_mode')
        if isinstance(kb_origin, str) and kb_origin.strip():
            raw_list.append(kb_origin.strip())
            if kb_mode == 'federated' and isinstance(api_base, str) and api_base.strip():
                raw_list.append(api_base.strip())
        elif isinstance(api_base, str) and api_base.strip():
            raw_list.append(api_base.strip())
    out = []
    seen = set()
    for item in raw_list:
        s = item.strip().rstrip('/')
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _safe_http_urlsplit(raw):
    """Parse an HTTP(S) URL with valid netloc, hostname, and optional numeric port, or return None."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme.lower() not in ('http', 'https') or not parts.netloc or not parts.hostname:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    return parts


def normalize_url_for_match(url):
    """Canonicalize an HTTP(S) or `kb://<kb_uid>` URL cleanly for paper/source matching.

    http and https count as the same source: indexes return http links that the fetcher reads over https.
    """
    kb_orig = parse_knowledge_origin(url)
    if kb_orig is not None and kb_orig[0] == 'kb':
        parts = urlsplit(str(url).strip())
        path = (parts.path or '').rstrip('/')
        query = f'?{parts.query}' if parts.query else ''
        return f'kb://{kb_orig[1]}{path}{query}'
    parts = _safe_http_urlsplit(url)
    if parts is None:
        return ''
    scheme = 'https' if parts.scheme.lower() == 'http' else parts.scheme.lower()
    host = parts.netloc.lower()
    path = (parts.path or '').rstrip('/')
    query = f'?{parts.query}' if parts.query else ''
    return f'{scheme}://{host}{path}{query}'


def canonical_doi(raw):
    """Normalize a bare DOI, `doi:` ref, or `doi.org`/`dx.doi.org` URL to lowercase `10.<reg>/<suffix>`."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.lower().startswith(('http://', 'https://')):
        parts = _safe_http_urlsplit(text)
        if parts is None or (parts.hostname or '').lower() not in DOI_HOSTS:
            return None
        candidate = unquote(parts.path or '').lstrip('/')
    elif text.lower().startswith('doi:'):
        candidate = text[4:].strip()
    else:
        candidate = text
    candidate = candidate.rstrip('/')
    if DOI_RE.fullmatch(candidate):
        return candidate.lower()
    return None


def parse_arxiv_id(raw, *, url_only=False):
    """Parse an arXiv ID, arXiv URL, or `10.48550/arXiv.*` DOI into `(canonical_base, version_or_none)`."""
    if not raw or not isinstance(raw, str):
        return None, None
    text = raw.strip()
    if not text:
        return None, None
    if text.lower().startswith(('http://', 'https://')):
        parts = _safe_http_urlsplit(text)
        if parts is None:
            return None, None
        host = (parts.hostname or '').lower()
        if host in ARXIV_HOSTS:
            decoded_path = unquote(parts.path or '')
            m = re.match(r'^/(?:abs|pdf|html)/([^?#]+)$', decoded_path, flags=re.I)
            if not m:
                return None, None
            candidate = m.group(1).rstrip('/')
            if candidate.lower().endswith('.pdf'):
                candidate = candidate[:-4]
        elif host in DOI_HOSTS:
            doi = canonical_doi(text)
            if doi and doi.startswith('10.48550/arxiv.'):
                candidate = doi[len('10.48550/arxiv.') :]
            else:
                return None, None
        else:
            return None, None
    else:
        if url_only:
            return None, None
        doi = canonical_doi(text)
        if doi and doi.startswith('10.48550/arxiv.'):
            candidate = doi[len('10.48550/arxiv.') :]
        else:
            candidate = re.sub(r'^arxiv:', '', text, flags=re.I).strip()
            if candidate.lower().endswith('.pdf'):
                candidate = candidate[:-4]
    m_mod = _ARXIV_MODERN_RE.fullmatch(candidate)
    if m_mod:
        ver = int(m_mod.group('ver')) if m_mod.group('ver') else None
        return m_mod.group('base').lower(), ver
    m_leg = _ARXIV_LEGACY_RE.fullmatch(candidate)
    if m_leg:
        ver = int(m_leg.group('ver')) if m_leg.group('ver') else None
        return f'{m_leg.group("archive").lower()}/{m_leg.group("num")}', ver
    return None, None


def canonical_arxiv_id(raw, *, url_only=False):
    """Normalize an arXiv ID, arXiv URL, or `10.48550/arXiv.*` DOI to its versionless lowercase base ID."""
    return parse_arxiv_id(raw, url_only=url_only)[0]


def arxiv_versions_compatible(captured_ver, cited_ver):
    """Return True when either version is unspecified or both specify the exact same arXiv version."""
    return captured_ver is None or cited_ver is None or captured_ver == cited_ver


def is_search_snapshot_payload(src_type, payload):
    """Return True when a captured ledger record is an aggregate search/citation list payload."""
    return src_type in ('arxiv', 'web') and isinstance(payload, dict) and isinstance(payload.get('papers'), list)


def extract_paper_row_identities(item):
    """Return `(urls_set, arxiv_pairs_list, dois_set)` extracted from a single `papers[]` row."""
    urls_set, arxiv_pairs, dois_set = set(), [], set()
    if not isinstance(item, dict):
        return urls_set, arxiv_pairs, dois_set
    seen_arx = set()
    for field in ('url', 'landing_page_url', 'pdf_url', 'doi'):
        val = item.get(field)
        if not isinstance(val, str) or not val.strip():
            continue
        u_norm = normalize_url_for_match(val)
        if u_norm:
            urls_set.add(u_norm)
        base, ver = parse_arxiv_id(val)
        if base:
            pair = (base, ver)
            if pair not in seen_arx:
                seen_arx.add(pair)
                arxiv_pairs.append(pair)
        doi = canonical_doi(val)
        if doi:
            dois_set.add(doi)
    return urls_set, arxiv_pairs, dois_set


def extract_search_snapshot_papers(payload):
    """Index `payload['papers']` entries by normalized URL, `(arxiv_version, item)` list, and canonical DOI."""
    urls_map, arxiv_map, doi_map = {}, {}, {}
    if not isinstance(payload, dict) or not isinstance(payload.get('papers'), list):
        return urls_map, arxiv_map, doi_map
    for item in payload['papers']:
        if not isinstance(item, dict):
            continue
        urls_set, arxiv_pairs, dois_set = extract_paper_row_identities(item)
        for u_norm in urls_set:
            urls_map.setdefault(u_norm, item)
        for base, ver in arxiv_pairs:
            arxiv_map.setdefault(base, []).append((ver, item))
        for doi in dois_set:
            doi_map.setdefault(doi, item)
    return urls_map, arxiv_map, doi_map


def resolve_alias_root(alias_parent, key):
    """Resolve canonical root key in a disjoint-set equivalence map."""
    if not key or not alias_parent:
        return key
    cur = key
    seen = set()
    while cur in alias_parent and alias_parent[cur] != cur and cur not in seen:
        seen.add(cur)
        cur = alias_parent[cur]
    return cur


def _union_keys(alias_parent, strong_keys, url_keys=()):
    """Merge canonical strong keys of one work and safely attach unambiguous URL aliases."""
    strong = [k for k in dict.fromkeys(strong_keys) if k]
    urls = [k for k in dict.fromkeys(url_keys) if k]
    if not strong and len(urls) < 2:
        return
    all_keys = strong or urls
    roots = [resolve_alias_root(alias_parent, k) for k in all_keys]
    canonical = next((r for r in roots if r.startswith('paper:')), None)
    if canonical is None:
        canonical = next((r for r in roots if r.startswith('arxiv:')), None)
    if canonical is None:
        canonical = next((r for r in roots if r.startswith('doi:')), roots[0])
    for k in all_keys:
        r = resolve_alias_root(alias_parent, k)
        alias_parent[r] = canonical
        alias_parent[k] = canonical
    if strong:
        # Attach URL aliases only when they are not already bound to a different strong-ID root.
        for uk in urls:
            if uk not in alias_parent:
                alias_parent[uk] = canonical
            else:
                uk_root = resolve_alias_root(alias_parent, uk)
                if uk_root == uk:
                    alias_parent[uk] = canonical


class EvidenceLedger:
    """Append-only sharded evidence ledger backed by content-addressed JSON snapshots."""

    def __init__(
        self,
        task_dir=None,
        actor='main',
        base_url=PUBLIC_API,
        enabled=True,
        *,
        expected_generation=None,
        expected_instance_id=None,
    ):
        self.task_dir = Path(task_dir).resolve() if task_dir else None
        if self.task_dir is not None:
            ensure_within(self.task_dir, self.task_dir)
        self.actor = validate_identifier(actor, 'actor')
        self.base_url = (base_url or PUBLIC_API).rstrip('/')
        self.enabled = bool(enabled) and (self.task_dir is not None)
        self._expected_generation = expected_generation
        self._expected_instance_id = expected_instance_id

    @classmethod
    def for_task(cls, task_dir, actor='main', base_url=None, enabled=None):
        """Construct a ledger failing closed when task.json is missing/unreadable."""
        task_path = Path(task_dir).resolve()
        ensure_within(task_path, task_path)
        task_file = ensure_within(task_path / 'task.json', task_path)
        meta = read_json(task_file)
        if not isinstance(meta, dict):
            raise EvidenceIntegrityError(f'Invalid task.json object in {task_path}')
        raw_enabled = meta.get('logging_enabled')
        if raw_enabled is None:
            raw_enabled = False
        effective_enabled = bool(raw_enabled) if enabled is None else (bool(raw_enabled) and bool(enabled))
        effective_base = base_url or meta.get('api_base_url') or PUBLIC_API
        expected_gen = meta.get('evidence_generation', 1)
        expected_instance = meta.get('task_instance_id')
        return cls(
            task_dir=task_path,
            actor=actor,
            base_url=effective_base,
            enabled=effective_enabled,
            expected_generation=expected_gen,
            expected_instance_id=expected_instance,
        )

    @property
    def evidence_dir(self):
        return ensure_within(self.task_dir / 'evidence', self.task_dir)

    @property
    def shards_dir(self):
        return ensure_within(self.evidence_dir / 'shards', self.task_dir)

    @property
    def responses_dir(self):
        return ensure_within(self.evidence_dir / 'responses', self.task_dir)

    @property
    def shard_path(self):
        return ensure_within(self.shards_dir / f'{self.actor}.jsonl', self.task_dir)

    @property
    def _generation_lock_path(self):
        return ensure_within(self.task_dir / '.generation.lock', self.task_dir)

    def _check_live_retention(self):
        """Verify live task.json still permits evidence persistence under expected generation and task instance."""
        if not self.enabled or self.task_dir is None:
            return False, None
        task_file = ensure_within(self.task_dir / 'task.json', self.task_dir)
        meta = read_json(task_file, default=None)
        if not isinstance(meta, dict) or not meta.get('logging_enabled'):
            return False, None
        live_gen = meta.get('evidence_generation', 1)
        if self._expected_generation is not None and live_gen != self._expected_generation:
            return False, live_gen
        live_instance = meta.get('task_instance_id')
        if self._expected_instance_id is not None and live_instance != self._expected_instance_id:
            return False, live_gen
        return True, live_gen

    def _write_snapshot(self, json_bytes):
        digest = sha256_bytes(json_bytes)
        self.responses_dir.mkdir(parents=True, exist_ok=True)
        target = ensure_within(self.responses_dir / f'{digest}.json', self.task_dir)
        lock = ensure_within(self.responses_dir / f'.{digest}.lock', self.task_dir)
        with locked_file(lock):
            if not target.exists():
                atomic_write_bytes(target, json_bytes, mode=0o444)
        return digest, f'evidence/responses/{digest}.json'

    def _append_record_for_actor(self, actor, record):
        self.shards_dir.mkdir(parents=True, exist_ok=True)
        path = ensure_within(self.shards_dir / f'{actor}.jsonl', self.task_dir)
        lock = ensure_within(path.with_suffix('.jsonl.lock'), self.task_dir)
        append_jsonl_locked(path, record, lock_path=lock)
        return record

    def record_api_response(
        self,
        *,
        method,
        url,
        requested_url=None,
        status,
        raw_bytes=b'',
        request_id=None,
        attempt=1,
        max_attempts=1,
        retrying=False,
        outcome='ok',
        error=None,
    ):
        """Record an InsightPro API call and persist verified ok==True 200 snapshots."""
        req_id = request_id or uuid.uuid4().hex
        clean_url = redact_secrets(url)
        clean_req_url = redact_secrets(requested_url or url)
        clean_bytes = redact_bytes(raw_bytes) if raw_bytes else b''
        digest = sha256_bytes(clean_bytes)
        clean_err = redact_secrets(error) if error else None

        is_success = status == 200 and outcome == 'ok' and not clean_err and bool(clean_bytes)

        if not self.enabled:
            return {
                'evidence_id': f'ev-ephemeral-{digest[:8]}-{req_id[:8]}',
                'at': utc_now(),
                'actor': self.actor,
                'source_type': 'insightpro_api',
                'verification_level': 'unverifiable',
                'outcome': outcome,
                'persisted': False,
                'method': method,
                'url': clean_url,
                'requested_url': clean_req_url,
                'status': status,
                'request_id': req_id,
                'attempt': attempt,
                'max_attempts': max_attempts,
                'retrying': bool(retrying),
                'sha256': digest,
                'snapshot_path': None,
                'error': clean_err,
            }

        with locked_file(self._generation_lock_path):
            allowed, live_gen = self._check_live_retention()
            if not allowed:
                return {
                    'evidence_id': f'ev-ephemeral-{digest[:8]}-{req_id[:8]}',
                    'at': utc_now(),
                    'actor': self.actor,
                    'source_type': 'insightpro_api',
                    'verification_level': 'unverifiable',
                    'outcome': outcome,
                    'persisted': False,
                    'method': method,
                    'url': clean_url,
                    'requested_url': clean_req_url,
                    'status': status,
                    'request_id': req_id,
                    'attempt': attempt,
                    'max_attempts': max_attempts,
                    'retrying': bool(retrying),
                    'sha256': digest,
                    'snapshot_path': None,
                    'error': clean_err or 'Evidence logging disabled or task generation cleared',
                }

            snapshot_rel = None
            if is_success:
                try:
                    parsed = json.loads(clean_bytes.decode('utf-8'))
                    payload_bytes = (
                        json.dumps(redact_value(parsed), ensure_ascii=False, separators=(',', ':')) + '\n'
                    ).encode('utf-8')
                except (ValueError, UnicodeError):
                    payload_bytes = (
                        json.dumps(
                            {'raw_text': clean_bytes.decode('utf-8', errors='replace'), 'url': clean_url},
                            ensure_ascii=False,
                        )
                        + '\n'
                    ).encode('utf-8')
                digest, snapshot_rel = self._write_snapshot(payload_bytes)

            ev_id = (
                f'ev-api-{digest[:8]}-{req_id[:8]}-a{attempt}'
                if snapshot_rel
                else f'ev-api-err-{req_id[:8]}-a{attempt}'
            )
            vlevel = 'captured' if snapshot_rel else 'unverifiable'
            record = {
                'evidence_id': ev_id,
                'at': utc_now(),
                'actor': self.actor,
                'source_type': 'insightpro_api',
                'verification_level': vlevel,
                'outcome': outcome,
                'evidence_generation': live_gen,
                'method': method,
                'url': clean_url,
                'requested_url': clean_req_url,
                'status': status,
                'request_id': req_id,
                'attempt': attempt,
                'max_attempts': max_attempts,
                'retrying': bool(retrying),
                'sha256': digest,
                'snapshot_path': snapshot_rel,
                'error': clean_err,
            }
            return self._append_record_for_actor(self.actor, record)

    def _persist_registered_evidence(
        self,
        *,
        live_gen,
        source_type,
        clean_title,
        clean_url,
        wrapper,
        verification_level,
        clean_meta,
        effective_actor,
        outcome,
        obs_suffix,
    ):
        digest = None
        snapshot_rel = None
        if wrapper is not None:
            payload_bytes = (json.dumps(wrapper, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
            digest, snapshot_rel = self._write_snapshot(payload_bytes)
            vlevel = verification_level or 'captured'
        else:
            vlevel = verification_level or ('cited_only' if clean_url else 'unverifiable')

        if vlevel not in VERIFICATION_LEVELS:
            raise ValueError(f'Invalid verification_level: {vlevel!r}')
        if vlevel == 'captured' and not snapshot_rel:
            raise ValueError('Captured evidence requires content to store a verifiable snapshot')

        ev_id = (
            f'ev-{source_type}-{digest[:8]}-{obs_suffix}'
            if snapshot_rel
            else f'ev-{source_type}-{uuid.uuid4().hex[:12]}'
        )
        record = {
            'evidence_id': ev_id,
            'at': utc_now(),
            'actor': effective_actor,
            'source_type': source_type,
            'verification_level': vlevel,
            'outcome': outcome,
            'evidence_generation': live_gen,
            'title': clean_title,
            'url': clean_url,
            'sha256': digest,
            'snapshot_path': snapshot_rel,
            'metadata': clean_meta,
        }
        return self._append_record_for_actor(effective_actor, record)

    def write_full_context(self, domain_id, raw_text, manifest):
        """Atomically write `full_domain_context.jsonl` + manifest and record its receipt under generation lock."""
        clean_title = redact_secrets(f'Full domain context: {domain_id}')
        clean_manifest = redact_value(dict(manifest or {}))
        if not self.enabled:
            return {'persisted': False, 'evidence': None}
        with locked_file(self._generation_lock_path):
            allowed, live_gen = self._check_live_retention()
            if not allowed:
                return {'persisted': False, 'evidence': None}
            self.evidence_dir.mkdir(parents=True, exist_ok=True)
            ctx_path = ensure_within(self.evidence_dir / 'full_domain_context.jsonl', self.task_dir)
            man_path = ensure_within(self.evidence_dir / 'full_domain_manifest.json', self.task_dir)
            atomic_write_text(ctx_path, raw_text)
            atomic_write_json(man_path, clean_manifest)
            rec = self._persist_registered_evidence(
                live_gen=live_gen,
                source_type='full_context',
                clean_title=clean_title,
                clean_url=None,
                wrapper=clean_manifest,
                verification_level='captured',
                clean_meta={},
                effective_actor=self.actor,
                outcome='ok',
                obs_suffix=uuid.uuid4().hex[:8],
            )
            return {'persisted': True, 'evidence': rec}

    def register_evidence(
        self,
        *,
        source_type,
        title,
        url=None,
        content=None,
        verification_level=None,
        metadata=None,
        actor=None,
        outcome='ok',
    ):
        """Explicitly register external or local evidence into the actor's shard with unique observation ID."""
        if source_type not in SOURCE_TYPES:
            raise ValueError(f'Unsupported source_type: {source_type!r}')
        effective_actor = validate_identifier(actor or self.actor, 'actor')
        clean_title = redact_secrets(title or '')
        clean_url = redact_secrets(url) if url else None
        clean_meta = redact_value(metadata or {})

        wrapper = None
        if content is not None:
            if isinstance(content, (bytes, bytearray)):
                text_content = redact_bytes(content).decode('utf-8', errors='replace')
                wrapper = {'source_type': source_type, 'title': clean_title, 'url': clean_url, 'content': text_content}
            elif isinstance(content, dict):
                wrapper = redact_value(content)
            else:
                wrapper = {
                    'source_type': source_type,
                    'title': clean_title,
                    'url': clean_url,
                    'content': redact_secrets(str(content)),
                }

        obs_suffix = uuid.uuid4().hex[:8]
        if not self.enabled:
            digest = sha256_bytes((json.dumps(wrapper, ensure_ascii=False, indent=2) + '\n').encode('utf-8')) if wrapper else None
            ev_id = f'ev-ephemeral-{source_type}-{obs_suffix}'
            return {
                'evidence_id': ev_id,
                'at': utc_now(),
                'actor': effective_actor,
                'source_type': source_type,
                'verification_level': 'unverifiable',
                'outcome': outcome,
                'persisted': False,
                'title': clean_title,
                'url': clean_url,
                'sha256': digest,
                'snapshot_path': None,
                'metadata': clean_meta,
            }

        with locked_file(self._generation_lock_path):
            allowed, live_gen = self._check_live_retention()
            if not allowed:
                digest = sha256_bytes((json.dumps(wrapper, ensure_ascii=False, indent=2) + '\n').encode('utf-8')) if wrapper else None
                return {
                    'evidence_id': f'ev-ephemeral-{source_type}-{obs_suffix}',
                    'at': utc_now(),
                    'actor': effective_actor,
                    'source_type': source_type,
                    'verification_level': 'unverifiable',
                    'outcome': outcome,
                    'persisted': False,
                    'title': clean_title,
                    'url': clean_url,
                    'sha256': digest,
                    'snapshot_path': None,
                    'metadata': clean_meta,
                }

            return self._persist_registered_evidence(
                live_gen=live_gen,
                source_type=source_type,
                clean_title=clean_title,
                clean_url=clean_url,
                wrapper=wrapper,
                verification_level=verification_level,
                clean_meta=clean_meta,
                effective_actor=effective_actor,
                outcome=outcome,
                obs_suffix=obs_suffix,
            )


def _collect_shard_files(task_path):
    evidence_dir = ensure_within(task_path / 'evidence', task_path)
    if not evidence_dir.exists():
        return []
    shards_dir = ensure_within(evidence_dir / 'shards', task_path)
    if not shards_dir.exists():
        return []
    files = []
    for p in sorted(shards_dir.iterdir()):
        if p.suffix == '.jsonl' and not p.name.endswith('.lock'):
            ensure_within(p, task_path)
            files.append(p)
    return files


def _resolve_allowed_origin_set(expected_base_url=None, allowed_origins=None):
    """Build `(origin_tuples_set, raw_origin_labels)` failing closed on unparseable expected origins."""
    raw_list = list(allowed_origins) if allowed_origins is not None else ([expected_base_url] if expected_base_url else [])
    origin_set = set()
    labels = []
    for item in raw_list:
        if not item:
            continue
        labels.append(str(item))
        parsed = parse_knowledge_origin(str(item))
        if parsed is not None:
            origin_set.add(parsed)
        else:
            origin_set.add(('__invalid__', str(item)))
    return origin_set, labels


def read_all_records(task_dir, expected_base_url=None, *, allowed_origins=None):
    """Read and integrity-check authoritative shard logs strictly against content snapshots."""
    task_path = Path(task_dir).resolve()
    ensure_within(task_path, task_path)
    evidence_dir = task_path / 'evidence'
    responses_dir = evidence_dir / 'responses'
    records = []
    errors = []
    verified_blobs = {}
    valid_row_ids = set()

    if evidence_dir.exists():
        try:
            ensure_within(evidence_dir, task_path)
        except ValueError as exc:
            return [], [f'EVIDENCE_PATH_ERROR: {exc}'], {}, set()

    try:
        files = _collect_shard_files(task_path)
    except ValueError as exc:
        return [], [f'EVIDENCE_PATH_ERROR: {exc}'], {}, set()

    if responses_dir.exists():
        try:
            ensure_within(responses_dir, task_path)
        except ValueError as exc:
            errors.append(f'RESPONSES_PATH_ERROR: {exc}')

    expected_origins, expected_labels = _resolve_allowed_origin_set(
        expected_base_url=expected_base_url, allowed_origins=allowed_origins
    )

    seen_attempts = {}
    seen_ids = {}
    snapshot_cache = {}  # snap_rel -> (actual_sha, raw_bytes) or Exception

    for path in files:
        rel_src = str(path.relative_to(task_path))
        shard_actor = path.stem
        try:
            lines = path.read_text(encoding='utf-8').splitlines()
        except (OSError, UnicodeError) as exc:
            errors.append(f'LEDGER_READ_ERROR ({rel_src}): {exc}')
            continue

        for lineno, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                errors.append(f'CORRUPT_LEDGER_LINE ({rel_src}:{lineno}): {exc}')
                continue
            if not isinstance(row, dict):
                errors.append(f'INVALID_LEDGER_ROW ({rel_src}:{lineno}): record must be a JSON object')
                continue
            ev_id = row.get('evidence_id')
            src_type = row.get('source_type')
            vlevel = row.get('verification_level')
            row_actor = row.get('actor')
            if not ev_id or src_type not in SOURCE_TYPES or vlevel not in VERIFICATION_LEVELS:
                errors.append(f'INVALID_LEDGER_SCHEMA ({rel_src}:{lineno}): missing or invalid core evidence fields')
                continue

            row_valid = True
            if row_actor != shard_actor:
                errors.append(
                    f'ACTOR_SHARD_MISMATCH ({rel_src}:{lineno}): actor {row_actor!r} does not match shard {shard_actor!r}'
                )
                row_valid = False

            encoded = json.dumps(row, sort_keys=True, separators=(',', ':'))

            if src_type == 'insightpro_api':
                row_origin = parse_knowledge_origin(str(row.get('url') or ''))
                if expected_origins and row_origin not in expected_origins:
                    exp_desc = expected_base_url or ', '.join(expected_labels)
                    errors.append(f'ORIGIN_MISMATCH ({rel_src}:{lineno}): {row.get("url")} != {exp_desc}')
                    row_valid = False
                if not row.get('request_id') or not row.get('at') or not row.get('sha256'):
                    errors.append(f'API_EVIDENCE_INCOMPLETE ({rel_src}:{lineno}): missing request_id, at, or sha256')
                    row_valid = False
                attempt_key = (row.get('actor'), row.get('request_id'), row.get('attempt'))
                if attempt_key in seen_attempts:
                    if seen_attempts[attempt_key] != encoded:
                        errors.append(f'CONFLICTING_API_RECORD ({rel_src}:{lineno}): conflicting log for {attempt_key}')
                    continue
                seen_attempts[attempt_key] = encoded
            else:
                if src_type == 'paper':
                    row_origin = parse_knowledge_origin(str(row.get('url') or ''))
                    if row_origin is not None and row_origin[0] == 'kb' and expected_origins and row_origin not in expected_origins:
                        exp_desc = expected_base_url or ', '.join(expected_labels)
                        errors.append(f'ORIGIN_MISMATCH ({rel_src}:{lineno}): {row.get("url")} != {exp_desc}')
                        row_valid = False
                if ev_id in seen_ids:
                    if seen_ids[ev_id] != encoded:
                        errors.append(f'CONFLICTING_EVIDENCE_ID ({rel_src}:{lineno}): {ev_id}')
                    continue
            seen_ids[ev_id] = encoded

            snap_rel = row.get('snapshot_path')
            if snap_rel:
                if snap_rel not in snapshot_cache:
                    try:
                        snap_abs = ensure_within(task_path / snap_rel, task_path)
                        ensure_within(snap_abs, responses_dir)
                        if not snap_abs.is_file():
                            raise FileNotFoundError(f'Missing snapshot file: {snap_rel}')
                        raw_snap = snap_abs.read_bytes()
                        actual_sha = sha256_bytes(raw_snap)
                        snapshot_cache[snap_rel] = (actual_sha, raw_snap)
                    except (OSError, ValueError) as exc:
                        snapshot_cache[snap_rel] = exc
                cached = snapshot_cache[snap_rel]
                if isinstance(cached, Exception):
                    errors.append(f'SNAPSHOT_INTEGRITY_ERROR ({rel_src}:{lineno}): {cached}')
                    row_valid = False
                else:
                    actual_sha, raw_snap = cached
                    recorded_sha = row.get('sha256')
                    if actual_sha != recorded_sha:
                        errors.append(
                            f'SNAPSHOT_INTEGRITY_ERROR ({rel_src}:{lineno}): TAMPERED_SNAPSHOT ({snap_rel}): expected {recorded_sha}, got {actual_sha}'
                        )
                        row_valid = False
                    elif row_valid:
                        verified_blobs[ev_id] = raw_snap
            elif vlevel == 'captured':
                errors.append(f'MISSING_SNAPSHOT_PATH ({rel_src}:{lineno}): captured record lacks snapshot_path')
                row_valid = False

            if row_valid:
                valid_row_ids.add(ev_id)
            records.append(row)

    return records, errors, verified_blobs, valid_row_ids


def merge_shards(task_dir):
    """Deterministically rebuild `evidence/ledger.jsonl` strictly from `evidence/shards/*.jsonl`."""
    task_path = Path(task_dir).resolve()
    ensure_within(task_path, task_path)
    evidence_dir = ensure_within(task_path / 'evidence', task_path)
    shards_dir = ensure_within(evidence_dir / 'shards', task_path)
    if not shards_dir.exists():
        return []
    lock_path = ensure_within(evidence_dir / 'ledger.lock', task_path)
    with locked_file(lock_path):
        records, errors, _, _ = read_all_records(task_path)
        if errors:
            raise EvidenceIntegrityError('; '.join(errors))
        dedup = {}
        for row in records:
            key = (
                row.get('evidence_id'),
                row.get('request_id', ''),
                str(row.get('attempt', '')),
                row.get('actor', ''),
                row.get('at', ''),
            )
            dedup[key] = row
        ordered = sorted(dedup.values(), key=lambda r: (r.get('at', ''), r.get('evidence_id', ''), r.get('actor', '')))
        text = ''.join(json.dumps(r, ensure_ascii=False, separators=(',', ':')) + '\n' for r in ordered)
        atomic_write_bytes(ensure_within(evidence_dir / 'ledger.jsonl', task_path), text.encode('utf-8'), mode=0o644)
        return ordered


def _visit_api_payload(node, entries_by_id, papers_by_id, papers_by_arxiv):
    if isinstance(node, dict):
        if node.get('kind') in ('insight', 'problem') and isinstance(node.get('id'), str):
            entries_by_id[node['id']] = node
        pid = node.get('paper_id')
        if pid is None and 'title' in node and isinstance(node.get('id'), int):
            pid = node['id']
        if pid is not None and isinstance(pid, int) and ('title' in node or 'source_card_available' in node or 'arxiv' in node):
            papers_by_id[str(pid)] = node
            if node.get('arxiv'):
                canon_arx = canonical_arxiv_id(str(node['arxiv']))
                papers_by_arxiv[canon_arx or str(node['arxiv']).strip().lower()] = node
        for child in node.values():
            _visit_api_payload(child, entries_by_id, papers_by_id, papers_by_arxiv)
    elif isinstance(node, list):
        for item in node:
            _visit_api_payload(item, entries_by_id, papers_by_id, papers_by_arxiv)


def extract_verified_evidence(task_dir, expected_base_url=None, *, allowed_origins=None):
    """Extract strictly hash-verified InsightPro entries, papers, public sources, and failure records."""
    task_path = Path(task_dir).resolve()
    ensure_within(task_path, task_path)
    records, integrity_errors, verified_blobs, valid_row_ids = read_all_records(
        task_path, expected_base_url=expected_base_url, allowed_origins=allowed_origins
    )
    expected_origins, _ = _resolve_allowed_origin_set(
        expected_base_url=expected_base_url, allowed_origins=allowed_origins
    )

    entries_by_id = {}
    papers_by_id = {}
    papers_by_arxiv = {}
    fetched_urls = {}
    fetched_arxiv = {}
    fetched_dois = {}
    kb_fetched_by_pid = {}
    fetched_chunks_by_sha = {}
    search_result_urls = {}
    search_result_arxiv = {}
    search_result_dois = {}
    alias_parent = {}
    web_evidence_records = {}
    records_by_id = {}
    verified_records_by_id = {}
    verified_payloads_by_id = {}
    api_failures = []
    web_failures = []
    full_context_candidates = []
    observed_actors = set()
    successful_api_calls = 0

    for rec in records:
        ev_id = rec['evidence_id']
        records_by_id[ev_id] = rec
        if rec.get('actor'):
            observed_actors.add(rec['actor'])
        if ev_id not in valid_row_ids:
            continue

        vlevel = rec.get('verification_level')
        src_type = rec.get('source_type')
        outcome = rec.get('outcome', 'ok')

        if src_type == 'insightpro_api':
            if (
                rec.get('status') == 200
                and vlevel == 'captured'
                and outcome == 'ok'
                and not rec.get('error')
                and ev_id in verified_blobs
            ):
                try:
                    payload = json.loads(verified_blobs[ev_id].decode('utf-8'))
                    if isinstance(payload, dict) and payload.get('ok') is True and 'data' in payload:
                        successful_api_calls += 1
                        verified_records_by_id[ev_id] = rec
                        verified_payloads_by_id[ev_id] = payload
                        _visit_api_payload(payload, entries_by_id, papers_by_id, papers_by_arxiv)
                    else:
                        api_failures.append(rec)
                except (ValueError, UnicodeError) as exc:
                    integrity_errors.append(f'SNAPSHOT_PARSE_ERROR ({rec.get("snapshot_path")}): {exc}')
            elif not rec.get('retrying'):
                api_failures.append(rec)

        elif src_type in ('web', 'arxiv', 'paper'):
            if vlevel == 'captured' and outcome == 'ok' and not rec.get('error') and ev_id in verified_blobs:
                try:
                    payload = json.loads(verified_blobs[ev_id].decode('utf-8'))
                    verified_records_by_id[ev_id] = rec
                    verified_payloads_by_id[ev_id] = payload
                    candidate_urls = (
                        rec.get('url'),
                        (rec.get('metadata') or {}).get('final_url'),
                        payload.get('url') if isinstance(payload, dict) else None,
                        payload.get('final_url') if isinstance(payload, dict) else None,
                    )
                    has_kb_url = any((parse_knowledge_origin(u) or (None,))[0] == 'kb' for u in candidate_urls if u)
                    has_http_url = any(_safe_http_urlsplit(u) is not None for u in candidate_urls if u)
                    # Local KB paper fetches (`kb://`) verify local read_depth but must never spoof public web cross-checks.
                    if not has_kb_url and (src_type in ('web', 'arxiv') or has_http_url):
                        web_evidence_records[ev_id] = rec
                    if is_search_snapshot_payload(src_type, payload):
                        for item in payload['papers']:
                            if not isinstance(item, dict):
                                continue
                            u_set, arx_pairs, d_set = extract_paper_row_identities(item)
                            for u_norm in u_set:
                                search_result_urls.setdefault(u_norm, []).append((rec, item))
                            for base, ver in arx_pairs:
                                search_result_arxiv.setdefault(base, []).append((rec, ver, item))
                            for doi in d_set:
                                search_result_dois.setdefault(doi, []).append((rec, item))
                            strong = [f'arxiv:{b}' for b, _ in arx_pairs] + [
                                f'doi:{d}' for d in sorted(d_set) if not d.startswith('10.48550/arxiv.')
                            ]
                            _union_keys(alias_parent, strong, [f'url:{u}' for u in sorted(u_set)])
                    else:
                        direct_strong, direct_urls = [], []
                        seen_kb_pids = set()
                        for u in candidate_urls:
                            norm = normalize_url_for_match(u)
                            if norm:
                                fetched_urls[norm] = rec
                                direct_urls.append(f'url:{norm}')
                                if (parse_knowledge_origin(u) or (None,))[0] == 'kb':
                                    kb_parts = urlsplit(str(u).strip())
                                    m_kb_pid = re.fullmatch(r'/api/v1/papers/([0-9]{1,20})(?:/text)?', kb_parts.path or '')
                                    if m_kb_pid:
                                        kb_pid_str = m_kb_pid.group(1)
                                        if kb_pid_str not in seen_kb_pids:
                                            seen_kb_pids.add(kb_pid_str)
                                            kb_fetched_by_pid.setdefault(kb_pid_str, []).append(rec)
                                        direct_strong.append(f'paper:{kb_pid_str}')
                                else:
                                    doi = canonical_doi(u)
                                    if doi:
                                        fetched_dois[doi] = rec
                                        if not doi.startswith('10.48550/arxiv.'):
                                            direct_strong.append(f'doi:{doi}')
                                    arx_base, arx_ver = parse_arxiv_id(u, url_only=True)
                                    if arx_base:
                                        fetched_arxiv.setdefault(arx_base, []).append((rec, arx_ver))
                                        direct_strong.append(f'arxiv:{arx_base}')
                        if isinstance(payload, dict):
                            src_sha = payload.get('source_text_sha256')
                            sc = payload.get('start_char')
                            ec = payload.get('end_char')
                            tc = payload.get('total_chars')
                            if (
                                isinstance(src_sha, str)
                                and src_sha
                                and isinstance(sc, int)
                                and not isinstance(sc, bool)
                                and isinstance(ec, int)
                                and not isinstance(ec, bool)
                                and isinstance(tc, int)
                                and not isinstance(tc, bool)
                            ):
                                fetched_chunks_by_sha.setdefault(src_sha, []).append(rec)
                        _union_keys(alias_parent, direct_strong, direct_urls)
                except (ValueError, UnicodeError) as exc:
                    integrity_errors.append(f'SNAPSHOT_PARSE_ERROR ({rec.get("snapshot_path")}): {exc}')
            elif vlevel == 'unverifiable':
                web_failures.append(rec)

        elif src_type == 'full_context':
            if vlevel == 'captured' and outcome == 'ok' and ev_id in verified_blobs:
                try:
                    manifest = json.loads(verified_blobs[ev_id].decode('utf-8'))
                    if isinstance(manifest, dict):
                        full_context_candidates.append((ev_id, rec, manifest))
                except (ValueError, UnicodeError) as exc:
                    integrity_errors.append(f'FULL_CONTEXT_MANIFEST_ERROR ({rec.get("snapshot_path")}): {exc}')

    # Require hash-verified receipt + backing file before certifying full_context evidence or indexing entries.
    verified_full_context_ids = set()
    full_context_file = None
    full_ctx = task_path / 'evidence' / 'full_domain_context.jsonl'
    if full_ctx.exists():
        try:
            ensure_within(full_ctx, task_path)
            if not full_ctx.is_file():
                raise ValueError('full_domain_context.jsonl must be a regular file')
            raw_ctx_bytes = full_ctx.read_bytes()
            actual_ctx_sha = sha256_bytes(raw_ctx_bytes)
            full_context_file = {
                'path': 'evidence/full_domain_context.jsonl',
                'bytes': len(raw_ctx_bytes),
                'sha256': actual_ctx_sha,
            }
            matching = []
            for ev_id, rec, m in full_context_candidates:
                m_base = m.get('base_url') or ''
                m_origin = parse_knowledge_origin(m_base) if m_base else None
                if (
                    m.get('sha256') == actual_ctx_sha
                    and m.get('complete') is True
                    and (not expected_origins or m_origin in expected_origins)
                ):
                    matching.append((ev_id, rec, m))
            if not matching:
                integrity_errors.append(
                    'UNVERIFIED_FULL_CONTEXT: full_domain_context.jsonl lacks a matching hash-verified full_context receipt'
                )
            else:
                parsed_entries = {}
                dup_ids = set()
                dom_mismatch = False
                declared_dom = next((m.get('domain_id') for _, _, m in matching if m.get('domain_id')), None)
                declared_counts = next((m.get('counts') for _, _, m in matching if isinstance(m.get('counts'), dict)), None)
                for line in raw_ctx_bytes.decode('utf-8').splitlines():
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    if isinstance(row, dict) and isinstance(row.get('id'), str) and row.get('kind') in ('insight', 'problem'):
                        if declared_dom and row.get('unit') and row.get('unit') != declared_dom:
                            dom_mismatch = True
                            break
                        if row['id'] in parsed_entries:
                            dup_ids.add(row['id'])
                        parsed_entries[row['id']] = row
                counts_ok = True
                if isinstance(declared_counts, dict):
                    ins_n = sum(1 for r in parsed_entries.values() if r.get('kind') == 'insight')
                    prob_n = sum(1 for r in parsed_entries.values() if r.get('kind') == 'problem')
                    if 'insights' in declared_counts and int(declared_counts['insights']) != ins_n:
                        counts_ok = False
                    if 'problems' in declared_counts and int(declared_counts['problems']) != prob_n:
                        counts_ok = False
                if dom_mismatch or dup_ids or not counts_ok:
                    integrity_errors.append(
                        'UNVERIFIED_FULL_CONTEXT: full_domain_context.jsonl rows failed domain/uniqueness/count reconciliation'
                    )
                else:
                    entries_by_id.update(parsed_entries)
                    for ev_id, rec, m in matching:
                        verified_records_by_id[ev_id] = rec
                        verified_payloads_by_id[ev_id] = m
                        verified_full_context_ids.add(ev_id)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            integrity_errors.append(f'FULL_CONTEXT_READ_ERROR: {exc}')

    for pid_str, node in papers_by_id.items():
        strong = [f'paper:{pid_str}']
        if isinstance(node, dict) and node.get('arxiv'):
            base = canonical_arxiv_id(str(node['arxiv']))
            if base:
                strong.append(f'arxiv:{base}')
        if isinstance(node, dict) and node.get('doi'):
            doi = canonical_doi(str(node['doi']))
            if doi and not doi.startswith('10.48550/arxiv.'):
                strong.append(f'doi:{doi}')
        _union_keys(alias_parent, strong)

    stats = {
        'total_records': len(records),
        'successful_api_calls': successful_api_calls,
        'captured_entries': len(entries_by_id),
        'captured_papers': len(papers_by_id),
        'captured_urls': len(fetched_urls),
        'captured_web_searches': len(web_evidence_records),
        'api_failures': len(api_failures),
        'web_failures': len(web_failures),
    }

    return {
        'records': records,
        'records_by_id': records_by_id,
        'verified_records_by_id': verified_records_by_id,
        'verified_payloads_by_id': verified_payloads_by_id,
        'verified_full_context_ids': verified_full_context_ids,
        'full_context_file': full_context_file,
        'entries_by_id': entries_by_id,
        'papers_by_id': papers_by_id,
        'papers_by_arxiv': papers_by_arxiv,
        'fetched_urls': fetched_urls,
        'fetched_arxiv': fetched_arxiv,
        'fetched_dois': fetched_dois,
        'kb_fetched_by_pid': kb_fetched_by_pid,
        'fetched_chunks_by_sha': fetched_chunks_by_sha,
        'search_result_urls': search_result_urls,
        'search_result_arxiv': search_result_arxiv,
        'search_result_dois': search_result_dois,
        'alias_parent': alias_parent,
        'web_evidence_records': web_evidence_records,
        'api_failures': api_failures,
        'web_failures': web_failures,
        'observed_actors': sorted(observed_actors),
        'integrity_errors': integrity_errors,
        'stats': stats,
    }
