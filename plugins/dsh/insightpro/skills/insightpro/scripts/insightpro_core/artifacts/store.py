"""Task-scoped artifact storage (.insightpro/tasks/<task_id>/), decoupled from harness sessions."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import uuid

from .. import CORE_VERSION, PUBLIC_API, SCHEMA_VERSION
from ..evidence.ledger import extract_verified_evidence, merge_shards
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
    slugify,
    utc_now,
    validate_identifier,
)

DEFAULT_TASKS_REL = Path('.insightpro') / 'tasks'
TASK_FORMAT = 'insightpro.task.v1'
TASK_MODES = ('strict_single', 'native_research', 'native_multi')
KNOWLEDGE_MODES = ('api', 'full')
WORKER_ROLES = ('explore', 'critique', 'revise', 'select', 'custom')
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
_VERSION_RE = re.compile(r'^v(\d{3,})\.json$')


def canonical_idea_content(card):
    """Return only the 8 scientific Idea Card fields for immutability comparison and hashing."""
    return {k: card.get(k) for k in IDEA_CONTENT_KEYS}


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
        tpath = Path(task_dir).resolve()
        meta = self.load_task(tpath)
        if not isinstance(card, dict):
            raise ValueError('Idea card payload must be a JSON object')
        clean_actor = validate_identifier(actor, 'actor')

        raw_id = idea_id or card.get('idea_id')
        if raw_id:
            clean_id = validate_identifier(raw_id, 'idea_id')
        else:
            base_slug = slugify(card.get('title') or 'idea', max_words=4, max_len=28)
            clean_id = validate_identifier(f'idea-{base_slug}-{uuid.uuid4().hex[:4]}', 'idea_id')

        ideas_root = ensure_within(tpath / 'ideas', tpath)
        idea_dir = ensure_within(ideas_root / clean_id, tpath)
        idea_dir.mkdir(parents=True, exist_ok=True)

        sanitized = redact_value(card)
        sanitized.pop('validation_binding', None)

        with locked_file(ensure_within(idea_dir / '.lock', tpath)):
            existing_versions = []
            for p in idea_dir.iterdir():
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

            next_ver = (current_latest_ver or 0) + 1
            prior = read_json(idea_dir / 'latest.json', default={})
            prev_ver = parent_version if parent_version is not None else prior.get('version')

            prov = dict(sanitized.get('provenance') or {})
            prov.update(
                {
                    'task_id': meta['task_id'],
                    'actor': clean_actor,
                    'parent_version': prev_ver,
                    'saved_at': utc_now(),
                    'core_version': CORE_VERSION,
                    'schema_version': SCHEMA_VERSION,
                }
            )
            sanitized['idea_id'] = clean_id
            sanitized['version'] = next_ver
            sanitized['content_sha256'] = content_digest(canonical_idea_content(sanitized))
            sanitized['provenance'] = prov
            sanitized['verification_status'] = verification_status if verification_status is not None else 'unverified'

            ver_path = ensure_within(idea_dir / f'v{next_ver:03d}.json', tpath)
            latest_path = ensure_within(idea_dir / 'latest.json', tpath)
            atomic_write_json(ver_path, sanitized, mode=0o444)
            atomic_write_json(latest_path, sanitized, mode=0o644)

        return ver_path, sanitized

    def load_idea(self, task_dir, idea_id, *, version=None):
        tpath = Path(task_dir).resolve()
        clean_id = validate_identifier(idea_id, 'idea_id')
        idea_dir = ensure_within(tpath / 'ideas' / clean_id, tpath)
        fname = f'v{int(version):03d}.json' if version is not None else 'latest.json'
        target = ensure_within(idea_dir / fname, tpath)
        if not target.is_file():
            raise FileNotFoundError(f'Idea {clean_id} ({fname}) not found in {tpath}')
        return read_json(target)

    def list_ideas(self, task_dir):
        tpath = Path(task_dir).resolve()
        ideas_root = tpath / 'ideas'
        if not ideas_root.is_dir():
            return []
        ensure_within(ideas_root, tpath)
        items = []
        for entry in sorted(ideas_root.iterdir()):
            if entry.is_dir():
                latest = entry / 'latest.json'
                if latest.is_file():
                    ensure_within(latest, tpath)
                    items.append(read_json(latest))
        return items

    def update_idea_status(
        self,
        task_dir,
        idea_id,
        verification_status,
        *,
        expected_version=None,
        expected_content_sha256=None,
        validation_binding=None,
        force=False,
    ):
        """Persist version-scoped validation receipt and update `latest.json` only if version & digest match."""
        tpath = Path(task_dir).resolve()
        clean_id = validate_identifier(idea_id, 'idea_id')
        idea_dir = ensure_within(tpath / 'ideas' / clean_id, tpath)
        latest_path = ensure_within(idea_dir / 'latest.json', tpath)

        if validation_binding is not None and expected_version is not None:
            val_ideas = ensure_within(tpath / 'validation' / 'ideas', tpath)
            val_ideas.mkdir(parents=True, exist_ok=True)
            receipt_path = ensure_within(val_ideas / f'{clean_id}@v{int(expected_version):03d}.json', tpath)
            atomic_write_json(receipt_path, validation_binding, mode=0o644)

        if not latest_path.is_file():
            return None
        with locked_file(ensure_within(idea_dir / '.lock', tpath)):
            data = read_json(latest_path)
            if not force:
                if expected_version is not None and data.get('version') != expected_version:
                    return None
                actual_digest = content_digest(canonical_idea_content(data))
                if expected_content_sha256 is not None and actual_digest != expected_content_sha256:
                    return None
            data['verification_status'] = verification_status
            if validation_binding is not None:
                data['validation_binding'] = validation_binding
            else:
                data.pop('validation_binding', None)
            atomic_write_json(latest_path, data, mode=0o644)
        return data

    def load_idea_validation_binding(self, task_dir, idea_id, version, evidence_generation=None):
        tpath = Path(task_dir).resolve()
        clean_id = validate_identifier(idea_id, 'idea_id')
        receipt = ensure_within(tpath / 'validation' / 'ideas' / f'{clean_id}@v{int(version):03d}.json', tpath)
        if not receipt.is_file():
            return None
        binding = read_json(receipt, default=None)
        if not isinstance(binding, dict):
            return None
        if binding.get('idea_id') != clean_id or binding.get('version') != version:
            return None
        if evidence_generation is not None and binding.get('evidence_generation') != evidence_generation:
            return None
        return binding

    def save_review(self, task_dir, review, *, review_id=None, actor=None):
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

            max_seq = 0
            for existing_path in sorted(reviews_dir.glob('*.json')):
                ensure_within(existing_path, tpath)
                prev = read_json(existing_path, default={})
                if isinstance(prev, dict) and isinstance(prev.get('seq'), int):
                    max_seq = max(max_seq, prev['seq'])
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
        rows.sort(key=lambda r: (int(r.get('seq') or 0), r.get('saved_at', ''), r.get('review_id', '')))
        return rows

    def save_validation_report(self, task_dir, report, *, name=None):
        tpath = Path(task_dir).resolve()
        val_dir = ensure_within(tpath / 'validation', tpath)
        val_dir.mkdir(parents=True, exist_ok=True)
        report_id = validate_identifier(name or report.get('report_id') or f'val-{uuid.uuid4().hex[:8]}', 'report_id')
        report_copy = dict(report)
        report_copy['report_id'] = report_id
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
            meta = self.load_task(abs_dir) if not os.path.islink(abs_dir) else {'task_id': Path(abs_dir).name}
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
            val_ideas_dir = tpath / 'validation' / 'ideas'
            if val_ideas_dir.exists() or os.path.islink(val_ideas_dir):
                safe_unlink_tree(val_ideas_dir, tpath)

            for stale_out in ('IDEAS.json', 'IDEA.md', 'SEARCH_LOG.md', 'SUMMARY.md'):
                p = tpath / 'outputs' / stale_out
                if p.exists() or os.path.islink(p):
                    safe_unlink_tree(p, tpath)

            for idea in self.list_ideas(tpath):
                self.update_idea_status(
                    tpath,
                    idea['idea_id'],
                    'unverified',
                    validation_binding=None,
                    force=True,
                )
        return {
            'cleaned_evidence_for': meta['task_id'],
            'logging_enabled': False,
            'evidence_generation': meta['evidence_generation'],
        }

    def export_outputs(self, task_dir, *, idea_ids=None):
        """Rebuild merged ledger and export IDEAS.json, IDEA.md, SEARCH_LOG.md, and SUMMARY.md."""
        tpath = Path(task_dir).resolve()
        meta = self.load_task(tpath)
        out_dir = ensure_within(tpath / 'outputs', tpath)
        out_dir.mkdir(parents=True, exist_ok=True)

        merge_error = None
        try:
            merge_shards(tpath)
        except Exception as exc:
            merge_error = str(exc)

        ev = extract_verified_evidence(tpath, expected_base_url=meta.get('api_base_url'))
        all_latest = {c['idea_id']: c for c in self.list_ideas(tpath)}
        reviews = self.list_reviews(tpath)
        live_gen = meta.get('evidence_generation', 1)

        withdrawn_ids = set()
        effective_cards = {}
        for cid, card in all_latest.items():
            # Attach exact version-bound certification receipt cleanly
            ver = card.get('version')
            digest = content_digest(canonical_idea_content(card))
            binding = self.load_idea_validation_binding(tpath, cid, ver, evidence_generation=live_gen) if ver else None
            c_copy = dict(card)
            if binding and binding.get('content_sha256') == digest:
                c_copy['verification_status'] = binding['verification_status']
                c_copy['validation_binding'] = binding
            elif (
                isinstance(card.get('validation_binding'), dict)
                and card['validation_binding'].get('version') == ver
                and card['validation_binding'].get('content_sha256') == digest
                and card['validation_binding'].get('evidence_generation') == live_gen
            ):
                c_copy['verification_status'] = card['validation_binding'].get('verification_status', 'unverified')
            else:
                c_copy['verification_status'] = 'unverified' if not meta.get('logging_enabled', True) else card.get('verification_status', 'unverified')
            effective_cards[cid] = c_copy

        selection_reasons = {}
        selected_order = None

        for rev in reviews:
            if rev.get('kind') == 'revision_response':
                for dec in rev.get('decisions') or []:
                    cid = dec.get('idea_id')
                    action = dec.get('action')
                    if action == 'withdraw':
                        withdrawn_ids.add(cid)
                        effective_cards.pop(cid, None)
                    elif action == 'revise':
                        res_ver = dec.get('resulting_version')
                        if isinstance(res_ver, int):
                            resolved = dict(self.load_idea(tpath, cid, version=res_ver))
                            binding = self.load_idea_validation_binding(tpath, cid, res_ver, evidence_generation=live_gen)
                            digest = content_digest(canonical_idea_content(resolved))
                            if binding and binding.get('content_sha256') == digest:
                                resolved['verification_status'] = binding['verification_status']
                                resolved['validation_binding'] = binding
                            else:
                                resolved['verification_status'] = 'unverified'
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
            for row in sorted(latest_sel.get('selected') or [], key=lambda x: x.get('rank', 999)):
                cid = row.get('idea_id')
                if cid in effective_cards and cid not in ordered:
                    ordered.append(cid)
                    selection_reasons[cid] = row.get('reason', '')
            if ordered:
                selected_order = ordered

        observed_actors = set(ev.get('observed_actors') or [])
        for c in all_latest.values():
            a = (c.get('provenance') or {}).get('actor')
            if a:
                observed_actors.add(a)
        for r in reviews:
            if r.get('actor'):
                observed_actors.add(r['actor'])
        observed_sorted = sorted(observed_actors) or ['main']
        delegation_observed = len(observed_sorted) > 1 or any(a != 'main' for a in observed_sorted)
        requested_mode = meta.get('requested_mode') or meta.get('mode')

        chosen_ids = list(idea_ids) if idea_ids else (selected_order or sorted(effective_cards.keys()))
        exported_cards = []
        for rank_idx, cid in enumerate(chosen_ids, 1):
            if cid not in effective_cards:
                continue
            card = dict(effective_cards[cid])
            if cid in selection_reasons:
                card['selection_rank'] = rank_idx
                card['selection_reason'] = selection_reasons[cid]
            exported_cards.append(card)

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
                md_lines.append(f'- **Selection rank #{card.get("selection_rank")} rationale**: {card["selection_reason"]}')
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

        # Render SUMMARY.md
        val_latest = read_json(tpath / 'validation' / 'latest-task.json', default=None) or read_json(
            tpath / 'validation' / 'latest.json', default={}
        )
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
            },
            'idea_count': len(exported_cards),
            'withdrawn_count': len(withdrawn_ids),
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

        if access_mode == 'shared-write':
            shared_cmd = f'python3 {q_cli} <command> --task-dir {q_tdir} --actor {q_actor}'
            role_instructions = {
                'explore': (
                    f'1. Read `{refs_abs}/ideation.md` and `{refs_abs}/novelty-crosscheck.md`.\n'
                    f'2. Run ALL InsightPro and web lookups with `--task-dir {q_tdir} --actor {q_actor}` '
                    f'so snapshots and shards isolate safely to your actor ledger.\n'
                    f'3. Do NOT inspect sibling workers\' drafts under `{tpath}/ideas/` before submitting.\n'
                    f'4. Write complete Idea Card JSON and save via `save-idea --task-dir {q_tdir} --actor {q_actor}`, then check `validate`.'
                ),
                'critique': (
                    f'1. Read `{refs_abs}/collaboration.md` and inspect candidate cards in `{tpath}/ideas/`.\n'
                    f'   Current ideas: {", ".join(idea_ids) if idea_ids else "(none yet)"}.\n'
                    f'2. Use `{cli_abs}` with `--task-dir {q_tdir} --actor {q_actor}` for targeted overlap/fact checks.\n'
                    f'3. Submit a `"kind": "critique"` JSON via `save-review --task-dir {q_tdir} --actor {q_actor}`.'
                ),
                'revise': (
                    f'1. Inspect critiques in `{tpath}/reviews/` and your cards in `{tpath}/ideas/`.\n'
                    f'2. Address sound challenges (`retain` / `revise` / `withdraw`) using `save-review` '
                    f'(`"kind": "revision_response"`): retained/withdrawn content MUST stay unchanged; '
                    f'revisions automatically create validated new card versions.'
                ),
                'select': (
                    f'1. Read `{refs_abs}/collaboration.md`, non-withdrawn cards in `{tpath}/ideas/`, '
                    f'and reviews in `{tpath}/reviews/`.\n'
                    f'   Candidate IDs: {", ".join(idea_ids) if idea_ids else "(none yet)"}.\n'
                    f'2. Judge independently by importance, mechanism novelty, prior-art separation, and soundness.\n'
                    f'3. Save `"kind": "selection"` ranked `1..K` via `save-review --task-dir {q_tdir} --actor {q_actor}`.'
                ),
                'custom': (
                    f'1. Complete this specific assignment: {effective_assignment}\n'
                    f'2. Run any InsightPro/web lookups using `--task-dir {q_tdir} --actor {q_actor}` so snapshots persist cleanly.\n'
                    + (f'3. Expected output / deliverable: {return_note}' if return_note else '3. Return concise verified findings with exact entry/paper IDs and evidence IDs.')
                ),
            }[role]
            write_rules = 'run `validate` before reporting back, never fabricate IDs/citations, and never spawn nested CLI processes.'
        else:
            api_base = meta.get('api_base_url')
            base_flag = f' --base {shlex.quote(api_base)}' if (api_base and api_base != PUBLIC_API) else ''
            shared_cmd = f'python3 {q_cli} <command> --no-log{base_flag}'
            expected_block = return_note or (
                'Return a structured JSON summary containing `actor`, `findings`, verified InsightPro `entry_ids` / `paper_ids`, '
                '`sources` (URL + excerpt notes), and any draft Idea Card / Review JSON for the parent coordinator to persist via '
                '`register-evidence`, `save-idea`, or `save-review` with `--actor` attribution.'
            )
            role_instructions = (
                f'1. **Read-only / Return-only mode**: Do NOT attempt to write into `{tpath}` or modify parent task files.\n'
                f'2. Inspect `{refs_abs}/` as needed and run InsightPro / web queries read-only (for example `{shared_cmd}`).\n'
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
            f'- **Research question**: {meta["question"]}\n'
            f'- **Scope & constraints**: {scope_text}\n'
            f'- **Primary domain**: `{domain_note}`\n'
            f'{cross_line}'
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
