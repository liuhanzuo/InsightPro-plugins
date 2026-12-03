"""Low-level safety, hashing, atomic IO, locking, and secret-redaction primitives."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
import uuid

ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$')

_SECRET_PATTERNS = (
    (re.compile(r'\bsk-[A-Za-z0-9_-]{12,}'), '[REDACTED_KEY]'),
    (re.compile(r'\bgh[pousr]_[A-Za-z0-9]{16,}'), '[REDACTED_TOKEN]'),
    (re.compile(r'\bAIza[0-9A-Za-z_-]{20,}'), '[REDACTED_API_KEY]'),
    (re.compile(r'(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]{10,}'), r'\1[REDACTED]'),
    (re.compile(r'(?i)([?&](?:api[-_]?key|access[-_]?token|auth[-_]?token|token|secret|password|key)=)([^&\s"\']+)'),
     r'\1[REDACTED]'),
)

_SENSITIVE_KEY_RE = re.compile(
    r'^(?:api[-_]?key|access[-_]?token|refresh[-_]?token|auth[-_]?token|authorization|'
    r'token|secret|client[-_]?secret|password|passwd|private[-_]?key|cookie|set-cookie)$',
    re.I,
)


def utc_now():
    """Return current UTC timestamp in ISO-8601 format with second precision."""
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def slugify(text, max_words=6, max_len=48):
    """Turn arbitrary text into a lowercase ASCII filesystem slug."""
    words = re.findall(r'[a-z0-9]+', str(text or '').lower())
    joined = '-'.join(words[:max_words])[:max_len].strip('-')
    return joined or 'task'


def validate_identifier(value, label='identifier'):
    """Validate an identifier so it can never escape directories or form traversal segments."""
    if not isinstance(value, str) or '..' in value or not ID_RE.fullmatch(value):
        raise ValueError(
            f'Invalid {label}: {value!r}; must match {ID_RE.pattern} without ".."'
        )
    return value


def ensure_within(path, root, *, check_symlinks=True):
    """Verify `path` stays strictly inside `root` without escaping via symlinks or `..`."""
    abs_root = os.path.abspath(str(root))
    abs_path = os.path.abspath(str(path))
    if os.path.commonpath([abs_root, abs_path]) != abs_root:
        raise ValueError(f'Path escapes directory boundary: {path}')
    if check_symlinks:
        if os.path.islink(abs_root):
            raise ValueError(f'Symlinked root directory is not allowed: {abs_root}')
        current = abs_path
        while True:
            if os.path.islink(current):
                raise ValueError(f'Symlinked path inside workspace is not allowed: {current}')
            if current == abs_root:
                break
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
    resolved_root = Path(abs_root).resolve()
    resolved_path = Path(abs_path).resolve()
    if resolved_path != resolved_root and not resolved_path.is_relative_to(resolved_root):
        raise ValueError(f'Resolved path escapes root boundary: {path}')
    return Path(abs_path)


def safe_unlink_tree(root_path, boundary_root):
    """Safely remove a directory tree or symlink inside `boundary_root` without chmodding symlink targets."""
    abs_bound = os.path.abspath(str(boundary_root))
    abs_target = os.path.abspath(str(root_path))
    if os.path.commonpath([abs_bound, abs_target]) != abs_bound:
        raise ValueError(f'Removal target escapes boundary: {root_path}')
    if os.path.islink(abs_target):
        os.unlink(abs_target)
        return
    if not os.path.exists(abs_target):
        return
    # Verify boundary alignment via resolve only when not itself a symlink
    ensure_within(abs_target, abs_bound, check_symlinks=True)
    if os.path.isfile(abs_target):
        try:
            os.chmod(abs_target, 0o644)
        except OSError:
            pass
        os.unlink(abs_target)
        return
    for dirpath, dirnames, filenames in os.walk(abs_target, topdown=False, followlinks=False):
        for fname in filenames:
            full = os.path.join(dirpath, fname)
            if os.path.islink(full):
                os.unlink(full)
            else:
                try:
                    os.chmod(full, 0o644)
                except OSError:
                    pass
                os.unlink(full)
        for dname in dirnames:
            full = os.path.join(dirpath, dname)
            if os.path.islink(full):
                os.unlink(full)
            else:
                try:
                    os.chmod(full, 0o755)
                except OSError:
                    pass
                os.rmdir(full)
    try:
        os.chmod(abs_target, 0o755)
    except OSError:
        pass
    os.rmdir(abs_target)


def redact_secrets(text):
    """Redact credential-like tokens and query parameters from text."""
    if not isinstance(text, str):
        text = str(text)
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def redact_value(obj):
    """Recursively redact sensitive JSON dictionary keys and inline credential patterns."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if (
                isinstance(k, str)
                and _SENSITIVE_KEY_RE.match(k)
                and v is not None
                and v != ''
                and not isinstance(v, (dict, list, bool))
            ):
                out[k] = '[REDACTED]'
            else:
                out[k] = redact_value(v)
        return out
    if isinstance(obj, list):
        return [redact_value(item) for item in obj]
    if isinstance(obj, str):
        return redact_secrets(obj)
    return obj


def redact_bytes(raw):
    """Redact credential-like tokens and structured credential fields in UTF-8 bytes."""
    if not isinstance(raw, (bytes, bytearray)):
        raise TypeError(f'Expected bytes, got {type(raw).__name__}')
    decoded = bytes(raw).decode('utf-8', errors='replace')
    stripped = decoded.lstrip()
    if stripped.startswith(('{', '[')):
        try:
            parsed = json.loads(decoded)
            cleaned_obj = redact_value(parsed)
            if cleaned_obj == parsed:
                return bytes(raw)
            return json.dumps(cleaned_obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        except ValueError:
            pass
    cleaned = redact_secrets(decoded)
    return cleaned.encode('utf-8') if cleaned != decoded else bytes(raw)


def canonical_json_bytes(obj):
    """Serialize a JSON-compatible object deterministically into compact UTF-8 bytes."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def content_digest(obj):
    """Compute SHA-256 hex digest of an object's canonical JSON serialization."""
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


def sha256_bytes(data):
    """Return hex SHA-256 of bytes or UTF-8 string."""
    if isinstance(data, str):
        data = data.encode('utf-8')
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    """Stream hex SHA-256 of a file cleanly."""
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


@contextmanager
def locked_file(lock_path):
    """Acquire a portable advisory exclusive file lock around critical task updates."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    if os.name == 'nt':
        import msvcrt

        acquired = False
        try:
            for _ in range(30):
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                    acquired = True
                    break
                except OSError:
                    time.sleep(0.1)
            if not acquired:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                acquired = True
            yield
        finally:
            try:
                if acquired:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            finally:
                os.close(fd)
    else:
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def atomic_write_bytes(path, data, *, mode=0o644):
    """Write bytes atomically via temp file + fsync + os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp), str(path))
    except Exception:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise
    return path


def atomic_write_text(path, text, *, mode=0o644):
    """Write UTF-8 text atomically."""
    return atomic_write_bytes(path, text.encode('utf-8'), mode=mode)


def atomic_write_json(path, obj, *, mode=0o644):
    """Serialize object as canonical pretty UTF-8 JSON and write atomically."""
    payload = json.dumps(obj, ensure_ascii=False, indent=2) + '\n'
    return atomic_write_text(path, payload, mode=mode)


_MISSING = object()


def read_json(path, default=_MISSING):
    """Read UTF-8 JSON file, returning `default` if provided and missing/invalid."""
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        if default is not _MISSING:
            return default
        raise


def append_jsonl_locked(path, record, *, lock_path=None):
    """Append a single JSON object line safely under exclusive flock."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
    lock_target = Path(lock_path) if lock_path else path.with_suffix(path.suffix + '.lock')
    with locked_file(lock_target):
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
