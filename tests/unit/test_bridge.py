#!/usr/bin/env python3
"""Deterministic unit and HTTP tests for `tests/helpers/sim_codex_bridge.py`."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.helpers.sim_codex_bridge import (  # noqa: E402
    DualProtocolBridge,
    _codex_decide,
    _compact_messages,
    _validate_tool_calls,
)


def _mock_codex_sequence(responses):
    queue = list(responses)

    class FakeProc:
        returncode = 0
        stderr = ''

    def _run(cmd, **kwargs):
        if not queue:
            raise AssertionError('Unexpected extra subprocess.run call')
        out_idx = cmd.index('-o') + 1
        Path(cmd[out_idx]).write_text(json.dumps(queue.pop(0)), encoding='utf-8')
        return FakeProc()

    return _run


class SimCodexBridgeUnitTests(unittest.TestCase):
    def test_compaction_keeps_atomic_groups_and_bounded_large_latest_turn(self):
        # 14 parallel 18KB tool results in the latest turn exceed 240KB in JSON, yet latest turn must stay bounded, never dropped.
        goal = {'role': 'user', 'text': 'INITIAL_GOAL'}
        call_msg = {
            'role': 'assistant',
            'parts': [{'type': 'tool_use', 'id': f'u{i}', 'name': 'Bash', 'input': {'command': f'cmd {i}'}} for i in range(14)],
        }
        result_msg = {
            'role': 'user',
            'parts': [{'type': 'tool_result', 'tool_use_id': f'u{i}', 'is_error': False, 'content': ('X' * 18000)} for i in range(14)],
        }
        out = _compact_messages([goal, call_msg, result_msg], budget=240000, recent_keep=8)
        self.assertEqual(len(out), 3)
        self.assertEqual(out[0]['text'], 'INITIAL_GOAL')
        self.assertEqual(len(out[1]['parts']), 14)
        self.assertEqual(len(out[2]['parts']), 14)
        self.assertLessEqual(len(json.dumps(out, ensure_ascii=False, indent=1)), 240000)

        # Older middle tool_call/tool_result group must never split in OpenAI format
        oai_msgs = [
            {'role': 'user', 'content': 'START'},
            {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {'name': 'b', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'c1', 'content': 'Y' * 25000},
            {'role': 'assistant', 'content': 'ok'},
            {'role': 'user', 'content': 'RECENT_TURN'},
        ]
        comp = _compact_messages(oai_msgs, budget=4500, recent_keep=2)
        roles = [m.get('role') for m in comp]
        self.assertEqual(roles[0], 'user')
        self.assertEqual(roles[-1], 'user')
        # Either the entire (assistant tool_calls + tool result) group is present together, or omitted together.
        has_tc = any(m.get('tool_calls') for m in comp)
        has_tr = any(m.get('role') == 'tool' for m in comp)
        self.assertEqual(has_tc, has_tr)

        # Leading group-0 (assistant tool_use + user tool_result) at index 0 must also never split
        leading_grp_msgs = [
            {'role': 'assistant', 'parts': [{'type': 'tool_use', 'id': 'u0', 'name': 'Bash', 'input': {'command': 'pwd'}}]},
            {'role': 'user', 'parts': [{'type': 'tool_result', 'tool_use_id': 'u0', 'content': 'A' * 3000}]},
            {'role': 'user', 'text': 'MIDDLE ' + ('B' * 3000)},
            {'role': 'user', 'text': 'LATEST_SMALL'},
        ]
        comp_lead = _compact_messages(leading_grp_msgs, budget=1200, recent_keep=1)
        has_u0_call = any(
            isinstance(m.get('parts'), list) and any(p.get('type') == 'tool_use' and p.get('id') == 'u0' for p in m['parts'])
            for m in comp_lead
        )
        has_u0_res = any(
            isinstance(m.get('parts'), list) and any(p.get('type') == 'tool_result' and p.get('tool_use_id') == 'u0' for p in m['parts'])
            for m in comp_lead
        )
        self.assertEqual(has_u0_call, has_u0_res)
        self.assertLessEqual(len(json.dumps(comp_lead, ensure_ascii=False, indent=1)), 1200)

        # Oversized 250KB tool_use input / OpenAI arguments must fit strictly under 240KB budget
        huge_msgs = [
            {'role': 'user', 'text': 'GO'},
            {'role': 'assistant', 'parts': [{'type': 'tool_use', 'id': 'w1', 'name': 'Write', 'input': {'file_path': 'x.md', 'content': 'Z' * 250000}}]},
            {'role': 'user', 'parts': [{'type': 'tool_result', 'tool_use_id': 'w1', 'content': 'ok'}]},
        ]
        comp_huge = _compact_messages(huge_msgs, budget=240000, recent_keep=8)
        self.assertEqual(len(comp_huge), 3)
        self.assertLessEqual(len(json.dumps(comp_huge, ensure_ascii=False, indent=1)), 240000)

        huge_oai = [
            {'role': 'user', 'content': 'GO'},
            {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {'name': 'Write', 'arguments': json.dumps({'content': 'W' * 250000})}}]},
            {'role': 'tool', 'tool_call_id': 'c1', 'content': 'ok'},
        ]
        comp_huge_oai = _compact_messages(huge_oai, budget=240000, recent_keep=8)
        self.assertEqual(len(comp_huge_oai), 3)
        self.assertLessEqual(len(json.dumps(comp_huge_oai, ensure_ascii=False, indent=1)), 240000)

    def test_validate_tool_calls_checks_schema_types_enum_and_additional_properties(self):
        specs = [
            {
                'name': 'Bash',
                'description': 'run shell',
                'parameters': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': ['command'],
                    'properties': {
                        'command': {'type': 'string'},
                        'timeout': {'type': 'integer'},
                        'mode': {'type': 'string', 'enum': ['fast', 'safe']},
                    },
                },
            }
        ]
        # Bool must NOT satisfy integer schema type
        calls, errs = _validate_tool_calls(
            [{'tool_name': 'Bash', 'arguments_json': json.dumps({'command': 'ls', 'timeout': True, 'mode': 'bad', 'extra': 1})}],
            specs,
        )
        self.assertEqual(calls, [])
        joined = ' | '.join(errs)
        self.assertIn('unexpected_properties(Bash)', joined)
        self.assertIn('invalid_type(Bash.timeout: expected integer)', joined)
        self.assertIn('invalid_enum(Bash.mode)', joined)

        # Bool-safe enum check & additionalProperties=False without explicit properties
        strict_specs = [
            {
                'name': 'Ping',
                'description': 'ping',
                'parameters': {
                    'type': 'object',
                    'additionalProperties': False,
                },
            },
            {
                'name': 'EnumNum',
                'description': 'num enum',
                'parameters': {
                    'type': 'object',
                    'properties': {'flag': {'type': 'integer', 'enum': [1]}},
                },
            },
        ]
        c_no_props, err_no_props = _validate_tool_calls(
            [{'tool_name': 'Ping', 'arguments_json': json.dumps({'unexpected': 1})}],
            strict_specs,
        )
        self.assertEqual(c_no_props, [])
        self.assertIn('unexpected_properties(Ping)', ' | '.join(err_no_props))

        c_bool_enum, err_bool_enum = _validate_tool_calls(
            [{'tool_name': 'EnumNum', 'arguments_json': json.dumps({'flag': True})}],
            strict_specs,
        )
        self.assertEqual(c_bool_enum, [])
        self.assertIn('invalid_enum(EnumNum.flag)', ' | '.join(err_bool_enum))

    def test_mixed_batch_and_empty_tools_trigger_repair_never_silent_drop(self):
        tools = [{'name': 'Bash', 'description': 'run', 'input_schema': {'type': 'object', 'required': ['command']}}]
        # Mixed batch: 1 valid + 1 invalid -> must trigger repair retry, NOT forward partial subset
        mixed_then_fixed = [
            {
                'action': 'tool_call',
                'text': 'Trying batch',
                'tool_calls': [
                    {'tool_name': 'Bash', 'arguments_json': '{"command": "echo ok"}'},
                    {'tool_name': 'Bash', 'arguments_json': '{}'},
                ],
            },
            {
                'action': 'tool_call',
                'text': '',
                'tool_calls': [{'tool_name': 'Bash', 'arguments_json': '{"command": "echo repaired"}'}],
            },
        ]
        with patch('tests.helpers.sim_codex_bridge.subprocess.run', side_effect=_mock_codex_sequence(mixed_then_fixed)):
            res = _codex_decide(harness_label='cc', system_text='sys', messages=[{'role': 'user', 'text': 'hi'}], tools=tools)
        self.assertEqual(res['action'], 'tool_call')
        self.assertEqual(len(res['tool_calls']), 1)
        self.assertEqual(res['tool_calls'][0]['arguments_obj']['command'], 'echo repaired')
        self.assertGreaterEqual(res['dropped_invalid_calls'], 1)

        # Empty tools + action=tool_call twice -> raises RuntimeError (never silently downgrades to final_answer)
        empty_tools_bad = [
            {'action': 'tool_call', 'text': 'Working...', 'tool_calls': [{'tool_name': 'Bash', 'arguments_json': '{"command": "ls"}'}]},
            {'action': 'tool_call', 'text': 'Still trying...', 'tool_calls': [{'tool_name': 'Bash', 'arguments_json': '{"command": "ls"}'}]},
        ]
        with patch('tests.helpers.sim_codex_bridge.subprocess.run', side_effect=_mock_codex_sequence(empty_tools_bad)):
            with self.assertRaises(RuntimeError):
                _codex_decide(harness_label='cc', system_text='sys', messages=[{'role': 'user', 'text': 'hi'}], tools=[])

    def test_shared_deadline_prevents_unbounded_repair_retry(self):
        tools = [{'name': 'Bash', 'description': 'run', 'input_schema': {'type': 'object', 'required': ['command']}}]
        invalid_once = [{'action': 'tool_call', 'text': '', 'tool_calls': [{'tool_name': 'Bash', 'arguments_json': '{}'}]}]
        ticks = iter([100.0, 100.1, 200.5])  # deadline=110 -> remaining <= 0 before repair retry
        with patch('tests.helpers.sim_codex_bridge.time.monotonic', side_effect=lambda: next(ticks)):
            with patch('tests.helpers.sim_codex_bridge.subprocess.run', side_effect=_mock_codex_sequence(invalid_once)):
                with self.assertRaises(TimeoutError):
                    _codex_decide(harness_label='cc', system_text='sys', messages=[{'role': 'user', 'text': 'hi'}], tools=tools, timeout=10)

    def test_http_single_call_enforcement_and_error_logging(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / 'bridge.jsonl'
            with DualProtocolBridge(codex_model='gpt-sim', log_path=log_path) as bridge:
                # 1. Anthropic disable_parallel_tool_use=True rejects 2 calls and repairs to 1 call (SSE)
                anth_seq = [
                    {
                        'action': 'tool_call',
                        'text': '',
                        'tool_calls': [
                            {'tool_name': 'Bash', 'arguments_json': '{"command": "echo 1"}'},
                            {'tool_name': 'Bash', 'arguments_json': '{"command": "echo 2"}'},
                        ],
                    },
                    {
                        'action': 'tool_call',
                        'text': '',
                        'tool_calls': [{'tool_name': 'Bash', 'arguments_json': '{"command": "echo only1"}'}],
                    },
                ]
                with patch('tests.helpers.sim_codex_bridge.subprocess.run', side_effect=_mock_codex_sequence(anth_seq)):
                    req = Request(
                        f'{bridge.base_url}/v1/messages',
                        data=json.dumps(
                            {
                                'model': 'claude-test',
                                'stream': True,
                                'tools': [{'name': 'Bash', 'description': 'bash', 'input_schema': {'type': 'object', 'required': ['command']}}],
                                'tool_choice': {'type': 'auto', 'disable_parallel_tool_use': True},
                                'messages': [{'role': 'user', 'content': 'run once'}],
                            }
                        ).encode('utf-8'),
                        headers={'Content-Type': 'application/json'},
                        method='POST',
                    )
                    with urlopen(req, timeout=10) as resp:
                        sse = resp.read().decode('utf-8')
                    self.assertIn('echo only1', sse)
                    self.assertIn('event: message_stop', sse)

                # 2. OpenAI parallel_tool_calls=False failing persistently returns HTTP 500 and logs action=error
                oai_seq = [
                    {
                        'action': 'tool_call',
                        'text': '',
                        'tool_calls': [
                            {'tool_name': 'Bash', 'arguments_json': '{"command": "a"}'},
                            {'tool_name': 'Bash', 'arguments_json': '{"command": "b"}'},
                        ],
                    },
                    {
                        'action': 'tool_call',
                        'text': '',
                        'tool_calls': [
                            {'tool_name': 'Bash', 'arguments_json': '{"command": "a"}'},
                            {'tool_name': 'Bash', 'arguments_json': '{"command": "b"}'},
                        ],
                    },
                ]
                with patch('tests.helpers.sim_codex_bridge.subprocess.run', side_effect=_mock_codex_sequence(oai_seq)):
                    req2 = Request(
                        f'{bridge.base_url}/v1/chat/completions',
                        data=json.dumps(
                            {
                                'model': 'dsh-test',
                                'stream': False,
                                'parallel_tool_calls': False,
                                'tools': [{'type': 'function', 'function': {'name': 'Bash', 'parameters': {'type': 'object', 'required': ['command']}}}],
                                'messages': [{'role': 'user', 'content': 'run'}],
                            }
                        ).encode('utf-8'),
                        headers={'Content-Type': 'application/json'},
                        method='POST',
                    )
                    with self.assertRaises(HTTPError) as http_err:
                        urlopen(req2, timeout=10)
                    self.assertEqual(http_err.exception.code, 500)
                    err_body = json.loads(http_err.exception.read().decode('utf-8'))
                    self.assertIn('parallel_tool_calls_disabled', err_body['error']['message'])

            log_rows = [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines() if line.strip()]
            self.assertEqual(len(log_rows), 2)
            self.assertEqual(log_rows[0]['action'], 'tool_call')
            self.assertIn('parallel_tool_calls_disabled', log_rows[0]['dropped_reasons'])
            self.assertEqual(log_rows[1]['action'], 'error')
            self.assertIn('parallel_tool_calls_disabled', log_rows[1]['error'])

    def test_final_answer_with_tool_calls_triggers_repair_and_rejects_persistent(self):
        tools = [{'name': 'Bash', 'description': 'run', 'input_schema': {'type': 'object', 'required': ['command']}}]
        bad_then_repaired = [
            {
                'action': 'final_answer',
                'text': 'premature',
                'tool_calls': [{'tool_name': 'Bash', 'arguments_json': '{"command": "ls"}'}],
            },
            {'action': 'final_answer', 'text': 'clean final', 'tool_calls': []},
        ]
        with patch('tests.helpers.sim_codex_bridge.subprocess.run', side_effect=_mock_codex_sequence(bad_then_repaired)):
            res = _codex_decide(harness_label='cc', system_text='sys', messages=[{'role': 'user', 'text': 'hi'}], tools=tools)
        self.assertEqual(res['action'], 'final_answer')
        self.assertEqual(res['text'], 'clean final')
        self.assertEqual(res['tool_calls'], [])
        self.assertGreaterEqual(res['dropped_invalid_calls'], 1)
        self.assertIn('unexpected_tool_calls_for_final_answer', res['dropped_reasons'])

        bad_twice = [
            {
                'action': 'final_answer',
                'text': 'premature 1',
                'tool_calls': [{'tool_name': 'Bash', 'arguments_json': '{"command": "ls"}'}],
            },
            {
                'action': 'final_answer',
                'text': 'premature 2',
                'tool_calls': [{'tool_name': 'Bash', 'arguments_json': '{"command": "pwd"}'}],
            },
        ]
        with patch('tests.helpers.sim_codex_bridge.subprocess.run', side_effect=_mock_codex_sequence(bad_twice)):
            with self.assertRaises(RuntimeError):
                _codex_decide(harness_label='cc', system_text='sys', messages=[{'role': 'user', 'text': 'hi'}], tools=tools)

    def test_send_json_serialization_failure_returns_clean_500(self):
        with DualProtocolBridge(codex_model='gpt-sim') as bridge:
            bad_decision = {
                'action': 'final_answer',
                'text': object(),
                'tool_calls': [],
                'dropped_invalid_calls': 0,
                'dropped_reasons': [],
            }
            with patch('tests.helpers.sim_codex_bridge._codex_decide', return_value=bad_decision):
                req = Request(
                    f'{bridge.base_url}/v1/chat/completions',
                    data=json.dumps({'model': 'm', 'stream': False, 'messages': [{'role': 'user', 'content': 'hi'}]}).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='POST',
                )
                with self.assertRaises(HTTPError) as http_err:
                    urlopen(req, timeout=10)
                self.assertEqual(http_err.exception.code, 500)
                body = json.loads(http_err.exception.read().decode('utf-8'))
                self.assertEqual(body['error']['type'], 'server_error')
                self.assertEqual(bridge.requests_log[-1]['action'], 'error')
                self.assertIn('TypeError', bridge.requests_log[-1]['error'])


if __name__ == '__main__':
    unittest.main()
