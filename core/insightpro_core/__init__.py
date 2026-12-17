"""InsightPro Core: harness-agnostic knowledge access, evidence ledger, artifacts, and deterministic validation."""
from pathlib import Path

PUBLIC_API = 'https://insightpro-api.einsia.ai'
SCHEMA_VERSION = '1.0.0'


def _load_core_version():
    here = Path(__file__).resolve()
    for candidate in (here.parent.parent / 'VERSION', here.parent / 'VERSION'):
        if candidate.is_file() and not candidate.is_symlink():
            text = candidate.read_text(encoding='utf-8').strip()
            if text:
                return text
    raise RuntimeError('Missing or empty InsightPro core VERSION file')


CORE_VERSION = _load_core_version()

__all__ = ['CORE_VERSION', 'SCHEMA_VERSION', 'PUBLIC_API']
