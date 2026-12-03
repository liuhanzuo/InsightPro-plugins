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
    'required': ['action', 'text', 'tool_name', 'arguments_json'],
    'properties': {
        'action': {'type': 'string', 'enum': ['tool_call', 'final_answer']},
        'text': {'type': 'string'},
        'tool_name': {'type': 'string'},
        'arguments_json': {'type': 'string'},
    },
}


def _truncate(text, limit=16000):
    s = str(text or '')
    return s if len(s) <= limit else s[:limit] + '\n...[truncated]...'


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


def _codex_decide(*, harness_label, system_text, messages, tools, model=None, timeout=180):
    tool_specs = _render_tool_specs(tools)
    prompt_parts = [
        f'You are simulating the assistant model backend inside the {harness_label} agent harness.',
        'Do NOT execute any shell commands or tools yourself; follow the harness system prompt and choose either ONE tool_call from the provided tool schemas or deliver the final_answer.',
        'Return ONLY a JSON object matching the output schema.',
    ]
    if tool_specs:
        prompt_parts.append('AVAILABLE_TOOLS:\n' + json.dumps(tool_specs, ensure_ascii=False, indent=1))
    else:
        prompt_parts.append('AVAILABLE_TOOLS: [] (you MUST return action="final_answer").')

    if system_text:
        prompt_parts.append('HARNESS_SYSTEM_PROMPT:\n' + _truncate(system_text, 24000))

    prompt_parts.append('CONVERSATION_MESSAGES:\n' + _truncate(json.dumps(messages, ensure_ascii=False, indent=1), 36000))
    prompt = '\n\n'.join(prompt_parts)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        schema_path = tmp_path / 'turn_schema.json'
        out_path = tmp_path / 'turn_out.json'
        schema_path.write_text(json.dumps(TURN_SCHEMA), encoding='utf-8')

        cmd = [
            'codex',
            'exec',
            '--ephemeral',
            '--sandbox',
            'read-only',
            '--skip-git-repo-check',
            '-c',
            'model_reasoning_effort="low"',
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

        decision = json.loads(out_path.read_text(encoding='utf-8'))

    valid_names = {t['name'] for t in tool_specs if t.get('name')}
    if decision.get('action') == 'tool_call':
        tname = decision.get('tool_name', '')
        if tname not in valid_names:
            # Downgrade safely to final_answer if backend suggested an unavailable tool name.
            decision = {
                'action': 'final_answer',
                'text': decision.get('text') or f'Requested unavailable tool {tname!r}.',
                'tool_name': '',
                'arguments_json': '{}',
            }
        else:
            try:
                parsed_args = json.loads(decision.get('arguments_json') or '{}')
                if not isinstance(parsed_args, dict):
                    parsed_args = {'value': parsed_args}
            except ValueError:
                parsed_args = {}
            decision['arguments_obj'] = parsed_args
            decision['arguments_json'] = json.dumps(parsed_args, ensure_ascii=False)
    return decision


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
                    parts.append({'type': 'text', 'text': _truncate(b.get('text', ''), 12000)})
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
                            'content': _truncate(res_text, 12000),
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
            row = {'role': role, 'content': _truncate(m.get('content'), 12000)}
            if m.get('tool_calls'):
                row['tool_calls'] = m['tool_calls']
            if m.get('tool_call_id'):
                row['tool_call_id'] = m['tool_call_id']
            conv.append(row)
    return '\n\n'.join(p for p in sys_parts if p), conv


class DualProtocolBridge:
    """Thread-safe local HTTP server bridging Claude Code & DSH API calls onto `codex exec`."""

    def __init__(self, *, codex_model=None, host='127.0.0.1', port=0):
        self.codex_model = codex_model
        self.requests_log = []
        self._lock = threading.Lock()
        bridge = self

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
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(raw)

            def _begin_sse(self):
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
                path = urlsplit(self.path).path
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

            def _handle_anthropic_messages(self, body):
                model_name = body.get('model') or 'claude-sim'
                sys_text = _extract_anthropic_system(body.get('system'))
                msgs = _normalize_anthropic_messages(body.get('messages'))
                tools = body.get('tools') or []

                with bridge._lock:
                    bridge.requests_log.append(
                        {'protocol': 'anthropic', 'model': model_name, 'tool_count': len(tools), 'msg_count': len(msgs)}
                    )

                decision = _codex_decide(
                    harness_label='Claude Code (Anthropic Messages simulation)',
                    system_text=sys_text,
                    messages=msgs,
                    tools=tools,
                    model=bridge.codex_model,
                )

                msg_id = f'msg_{uuid.uuid4().hex[:16]}'
                is_tool = decision['action'] == 'tool_call'
                stop_reason = 'tool_use' if is_tool else 'end_turn'

                if is_tool:
                    tool_use_id = f'toolu_{uuid.uuid4().hex[:16]}'
                    content_blocks = [
                        {
                            'type': 'tool_use',
                            'id': tool_use_id,
                            'name': decision['tool_name'],
                            'input': decision['arguments_obj'],
                        }
                    ]
                else:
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
                    return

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
                    self._emit_sse(
                        'content_block_start',
                        {
                            'type': 'content_block_start',
                            'index': 0,
                            'content_block': {
                                'type': 'tool_use',
                                'id': tool_use_id,
                                'name': decision['tool_name'],
                                'input': {},
                            },
                        },
                    )
                    self._emit_sse(
                        'content_block_delta',
                        {
                            'type': 'content_block_delta',
                            'index': 0,
                            'delta': {'type': 'input_json_delta', 'partial_json': decision['arguments_json']},
                        },
                    )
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

            def _handle_openai_chat(self, body):
                model_name = body.get('model') or 'codex-sim'
                sys_text, conv = _normalize_openai_messages(body.get('messages'))
                tools = body.get('tools') or []

                with bridge._lock:
                    bridge.requests_log.append(
                        {'protocol': 'openai-chat', 'model': model_name, 'tool_count': len(tools), 'msg_count': len(conv)}
                    )

                decision = _codex_decide(
                    harness_label='DeepSeek Harness (DSH OpenAI Chat Completions simulation)',
                    system_text=sys_text,
                    messages=conv,
                    tools=tools,
                    model=bridge.codex_model,
                )

                cid = f'chatcmpl-{uuid.uuid4().hex[:16]}'
                created = int(time.time())
                is_tool = decision['action'] == 'tool_call'
                finish_reason = 'tool_calls' if is_tool else 'stop'

                if is_tool:
                    tc_id = f'call_{uuid.uuid4().hex[:14]}'
                    message_obj = {
                        'role': 'assistant',
                        'content': None,
                        'tool_calls': [
                            {
                                'id': tc_id,
                                'type': 'function',
                                'function': {
                                    'name': decision['tool_name'],
                                    'arguments': decision['arguments_json'],
                                },
                            }
                        ],
                    }
                else:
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
                    return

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
                                            {
                                                'index': 0,
                                                'id': tc_id,
                                                'type': 'function',
                                                'function': {
                                                    'name': decision['tool_name'],
                                                    'arguments': decision['arguments_json'],
                                                },
                                            }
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

        self.httpd = ThreadingHTTPServer((host, port), Handler)
        self.httpd.daemon_threads = True
        self.base_url = f'http://{host}:{self.httpd.server_port}'
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.stop()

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
    args = ap.parse_args()
    bridge = DualProtocolBridge(codex_model=args.model, port=args.port)
    url = bridge.start()
    print(f'DualProtocolBridge listening on {url}', flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        bridge.stop()


if __name__ == '__main__':
    main()
