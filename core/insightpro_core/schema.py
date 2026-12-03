"""Stdlib Draft 2020-12 JSON Schema subset validator anchored on `schemas/`."""
import json
from pathlib import Path
import re

_SCHEMA_CACHE = {}


def _schemas_dir():
    here = Path(__file__).resolve()
    for candidate in (here.parent.parent / 'schemas', here.parents[2] / 'schemas'):
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError('Could not locate InsightPro schemas/ directory')


def load_schema(schema_name):
    """Load a canonical JSON Schema file from `schemas/<schema_name>.schema.json`."""
    if schema_name not in _SCHEMA_CACHE:
        fname = schema_name if schema_name.endswith('.json') else f'{schema_name}.schema.json'
        path = _schemas_dir() / fname
        _SCHEMA_CACHE[schema_name] = json.loads(path.read_text(encoding='utf-8'))
    return _SCHEMA_CACHE[schema_name]


def _matches_type(val, expected):
    if expected == 'object':
        return isinstance(val, dict)
    if expected == 'array':
        return isinstance(val, list)
    if expected == 'string':
        return isinstance(val, str)
    if expected == 'integer':
        return isinstance(val, int) and not isinstance(val, bool)
    if expected == 'number':
        return isinstance(val, (int, float)) and not isinstance(val, bool)
    if expected == 'boolean':
        return isinstance(val, bool)
    if expected == 'null':
        return val is None
    return True


def _validate_node(instance, schema, path=''):
    issues = []
    if not isinstance(schema, dict) or not schema:
        return issues

    if 'const' in schema and instance != schema['const']:
        issues.append(('SCHEMA_CONST_MISMATCH', f'Expected {schema["const"]!r} at {path or "root"}', path))
        return issues

    if 'enum' in schema and instance not in schema['enum']:
        issues.append(('SCHEMA_ENUM_MISMATCH', f'Value {instance!r} at {path or "root"} not in {schema["enum"]}', path))
        return issues

    if 'type' in schema:
        allowed = schema['type'] if isinstance(schema['type'], list) else [schema['type']]
        if not any(_matches_type(instance, t) for t in allowed):
            issues.append(
                (
                    'SCHEMA_TYPE_ERROR',
                    f'Expected type {"|".join(allowed)} at {path or "root"}, got {type(instance).__name__}',
                    path,
                )
            )
            return issues

    if isinstance(instance, str):
        if 'minLength' in schema and len(instance) < schema['minLength']:
            issues.append(
                ('SCHEMA_MIN_LENGTH', f'String at {path or "root"} must have length >= {schema["minLength"]}', path)
            )
        if 'pattern' in schema and not re.search(schema['pattern'], instance):
            issues.append(
                ('SCHEMA_PATTERN_MISMATCH', f'String at {path or "root"} does not match {schema["pattern"]}', path)
            )

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if 'minimum' in schema and instance < schema['minimum']:
            issues.append(('SCHEMA_MINIMUM', f'Value {instance} at {path or "root"} < {schema["minimum"]}', path))
        if 'maximum' in schema and instance > schema['maximum']:
            issues.append(('SCHEMA_MAXIMUM', f'Value {instance} at {path or "root"} > {schema["maximum"]}', path))

    if isinstance(instance, list):
        if 'minItems' in schema and len(instance) < schema['minItems']:
            issues.append(
                ('SCHEMA_MIN_ITEMS', f'Array at {path or "root"} needs >= {schema["minItems"]} item(s)', path)
            )
        item_schema = schema.get('items')
        if isinstance(item_schema, dict):
            for idx, item in enumerate(instance):
                sub_path = f'{path}[{idx}]' if path else f'[{idx}]'
                issues.extend(_validate_node(item, item_schema, sub_path))

    if isinstance(instance, dict):
        for req_key in schema.get('required') or []:
            if req_key not in instance:
                sub_path = f'{path}.{req_key}' if path else req_key
                issues.append(('SCHEMA_REQUIRED', f'Missing required property "{sub_path}"', sub_path))

        props = schema.get('properties') or {}
        for key, prop_schema in props.items():
            if key in instance:
                sub_path = f'{path}.{key}' if path else key
                issues.extend(_validate_node(instance[key], prop_schema, sub_path))

        if schema.get('additionalProperties') is False:
            extra = sorted(set(instance.keys()) - set(props.keys()))
            for key in extra:
                sub_path = f'{path}.{key}' if path else key
                issues.append(('SCHEMA_ADDITIONAL_PROP', f'Unexpected property "{sub_path}"', sub_path))

    if 'oneOf' in schema:
        branches = schema['oneOf']
        branch_results = [_validate_node(instance, b, path) for b in branches]
        valid_count = sum(1 for errs in branch_results if not errs)
        if valid_count == 0:
            # Prefer specific errors from the branch whose `kind` (or const selector) matches the input.
            chosen = None
            if isinstance(instance, dict) and 'kind' in instance:
                for b, errs in zip(branches, branch_results):
                    b_kind = ((b.get('properties') or {}).get('kind') or {}).get('const')
                    if b_kind == instance.get('kind'):
                        chosen = errs
                        break
            if chosen:
                issues.extend(chosen)
            else:
                issues.append(
                    ('SCHEMA_ONEOF_NONE', f'Value at {path or "root"} did not match any valid variant', path)
                )
        elif valid_count > 1:
            issues.append(('SCHEMA_ONEOF_MULTIPLE', f'Value at {path or "root"} matched multiple variants', path))

    return issues


def validate_schema(instance, schema_name):
    """Validate `instance` against `schemas/<schema_name>.schema.json`, returning (code, msg, path) tuples."""
    schema = load_schema(schema_name)
    return _validate_node(instance, schema, '')
