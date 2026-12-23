"""Task-scoped artifact storage (.insightpro/tasks/<task_id>/), decoupled from harness sessions."""
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import uuid

from .. import CORE_VERSION, PUBLIC_API, SCHEMA_VERSION
from ..evidence.ledger import expected_origins_for_task, extract_verified_evidence, merge_shards, parse_knowledge_origin
from ..knowledge.client import normalize_base
from ..utils import (
    atomic_write_json,
    atomic_write_text,
    content_digest,
    ensure_within,
    locked_file,
    read_json,
    redact_secrets,
    redact_value,
    safe_unlink_tree,
    sha256_file,
    slugify,
    utc_now,
    validate_identifier,
)

DEFAULT_TASKS_REL = Path('.insightpro') / 'tasks'
TASK_FORMAT = 'insightpro.task.v1'
TASK_MODES = ('strict_single', 'native_research', 'native_multi')
KNOWLEDGE_MODES = ('api', 'full')
WORKER_ROLES = ('explore', 'critique', 'revise', 'select', 'blueprint', 'custom')
ACCESS_MODES = ('shared-write', 'return-only')
IDEA_CONTENT_KEYS = (
    'title',
    'problem',
    'mechanism',
    'previous_work',
    'novelty_check',
    'experiment',
    'failure_conditions',
    'scientific_potential',
)
BLUEPRINT_CONTENT_KEYS = (
    'title',
    'source_idea_id',
    'source_version',
    'source_content_sha256',
    'sections',
    'sources',
    'writer_additions',
    'unresolved',
    'core_mechanism_status',
)
BLUEPRINT_SECTIONS = (
    'Title and core claim',
    'Why we propose this idea: from problem and insight to design',
    'Problem definition',
    'Full elaboration of the method',
    'A concrete example',
    'Substantive differences from the closest prior work',
    'Initial validation plan',
    'Contribution, scope boundaries, and open questions',
    'Additions relative to the original card',
)
_VERSION_RE = re.compile(r'^v(\d{3,})\.json$')


def canonical_idea_content(card):
    """Return only the 8 scientific Idea Card fields for immutability comparison and hashing."""
    return {k: card.get(k) for k in IDEA_CONTENT_KEYS}


def canonical_blueprint_content(bp):
    """Return canonical Research Blueprint fields for immutability comparison and hashing."""
    return {k: bp.get(k) for k in BLUEPRINT_CONTENT_KEYS}


def _safe_int_sort_key(val):
    """Total-order sort key placing valid integers before non-integer malformed values."""
    if isinstance(val, int) and not isinstance(val, bool):
        return (0, val)
    return (1, str(val))


class TaskStore:
    """Manage task directories, versioned Idea Cards, immutable reviews, validation reports, and exports."""

    def __init__(self, tasks_root=None):
        env_root = os.environ.get('INSIGHTPRO_TASKS_DIR')
        base = tasks_root or env_root or (Path.cwd() / DEFAULT_TASKS_REL)
        self.tasks_root = Path(base).resolve()

    def task_dir(self, task_id):
        tid = validate_identifier(task_id, 'task_id')
        return ensure_within(self.tasks_root / tid, self.tasks_root)

    @staticmethod
    def is_insightpro_task_dir(task_dir):
        """Strictly verify whether `task_dir` is an authentic InsightPro task workspace."""
        if not task_dir:
            return False
        abs_dir = os.path.abspath(str(task_dir))
        if os.path.islink(abs_dir) or not os.path.isdir(abs_dir):
            return False
        task_json_abs = os.path.join(abs_dir, 'task.json')
        if os.path.islink(task_json_abs) or not os.path.isfile(task_json_abs):
            return False
        tpath = Path(abs_dir).resolve()
        env_root = os.environ.get('INSIGHTPRO_TASKS_DIR')
        valid_parent = (
            tpath.parent.name == 'tasks'
            or (env_root and tpath.parent == Path(env_root).resolve())
        )
        if not valid_parent:
            return False
        meta = read_json(task_json_abs, default=None)
        if not isinstance(meta, dict):
            return False
        return (
            meta.get('task_format') == TASK_FORMAT
            and meta.get('task_id') == tpath.name
            and meta.get('mode') in TASK_MODES
            and meta.get('knowledge_mode') in KNOWLEDGE_MODES
        )

    def init_task(
        self,
        *,
        question,
        scope='',
        mode='native_research',
        knowledge_mode='api',
        primary_domain=None,
        cross_domains=None,
        task_id=None,
        harness=None,
        model=None,
        api_base_url=PUBLIC_API,
        kb_path=None,
        kb_origin=None,
        federate=False,
        logging_enabled=True,
    ):
        """Create and exclusively initialize a new task workspace under `.insightpro/tasks/<task_id>/`."""
        if not str(question or '').strip():
            raise ValueError('Task question must be non-empty')
        if mode not in TASK_MODES:
            raise ValueError(f'Unsupported task mode {mode!r}; expected one of {TASK_MODES}')
        if knowledge_mode not in KNOWLEDGE_MODES:
            raise ValueError(f'Unsupported knowledge_mode {knowledge_mode!r}; expected one of {KNOWLEDGE_MODES}')

        clean_base = normalize_base(api_base_url or PUBLIC_API)
        if federate and not kb_path:
            raise ValueError('--federate requires --kb <path>')

        clean_kb_path = None
        clean_kb_origin = None
        if kb_path:
            raw_kb = Path(kb_path).expanduser().resolve()
            kb_dir = raw_kb.parent if raw_kb.is_file() and raw_kb.name == 'kb.sqlite' else raw_kb
            clean_kb_path = str(kb_dir)
            if kb_origin:
                clean_kb_origin = str(kb_origin).strip().rstrip('/')
            else:
                kb_manifest = read_json(kb_dir / 'kb.json', default=None)
                if isinstance(kb_manifest, dict) and isinstance(kb_manifest.get('origin_uri'), str):
                    clean_kb_origin = kb_manifest['origin_uri'].strip().rstrip('/')
            parsed_kb = parse_knowledge_origin(clean_kb_origin) if clean_kb_origin else None
            if parsed_kb is None or parsed_kb[0] != 'kb':
                raise ValueError(f'Invalid or missing kb_origin for local KB {clean_kb_path!r}: {clean_kb_origin!r}')
            clean_kb_origin = f'kb://{parsed_kb[1]}'
            kb_mode = 'federated' if federate else 'local'
            allowed_origins = [clean_kb_origin, clean_base] if federate else [clean_kb_origin]
        else:
            kb_mode = 'remote'
            allowed_origins = [clean_base]

        if task_id:
            tid = validate_identifier(task_id, 'task_id')
        else:
            stamp = datetime.now(timezone.utc).strftime('%Y%m%d')
            tid = validate_identifier(f'{stamp}-{slugify(question)}-{uuid.uuid4().hex[:6]}', 'task_id')

        tdir = self.task_dir(tid)
        self.tasks_root.mkdir(parents=True, exist_ok=True)
        now = utc_now()
        meta = {
            'task_format': TASK_FORMAT,
            'task_id': tid,
            'task_instance_id': uuid.uuid4().hex,
            'question': redact_secrets(str(question).strip()),
            'scope': redact_secrets(str(scope or '').strip()),
            'mode': mode,
            'requested_mode': mode,
            'host_enforcement': 'unverified_by_core',
            'knowledge_mode': knowledge_mode,
            'primary_domain': primary_domain,
            'cross_domains': list(cross_domains or []),
            'harness': harness,
            'model': model,
            'api_base_url': clean_base,
            'kb_mode': kb_mode,
            'kb_path': clean_kb_path,
            'kb_origin': clean_kb_origin,
            'allowed_api_origins': allowed_origins,
            'logging_enabled': bool(logging_enabled),
            'evidence_generation': 1,
            'evidence_cleared_at': None,
            'core_version': CORE_VERSION,
            'schema_version': SCHEMA_VERSION,
            'created_at': now,
            'updated_at': now,
        }

        with locked_file(self.tasks_root / f'.{tid}.init.lock'):
            tdir.mkdir(parents=True, exist_ok=True)
            tj_path = ensure_within(tdir / 'task.json', tdir)
            payload = (json.dumps(meta, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
            fd = os.open(str(tj_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            try:
                with os.fdopen(fd, 'wb') as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
            except Exception:
                raise
            for sub in (
                'evidence/shards',
                'evidence/responses',
                'evidence/reading_cache',
                'ideas',
                'blueprints',
                'reviews',
                'validation',
                'outputs',
            ):
                ensure_within(tdir / sub, tdir).mkdir(parents=True, exist_ok=True)
        return tdir, meta

    def load_task(self, task_dir):
        abs_dir = os.path.abspath(str(task_dir))
        if os.path.islink(abs_dir):
            raise ValueError(f'Symlinked task directory is not allowed: {task_dir}')
        tpath = Path(abs_dir).resolve()
        tj = ensure_within(tpath / 'task.json', tpath)
        if not tj.is_file():
            raise FileNotFoundError(f'Missing task.json in {tpath}')
        data = read_json(tj)
        if not isinstance(data, dict):
            raise ValueError(f'Invalid task.json object in {tpath}')
        return data

    def list_tasks(self):
        if not self.tasks_root.is_dir():
            return []
        tasks = []
        for entry in sorted(self.tasks_root.iterdir()):
            if entry.is_dir() and not os.path.islink(entry) and (entry / 'task.json').is_file():
                try:
                    tasks.append(read_json(entry / 'task.json'))
                except (OSError, ValueError):
                    pass
        return tasks

    def _save_versioned_record(
        self,
        task_dir,
        payload,
        *,
        kind_dir,
        id_field,
        canonical_fn,
        record_id,
        actor='main',
        parent_version=None,
        verification_status=None,
        extra_provenance=None,
        extra_fields=None,
    ):
        """Persist an immutable versioned artifact (`vNNN.json` + `latest.json`) under per-artifact flock."""
        tpath = Path(task_dir).resolve()
        meta = self.load_task(tpath)
        if not isinstance(payload, dict):
            raise ValueError(f'{kind_dir[:-1].title()} payload must be a JSON object')
        clean_actor = validate_identifier(actor, 'actor')
        clean_id = validate_identifier(record_id, id_field)

        artifacts_root = ensure_within(tpath / kind_dir, tpath)
        artifact_dir = ensure_within(artifacts_root / clean_id, tpath)
        artifact_dir.mkdir(parents=True, exist_ok=True)

        sanitized = redact_value(payload)
        sanitized.pop('validation_binding', None)
        if extra_fields:
            sanitized.update(extra_fields)

        with locked_file(ensure_within(artifact_dir / '.lock', tpath)):
            existing_versions = []
            for p in artifact_dir.iterdir():
                m = _VERSION_RE.match(p.name)
                if m:
                    existing_versions.append(int(m.group(1)))
            current_latest_ver = max(existing_versions, default=None)

            if parent_version is not None:
                if (
                    not isinstance(parent_version, int)
                    or isinstance(parent_version, bool)
                    or parent_version not in existing_versions
                ):
                    raise ValueError(
                        f'Invalid parent_version={parent_version!r} for {clean_id}; existing versions: {sorted(existing_versions)}'
                    )
                if parent_version != current_latest_ver:
                    raise ValueError(
                        f'Stale parent_version={parent_version} for {clean_id}; latest is v{current_latest_ver}'
                    )

            latest_path = ensure_within(artifact_dir / 'latest.json', tpath)
            next_ver = (current_latest_ver or 0) + 1
            prior = read_json(latest_path, default={}) if latest_path.is_file() else {}
            prev_ver = parent_version if parent_version is not None else (prior.get('version') if isinstance(prior, dict) else None)

            prior_prov = prior.get('provenance') if isinstance(prior, dict) and isinstance(prior.get('provenance'), dict) else {}
            origin_actor = prior_prov.get('origin_actor') or prior_prov.get('actor')
            if (not isinstance(origin_actor, str) or not origin_actor.strip()) and existing_versions:
                first_path = ensure_within(artifact_dir / f'v{min(existing_versions):03d}.json', tpath)
                first_rec = read_json(first_path, default={})
                if isinstance(first_rec, dict) and isinstance(first_rec.get('provenance'), dict):
                    origin_actor = first_rec['provenance'].get('origin_actor') or first_rec['provenance'].get('actor')
            if not isinstance(origin_actor, str) or not origin_actor.strip():
                origin_actor = clean_actor

            prov = dict(sanitized.get('provenance') or {})
            if extra_provenance:
                prov.update(extra_provenance)
            prov.update(
                {
                    'task_id': meta['task_id'],
                    'actor': clean_actor,
                    'origin_actor': origin_actor,
                    'parent_version': prev_ver,
                    'saved_at': utc_now(),
                    'core_version': CORE_VERSION,
                    'schema_version': SCHEMA_VERSION,
                }
            )
            sanitized[id_field] = clean_id
            sanitized['version'] = next_ver
            sanitized['content_sha256'] = content_digest(canonical_fn(sanitized))
            sanitized['provenance'] = prov
            sanitized['verification_status'] = verification_status if verification_status is not None else 'unverified'

            ver_path = ensure_within(artifact_dir / f'v{next_ver:03d}.json', tpath)
            atomic_write_json(ver_path, sanitized, mode=0o444)
            atomic_write_json(latest_path, sanitized, mode=0o644)

        return ver_path, sanitized

    def _load_versioned_record(self, task_dir, kind_dir, id_label, record_id, *, version=None):
        tpath = Path(task_dir).resolve()
        clean_id = validate_identifier(record_id, id_label)
        artifact_dir = ensure_within(tpath / kind_dir / clean_id, tpath)
        fname = f'v{int(version):03d}.json' if version is not None else 'latest.json'
        target = ensure_within(artifact_dir / fname, tpath)
        if not target.is_file():
            raise FileNotFoundError(f'{id_label} {clean_id} ({fname}) not found in {tpath}')
        return read_json(target)

    def _list_versioned_records(self, task_dir, kind_dir):
        tpath = Path(task_dir).resolve()
        root = tpath / kind_dir
        if not root.is_dir():
            return []
        ensure_within(root, tpath)
        items = []
        for entry in sorted(root.iterdir()):
            if entry.is_dir():
                latest = entry / 'latest.json'
                if latest.is_file():
                    ensure_within(latest, tpath)
                    items.append(read_json(latest))
        return items

    def list_idea_ownership(self, task_dir):
        """Return `{idea_id: {'owner': <origin_actor>, 'all_authors': set(...)}}` across all saved versions."""
        tpath = Path(task_dir).resolve()
        root = tpath / 'ideas'
        if not root.is_dir():
            return {}
        ensure_within(root, tpath)
        ownership = {}
        for entry in sorted(root.iterdir()):
            if not entry.is_dir():
                continue
            ensure_within(entry, tpath)
            cid = entry.name
            ver_paths = []
            for p in entry.iterdir():
                m = _VERSION_RE.match(p.name)
                if m and p.is_file():
                    ensure_within(p, tpath)
                    ver_paths.append((int(m.group(1)), p))
            ver_paths.sort(key=lambda pair: pair[0])

            latest_path = entry / 'latest.json'
            latest_rec = None
            if latest_path.is_file():
                ensure_within(latest_path, tpath)
                latest_rec = read_json(latest_path, default=None)

            all_authors = set()
            earliest_actor = None
            for _, vp in ver_paths:
                rec = read_json(vp, default=None)
                if not isinstance(rec, dict):
                    continue
                prov = rec.get('provenance') or {}
                if not isinstance(prov, dict):
                    continue
                for key in ('origin_actor', 'actor'):
                    val = prov.get(key)
                    if isinstance(val, str) and val.strip():
                        all_authors.add(val.strip())
                if earliest_actor is None:
                    cand = prov.get('origin_actor') or prov.get('actor')
                    if isinstance(cand, str) and cand.strip():
                        earliest_actor = cand.strip()

            owner = None
            if isinstance(latest_rec, dict) and isinstance(latest_rec.get('provenance'), dict):
                lprov = latest_rec['provenance']
                for key in ('origin_actor', 'actor'):
                    val = lprov.get(key)
                    if isinstance(val, str) and val.strip():
                        all_authors.add(val.strip())
                lo = lprov.get('origin_actor')
                if isinstance(lo, str) and lo.strip():
                    owner = lo.strip()
            if owner is None:
                owner = earliest_actor
            if owner is None and isinstance(latest_rec, dict) and isinstance(latest_rec.get('provenance'), dict):
                la = latest_rec['provenance'].get('actor')
                if isinstance(la, str) and la.strip():
                    owner = la.strip()
            if owner:
                all_authors.add(owner)

            if ver_paths or isinstance(latest_rec, dict):
                ownership[cid] = {'owner': owner, 'all_authors': all_authors}
        return ownership

    def _update_versioned_status(
        self,
        task_dir,
        *,
        kind_dir,
        val_subdir,
        id_field,
        canonical_fn,
        record_id,
        verification_status,
        expected_version=None,
        expected_content_sha256=None,
        validation_binding=None,
        expected_generation=None,
        force=False,
        _hold_generation_lock=True,
    ):
        tpath = Path(task_dir).resolve()
        clean_id = validate_identifier(record_id, id_field)
        artifact_dir = ensure_within(tpath / kind_dir / clean_id, tpath)
        latest_path = ensure_within(artifact_dir / 'latest.json', tpath)
        gen_ctx = locked_file(ensure_within(tpath / '.generation.lock', tpath)) if _hold_generation_lock else nullcontext()

        with gen_ctx:
            if not force:
                live_meta = self.load_task(tpath)
                exp_gen = expected_generation if expected_generation is not None else (
                    validation_binding.get('evidence_generation') if isinstance(validation_binding, dict) else None
                )
                if exp_gen is not None and live_meta.get('evidence_generation', 1) != exp_gen:
                    return None
                if verification_status != 'unverified' and not live_meta.get('logging_enabled', True):
                    return None

            with locked_file(ensure_within(artifact_dir / '.lock', tpath)):
                if validation_binding is not None and expected_version is not None:
                    if not force:
                        ver_path = ensure_within(artifact_dir / f'v{int(expected_version):03d}.json', tpath)
                        if not ver_path.is_file():
                            return None
                        ver_data = read_json(ver_path, default=None)
                        if not isinstance(ver_data, dict):
                            return None
                        if expected_content_sha256 is not None and content_digest(canonical_fn(ver_data)) != expected_content_sha256:
                            return None
                    val_dir = ensure_within(tpath / 'validation' / val_subdir, tpath)
                    val_dir.mkdir(parents=True, exist_ok=True)
                    receipt_path = ensure_within(val_dir / f'{clean_id}@v{int(expected_version):03d}.json', tpath)
                    atomic_write_json(receipt_path, validation_binding, mode=0o644)

                if not latest_path.is_file():
                    return None
                data = read_json(latest_path)
                if not force:
                    if expected_version is not None and data.get('version') != expected_version:
                        return None
                    actual_digest = content_digest(canonical_fn(data))
                    if expected_content_sha256 is not None and actual_digest != expected_content_sha256:
                        return None
                data['verification_status'] = verification_status
                if validation_binding is not None:
                    data['validation_binding'] = validation_binding
                else:
                    data.pop('validation_binding', None)
                atomic_write_json(latest_path, data, mode=0o644)
        return data

    def _load_versioned_binding(self, task_dir, val_subdir, id_field, record_id, version, evidence_generation=None):
        tpath = Path(task_dir).resolve()
        clean_id = validate_identifier(record_id, id_field)
        receipt = ensure_within(tpath / 'validation' / val_subdir / f'{clean_id}@v{int(version):03d}.json', tpath)
        if not receipt.is_file():
            return None
        binding = read_json(receipt, default=None)
        if not isinstance(binding, dict):
            return None
        if binding.get(id_field) != clean_id or binding.get('version') != version:
            return None
        if evidence_generation is not None and binding.get('evidence_generation') != evidence_generation:
            return None
        return binding

    def save_idea(
        self,
        task_dir,
        card,
        *,
        idea_id=None,
        actor='main',
        parent_version=None,
        verification_status=None,
    ):
        """Persist an immutable versioned Idea Card (`vNNN.json` + `latest.json`) under per-idea flock."""
        if not isinstance(card, dict):
            raise ValueError('Idea card payload must be a JSON object')
        raw_id = idea_id or card.get('idea_id')
        if raw_id:
            clean_id = validate_identifier(raw_id, 'idea_id')
        else:
            base_slug = slugify(card.get('title') or 'idea', max_words=4, max_len=28)
            clean_id = validate_identifier(f'idea-{base_slug}-{uuid.uuid4().hex[:4]}', 'idea_id')
        return self._save_versioned_record(
            task_dir,
            card,
            kind_dir='ideas',
            id_field='idea_id',
            canonical_fn=canonical_idea_content,
            record_id=clean_id,
            actor=actor,
            parent_version=parent_version,
            verification_status=verification_status,
        )

    def load_idea(self, task_dir, idea_id, *, version=None):
        return self._load_versioned_record(task_dir, 'ideas', 'idea_id', idea_id, version=version)

    def list_ideas(self, task_dir):
        return self._list_versioned_records(task_dir, 'ideas')

    def update_idea_status(
        self,
        task_dir,
        idea_id,
        verification_status,
        *,
        expected_version=None,
        expected_content_sha256=None,
        validation_binding=None,
        expected_generation=None,
        force=False,
        _hold_generation_lock=True,
    ):
        """Persist version-scoped validation receipt and update `latest.json` only if generation, version & digest match."""
        return self._update_versioned_status(
            task_dir,
            kind_dir='ideas',
            val_subdir='ideas',
            id_field='idea_id',
            canonical_fn=canonical_idea_content,
            record_id=idea_id,
            verification_status=verification_status,
            expected_version=expected_version,
            expected_content_sha256=expected_content_sha256,
            validation_binding=validation_binding,
            expected_generation=expected_generation,
            force=force,
            _hold_generation_lock=_hold_generation_lock,
        )

    def load_idea_validation_binding(self, task_dir, idea_id, version, evidence_generation=None):
        return self._load_versioned_binding(
            task_dir, 'ideas', 'idea_id', idea_id, version, evidence_generation=evidence_generation
        )

    def resolve_blueprint_source(self, task_dir, blueprint, *, source_idea_id=None, source_version=None):
        """Resolve and verify frozen source card ID, integer version, and content digest for a Blueprint."""
        tpath = Path(task_dir).resolve()
        if not isinstance(blueprint, dict):
            raise ValueError('Blueprint payload must be a JSON object')

        payload_src_id = blueprint.get('source_idea_id')
        if source_idea_id and payload_src_id and source_idea_id != payload_src_id:
            raise ValueError(
                f'Explicit source_idea_id {source_idea_id!r} contradicts blueprint.source_idea_id {payload_src_id!r}'
            )
        raw_src_id = source_idea_id or payload_src_id
        if not raw_src_id:
            raise ValueError('Blueprint requires source_idea_id (via --source-idea-id or payload field)')
        clean_src_id = validate_identifier(raw_src_id, 'source_idea_id')

        payload_sv = blueprint.get('source_version')
        if payload_sv is not None and (isinstance(payload_sv, bool) or not isinstance(payload_sv, int) or payload_sv < 1):
            raise ValueError(f'Invalid blueprint source_version: {payload_sv!r}')
        if source_version is not None and (isinstance(source_version, bool) or not isinstance(source_version, int) or source_version < 1):
            raise ValueError(f'Invalid explicit source_version: {source_version!r}')
        if source_version is not None and payload_sv is not None and source_version != payload_sv:
            raise ValueError(
                f'Explicit source_version={source_version} contradicts blueprint.source_version={payload_sv}'
            )
        if source_version is not None:
            resolved_sv = source_version
        elif payload_sv is not None:
            resolved_sv = payload_sv
        else:
            latest_card = self.load_idea(tpath, clean_src_id)
            resolved_sv = latest_card.get('version')
            if isinstance(resolved_sv, bool) or not isinstance(resolved_sv, int) or resolved_sv < 1:
                raise ValueError(f'Source idea {clean_src_id!r} lacks a valid integer version')

        source_card = self.load_idea(tpath, clean_src_id, version=resolved_sv)
        actual_source_sha = content_digest(canonical_idea_content(source_card))
        payload_sha = blueprint.get('source_content_sha256')
        if payload_sha is not None and payload_sha != actual_source_sha:
            raise ValueError(
                f'blueprint.source_content_sha256 ({payload_sha}) does not match frozen {clean_src_id}@v{resolved_sv} ({actual_source_sha})'
            )
        return clean_src_id, resolved_sv, actual_source_sha, source_card

    def save_blueprint(
        self,
        task_dir,
        blueprint,
        *,
        blueprint_id=None,
        source_idea_id=None,
        source_version=None,
        actor='main',
        parent_version=None,
        verification_status=None,
    ):
        """Persist an immutable versioned Research Blueprint bound to a frozen source Idea Card version."""
        tpath = Path(task_dir).resolve()
        self.load_task(tpath)
        clean_src_id, resolved_sv, actual_source_sha, _ = self.resolve_blueprint_source(
            tpath,
            blueprint,
            source_idea_id=source_idea_id,
            source_version=source_version,
        )

        raw_bp_id = blueprint_id or blueprint.get('blueprint_id')
        if raw_bp_id:
            clean_bp_id = validate_identifier(raw_bp_id, 'blueprint_id')
        else:
            candidate_bp = f'bp-{clean_src_id}'
            if len(candidate_bp) <= 96:
                clean_bp_id = validate_identifier(candidate_bp, 'blueprint_id')
            else:
                clean_bp_id = validate_identifier(
                    f'bp-{slugify(clean_src_id, max_words=6, max_len=48)}-{uuid.uuid4().hex[:4]}',
                    'blueprint_id',
                )

        bound_fields = {
            'source_idea_id': clean_src_id,
            'source_version': resolved_sv,
            'source_content_sha256': actual_source_sha,
        }
        return self._save_versioned_record(
            tpath,
            blueprint,
            kind_dir='blueprints',
            id_field='blueprint_id',
            canonical_fn=canonical_blueprint_content,
            record_id=clean_bp_id,
            actor=actor,
            parent_version=parent_version,
            verification_status=verification_status,
            extra_provenance=bound_fields,
            extra_fields=bound_fields,
        )

    def load_blueprint(self, task_dir, blueprint_id, *, version=None):
        return self._load_versioned_record(task_dir, 'blueprints', 'blueprint_id', blueprint_id, version=version)

    def list_blueprints(self, task_dir):
        return self._list_versioned_records(task_dir, 'blueprints')

    def update_blueprint_status(
        self,
        task_dir,
        blueprint_id,
        verification_status,
        *,
        expected_version=None,
        expected_content_sha256=None,
        validation_binding=None,
        expected_generation=None,
        force=False,
        _hold_generation_lock=True,
    ):
        """Persist version-scoped blueprint certification receipt and update `latest.json` if generation & digest match."""
        return self._update_versioned_status(
            task_dir,
            kind_dir='blueprints',
            val_subdir='blueprints',
            id_field='blueprint_id',
            canonical_fn=canonical_blueprint_content,
            record_id=blueprint_id,
            verification_status=verification_status,
            expected_version=expected_version,
            expected_content_sha256=expected_content_sha256,
            validation_binding=validation_binding,
            expected_generation=expected_generation,
            force=force,
            _hold_generation_lock=_hold_generation_lock,
        )

    def load_blueprint_validation_binding(self, task_dir, blueprint_id, version, evidence_generation=None):
        return self._load_versioned_binding(
            task_dir, 'blueprints', 'blueprint_id', blueprint_id, version, evidence_generation=evidence_generation
        )

    def save_review(self, task_dir, review, *, review_id=None, actor=None, pre_write_check=None):
        """Save an immutable chronological critique, revision response, or selection event under flock."""
        tpath = Path(task_dir).resolve()
        meta = self.load_task(tpath)
        if not isinstance(review, dict):
            raise ValueError('Review payload must be a JSON object')

        payload_actor = review.get('actor')
        if actor is not None:
            clean_actor = validate_identifier(actor, 'actor')
            if payload_actor and payload_actor != clean_actor:
                raise ValueError(
                    f'Review payload actor {payload_actor!r} contradicts explicit actor {clean_actor!r}'
                )
        elif payload_actor:
            clean_actor = validate_identifier(payload_actor, 'actor')
        else:
            clean_actor = 'main'

        kind = review.get('kind')
        if kind not in ('critique', 'revision_response', 'selection'):
            raise ValueError(f'Invalid review kind: {kind!r}')

        raw_id = review_id or review.get('review_id')
        if raw_id:
            clean_id = validate_identifier(raw_id, 'review_id')
        else:
            clean_id = validate_identifier(f'rev-{kind}-{clean_actor}-{uuid.uuid4().hex[:6]}', 'review_id')

        reviews_dir = ensure_within(tpath / 'reviews', tpath)
        reviews_dir.mkdir(parents=True, exist_ok=True)
        payload = redact_value(review)

        with locked_file(ensure_within(reviews_dir / '.lock', tpath)):
            target = ensure_within(reviews_dir / f'{clean_id}.json', tpath)
            if target.exists():
                raise FileExistsError(f'Review {clean_id!r} already exists; reviews are append-only immutable records')

            existing_reviews = []
            max_seq = 0
            for existing_path in sorted(reviews_dir.glob('*.json')):
                ensure_within(existing_path, tpath)
                prev = read_json(existing_path, default={})
                if isinstance(prev, dict):
                    existing_reviews.append(prev)
                    if isinstance(prev.get('seq'), int) and not isinstance(prev.get('seq'), bool):
                        max_seq = max(max_seq, prev['seq'])
            existing_reviews.sort(
                key=lambda r: (_safe_int_sort_key(r.get('seq') or 0), str(r.get('saved_at', '')), str(r.get('review_id', '')))
            )
            next_seq = max_seq + 1

            # Freeze target_version on revision_response decisions cleanly if omitted
            if kind == 'revision_response' and isinstance(payload.get('decisions'), list):
                latest_map = {c['idea_id']: c.get('version') for c in self.list_ideas(tpath)}
                for dec in payload['decisions']:
                    if isinstance(dec, dict) and 'target_version' not in dec:
                        cid = dec.get('idea_id')
                        if cid in latest_map:
                            dec['target_version'] = latest_map[cid]

            payload.update(
                {
                    'review_id': clean_id,
                    'seq': next_seq,
                    'actor': clean_actor,
                    'task_id': meta['task_id'],
                    'saved_at': utc_now(),
                    'core_version': CORE_VERSION,
                    'schema_version': SCHEMA_VERSION,
                }
            )
            if pre_write_check is not None:
                pre_write_check(payload, next_seq, existing_reviews)
            atomic_write_json(target, payload, mode=0o444)
        return target, payload

    def list_reviews(self, task_dir):
        tpath = Path(task_dir).resolve()
        reviews_dir = tpath / 'reviews'
        if not reviews_dir.is_dir():
            return []
        ensure_within(reviews_dir, tpath)
        rows = []
        for path in sorted(reviews_dir.glob('*.json')):
            ensure_within(path, tpath)
            rows.append(read_json(path))
        rows.sort(
            key=lambda r: (_safe_int_sort_key(r.get('seq') or 0), str(r.get('saved_at', '')), str(r.get('review_id', '')))
        )
        return rows

    def save_validation_report(self, task_dir, report, *, name=None, expected_generation=None):
        tpath = Path(task_dir).resolve()
        report_id = validate_identifier(name or report.get('report_id') or f'val-{uuid.uuid4().hex[:8]}', 'report_id')
        report_copy = dict(report)
        report_copy['report_id'] = report_id
        with locked_file(ensure_within(tpath / '.generation.lock', tpath)):
            exp_gen = expected_generation if expected_generation is not None else report_copy.get('evidence_generation')
            task_file = tpath / 'task.json'
            if exp_gen is not None and task_file.is_file():
                live_meta = read_json(task_file, default=None)
                if isinstance(live_meta, dict) and live_meta.get('evidence_generation', 1) != exp_gen:
                    return None, report_copy
            val_dir = ensure_within(tpath / 'validation', tpath)
            val_dir.mkdir(parents=True, exist_ok=True)
            target = ensure_within(val_dir / f'{report_id}.json', tpath)
            atomic_write_json(target, report_copy)
            atomic_write_json(ensure_within(val_dir / 'latest.json', tpath), report_copy)
        return target, report_copy

    def clean_task(self, task_dir, *, evidence_only=False):
        """Safely clear evidence (invalidating stale reports/exports/workers) or remove task folder."""
        abs_dir = os.path.abspath(str(task_dir))
        if os.path.commonpath([str(self.tasks_root), abs_dir]) != str(self.tasks_root):
            # Fallback resolve comparison if OS temp dir aliases like /var -> /private/var apply
            resolved = Path(abs_dir).resolve()
            if resolved != self.tasks_root and not resolved.is_relative_to(self.tasks_root):
                raise ValueError(f'Task path escapes tasks_root: {task_dir}')
            abs_dir = str(resolved)

        if not evidence_only:
            tid = Path(abs_dir).name
            try:
                clean_tid = validate_identifier(tid, 'task_id')
                lock_path = self.tasks_root / f'.{clean_tid}.init.lock'
            except ValueError:
                lock_path = self.tasks_root / '.clean.lock'
            with locked_file(lock_path):
                meta = self.load_task(abs_dir) if not os.path.islink(abs_dir) else {'task_id': tid}
                safe_unlink_tree(abs_dir, self.tasks_root)
                return {'removed_task': meta['task_id'], 'path': abs_dir}

        tpath = Path(abs_dir).resolve()
        ensure_within(tpath, self.tasks_root)
        gen_lock = ensure_within(tpath / '.generation.lock', tpath)
        with locked_file(gen_lock):
            meta = self.load_task(tpath)
            meta['logging_enabled'] = False
            meta['evidence_generation'] = int(meta.get('evidence_generation', 1)) + 1
            meta['evidence_cleared_at'] = utc_now()
            meta['updated_at'] = utc_now()
            atomic_write_json(ensure_within(tpath / 'task.json', tpath), meta)

            safe_unlink_tree(tpath / 'evidence', tpath)
            for sub in ('evidence/shards', 'evidence/responses', 'evidence/reading_cache'):
                ensure_within(tpath / sub, tpath).mkdir(parents=True, exist_ok=True)

            # Invalidate stale validation receipts & exported evidence/deliverables cleanly
            for stale_val in ('latest.json', 'latest-task.json', 'hook-latest.json'):
                p = tpath / 'validation' / stale_val
                if p.exists() or os.path.islink(p):
                    safe_unlink_tree(p, tpath)
            for val_subdir in ('ideas', 'blueprints'):
                val_sub_dir = tpath / 'validation' / val_subdir
                if val_sub_dir.exists() or os.path.islink(val_sub_dir):
                    safe_unlink_tree(val_sub_dir, tpath)

            out_clean_dir = tpath / 'outputs'
            if os.path.islink(out_clean_dir):
                safe_unlink_tree(out_clean_dir, tpath)
            elif out_clean_dir.is_dir():
                ensure_within(out_clean_dir, tpath)
                for stale_out in ('IDEAS.json', 'IDEA.md', 'SEARCH_LOG.md', 'SUMMARY.md', 'evidence_index.json', 'blueprints'):
                    p = out_clean_dir / stale_out
                    if p.exists() or os.path.islink(p):
                        safe_unlink_tree(p, tpath)
                for leftover in list(out_clean_dir.glob('.blueprints.stage.*')):
                    safe_unlink_tree(leftover, tpath)

            for idea in self.list_ideas(tpath):
                self.update_idea_status(
                    tpath,
                    idea['idea_id'],
                    'unverified',
                    validation_binding=None,
                    force=True,
                    _hold_generation_lock=False,
                )
            for bp in self.list_blueprints(tpath):
                self.update_blueprint_status(
                    tpath,
                    bp['blueprint_id'],
                    'unverified',
                    validation_binding=None,
                    force=True,
                    _hold_generation_lock=False,
                )
        return {
            'cleaned_evidence_for': meta['task_id'],
            'logging_enabled': False,
            'evidence_generation': meta['evidence_generation'],
        }

    def export_outputs(self, task_dir, *, idea_ids=None):
        """Rebuild merged ledger and export IDEAS.json, IDEA.md, SEARCH_LOG.md, Blueprints, and SUMMARY.md."""
        tpath = Path(task_dir).resolve()
        with locked_file(ensure_within(tpath / '.generation.lock', tpath)):
            meta = self.load_task(tpath)
            out_dir = tpath / 'outputs'
            if os.path.islink(out_dir):
                raise ValueError(f'Symlinked outputs directory is not allowed: {out_dir}')
            out_dir = ensure_within(out_dir, tpath)
            out_dir.mkdir(parents=True, exist_ok=True)
            for leftover in list(out_dir.glob('.blueprints.stage.*')):
                safe_unlink_tree(leftover, tpath)

            merge_error = None
            try:
                merge_shards(tpath)
            except Exception as exc:
                merge_error = str(exc)

            ev = extract_verified_evidence(
                tpath,
                expected_base_url=meta.get('api_base_url'),
                allowed_origins=expected_origins_for_task(meta),
            )
            all_latest = {c['idea_id']: c for c in self.list_ideas(tpath)}
            all_blueprints = self.list_blueprints(tpath)
            reviews = self.list_reviews(tpath)
            live_gen = meta.get('evidence_generation', 1)

            withdrawn_ids = set()
            effective_cards = {}
            for cid, card in all_latest.items():
                # Attach exact version-bound certification receipt cleanly (no bare status fallback)
                ver = card.get('version')
                digest = content_digest(canonical_idea_content(card))
                binding = (
                    self.load_idea_validation_binding(tpath, cid, ver, evidence_generation=live_gen)
                    if isinstance(ver, int) and not isinstance(ver, bool)
                    else None
                )
                c_copy = dict(card)
                if binding and binding.get('content_sha256') == digest:
                    c_copy['verification_status'] = binding['verification_status']
                    c_copy['validation_binding'] = binding
                elif (
                    isinstance(card.get('validation_binding'), dict)
                    and card['validation_binding'].get('version') == ver
                    and card['validation_binding'].get('content_sha256') == digest
                    and card['validation_binding'].get('evidence_generation') == live_gen
                    and meta.get('logging_enabled', True)
                ):
                    c_copy['verification_status'] = card['validation_binding'].get('verification_status', 'unverified')
                else:
                    c_copy['verification_status'] = 'unverified'
                    c_copy.pop('validation_binding', None)
                effective_cards[cid] = c_copy

            selection_reasons = {}
            selected_order = None

            for rev in reviews:
                if rev.get('kind') == 'revision_response':
                    for dec in rev.get('decisions') or []:
                        if not isinstance(dec, dict):
                            continue
                        cid = dec.get('idea_id')
                        action = dec.get('action')
                        if action == 'withdraw':
                            withdrawn_ids.add(cid)
                            effective_cards.pop(cid, None)
                        elif action == 'revise':
                            res_ver = dec.get('resulting_version')
                            if isinstance(res_ver, int) and not isinstance(res_ver, bool):
                                resolved = dict(self.load_idea(tpath, cid, version=res_ver))
                                binding = self.load_idea_validation_binding(
                                    tpath, cid, res_ver, evidence_generation=live_gen
                                )
                                digest = content_digest(canonical_idea_content(resolved))
                                if binding and binding.get('content_sha256') == digest:
                                    resolved['verification_status'] = binding['verification_status']
                                    resolved['validation_binding'] = binding
                                else:
                                    resolved['verification_status'] = 'unverified'
                                    resolved.pop('validation_binding', None)
                                effective_cards[cid] = resolved
                            elif isinstance(dec.get('idea'), dict):
                                # Legacy/manual unversioned revision payload: NEVER inherit stale v1 version or verified status!
                                unval = redact_value(dec['idea'])
                                unval['idea_id'] = cid
                                unval['version'] = None
                                unval['verification_status'] = 'unverified'
                                unval['unvalidated_revision'] = True
                                effective_cards[cid] = unval

            selection_reviews = [r for r in reviews if r.get('kind') == 'selection']
            if selection_reviews and not idea_ids:
                latest_sel = selection_reviews[-1]
                ordered = []
                sel_rows = [row for row in (latest_sel.get('selected') or []) if isinstance(row, dict)]
                for row in sorted(sel_rows, key=lambda x: _safe_int_sort_key(x.get('rank', 999))):
                    cid = row.get('idea_id')
                    if cid in effective_cards and cid not in ordered:
                        ordered.append(cid)
                        selection_reasons[cid] = row.get('reason', '')
                if ordered:
                    selected_order = ordered

            observed_actors = set(ev.get('observed_actors') or [])
            for c in all_latest.values():
                a = (c.get('provenance') or {}).get('actor')
                if isinstance(a, str) and a:
                    observed_actors.add(a)
            for b in all_blueprints:
                a = (b.get('provenance') or {}).get('actor')
                if isinstance(a, str) and a:
                    observed_actors.add(a)
            for r in reviews:
                a = r.get('actor')
                if isinstance(a, str) and a:
                    observed_actors.add(a)
            observed_sorted = sorted(observed_actors) or ['main']
            delegation_observed = len(observed_sorted) > 1 or any(a != 'main' for a in observed_sorted)
            requested_mode = meta.get('requested_mode') or meta.get('mode')

            chosen_ids = list(idea_ids) if idea_ids else (selected_order or sorted(effective_cards.keys()))
            chosen_id_set = set(chosen_ids)
            exported_cards = []
            for rank_idx, cid in enumerate(chosen_ids, 1):
                if cid not in effective_cards:
                    continue
                card = dict(effective_cards[cid])
                if cid in selection_reasons:
                    card['selection_rank'] = rank_idx
                    card['selection_reason'] = selection_reasons[cid]
                exported_cards.append(card)

            # Export validated / bound Research Blueprints into staging tree, then replace outputs/blueprints atomically
            exported_blueprints = {}
            bp_meta_by_id = {}
            blueprint_summaries = []
            blueprints_out_root = ensure_within(out_dir / 'blueprints', tpath)
            stage_dir = ensure_within(out_dir / f'.blueprints.stage.{uuid.uuid4().hex[:8]}', tpath)

            try:
                for raw_bp in all_blueprints:
                    bp_id = raw_bp.get('blueprint_id')
                    src_id = raw_bp.get('source_idea_id')
                    if not isinstance(bp_id, str) or not bp_id:
                        continue
                    try:
                        validate_identifier(bp_id, 'blueprint_id')
                    except ValueError:
                        continue
                    if not isinstance(src_id, str) or src_id not in effective_cards:
                        continue
                    if idea_ids and src_id not in chosen_id_set:
                        continue

                    bp_copy = dict(raw_bp)
                    bp_ver = bp_copy.get('version')
                    bp_digest = content_digest(canonical_blueprint_content(bp_copy))
                    bp_binding = (
                        self.load_blueprint_validation_binding(tpath, bp_id, bp_ver, evidence_generation=live_gen)
                        if isinstance(bp_ver, int) and not isinstance(bp_ver, bool)
                        else None
                    )
                    if bp_binding and bp_binding.get('content_sha256') == bp_digest:
                        bp_copy['verification_status'] = bp_binding['verification_status']
                        bp_copy['validation_binding'] = bp_binding
                    elif (
                        isinstance(raw_bp.get('validation_binding'), dict)
                        and raw_bp['validation_binding'].get('version') == bp_ver
                        and raw_bp['validation_binding'].get('content_sha256') == bp_digest
                        and raw_bp['validation_binding'].get('evidence_generation') == live_gen
                        and meta.get('logging_enabled', True)
                    ):
                        bp_copy['verification_status'] = raw_bp['validation_binding'].get(
                            'verification_status', 'unverified'
                        )
                    else:
                        bp_copy['verification_status'] = 'unverified'
                        bp_copy.pop('validation_binding', None)

                    src_ver = bp_copy.get('source_version')
                    try:
                        frozen_src_card = (
                            self.load_idea(tpath, src_id, version=src_ver)
                            if (isinstance(src_ver, int) and not isinstance(src_ver, bool) and src_ver >= 1)
                            else None
                        )
                    except (FileNotFoundError, ValueError):
                        frozen_src_card = None

                    actual_src_sha = (
                        content_digest(canonical_idea_content(frozen_src_card)) if frozen_src_card is not None else None
                    )
                    bp_src_sha = bp_copy.get('source_content_sha256')
                    binding_src_sha = (
                        bp_binding.get('source_content_sha256')
                        if bp_binding
                        else (bp_copy.get('validation_binding') or {}).get('source_content_sha256')
                    )
                    source_binding_valid = (
                        frozen_src_card is not None
                        and bool(bp_src_sha)
                        and bp_src_sha == actual_src_sha
                        and (not binding_src_sha or binding_src_sha == actual_src_sha)
                    )
                    if not source_binding_valid:
                        bp_copy['verification_status'] = 'unverified'
                        bp_copy.pop('validation_binding', None)

                    raw_sources = bp_copy.get('sources') if isinstance(bp_copy.get('sources'), list) else []
                    if bp_copy.get('verification_status') == 'verified':
                        fc_verified = bool(ev.get('verified_full_context_ids'))
                        for src in raw_sources:
                            if not isinstance(src, dict):
                                continue
                            sev_id = src.get('evidence_id')
                            spath = str(src.get('path') or '').strip().lstrip('./')
                            if sev_id and sev_id not in ev['verified_records_by_id']:
                                bp_copy['verification_status'] = 'partial'
                                bp_copy.pop('validation_binding', None)
                                break
                            if spath == 'evidence/full_domain_context.jsonl' and not fc_verified:
                                bp_copy['verification_status'] = 'partial'
                                bp_copy.pop('validation_binding', None)
                                break

                    stage_bp_dir = ensure_within(stage_dir / bp_id, tpath)
                    stage_bp_dir.mkdir(parents=True, exist_ok=True)
                    final_bp_dir = blueprints_out_root / bp_id

                    atomic_write_json(ensure_within(stage_bp_dir / 'RESEARCH_BLUEPRINT.json', tpath), bp_copy)

                    if frozen_src_card is not None:
                        atomic_write_json(ensure_within(stage_bp_dir / 'IDEA_CARD.json', tpath), frozen_src_card)
                    else:
                        atomic_write_json(
                            ensure_within(stage_bp_dir / 'IDEA_CARD.json', tpath),
                            {'missing_source_idea_id': src_id, 'source_version': src_ver},
                        )

                    related_reviews = []
                    for r in reviews:
                        rkind = r.get('kind')
                        matched = False
                        if rkind == 'critique':
                            matched = any(
                                src_id in (n.get('idea_ids') or [])
                                for n in (r.get('notes') or [])
                                if isinstance(n, dict) and isinstance(n.get('idea_ids'), list)
                            )
                        elif rkind == 'revision_response':
                            matched = any(d.get('idea_id') == src_id for d in (r.get('decisions') or []) if isinstance(d, dict))
                        elif rkind == 'selection':
                            matched = any(s.get('idea_id') == src_id for s in (r.get('selected') or []) if isinstance(s, dict))
                        if matched:
                            related_reviews.append(
                                {
                                    'review_id': r.get('review_id'),
                                    'seq': r.get('seq'),
                                    'kind': rkind,
                                    'actor': r.get('actor'),
                                    'saved_at': r.get('saved_at'),
                                }
                            )
                    raw_sections = bp_copy.get('sections') if isinstance(bp_copy.get('sections'), list) else []
                    raw_additions = bp_copy.get('writer_additions')
                    additions = raw_additions if isinstance(raw_additions, list) else ([str(raw_additions)] if raw_additions else [])
                    raw_unresolved = bp_copy.get('unresolved')
                    unresolved = raw_unresolved if isinstance(raw_unresolved, list) else ([str(raw_unresolved)] if raw_unresolved else [])

                    atomic_write_json(
                        ensure_within(stage_bp_dir / 'research_record.json', tpath),
                        {
                            'schema': 'explicit-source-index-v1',
                            'task_id': meta['task_id'],
                            'source_idea_id': src_id,
                            'source_version': src_ver,
                            'source_content_sha256': bp_copy.get('source_content_sha256'),
                            'original_fields': canonical_idea_content(frozen_src_card) if frozen_src_card else None,
                            'reviews': related_reviews,
                            'evidence_count': ev['stats']['total_records'],
                            'evidence_index': 'outputs/evidence_index.json',
                            'writing_stage': {
                                'core_mechanism_status': bp_copy.get('core_mechanism_status'),
                                'writer_additions': additions,
                                'unresolved': unresolved,
                                'sources': raw_sources,
                            },
                            'provenance': 'Retrospective extraction of explicit saved outputs, not reconstructed private reasoning.',
                        },
                    )
                    atomic_write_json(
                        ensure_within(stage_bp_dir / 'mechanisms.json', tpath),
                        {
                            'schema': 'blueprint-mechanisms-v1',
                            'task_id': meta['task_id'],
                            'blueprint_id': bp_id,
                            'blueprint_version': bp_ver,
                            'verification_status': bp_copy.get('verification_status', 'unverified'),
                            'source_idea_id': src_id,
                            'source_version': src_ver,
                            'source_content_sha256': bp_copy.get('source_content_sha256'),
                            'core_mechanism_status': bp_copy.get('core_mechanism_status'),
                            'original_problem': frozen_src_card.get('problem') if isinstance(frozen_src_card, dict) else None,
                            'original_mechanism': frozen_src_card.get('mechanism') if isinstance(frozen_src_card, dict) else None,
                            'elaboration_section': next(
                                (
                                    sec.get('content')
                                    for sec in raw_sections
                                    if isinstance(sec, dict) and sec.get('number') == 4
                                ),
                                None,
                            ),
                            'writer_additions': additions,
                            'unresolved': unresolved,
                            'sources': raw_sources,
                            'evidence_index': 'outputs/evidence_index.json',
                        },
                    )

                    bp_vstatus = bp_copy.get('verification_status', 'unverified')
                    bp_ver_label = f'v{bp_ver}' if isinstance(bp_ver, int) and not isinstance(bp_ver, bool) else 'unversioned'
                    bp_md_lines = [
                        f'# {bp_copy.get("title", "Untitled Research Blueprint")}',
                        '',
                        f'- **Blueprint ID**: `{bp_id}` ({bp_ver_label}) | **Verification status**: `{bp_vstatus}`',
                        f'- **Source Idea**: `{src_id}` (v{src_ver}, sha256: `{bp_copy.get("source_content_sha256", "")}`) | '
                        f'**Core mechanism status**: `{bp_copy.get("core_mechanism_status")}`',
                        '',
                    ]
                    for sec in sorted(
                        raw_sections,
                        key=lambda x: _safe_int_sort_key(x.get('number', 999)) if isinstance(x, dict) else (1, str(x)),
                    ):
                        if not isinstance(sec, dict):
                            continue
                        num = sec.get('number')
                        heading = (
                            BLUEPRINT_SECTIONS[num - 1]
                            if isinstance(num, int) and not isinstance(num, bool) and 1 <= num <= len(BLUEPRINT_SECTIONS)
                            else (sec.get('heading') or f'Section {num}')
                        )
                        bp_md_lines.extend([f'## {num}. {heading}', '', str(sec.get('content', '')).strip(), ''])

                    bp_md_lines.extend(['## Sources and Reading Depth', ''])
                    for src in raw_sources:
                        if not isinstance(src, dict):
                            continue
                        ref_parts = [x for x in (src.get('evidence_id'), src.get('path'), src.get('url'), src.get('title')) if x]
                        ref_label = ' · '.join(str(p) for p in ref_parts) or 'unspecified'
                        bp_md_lines.append(f'- `{ref_label}`: {src.get("reading_depth", "")}; {src.get("used_for", "")}')

                    bp_md_lines.extend(['', '## Writer Additions', ''])
                    bp_md_lines.extend([f'- {item}' for item in additions] if additions else ['- None recorded.'])

                    bp_md_lines.extend(['', '## Unresolved Questions', ''])
                    bp_md_lines.extend([f'- {item}' for item in unresolved] if unresolved else ['- None recorded.'])

                    atomic_write_text(
                        ensure_within(stage_bp_dir / 'RESEARCH_BLUEPRINT.md', tpath), '\n'.join(bp_md_lines) + '\n'
                    )

                    exported_blueprints[bp_id] = {
                        'RESEARCH_BLUEPRINT.json': str(final_bp_dir / 'RESEARCH_BLUEPRINT.json'),
                        'RESEARCH_BLUEPRINT.md': str(final_bp_dir / 'RESEARCH_BLUEPRINT.md'),
                        'IDEA_CARD.json': str(final_bp_dir / 'IDEA_CARD.json'),
                        'research_record.json': str(final_bp_dir / 'research_record.json'),
                        'mechanisms.json': str(final_bp_dir / 'mechanisms.json'),
                    }
                    bp_meta_by_id[bp_id] = bp_copy
                    blueprint_summaries.append(
                        f'- **{bp_copy.get("title")}** (`{bp_id}`, {bp_ver_label}, `{bp_vstatus}` · '
                        f'from `{src_id}@v{src_ver}`, mechanism `{bp_copy.get("core_mechanism_status")}`)'
                    )

                atomic_write_json(ensure_within(out_dir / 'IDEAS.json', tpath), exported_cards)

                # Render IDEA.md
                md_lines = [
                    f'# InsightPro Research Deliverables — {meta["question"]}',
                    '',
                    f'- **Task ID**: `{meta["task_id"]}`',
                    f'- **Requested mode**: `{requested_mode}` (host enforcement: `{meta.get("host_enforcement", "unverified_by_core")}`; knowledge: `{meta["knowledge_mode"]}`)',
                    f'- **Observed actors**: {", ".join(f"`{a}`" for a in observed_sorted)} (delegation observed: `{delegation_observed}`)',
                    f'- **Logging enabled**: `{meta["logging_enabled"]}` (evidence generation: {live_gen})',
                    f'- **Active ideas exported**: {len(exported_cards)} (withdrawn: {len(withdrawn_ids)})',
                    '',
                ]
                for idx, card in enumerate(exported_cards, 1):
                    vstatus = card.get('verification_status', 'unverified')
                    ver_label = f'v{card["version"]}' if card.get('version') is not None else 'unversioned'
                    md_lines.extend(
                        [
                            f'## {idx}. {card.get("title", "Untitled")} (`{card.get("idea_id")}`)',
                            '',
                            f'- **Version**: {ver_label} | **Verification status**: `{vstatus}`',
                        ]
                    )
                    if card.get('selection_reason'):
                        md_lines.append(
                            f'- **Selection rank #{card.get("selection_rank")} rationale**: {card["selection_reason"]}'
                        )
                    md_lines.extend(
                        [
                            '',
                            '### Problem',
                            str(card.get('problem', '')),
                            '',
                            '### Mechanism',
                            str(card.get('mechanism', '')),
                            '',
                            '### Previous Work',
                        ]
                    )
                    for w in card.get('previous_work') or []:
                        if isinstance(w, dict):
                            pid_note = f' (paper_id {w["paper_id"]})' if w.get('paper_id') else ''
                            md_lines.append(
                                f'- **{w.get("title")}**{pid_note} — {w.get("url")} '
                                f'[{w.get("read_depth")}; {w.get("source_location")}]'
                            )
                            md_lines.append(f'  - Overlap: {w.get("overlap")}')
                            md_lines.append(f'  - Difference: {w.get("difference")}')
                    nc = card.get('novelty_check') or {}
                    md_lines.extend(
                        [
                            '',
                            '### Novelty Check',
                            f'- **Already-done test**: {nc.get("already_done_test", "")}',
                            f'- **Remaining contribution**: {nc.get("remaining_contribution", "")}',
                            f'- **Unresolved risks**: {json.dumps(nc.get("unresolved_risks", ""), ensure_ascii=False)}',
                            '',
                            '### Experiment / Validation Plan',
                            json.dumps(card.get('experiment', ''), ensure_ascii=False, indent=2)
                            if isinstance(card.get('experiment'), (dict, list))
                            else str(card.get('experiment', '')),
                            '',
                            '### Failure Conditions',
                            json.dumps(card.get('failure_conditions', ''), ensure_ascii=False, indent=2)
                            if isinstance(card.get('failure_conditions'), (dict, list))
                            else str(card.get('failure_conditions', '')),
                            '',
                            '### Scientific Potential',
                            json.dumps(card.get('scientific_potential', ''), ensure_ascii=False, indent=2)
                            if isinstance(card.get('scientific_potential'), (dict, list))
                            else str(card.get('scientific_potential', '')),
                            '',
                        ]
                    )
                atomic_write_text(ensure_within(out_dir / 'IDEA.md', tpath), '\n'.join(md_lines))

                # Render SEARCH_LOG.md
                log_lines = [
                    f'# InsightPro Search & Evidence Log — `{meta["task_id"]}`',
                    '',
                    f'- **Question**: {meta["question"]}',
                    f'- **Logging enabled**: `{meta["logging_enabled"]}` (generation: {live_gen})',
                    f'- **Verified entries captured**: {ev["stats"]["captured_entries"]}',
                    f'- **Verified papers captured**: {ev["stats"]["captured_papers"]}',
                    f'- **Captured public sources**: {ev["stats"]["captured_urls"]}',
                    f'- **Recorded API/web failures**: {ev["stats"]["api_failures"] + ev["stats"]["web_failures"]}',
                    '',
                ]
                if merge_error or ev['integrity_errors']:
                    log_lines.extend(['## Integrity Errors Detected', ''])
                    if merge_error:
                        log_lines.append(f'- MERGE_ERROR: {merge_error}')
                    log_lines.extend(f'- {e}' for e in ev['integrity_errors'])
                    log_lines.append('')

                log_lines.extend(['## Opening survey & captured evidence ledger', ''])
                for rec in ev['records']:
                    status_tag = rec.get('verification_level', 'unverifiable')
                    err_note = f' | error: {rec["error"]}' if rec.get('error') else ''
                    log_lines.append(
                        f'- `{rec["at"]}` [{rec["actor"]}] `{rec["evidence_id"]}` '
                        f'({rec["source_type"]}, `{status_tag}`) {rec.get("title") or rec.get("url") or ""}{err_note}'
                    )

                log_lines.extend(['', '## Final search & novelty queries recorded on cards', ''])
                for card in exported_cards:
                    nc = card.get('novelty_check') or {}
                    log_lines.append(f'### `{card.get("idea_id")}` — {card.get("title")}')
                    log_lines.append(f'- Search queries: {json.dumps(nc.get("search_queries", []), ensure_ascii=False)}')
                    if nc.get('final_search') is not None:
                        log_lines.append(f'- Final search: {json.dumps(nc.get("final_search"), ensure_ascii=False)}')
                    if nc.get('closest_outside_library') is not None:
                        log_lines.append(
                            f'- Closest outside library: {json.dumps(nc.get("closest_outside_library"), ensure_ascii=False)}'
                        )
                    log_lines.append('')
                atomic_write_text(ensure_within(out_dir / 'SEARCH_LOG.md', tpath), '\n'.join(log_lines))

                if blueprints_out_root.exists() or os.path.islink(blueprints_out_root):
                    safe_unlink_tree(blueprints_out_root, tpath)
                if exported_blueprints and stage_dir.exists():
                    os.replace(str(stage_dir), str(blueprints_out_root))
                elif stage_dir.exists():
                    safe_unlink_tree(stage_dir, tpath)
            except Exception:
                if stage_dir.exists() or os.path.islink(stage_dir):
                    safe_unlink_tree(stage_dir, tpath)
                raise

            def _safe_file_digest(file_path):
                try:
                    resolved = ensure_within(file_path, tpath)
                except ValueError:
                    return None
                flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                try:
                    fd = os.open(str(resolved), flags)
                except OSError:
                    return None
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode):
                        return None
                    h = hashlib.sha256()
                    total_bytes = 0
                    while True:
                        chunk = os.read(fd, 65536)
                        if not chunk:
                            break
                        h.update(chunk)
                        total_bytes += len(chunk)
                finally:
                    os.close(fd)
                return {
                    'path': resolved.relative_to(tpath).as_posix(),
                    'bytes': total_bytes,
                    'sha256': h.hexdigest(),
                }

            shard_entries = []
            shards_dir = tpath / 'evidence' / 'shards'
            if shards_dir.is_dir():
                for sp in sorted(shards_dir.glob('*.jsonl')):
                    dig = _safe_file_digest(sp)
                    if dig is not None:
                        dig['actor'] = sp.stem
                        shard_entries.append(dig)

            response_entries = []
            resp_dir = tpath / 'evidence' / 'responses'
            if resp_dir.is_dir():
                for rp in sorted(resp_dir.glob('*.json')):
                    dig = _safe_file_digest(rp)
                    if dig is not None:
                        response_entries.append(dig)

            ledger_entry = _safe_file_digest(tpath / 'evidence' / 'ledger.jsonl')
            if ledger_entry is not None and merge_error:
                ledger_entry['stale'] = True
                ledger_entry['merge_error'] = merge_error
            fc_ids = sorted(ev.get('verified_full_context_ids') or ())
            fc_info = ev.get('full_context_file')
            fc_entry = dict(fc_info) if isinstance(fc_info, dict) else _safe_file_digest(tpath / 'evidence' / 'full_domain_context.jsonl')
            if fc_entry is not None:
                fc_entry['verified'] = bool(fc_ids and isinstance(fc_info, dict) and fc_entry.get('sha256') == fc_info.get('sha256'))
                if fc_entry['verified']:
                    fc_entry['evidence_ids'] = fc_ids

            idea_index_entries = []
            for card in exported_cards:
                cid = card.get('idea_id')
                ver = card.get('version')
                rel_p = (
                    _safe_file_digest(tpath / 'ideas' / cid / f'v{ver:03d}.json')
                    if isinstance(cid, str) and isinstance(ver, int) and not isinstance(ver, bool)
                    else None
                )
                idea_index_entries.append(
                    {
                        'idea_id': cid,
                        'version': ver,
                        'path': rel_p['path'] if rel_p else None,
                        'sha256': rel_p['sha256'] if rel_p else None,
                        'content_sha256': content_digest(canonical_idea_content(card)),
                        'verification_status': card.get('verification_status', 'unverified'),
                    }
                )

            review_index_entries = []
            for r in reviews:
                rid = r.get('review_id')
                rdig = _safe_file_digest(tpath / 'reviews' / f'{rid}.json') if isinstance(rid, str) and rid else None
                review_index_entries.append(
                    {
                        'review_id': rid,
                        'seq': r.get('seq'),
                        'kind': r.get('kind'),
                        'actor': r.get('actor'),
                        'path': rdig['path'] if rdig else None,
                        'sha256': rdig['sha256'] if rdig else None,
                    }
                )

            bp_index_entries = []
            for bp_id in sorted(exported_blueprints):
                bp_meta = bp_meta_by_id.get(bp_id) or {}
                file_entries = {}
                for fname, fpath in exported_blueprints[bp_id].items():
                    fdig = _safe_file_digest(fpath)
                    if fdig is not None:
                        file_entries[fname] = fdig
                bp_index_entries.append(
                    {
                        'blueprint_id': bp_id,
                        'version': bp_meta.get('version'),
                        'verification_status': bp_meta.get('verification_status', 'unverified'),
                        'source_idea_id': bp_meta.get('source_idea_id'),
                        'source_version': bp_meta.get('source_version'),
                        'core_mechanism_status': bp_meta.get('core_mechanism_status'),
                        'bundle_dir': f'outputs/blueprints/{bp_id}',
                        'files': file_entries,
                    }
                )

            output_entries = {}
            for name in ('IDEAS.json', 'IDEA.md', 'SEARCH_LOG.md'):
                odig = _safe_file_digest(out_dir / name)
                if odig is not None:
                    output_entries[name] = odig

            atomic_write_json(
                ensure_within(out_dir / 'evidence_index.json', tpath),
                {
                    'schema': 'evidence-index-v1',
                    'task_id': meta['task_id'],
                    'evidence_generation': live_gen,
                    'logging_enabled': bool(meta.get('logging_enabled', True)),
                    'generated_at': utc_now(),
                    'evidence_stats': ev['stats'],
                    'integrity_errors': list(ev['integrity_errors']) + ([merge_error] if merge_error else []),
                    'shards': shard_entries,
                    'responses': response_entries,
                    'ledger': ledger_entry,
                    'full_context': fc_entry,
                    'exported_ideas': idea_index_entries,
                    'reviews': review_index_entries,
                    'blueprints': bp_index_entries,
                    'outputs': output_entries,
                },
            )

            # Render SUMMARY.md
            val_latest = read_json(tpath / 'validation' / 'latest-task.json', default=None) or read_json(
                tpath / 'validation' / 'latest.json', default={}
            )
            if (
                not isinstance(val_latest, dict)
                or (
                    val_latest.get('evidence_generation') is not None
                    and val_latest.get('evidence_generation') != live_gen
                )
            ):
                val_latest = {}
            sum_lines = [
                f'# InsightPro Task Summary — `{meta["task_id"]}`',
                '',
                f'- **Research question**: {meta["question"]}',
                f'- **Primary domain**: `{meta.get("primary_domain") or "unspecified"}`',
                f'- **Requested mode**: `{requested_mode}` | **Delegation observed**: `{delegation_observed}` ({", ".join(observed_sorted)})',
                f'- **Core**: `{CORE_VERSION}` | **Schema**: `{SCHEMA_VERSION}`',
                f'- **Latest validation**: `{val_latest.get("status", "not_run")}` '
                f'(verification: `{val_latest.get("verification_status", "unverified")}`)',
                '',
                '## Delivered Ideas',
            ]
            for idx, card in enumerate(exported_cards, 1):
                ver_tag = f'v{card["version"]}' if card.get('version') is not None else 'unversioned'
                sum_lines.append(
                    f'{idx}. **{card.get("title")}** (`{card.get("idea_id")}`, {ver_tag}, '
                    f'`{card.get("verification_status", "unverified")}`)'
                )
            if withdrawn_ids:
                sum_lines.extend(['', f'## Withdrawn Ideas ({len(withdrawn_ids)})', ', '.join(sorted(withdrawn_ids))])
            if reviews:
                sum_lines.extend(['', f'## Reviews & Decisions ({len(reviews)} recorded)'])
                for r in reviews:
                    sum_lines.append(
                        f'- `#{r.get("seq", "?")}` `{r.get("review_id")}` ({r.get("kind")} by `{r.get("actor")}` at {r.get("saved_at")})'
                    )
            if blueprint_summaries:
                sum_lines.extend(['', f'## Research Blueprints ({len(blueprint_summaries)} exported)'])
                sum_lines.extend(blueprint_summaries)
            atomic_write_text(ensure_within(out_dir / 'SUMMARY.md', tpath), '\n'.join(sum_lines) + '\n')

            return {
                'task_id': meta['task_id'],
                'outputs_dir': str(out_dir),
                'requested_mode': requested_mode,
                'delegation_observed': delegation_observed,
                'observed_actors': observed_sorted,
                'files': {
                    'IDEAS.json': str(out_dir / 'IDEAS.json'),
                    'IDEA.md': str(out_dir / 'IDEA.md'),
                    'SEARCH_LOG.md': str(out_dir / 'SEARCH_LOG.md'),
                    'SUMMARY.md': str(out_dir / 'SUMMARY.md'),
                    'evidence_index.json': str(out_dir / 'evidence_index.json'),
                },
                'blueprints': exported_blueprints,
                'idea_count': len(exported_cards),
                'withdrawn_count': len(withdrawn_ids),
                'blueprint_count': len(exported_blueprints),
            }

    def build_worker_brief(
        self,
        task_dir,
        *,
        actor,
        role='explore',
        focus='',
        assignment='',
        expected_return='',
        access_mode='shared-write',
        allow_strict_single_override=False,
        cli_path=None,
        references_dir=None,
    ):
        """Generate a self-contained worker handoff prompt supporting shared-write and return-only modes."""
        if role not in WORKER_ROLES:
            raise ValueError(f'Unsupported worker role {role!r}; expected one of {WORKER_ROLES}')
        if access_mode not in ACCESS_MODES:
            raise ValueError(f'Unsupported access_mode {access_mode!r}; expected one of {ACCESS_MODES}')

        clean_actor = validate_identifier(actor, 'actor')
        tpath = Path(task_dir).resolve()
        meta = self.load_task(tpath)
        requested_mode = meta.get('requested_mode') or meta.get('mode')
        if requested_mode == 'strict_single' and not allow_strict_single_override:
            raise ValueError(
                'Task requested_mode is "strict_single": do not spawn workers in this task '
                '(or pass --override-strict-single if host multi-agent mode cannot be disabled).'
            )

        effective_assignment = str(assignment or focus or '').strip()
        if role == 'custom' and not effective_assignment:
            raise ValueError('Custom worker role requires --assignment or --focus describing the task')

        ideas = self.list_ideas(tpath)
        idea_ids = [c['idea_id'] for c in ideas]

        if cli_path is None:
            pkg_root = Path(__file__).resolve().parents[2]
            cli_path = pkg_root / 'insightpro_cli.py'
        if references_dir is None:
            pkg_root = Path(__file__).resolve().parents[2]
            if (pkg_root.parent / 'references').is_dir():
                references_dir = pkg_root.parent / 'references'
            else:
                references_dir = pkg_root / 'skills' / 'insightpro' / 'references'

        cli_abs = str(Path(cli_path).resolve())
        refs_abs = str(Path(references_dir).resolve())
        domain_note = meta.get('primary_domain') or 'unassigned (locate via `domains`)'
        cross_domains = meta.get('cross_domains') or []
        cross_line = f'- **Cross-domains**: {", ".join(cross_domains)}\n' if cross_domains else ''
        scope_text = meta.get('scope') or '(none recorded)'
        assignment_line = f'- **Assigned focus / task**: {effective_assignment}\n' if effective_assignment else ''
        return_note = str(expected_return or '').strip()

        q_cli = shlex.quote(cli_abs)
        q_tdir = shlex.quote(str(tpath))
        q_actor = shlex.quote(clean_actor)
        kb_path = meta.get('kb_path')
        kb_mode = meta.get('kb_mode') or ('local' if kb_path else 'remote')
        kb_flags = ''
        kb_line = ''
        if kb_path and kb_mode in ('local', 'federated'):
            kb_flags = f' --kb {shlex.quote(str(kb_path))}' + (' --federate' if kb_mode == 'federated' else '')
            kb_line = f'- **Knowledge Backend**: `{kb_mode}` (`{kb_path}`)\n'
        fetch_hint = '`kb-fetch <paper_id>` / `web-fetch`' if kb_path else '`web-fetch`'
        api_base = meta.get('api_base_url')
        ret_base_flag = f' --base {shlex.quote(api_base)}' if (api_base and api_base != PUBLIC_API and kb_mode != 'local') else ''

        full_ctx_note = ''
        if meta.get('knowledge_mode') == 'full':
            dom_arg = meta.get('primary_domain') or '<domain_id>'
            q_dom = shlex.quote(dom_arg)
            if access_mode == 'shared-write':
                full_ctx_note = (
                    f'- **Full Knowledge Mode**: Read `{tpath}/evidence/full_domain_context.jsonl` completely in chunks '
                    f'(export first if missing via `python3 {q_cli} domain-context {q_dom} --task-dir {q_tdir} --actor {q_actor}`; '
                    f'downloading does not count as reading).\n'
                )
            else:
                full_ctx_note = (
                    f'- **Full Knowledge Mode (read-only)**: Read the parent-exported `{tpath}/evidence/full_domain_context.jsonl` '
                    f'completely in chunks without writing into `{tpath}` (if absent, ask parent coordinator to export it or write to an external scratch folder via '
                    f'`python3 {q_cli} domain-context {q_dom} --no-log{kb_flags}{ret_base_flag} --output-dir <scratch_dir>`).\n'
                )

        if access_mode == 'shared-write':
            shared_cmd = f'python3 {q_cli} <command> --task-dir {q_tdir} --actor {q_actor}'
            role_instructions = {
                'explore': (
                    f'1. Read `{refs_abs}/ideation.md` and `{refs_abs}/novelty-crosscheck.md`.\n'
                    f'2. Run ALL InsightPro and web lookups with `--task-dir {q_tdir} --actor {q_actor}` '
                    f'so snapshots and shards isolate safely to your actor ledger.\n'
                    f'3. Pursue bold yet grounded hypotheses (do not discard promising ideas solely because experiments '
                    f'are unrun or budgets undecided, yet repair real duplication/contradictions substantively); apply '
                    f'G01–G06 flexibly and complete all 3 web cross-check stages (fetch `>= 3` key prior-work sources via {fetch_hint}).\n'
                    f'4. Do NOT inspect sibling workers\' drafts under `{tpath}/ideas/` before submitting.\n'
                    f'5. Save complete Idea Card JSON via `save-idea --file <idea.json> --task-dir {q_tdir} --actor {q_actor} --require-web-crosscheck`, '
                    f'then confirm `validate`.'
                ),
                'critique': (
                    f'1. Read `{refs_abs}/collaboration.md` and inspect peers\' candidate cards in `{tpath}/ideas/`.\n'
                    f'   Current ideas: {", ".join(idea_ids) if idea_ids else "(none yet)"}.\n'
                    f'2. Compare mechanisms, nearest neighbors, key assumptions, and counterexamples. Do NOT manufacture '
                    f'negative comments to hit a quota and do NOT dismiss ideas solely because experiments are unrun or '
                    f'heavyweight; flag real contradictions, prior-work coverage, leakage, and untestable claims explicitly.\n'
                    f'3. Critique ONLY peer authors\' cards (`target_actor` must match card owner; never self-critique in multi-agent mode).\n'
                    f'4. Use `{cli_abs}` with `--task-dir {q_tdir} --actor {q_actor}` for targeted checks and submit `"kind": "critique"` via `save-review --file <review.json>`.'
                ),
                'revise': (
                    f'1. Inspect critiques in `{tpath}/reviews/` and your own cards in `{tpath}/ideas/`.\n'
                    f'2. Respond point-by-point to every critic in `"responses": [{{"critic": "<critic_actor>", "response": "..."}}]` '
                    f'(disregard objections resting solely on "no experimental results yet" and avoid mechanically shrinking '
                    f'bold ideas into minor engineering tweaks; fix genuine math, logic, or prior-work flaws substantively via '
                    f'`retain` / `revise` / `withdraw` — withdraw flawed cards rather than padding count).\n'
                    f'3. Handle ALL your own active cards (`retain`/`withdraw` must preserve exact original card content) via `save-review --file <review.json>` (`"kind": "revision_response"`).'
                ),
                'select': (
                    f'1. Read `{refs_abs}/collaboration.md`, non-withdrawn cards in `{tpath}/ideas/`, '
                    f'and reviews in `{tpath}/reviews/`.\n'
                    f'   Candidate IDs: {", ".join(idea_ids) if idea_ids else "(none yet)"}.\n'
                    f'2. Treat peer critiques as evidence leads, NOT votes; judge independently (never rank by author '
                    f'identity, endorsement count, or edit size). Prioritize Novelty & Importance first, then Soundness '
                    f'(logical self-consistency, not experimental completeness). Never rewrite or merge original cards.\n'
                    f'3. Ensure selector actor is independent of candidate card authors and save `"kind": "selection"` ranked `1..K` via `save-review --file <review.json>`.'
                ),
                'blueprint': (
                    f'1. Read `{refs_abs}/blueprint.md` and inspect the target validated card under `{tpath}/ideas/` and '
                    f'prior evidence in `{tpath}/evidence/` and `{tpath}/reviews/`.\n'
                    f'   Available cards: {", ".join(idea_ids) if idea_ids else "(none yet)"}.\n'
                    f'2. Freeze exact `source_idea_id` and `source_version`; preserve the original card\'s core problem, claim, '
                    f'and mechanism verbatim. Distinguish historical evidence from writing-stage additions, avoid hand-waving '
                    f'phrases ("design a better module", "joint optimization", "adaptive selection"), reuse existing evidence '
                    f'lightly, and set `core_mechanism_status` (`preserved` / `uncertain` / `needs_revision`) honestly.\n'
                    f'3. Save 9-section JSON via `save-blueprint --file <blueprint.json> --task-dir {q_tdir} --actor {q_actor} --source-idea-id <id> --source-version <v>` '
                    f'and confirm `validate --blueprint-id <bp_id>`.'
                ),
                'custom': (
                    f'1. Complete this specific assignment: {effective_assignment}\n'
                    f'2. Run any InsightPro/web lookups using `--task-dir {q_tdir} --actor {q_actor}` so snapshots persist cleanly.\n'
                    + (f'3. Expected output / deliverable: {return_note}' if return_note else '3. Return concise verified findings with exact entry/paper IDs and evidence IDs.')
                ),
            }[role]
            write_rules = 'run `validate` before reporting back, never fabricate IDs/citations, and never spawn nested CLI processes.'
        else:
            shared_cmd = f'python3 {q_cli} <command> --no-log{kb_flags}{ret_base_flag}'
            role_notes = {
                'explore': f'Read `ideation.md` & `novelty-crosscheck.md`; pursue bold-yet-grounded claims across G01–G06 with >=3 fetched works (via {fetch_hint}).',
                'critique': 'Read `collaboration.md`; critique peers only (never self-critique), treat unrun experiments tolerantly, flag real logic/overlap flaws.',
                'revise': 'Read `collaboration.md`; include point-by-point `responses[]` for every critic, keep bold sound claims, fix real flaws via retain/revise/withdraw on own cards only.',
                'select': 'Read `collaboration.md`; critiques are evidence leads not votes, prioritize Novelty+Importance then Soundness, keep cards unchanged.',
                'blueprint': 'Read `blueprint.md`; freeze exact source_idea_id@vNNN verbatim, write all 9 rigorous sections, label writer_additions explicitly.',
                'custom': 'Focus strictly on the assigned question/verification and return concrete cited evidence.',
            }[role]
            expected_block = return_note or (
                'Return a structured JSON summary containing `actor`, `findings`, verified InsightPro `entry_ids` / `paper_ids`, '
                '`sources` (URL + excerpt notes), and any draft Idea Card / Review / Blueprint JSON for the parent coordinator to persist via '
                '`register-evidence`, `save-idea`, `save-review`, or `save-blueprint` with `--actor` attribution.'
            )
            role_instructions = (
                f'1. **Read-only / Return-only mode**: Do NOT attempt to write into `{tpath}` or modify parent task files.\n'
                f'2. Inspect `{refs_abs}/` as needed ({role_notes}) and run InsightPro / web queries read-only (for example `{shared_cmd}`).\n'
                f'3. Execute assignment (`{role}`): {effective_assignment or role}\n'
                f'4. Deliverable format: {expected_block}'
            )
            write_rules = 'stay strictly read-only, never fabricate IDs/citations, report exact source URLs/receipts retrieved, and never spawn nested CLI processes.'

        brief = (
            f'# InsightPro Worker Brief ({role} · {access_mode})\n\n'
            f'- **Task ID**: `{meta["task_id"]}`\n'
            f'- **Absolute Task Dir**: `{tpath}`\n'
            f'- **Tasks Root**: `{tpath.parent}`\n'
            f'- **Actor ID**: `{clean_actor}`\n'
            f'- **Requested Mode / Knowledge**: `{requested_mode}` / `{meta.get("knowledge_mode", "api")}`\n'
            f'{kb_line}'
            f'- **Research question**: {meta["question"]}\n'
            f'- **Scope & constraints**: {scope_text}\n'
            f'- **Primary domain**: `{domain_note}`\n'
            f'{cross_line}'
            f'{full_ctx_note}'
            f'{assignment_line}'
            f'- **Core CLI**: `{shared_cmd}`\n'
            f'- **References dir**: `{refs_abs}`\n\n'
            f'## Assignment Steps\n'
            f'{role_instructions}\n\n'
            f'Hard rules: stay read-only with InsightPro API, {write_rules}'
        )

        return {
            'ok': True,
            'task_id': meta['task_id'],
            'task_dir': str(tpath),
            'tasks_root': str(tpath.parent),
            'actor': clean_actor,
            'role': role,
            'access_mode': access_mode,
            'focus': str(focus or '').strip(),
            'assignment': effective_assignment,
            'expected_return': return_note,
            'question': meta['question'],
            'scope': meta.get('scope', ''),
            'requested_mode': requested_mode,
            'knowledge_mode': meta.get('knowledge_mode', 'api'),
            'primary_domain': meta.get('primary_domain'),
            'cross_domains': cross_domains,
            'idea_ids': idea_ids,
            'cli_path': cli_abs,
            'cli_argv_prefix': ['python3', cli_abs],
            'references_dir': refs_abs,
            'brief': brief,
        }
