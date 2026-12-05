"""InsightPro Core: harness-agnostic knowledge access, evidence ledger, artifacts, and deterministic validation."""
from pathlib import Path

PUBLIC_API = 'https://insightpro-api.einsia.ai'
SCHEMA_VERSION = '1.0.0'


def _load_core_version():
    here = Path(__file__).resolve()
    for candidate in (here.parent.parent / 'VERSION', here.parent / 'VERSION'):
        if candidate.is_file():
            text = candidate.read_text(encoding='utf-8').strip()
            if text:
                return text
    return '0.4.0'


CORE_VERSION = _load_core_version()

__all__ = ['CORE_VERSION', 'SCHEMA_VERSION', 'PUBLIC_API']
