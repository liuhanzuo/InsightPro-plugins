#!/usr/bin/env python3
"""Test-only dual-protocol HTTP bridge (Anthropic Messages + OpenAI Chat Completions) backed by `codex exec`.

Lets test harnesses drive real `claude` (Claude Code) and `dsh` (DeepSeek Harness) CLIs
locally using the user's logged-in Codex GPT model when native Anthropic/DeepSeek API
credentials are absent. Standard library only; never packaged into `plugins/`.
"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import uuid

TURN_SCHEMA = {
    'type': 'object',
    'additionalProperties': False,
    'required': ['action', 'text', 'tool_calls'],
    'properties': {
        'action': {'type': 'string', 'enum': ['tool_call', 'final_answer']},
        'text': {'type': 'string'},
        'tool_calls': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'required': ['tool_name', 'arguments_json'],
                'properties': {
                    'tool_name': {'type': 'string'},
                    'arguments_json': {'type': 'string'},
                },
            },
        },
    },
}


def _truncate(text, limit=18000):
    s = str(text or '')
    return s if len(s) <= limit else s[:limit] + '\n...[truncated]...'


def _shrink_text(text, head=500, tail=250):
    s = str(text or '')
    min_cut = head + tail + 40
    if len(s) <= max(min_cut, head + tail + 120):
        return s
    return f'{s[:head]}\n...[compacted ({len(s)} chars)]...\n{s[-tail:]}'


def _compact_message_copy(msg, *, head=500, tail=250):
    """Compact large tool_result/text payloads in a message copy while keeping tool_use calls intact."""
    if not isinstance(msg, dict):
        return msg
    out = dict(msg)
    if isinstance(out.get('text'), str):
        out['text'] = _shrink_text(out['text'], head=head, tail=tail)
    if isinstance(out.get('content'), str):
        out['content'] = _shrink_text(out['content'], head=head, tail=tail)
    if isinstance(out.get('parts'), list):
        new_parts = []
        for p in out['parts']:
            if not isinstance(p, dict):
                new_parts.append(p)
                continue
            pc = dict(p)
            ptype = pc.get('type')
            if ptype == 'tool_result' and isinstance(pc.get('content'), str):
                pc['content'] = _shrink_text(pc['content'], head=head, tail=tail)
            elif ptype == 'text' and isinstance(pc.get('text'), str):
                pc['text'] = _shrink_text(pc['text'], head=head, tail=tail)
            new_parts.append(pc)
        out['parts'] = new_parts
    return out


def _is_tool_call_msg(msg):
    if not isinstance(msg, dict) or msg.get('role') != 'assistant':
        return False
    if msg.get('tool_calls'):
        return True
    parts = msg.get('parts')
    return isinstance(parts, list) and any(isinstance(p, dict) and p.get('type') == 'tool_use' for p in parts)


def _is_tool_result_msg(msg):
    if not isinstance(msg, dict):
        return False
    if msg.get('role') == 'tool':
        return True
    parts = msg.get('parts')
    return msg.get('role') == 'user' and isinstance(parts, list) and any(
        isinstance(p, dict) and p.get('type') == 'tool_result' for p in parts
    )


def _group_messages(msgs):
    """Group assistant tool-call turns with their immediately following tool-result message(s)."""
    groups = []
    i = 0
    n = len(msgs)
    while i < n:
        grp = [msgs[i]]
        if _is_tool_call_msg(msgs[i]):
            i += 1
            while i < n and _is_tool_result_msg(msgs[i]):
                grp.append(msgs[i])
                i += 1
        else:
            i += 1
        groups.append(grp)
    return groups


_IDENTITY_KEYS = frozenset({'role', 'type', 'id', 'name', 'tool_use_id', 'tool_call_id'})


def _shrink_string_to(text, limit):
    s = str(text or '')
    if len(s) <= limit:
        return s
    if limit >= 120:
        half = max(20, (limit - 40) // 2)
        return _shrink_text(s, head=half, tail=half)[:limit]
    if limit >= 32:
        keep = max(4, (limit - 14) // 2)
        return f'{s[:keep]}...[comp]...{s[-keep:]}'[:limit]
    return s[:limit]


def _shrink_payload_strings(obj, *, limit, compact_tool_results=False):
    """Recursively shrink string payloads (including tool_use input and tool_calls arguments) cleanly."""
    if isinstance(obj, str):
        return _shrink_string_to(obj, limit)
    if isinstance(obj, list):
        return [_shrink_payload_strings(x, limit=limit, compact_tool_results=compact_tool_results) for x in obj]
    if isinstance(obj, dict):
        is_tool_result = obj.get('type') == 'tool_result' or obj.get('role') == 'tool'
        out = {}
        for k, v in obj.items():
            if k in _IDENTITY_KEYS:
                out[k] = v
            elif compact_tool_results and is_tool_result and k == 'content':
                out[k] = '[compacted]' if isinstance(v, (str, list, dict)) else v
            elif k == 'arguments' and isinstance(v, str):
                try:
                    parsed = json.loads(v)
                    shrunk = _shrink_payload_strings(parsed, limit=limit, compact_tool_results=False)
                    dumped = json.dumps(shrunk, ensure_ascii=False)
                    out[k] = dumped if len(dumped) <= max(limit, 64) else _shrink_string_to(v, limit)
                except Exception:
                    out[k] = _shrink_string_to(v, limit)
            else:
                out[k] = _shrink_payload_strings(v, limit=limit, compact_tool_results=compact_tool_results)
        return out
    return obj


def _fit_to_budget(msgs, budget, jlen):
    """Progressively shrink nested tool args/content until serialized JSON fits within `budget`."""
    if jlen(msgs) <= budget:
        return msgs
    cur = _shrink_payload_strings(msgs, limit=8000, compact_tool_results=True)
    if jlen(cur) <= budget:
        return cur
    for lim in (4000, 1500, 600, 250, 100, 40, 16, 8):
        cur = _shrink_payload_strings(cur, limit=lim, compact_tool_results=True)
        if jlen(cur) <= budget:
            return cur
    return cur


def _compact_messages(messages, budget=240000, recent_keep=8):
    """Two-stage atomic-group compaction: keep initial group + newest group, never split call/result pairs."""
    if not messages:
        return []

    def _jlen(obj):
        return len(json.dumps(obj, ensure_ascii=False, indent=1))

    if _jlen(messages) <= budget:
        return messages

    all_groups = _group_messages(messages)
    first_group = list(all_groups[0])
    groups = all_groups[1:]
    if not groups:
        for h, t in ((10000, 4000), (4000, 1000), (1500, 400), (500, 200), (180, 80), (60, 30), (20, 20)):
            cand = [_compact_message_copy(m, head=h, tail=t) for m in first_group]
            if _jlen(cand) <= budget:
                return cand
        return _fit_to_budget([_compact_message_copy(m, head=20, tail=20) for m in first_group], budget, _jlen)

    recent_groups = []
    recent_count = 0
    split_idx = len(groups)
    while split_idx > 0 and (not recent_groups or recent_count < max(1, recent_keep)):
        split_idx -= 1
        grp = groups[split_idx]
        recent_groups.append(grp)
        recent_count += len(grp)
    recent_groups.reverse()
    middle_groups = [[_compact_message_copy(m) for m in grp] for grp in groups[:split_idx]]

    def _assemble(head_grp, mid_list, rec_list, omitted_cnt):
        out = list(head_grp)
        if omitted_cnt > 0:
            out.append(
                {
                    'role': 'system',
                    'note': f'... omitted {omitted_cnt} earlier conversation message(s) to preserve recent context ...',
                }
            )
        for g in mid_list:
            out.extend(g)
        for g in rec_list:
            out.extend(g)
        return out

    omitted = 0
    while middle_groups and _jlen(_assemble(first_group, middle_groups, recent_groups, omitted)) > budget:
        dropped = middle_groups.pop(0)
        omitted += len(dropped)

    while len(recent_groups) > 1 and _jlen(_assemble(first_group, middle_groups, recent_groups, omitted)) > budget:
        dropped = recent_groups.pop(0)
        omitted += len(dropped)

    cand_first = first_group
    if _jlen(_assemble(cand_first, middle_groups, recent_groups, omitted)) > budget and _jlen(cand_first) > max(2000, budget // 3):
        for h, t in ((4000, 1000), (1500, 400), (400, 150), (120, 60)):
            cand_first = [_compact_message_copy(m, head=h, tail=t) for m in first_group]
            if _jlen(_assemble(cand_first, middle_groups, recent_groups, omitted)) <= budget:
                break

    for h, t in ((4000, 1000), (1500, 400), (500, 200), (180, 80), (60, 30)):
        out = _assemble(cand_first, middle_groups, recent_groups, omitted)
        if _jlen(out) <= budget:
            return out
        recent_groups = [[_compact_message_copy(m, head=h, tail=t) for m in g] for g in recent_groups]

    # Last-resort bounded fallback: compact nested tool arguments & tool_result payloads strictly to budget.
    out = _assemble(cand_first, middle_groups, recent_groups, omitted)
    if _jlen(out) > budget:
        out = _fit_to_budget(out, budget, _jlen)
    return out


def _render_tool_specs(tools):
    rendered = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        if t.get('type') == 'function' and isinstance(t.get('function'), dict):
            fn = t['function']
            rendered.append(
                {
                    'name': fn.get('name', ''),
                    'description': _truncate(fn.get('description', ''), 800),
                    'parameters': fn.get('parameters') or {},
                }
            )
        else:
            rendered.append(
                {
                    'name': t.get('name', ''),
                    'description': _truncate(t.get('description', ''), 800),
                    'parameters': t.get('input_schema') or {},
                }
            )
    return rendered


def _schema_type_matches(value, expected):
    if expected == 'string':
        return isinstance(value, str)
    if expected == 'integer':
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == 'number':
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == 'boolean':
        return isinstance(value, bool)
    if expected == 'array':
        return isinstance(value, list)
    if expected == 'object':
        return isinstance(value, dict)
    if expected == 'null':
        return value is None
    return True


def _json_scalar_equal(a, b):
    """Compare JSON values with strict distinction between booleans and numbers."""
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    if isinstance(a, (list, dict)) or isinstance(b, (list, dict)):
        if type(a) is not type(b):
            return False
        if isinstance(a, list):
            return len(a) == len(b) and all(_json_scalar_equal(x, y) for x, y in zip(a, b))
        return a.keys() == b.keys() and all(_json_scalar_equal(a[k], b[k]) for k in a)
    return a == b


def _validate_schema_value(value, schema, path='args'):
    """Validate basic JSON Schema constraints (type, enum, required, additionalProperties, properties/items)."""
    if not isinstance(schema, dict) or not schema:
        return []
    errors = []
    if 'enum' in schema and isinstance(schema['enum'], list):
        if not any(_json_scalar_equal(value, cand) for cand in schema['enum']):
            errors.append(f'invalid_enum({path})')
            return errors

    expected_type = schema.get('type')
    if isinstance(expected_type, str):
        if not _schema_type_matches(value, expected_type):
            errors.append(f'invalid_type({path}: expected {expected_type})')
            return errors
    elif isinstance(expected_type, list) and expected_type:
        if not any(_schema_type_matches(value, t) for t in expected_type if isinstance(t, str)):
            errors.append(f'invalid_type({path}: expected {expected_type})')
            return errors

    if isinstance(value, dict):
        props = schema.get('properties') if isinstance(schema.get('properties'), dict) else {}
        req = schema.get('required') or []
        missing = sorted(str(k) for k in req if str(k) not in value)
        if missing:
            errors.append(f'missing_required({path}): {missing}')
        if schema.get('additionalProperties') is False:
            extra = sorted(k for k in value.keys() if k not in props)
            if extra:
                errors.append(f'unexpected_properties({path}): {extra}')
        for k, v in value.items():
            if k in props and isinstance(props[k], dict):
                errors.extend(_validate_schema_value(v, props[k], f'{path}.{k}'))
    elif isinstance(value, list) and isinstance(schema.get('items'), dict):
        item_schema = schema['items']
        for idx, item in enumerate(value):
            errors.extend(_validate_schema_value(item, item_schema, f'{path}[{idx}]'))
    return errors


def _validate_tool_calls(raw_calls, tool_specs, *, allow_parallel=True):
    """Validate all emitted tool calls against tool schemas and request parallelism constraints."""
    if not tool_specs:
        return [], ['tools_empty']
    calls = list(raw_calls or [])
    if not calls:
        return [], ['empty_tool_calls']

    params_by_tool = {
        t['name']: (t.get('parameters') or {})
        for t in tool_specs
        if t.get('name')
    }
    validated = []
    reasons = []
    if not allow_parallel and len(calls) > 1:
        reasons.append('parallel_tool_calls_disabled')

    for tc in calls:
        if not isinstance(tc, dict):
            reasons.append('invalid_call_item')
            continue
        tname = tc.get('tool_name', '')
        if tname not in params_by_tool:
            reasons.append(f'unknown_tool({tname})')
            continue
        raw_args = (tc.get('arguments_json') or '').strip()
        if raw_args:
            try:
                parsed_args = json.loads(raw_args)
            except ValueError as exc:
                reasons.append(f'invalid_json({tname}): {exc}')
                continue
            if not isinstance(parsed_args, dict):
                reasons.append(f'non_object_args({tname})')
                continue
        else:
            parsed_args = {}

        schema = dict(params_by_tool[tname])
        if 'type' not in schema:
            schema['type'] = 'object'
        schema_errs = _validate_schema_value(parsed_args, schema, tname)
        if schema_errs:
            reasons.extend(schema_errs)
            continue
        validated.append(
            {
                'tool_name': tname,
                'arguments_obj': parsed_args,
                'arguments_json': json.dumps(parsed_args, ensure_ascii=False),
            }
        )
    return validated, reasons


def _invoke_codex_schema(prompt, *, model=None, reasoning_effort='low', timeout=300):
    """Invoke `codex exec --output-schema` once and return the parsed JSON decision."""
    if timeout is not None and timeout <= 0:
        raise TimeoutError('codex exec simulation deadline exceeded')
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        schema_path = tmp_path / 'turn_schema.json'
        out_path = tmp_path / 'turn_out.json'
        schema_path.write_text(json.dumps(TURN_SCHEMA), encoding='utf-8')

        effort = str(reasoning_effort or 'low').strip() or 'low'
        cmd = [
            'codex',
            'exec',
            '--ephemeral',
            '--sandbox',
            'read-only',
            '--skip-git-repo-check',
            '-c',
            f'model_reasoning_effort="{effort}"',
            '--output-schema',
            str(schema_path),
            '-o',
            str(out_path),
        ]
        if model:
            cmd.extend(['-m', model])
        cmd.append('-')

        proc = subprocess.run(cmd, input=prompt, text=True, capture_output=True, timeout=timeout, cwd=tmp)
        if proc.returncode != 0 or not out_path.is_file():
            raise RuntimeError(f'codex exec simulation failed (rc={proc.returncode}): {proc.stderr[:500]}')

        return json.loads(out_path.read_text(encoding='utf-8'))


def _codex_decide(
    *,
    harness_label,
    system_text,
    messages,
    tools,
    model=None,
    reasoning_effort='low',
    timeout=300,
    allow_parallel=True,
):
    tool_specs = _render_tool_specs(tools)
    compacted_messages = _compact_messages(messages, budget=240000)
    call_rule = (
        'multiple parallel tool calls are allowed in one turn when helpful'
        if allow_parallel
        else 'emit AT MOST ONE tool_call (parallel tool calls are disabled for this request)'
    )
    prompt_parts = [
        f'You are simulating the assistant model backend inside the {harness_label} agent harness.',
        (
            'Do NOT execute any shell commands or inspect files outside the prompt yourself; '
            f'follow the harness system prompt and either set action="tool_call" with tool_calls ({call_rule}) '
            'from AVAILABLE_TOOLS, or set action="final_answer" with tool_calls=[] and provide your response in "text".'
        ),
        'Return ONLY a JSON object matching the output schema.',
    ]
    if tool_specs:
        prompt_parts.append('AVAILABLE_TOOLS:\n' + json.dumps(tool_specs, ensure_ascii=False, indent=1))
    else:
        prompt_parts.append('AVAILABLE_TOOLS: [] (you MUST return action="final_answer" and tool_calls=[]).')

    if system_text:
        prompt_parts.append('HARNESS_SYSTEM_PROMPT:\n' + _truncate(system_text, 32000))

    prompt_parts.append('CONVERSATION_MESSAGES:\n' + json.dumps(compacted_messages, ensure_ascii=False, indent=1))
    prompt = '\n\n'.join(prompt_parts)

    deadline = time.monotonic() + float(timeout)
    decision = _invoke_codex_schema(
        prompt,
        model=model,
        reasoning_effort=reasoning_effort,
        timeout=max(0.0, deadline - time.monotonic()),
    )

    def _check_decision(dec):
        act = dec.get('action')
        raw_calls = dec.get('tool_calls') or []
        if act == 'tool_call':
            return _validate_tool_calls(raw_calls, tool_specs, allow_parallel=allow_parallel)
        if act == 'final_answer':
            if raw_calls:
                return [], ['unexpected_tool_calls_for_final_answer']
            return [], []
        return [], [f'invalid_action:{act!r}']

    validated_calls, reasons = _check_decision(decision)
    all_dropped_reasons = list(reasons)
    needs_retry = bool(reasons) or (decision.get('action') == 'tool_call' and not validated_calls)
    if needs_retry:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f'codex exec simulation deadline exceeded before repair retry: {all_dropped_reasons}')
        repair_prompt = (
            f'{prompt}\n\n'
            'VALIDATION_FEEDBACK_FROM_PREVIOUS_ATTEMPT:\n'
            f'Your previous response (action={decision.get("action")!r}) failed validation: {all_dropped_reasons}.\n'
            'Fix all tool calls to strictly match AVAILABLE_TOOLS schemas and parallelism rules, '
            'or return action="final_answer" with tool_calls=[] ONLY if the task is genuinely finished.'
        )
        decision = _invoke_codex_schema(
            repair_prompt,
            model=model,
            reasoning_effort=reasoning_effort,
            timeout=remaining,
        )
        validated_calls, retry_reasons = _check_decision(decision)
        all_dropped_reasons.extend(retry_reasons)
        still_invalid = bool(retry_reasons) or (decision.get('action') == 'tool_call' and not validated_calls)
        if still_invalid:
            raise RuntimeError(f'Tool call validation failed after repair retry: {all_dropped_reasons}')
    return {
        'action': 'tool_call' if validated_calls else 'final_answer',
        'text': decision.get('text') or '',
        'tool_calls': validated_calls,
        'dropped_invalid_calls': len(all_dropped_reasons),
        'dropped_reasons': all_dropped_reasons,
    }


def _extract_anthropic_system(sys_val):
    if isinstance(sys_val, str):
        return sys_val
    if isinstance(sys_val, list):
        return '\n'.join(
            block.get('text', '') for block in sys_val if isinstance(block, dict) and block.get('type') == 'text'
        )
    return ''


def _normalize_anthropic_messages(msgs):
    out = []
    for m in msgs or []:
        if not isinstance(m, dict):
            continue
        role = m.get('role', 'user')
        content = m.get('content')
        if isinstance(content, str):
            out.append({'role': role, 'text': content})
        elif isinstance(content, list):
            parts = []
            for b in content:
                if not isinstance(b, dict):
                    continue
                btype = b.get('type')
                if btype == 'text':
                    parts.append({'type': 'text', 'text': _truncate(b.get('text', ''), 18000)})
                elif btype == 'tool_use':
                    parts.append({'type': 'tool_use', 'id': b.get('id'), 'name': b.get('name'), 'input': b.get('input')})
                elif btype == 'tool_result':
                    res_c = b.get('content')
                    if isinstance(res_c, list):
                        res_text = '\n'.join(x.get('text', '') for x in res_c if isinstance(x, dict))
                    else:
                        res_text = str(res_c or '')
                    parts.append(
                        {
                            'type': 'tool_result',
                            'tool_use_id': b.get('tool_use_id'),
                            'is_error': bool(b.get('is_error', False)),
                            'content': _truncate(res_text, 18000),
                        }
                    )
            out.append({'role': role, 'parts': parts})
    return out


def _normalize_openai_messages(msgs):
    sys_parts = []
    conv = []
    for m in msgs or []:
        if not isinstance(m, dict):
            continue
        role = m.get('role')
        if role in ('system', 'developer'):
            c = m.get('content')
            if isinstance(c, list):
                c = '\n'.join(x.get('text', '') for x in c if isinstance(x, dict))
            sys_parts.append(str(c or ''))
        else:
            row = {'role': role, 'content': _truncate(m.get('content'), 18000)}
            if m.get('tool_calls'):
                row['tool_calls'] = m['tool_calls']
            if m.get('tool_call_id'):
                row['tool_call_id'] = m['tool_call_id']
            conv.append(row)
    return '\n\n'.join(p for p in sys_parts if p), conv


class DualProtocolBridge:
    """Thread-safe local HTTP server bridging Claude Code & DSH API calls onto `codex exec`."""

    def __init__(self, *, codex_model=None, codex_reasoning_effort='low', log_path=None, host='127.0.0.1', port=0):
        self.codex_model = codex_model
        self.codex_reasoning_effort = codex_reasoning_effort
        self.log_path = Path(log_path) if log_path else None
        self.requests_log = []
        self._lock = threading.Lock()
        bridge = self

        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, fmt, *args):
                pass

            def _read_json(self):
                length = int(self.headers.get('Content-Length', '0'))
                raw = self.rfile.read(length) if length > 0 else b'{}'
                return json.loads(raw.decode('utf-8'))

            def _send_json(self, code, obj):
                raw = json.dumps(obj, ensure_ascii=False).encode('utf-8')
                self._headers_sent = True
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(raw)

            def _begin_sse(self):
                self._headers_sent = True
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Connection', 'close')
                self.end_headers()

            def _emit_sse(self, event, data_obj):
                lines = []
                if event is not None:
                    lines.append(f'event: {event}\n')
                payload = data_obj if isinstance(data_obj, str) else json.dumps(data_obj, ensure_ascii=False)
                lines.append(f'data: {payload}\n\n')
                self.wfile.write(''.join(lines).encode('utf-8'))
                self.wfile.flush()

            def do_GET(self):
                path = urlsplit(self.path).path
                if path in ('/health', '/'):
                    self._send_json(200, {'ok': True})
                elif path in ('/v1/models', '/models'):
                    self._send_json(200, {'object': 'list', 'data': [{'id': 'codex-sim', 'object': 'model'}]})
                else:
                    self._send_json(404, {'error': f'unknown GET {path}'})

            def do_POST(self):
                self._headers_sent = False
                path = urlsplit(self.path).path
                try:
                    body = self._read_json()

                    if path.endswith('/count_tokens'):
                        self._send_json(200, {'input_tokens': 128})
                        return

                    if path in ('/v1/messages', '/messages'):
                        self._handle_anthropic_messages(body)
                        return

                    if path in ('/v1/chat/completions', '/chat/completions'):
                        self._handle_openai_chat(body)
                        return

                    self._send_json(404, {'error': f'unsupported endpoint {path}'})
                except Exception as exc:
                    if not getattr(self, '_headers_sent', False):
                        self._send_json(500, {'error': {'type': 'server_error', 'message': str(exc)}})
                    else:
                        self.close_connection = True
                        raise

            def _record_decision_result(self, *, protocol, model_name, tools, msgs, decision):
                calls = decision['tool_calls']
                bridge._record_request(
                    {
                        'ts': round(time.time(), 3),
                        'protocol': protocol,
                        'model': model_name,
                        'tool_count': len(tools),
                        'msg_count': len(msgs),
                        'action': decision['action'],
                        'tool_names': [c['tool_name'] for c in calls],
                        'dropped_invalid_calls': decision.get('dropped_invalid_calls', 0),
                        'dropped_reasons': decision.get('dropped_reasons', []),
                    }
                )

            def _record_decision_error(self, *, protocol, model_name, tools, msgs, exc):
                bridge._record_request(
                    {
                        'ts': round(time.time(), 3),
                        'protocol': protocol,
                        'model': model_name,
                        'tool_count': len(tools),
                        'msg_count': len(msgs),
                        'action': 'error',
                        'tool_names': [],
                        'dropped_invalid_calls': 0,
                        'dropped_reasons': [],
                        'error': f'{type(exc).__name__}: {exc}'[:300],
                    }
                )

            def _handle_anthropic_messages(self, body):
                model_name = body.get('model') or 'claude-sim'
                sys_text = _extract_anthropic_system(body.get('system'))
                msgs = _normalize_anthropic_messages(body.get('messages'))
                tools = body.get('tools') or []
                tool_choice = body.get('tool_choice')
                allow_parallel = not (isinstance(tool_choice, dict) and bool(tool_choice.get('disable_parallel_tool_use')))

                try:
                    decision = _codex_decide(
                        harness_label='Claude Code (Anthropic Messages simulation)',
                        system_text=sys_text,
                        messages=msgs,
                        tools=tools,
                        model=bridge.codex_model,
                        reasoning_effort=bridge.codex_reasoning_effort,
                        allow_parallel=allow_parallel,
                    )
                    calls = decision['tool_calls']

                    msg_id = f'msg_{uuid.uuid4().hex[:16]}'
                    is_tool = decision['action'] == 'tool_call' and bool(calls)
                    stop_reason = 'tool_use' if is_tool else 'end_turn'

                    if is_tool:
                        tool_use_items = [(f'toolu_{uuid.uuid4().hex[:16]}', c) for c in calls]
                        content_blocks = [
                            {
                                'type': 'tool_use',
                                'id': tid,
                                'name': c['tool_name'],
                                'input': c['arguments_obj'],
                            }
                            for tid, c in tool_use_items
                        ]
                    else:
                        tool_use_items = []
                        content_blocks = [{'type': 'text', 'text': decision.get('text') or ''}]

                    if not body.get('stream', False):
                        self._send_json(
                            200,
                            {
                                'id': msg_id,
                                'type': 'message',
                                'role': 'assistant',
                                'model': model_name,
                                'content': content_blocks,
                                'stop_reason': stop_reason,
                                'stop_sequence': None,
                                'usage': {'input_tokens': 120, 'output_tokens': 40},
                            },
                        )
                    else:
                        self._begin_sse()
                        self._emit_sse(
                            'message_start',
                            {
                                'type': 'message_start',
                                'message': {
                                    'id': msg_id,
                                    'type': 'message',
                                    'role': 'assistant',
                                    'model': model_name,
                                    'content': [],
                                    'stop_reason': None,
                                    'stop_sequence': None,
                                    'usage': {'input_tokens': 120, 'output_tokens': 1},
                                },
                            },
                        )
                        if is_tool:
                            for idx, (tid, c) in enumerate(tool_use_items):
                                self._emit_sse(
                                    'content_block_start',
                                    {
                                        'type': 'content_block_start',
                                        'index': idx,
                                        'content_block': {
                                            'type': 'tool_use',
                                            'id': tid,
                                            'name': c['tool_name'],
                                            'input': {},
                                        },
                                    },
                                )
                                self._emit_sse(
                                    'content_block_delta',
                                    {
                                        'type': 'content_block_delta',
                                        'index': idx,
                                        'delta': {'type': 'input_json_delta', 'partial_json': c['arguments_json']},
                                    },
                                )
                                self._emit_sse('content_block_stop', {'type': 'content_block_stop', 'index': idx})
                        else:
                            self._emit_sse(
                                'content_block_start',
                                {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
                            )
                            self._emit_sse(
                                'content_block_delta',
                                {
                                    'type': 'content_block_delta',
                                    'index': 0,
                                    'delta': {'type': 'text_delta', 'text': decision.get('text') or ''},
                                },
                            )
                            self._emit_sse('content_block_stop', {'type': 'content_block_stop', 'index': 0})
                        self._emit_sse(
                            'message_delta',
                            {
                                'type': 'message_delta',
                                'delta': {'stop_reason': stop_reason, 'stop_sequence': None},
                                'usage': {'output_tokens': 40},
                            },
                        )
                        self._emit_sse('message_stop', {'type': 'message_stop'})
                except Exception as exc:
                    self._record_decision_error(
                        protocol='anthropic',
                        model_name=model_name,
                        tools=tools,
                        msgs=msgs,
                        exc=exc,
                    )
                    raise
                self._record_decision_result(
                    protocol='anthropic',
                    model_name=model_name,
                    tools=tools,
                    msgs=msgs,
                    decision=decision,
                )

            def _handle_openai_chat(self, body):
                model_name = body.get('model') or 'codex-sim'
                sys_text, conv = _normalize_openai_messages(body.get('messages'))
                tools = body.get('tools') or []
                allow_parallel = body.get('parallel_tool_calls') is not False

                try:
                    decision = _codex_decide(
                        harness_label='DeepSeek Harness (DSH OpenAI Chat Completions simulation)',
                        system_text=sys_text,
                        messages=conv,
                        tools=tools,
                        model=bridge.codex_model,
                        reasoning_effort=bridge.codex_reasoning_effort,
                        allow_parallel=allow_parallel,
                    )
                    calls = decision['tool_calls']

                    cid = f'chatcmpl-{uuid.uuid4().hex[:16]}'
                    created = int(time.time())
                    is_tool = decision['action'] == 'tool_call' and bool(calls)
                    finish_reason = 'tool_calls' if is_tool else 'stop'

                    if is_tool:
                        tool_call_objs = [
                            {
                                'id': f'call_{uuid.uuid4().hex[:14]}',
                                'type': 'function',
                                'function': {
                                    'name': c['tool_name'],
                                    'arguments': c['arguments_json'],
                                },
                            }
                            for c in calls
                        ]
                        message_obj = {
                            'role': 'assistant',
                            'content': None,
                            'tool_calls': tool_call_objs,
                        }
                    else:
                        tool_call_objs = []
                        message_obj = {'role': 'assistant', 'content': decision.get('text') or ''}

                    if not body.get('stream', False):
                        self._send_json(
                            200,
                            {
                                'id': cid,
                                'object': 'chat.completion',
                                'created': created,
                                'model': model_name,
                                'choices': [{'index': 0, 'message': message_obj, 'finish_reason': finish_reason}],
                                'usage': {'prompt_tokens': 120, 'completion_tokens': 40, 'total_tokens': 160},
                            },
                        )
                    else:
                        self._begin_sse()
                        if is_tool:
                            self._emit_sse(
                                None,
                                {
                                    'id': cid,
                                    'object': 'chat.completion.chunk',
                                    'created': created,
                                    'model': model_name,
                                    'choices': [
                                        {
                                            'index': 0,
                                            'delta': {
                                                'role': 'assistant',
                                                'tool_calls': [
                                                    dict(tc, index=idx) for idx, tc in enumerate(tool_call_objs)
                                                ],
                                            },
                                            'finish_reason': None,
                                        }
                                    ],
                                },
                            )
                        else:
                            self._emit_sse(
                                None,
                                {
                                    'id': cid,
                                    'object': 'chat.completion.chunk',
                                    'created': created,
                                    'model': model_name,
                                    'choices': [
                                        {
                                            'index': 0,
                                            'delta': {'role': 'assistant', 'content': decision.get('text') or ''},
                                            'finish_reason': None,
                                        }
                                    ],
                                },
                            )
                        self._emit_sse(
                            None,
                            {
                                'id': cid,
                                'object': 'chat.completion.chunk',
                                'created': created,
                                'model': model_name,
                                'choices': [{'index': 0, 'delta': {}, 'finish_reason': finish_reason}],
                                'usage': {'prompt_tokens': 120, 'completion_tokens': 40, 'total_tokens': 160},
                            },
                        )
                        self._emit_sse(None, '[DONE]')
                except Exception as exc:
                    self._record_decision_error(
                        protocol='openai-chat',
                        model_name=model_name,
                        tools=tools,
                        msgs=conv,
                        exc=exc,
                    )
                    raise
                self._record_decision_result(
                    protocol='openai-chat',
                    model_name=model_name,
                    tools=tools,
                    msgs=conv,
                    decision=decision,
                )

        self.httpd = ThreadingHTTPServer((host, port), Handler)
        self.httpd.daemon_threads = True
        self.base_url = f'http://{host}:{self.httpd.server_port}'
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.stop()

    def _record_request(self, entry):
        with self._lock:
            self.requests_log.append(entry)
            if self.log_path:
                with open(self.log_path, 'a', encoding='utf-8') as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + '\n')

    def start(self):
        self._thread.start()
        return self.base_url

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--port', type=int, default=0)
    ap.add_argument('--model', default=None)
    ap.add_argument('--reasoning-effort', default='low')
    ap.add_argument('--log-path', default=None)
    args = ap.parse_args()
    bridge = DualProtocolBridge(
        codex_model=args.model,
        codex_reasoning_effort=args.reasoning_effort,
        log_path=args.log_path,
        port=args.port,
    )
    url = bridge.start()
    print(f'DualProtocolBridge listening on {url}', flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        bridge.stop()


if __name__ == '__main__':
    main()
