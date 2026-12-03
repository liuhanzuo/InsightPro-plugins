"""Sharded, content-addressed, concurrency-safe Evidence Ledger."""
import json
from pathlib import Path
from urllib.parse import urlsplit
import uuid

from .. import PUBLIC_API
from ..utils import (
    append_jsonl_locked,
    atomic_write_bytes,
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


def normalize_url_for_match(url):
    """Canonicalize an HTTP(S) URL cleanly for paper/source matching.

    http and https count as the same source: indexes return http links that the fetcher reads over https.
    """
    if not url or not isinstance(url, str):
        return ''
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme == 'http':
        scheme = 'https'
    host = (parts.netloc or '').lower()
    path = (parts.path or '').rstrip('/')
    query = f'?{parts.query}' if parts.query else ''
    return f'{scheme}://{host}{path}{query}'


class EvidenceLedger:
    """Append-only sharded evidence ledger backed by content-addressed JSON snapshots."""

    def __init__(self, task_dir=None, actor='main', base_url=PUBLIC_API, enabled=True, *, expected_generation=None):
        self.task_dir = Path(task_dir).resolve() if task_dir else None
        if self.task_dir is not None:
            ensure_within(self.task_dir, self.task_dir)
        self.actor = validate_identifier(actor, 'actor')
        self.base_url = (base_url or PUBLIC_API).rstrip('/')
        self.enabled = bool(enabled) and (self.task_dir is not None)
        self._expected_generation = expected_generation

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
        return cls(
            task_dir=task_path,
            actor=actor,
            base_url=effective_base,
            enabled=effective_enabled,
            expected_generation=expected_gen,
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
        """Verify live task.json still permits evidence persistence under expected generation."""
        if not self.enabled or self.task_dir is None:
            return False, None
        task_file = ensure_within(self.task_dir / 'task.json', self.task_dir)
        meta = read_json(task_file, default=None)
        if not isinstance(meta, dict) or not meta.get('logging_enabled'):
            return False, None
        live_gen = meta.get('evidence_generation', 1)
        if self._expected_generation is not None and live_gen != self._expected_generation:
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


def read_all_records(task_dir, expected_base_url=None):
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

    expected_origin = None
    if expected_base_url:
        parsed_exp = urlsplit(expected_base_url)
        expected_origin = (parsed_exp.scheme.lower(), parsed_exp.netloc.lower())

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
                url_parts = urlsplit(str(row.get('url') or ''))
                if expected_origin and (url_parts.scheme.lower(), url_parts.netloc.lower()) != expected_origin:
                    errors.append(f'ORIGIN_MISMATCH ({rel_src}:{lineno}): {row.get("url")} != {expected_base_url}')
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
                papers_by_arxiv[str(node['arxiv']).lower()] = node
        for child in node.values():
            _visit_api_payload(child, entries_by_id, papers_by_id, papers_by_arxiv)
    elif isinstance(node, list):
        for item in node:
            _visit_api_payload(item, entries_by_id, papers_by_id, papers_by_arxiv)


def extract_verified_evidence(task_dir, expected_base_url=None):
    """Extract strictly hash-verified InsightPro entries, papers, public sources, and failure records."""
    task_path = Path(task_dir).resolve()
    ensure_within(task_path, task_path)
    records, integrity_errors, verified_blobs, valid_row_ids = read_all_records(
        task_path, expected_base_url=expected_base_url
    )

    entries_by_id = {}
    papers_by_id = {}
    papers_by_arxiv = {}
    fetched_urls = {}
    web_evidence_records = {}
    records_by_id = {}
    verified_records_by_id = {}
    verified_payloads_by_id = {}
    api_failures = []
    web_failures = []
    full_context_manifests = []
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
                    web_evidence_records[ev_id] = rec
                    for u in (
                        rec.get('url'),
                        (rec.get('metadata') or {}).get('final_url'),
                        payload.get('url'),
                        payload.get('final_url'),
                    ):
                        norm = normalize_url_for_match(u)
                        if norm:
                            fetched_urls[norm] = rec
                except (ValueError, UnicodeError) as exc:
                    integrity_errors.append(f'SNAPSHOT_PARSE_ERROR ({rec.get("snapshot_path")}): {exc}')
            elif vlevel == 'unverifiable':
                web_failures.append(rec)

        elif src_type == 'full_context':
            if vlevel == 'captured' and outcome == 'ok' and ev_id in verified_blobs:
                try:
                    manifest = json.loads(verified_blobs[ev_id].decode('utf-8'))
                    if isinstance(manifest, dict):
                        verified_records_by_id[ev_id] = rec
                        verified_payloads_by_id[ev_id] = manifest
                        full_context_manifests.append(manifest)
                except (ValueError, UnicodeError) as exc:
                    integrity_errors.append(f'FULL_CONTEXT_MANIFEST_ERROR ({rec.get("snapshot_path")}): {exc}')

    # Require hash-verified receipt for full_domain_context.jsonl before indexing entries from it.
    full_ctx = task_path / 'evidence' / 'full_domain_context.jsonl'
    if full_ctx.exists():
        try:
            ensure_within(full_ctx, task_path)
            actual_ctx_sha = sha256_file(full_ctx)
            exp_origin = (urlsplit(expected_base_url).scheme.lower(), urlsplit(expected_base_url).netloc.lower()) if expected_base_url else None
            matching_manifest = None
            for m in full_context_manifests:
                m_base = m.get('base_url') or ''
                m_origin = (urlsplit(m_base).scheme.lower(), urlsplit(m_base).netloc.lower()) if m_base else None
                if (
                    m.get('sha256') == actual_ctx_sha
                    and m.get('complete') is True
                    and (not exp_origin or m_origin == exp_origin)
                ):
                    matching_manifest = m
                    break
            if matching_manifest is None:
                integrity_errors.append(
                    'UNVERIFIED_FULL_CONTEXT: full_domain_context.jsonl lacks a matching hash-verified full_context receipt'
                )
            else:
                for line in full_ctx.read_text(encoding='utf-8').splitlines():
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    if isinstance(row, dict) and isinstance(row.get('id'), str) and row.get('kind') in ('insight', 'problem'):
                        entries_by_id[row['id']] = row
        except (OSError, ValueError) as exc:
            integrity_errors.append(f'FULL_CONTEXT_READ_ERROR: {exc}')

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
        'entries_by_id': entries_by_id,
        'papers_by_id': papers_by_id,
        'papers_by_arxiv': papers_by_arxiv,
        'fetched_urls': fetched_urls,
        'web_evidence_records': web_evidence_records,
        'api_failures': api_failures,
        'web_failures': web_failures,
        'observed_actors': sorted(observed_actors),
        'integrity_errors': integrity_errors,
        'stats': stats,
    }
