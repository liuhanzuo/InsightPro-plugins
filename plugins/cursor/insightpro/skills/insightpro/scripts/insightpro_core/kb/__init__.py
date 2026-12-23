"""Local InsightPro Knowledge Base builder, query engine, and read-only HTTP server."""
import hashlib
from pathlib import Path
import re
import uuid

from ..utils import ensure_within, slugify

KB_FORMAT = 'insightpro.kb.v1'
KB_API_VERSION = '1.3.0'
KB_DOMAIN_ID_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,47}$')
KB_UID_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,47}$')
LOCAL_PAPER_ID_BASE = 1_000_000_000_000_000
LOCAL_PAPER_ID_SPAN = 8_000_000_000_000_000


def normalize_domain_id(raw, default='local-domain'):
    """Convert arbitrary domain identifier or name into a strict `^[a-z0-9][a-z0-9-]{0,47}$` slug."""
    text = str(raw or '').strip().lower()
    if KB_DOMAIN_ID_RE.fullmatch(text):
        return text
    slug = slugify(text, max_words=6, max_len=48)
    slug = re.sub(r'[^a-z0-9-]+', '-', slug).strip('-')[:48].strip('-')
    if KB_DOMAIN_ID_RE.fullmatch(slug):
        return slug
    return default


def make_kb_uid(name_or_id):
    """Mint a canonical immutable `kb_uid` matching `^[a-z0-9][a-z0-9-]{0,47}$`."""
    base = normalize_domain_id(name_or_id, default='kb')[:38].strip('-') or 'kb'
    return f'{base}-{uuid.uuid4().hex[:8]}'


def mint_local_paper_id(kb_uid, identity_key, used_ids=None):
    """Deterministically assign a collision-free numeric paper ID in `[10^15, 9*10^15 - 1]`."""
    digest = hashlib.sha256(f'{kb_uid}:{identity_key}'.encode('utf-8')).digest()
    offset = int.from_bytes(digest[:8], 'big') % LOCAL_PAPER_ID_SPAN
    pid = LOCAL_PAPER_ID_BASE + offset
    if used_ids is not None:
        while pid in used_ids:
            offset = (offset + 1) % LOCAL_PAPER_ID_SPAN
            pid = LOCAL_PAPER_ID_BASE + offset
        used_ids.add(pid)
    return pid


def resolve_kb_paths(kb_path):
    """Resolve `<kb_dir>` (or `<kb_dir>/kb.sqlite`) safely into `(kb_dir, sqlite_path, manifest_path)`."""
    raw = Path(kb_path).expanduser().resolve()
    if raw.is_file() and raw.name == 'kb.sqlite':
        kb_dir = raw.parent
    else:
        kb_dir = raw
    if kb_dir.exists():
        ensure_within(kb_dir, kb_dir, check_symlinks=True)
        sqlite_path = ensure_within(kb_dir / 'kb.sqlite', kb_dir, check_symlinks=True)
        manifest_path = ensure_within(kb_dir / 'kb.json', kb_dir, check_symlinks=True)
    else:
        sqlite_path = kb_dir / 'kb.sqlite'
        manifest_path = kb_dir / 'kb.json'
    return kb_dir, sqlite_path, manifest_path


__all__ = [
    'KB_API_VERSION',
    'KB_DOMAIN_ID_RE',
    'KB_FORMAT',
    'KB_UID_RE',
    'LOCAL_PAPER_ID_BASE',
    'LOCAL_PAPER_ID_SPAN',
    'make_kb_uid',
    'mint_local_paper_id',
    'normalize_domain_id',
    'resolve_kb_paths',
]
