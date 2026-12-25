"""Unit-тесты для ACP-слоя Google Antigravity (без Docker и без запуска внешних бинарников)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Минимальные заглушки для запуска на хосте без контейнерных зависимостей.
if 'fastapi' not in sys.modules:
    fastapi_stub = types.ModuleType('fastapi')

    class HTTPException(Exception):
        def __init__(self, status_code: int, detail: str = ''):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

    fastapi_stub.HTTPException = HTTPException
    sys.modules['fastapi'] = fastapi_stub

from common.identity import current_user_id  # noqa: E402
import common.antigravity as ag  # noqa: E402


class _FakeAdapter:
    def __init__(self, tool_names: list[str] | None = None):
        self.schemas = {name: {'name': name} for name in (tool_names or [])}
        self.active_calls = 0
        self.waiting_for_user = False
        self.fatal_error = None
        self.terminal_result = None
        self.context_window = None
        self.last_usage = None
        self.compaction_count = 0
        self.on_token_usage = None
        self.on_compaction = None


class _FakeProgress:
    def __init__(self):
        self.updates: list[dict] = []
        self.events: list[str] = []
        self.reasoning_calls: list[tuple[str, object]] = []
        self.began = False

    def begin_response(self):
        self.began = True

    def update(self, **kwargs):
        self.updates.append(kwargs)

    def add(self, text, **kwargs):
        self.events.append(text)

    def reasoning_delta(self, delta, key):
        self.reasoning_calls.append((delta, key))


class _FakeStdin:
    def __init__(self):
        self.written: list[dict] = []
        self.closed = False

    def write(self, raw: bytes):
        for line in raw.decode('utf-8').splitlines():
            if line.strip():
                self.written.append(json.loads(line))

    async def drain(self):
        return None

    def close(self):
        self.closed = True


class _FakeLoginProc:
    def __init__(self, returncode: int = 0, stdout: bytes = b'', stderr: bytes = b''):
        self.returncode = None
        self._final_rc = returncode
        self._stdout = stdout
        self._stderr = stderr
        self.stdin = _FakeLoginStdin()

    async def communicate(self):
        self.returncode = self._final_rc
        return self._stdout, self._stderr


class _FakeLoginStdin:
    def __init__(self):
        self.data = b''
        self.eof = False

    def write(self, chunk: bytes):
        self.data += chunk

    async def drain(self):
        return None

    def write_eof(self):
        self.eof = True

    def close(self):
        self.eof = True


class AntigravityAcpHelpersTest(unittest.TestCase):
    def test_sanitize_text_redacts_secrets_and_query_params(self):
        raw = 'Error Bearer secret-token-123 at https://example.com/cb?code=abc&state=xyz ya29.abc_123'
        safe = ag._sanitize_text(raw)
        self.assertNotIn('secret-token-123', safe)
        self.assertNotIn('code=abc', safe)
        self.assertNotIn('ya29.abc_123', safe)
        self.assertIn('[redacted]', safe)
        self.assertIn('https://example.com/cb', safe)

    def test_classify_acp_error_categories(self):
        msg, code, kind, auth_exp, quota = ag._classify_acp_error('AUTH_REQUIRED: please sign in', -32000)
        self.assertEqual((code, kind, auth_exp, quota), (401, 'unauthorized', True, False))
        self.assertIn('Подключения AI', msg)

        _, code, kind, auth_exp, quota = ag._classify_acp_error('prompt is too long: context window exceeded')
        self.assertEqual((code, kind, auth_exp, quota), (413, 'contextWindowExceeded', False, False))

        _, code, kind, auth_exp, quota = ag._classify_acp_error('RESOURCE_EXHAUSTED: 429 rate limit')
        self.assertEqual((code, kind, auth_exp, quota), (429, 'usageLimitExceeded', False, True))

    def test_extract_models_from_session_flat_and_grouped(self):
        session_result = {
            'configOptions': [
                {
                    'id': 'model',
                    'currentValue': 'gemini-4-neon',
                    'options': [
                        {
                            'group': 'Gemini',
                            'options': [
                                {'value': 'gemini-4-neon', 'name': 'Gemini Neon', 'description': 'Fast'},
                                {'value': 'gemini-4-pro', 'name': 'Gemini Pro'},
                            ],
                        },
                    ],
                },
                {
                    'id': 'thought_level',
                    'options': [{'value': 'low'}, {'value': 'high'}],
                },
            ],
            '_meta': {'antigravity': {'tier': {'name': 'Pro'}}},
        }
        models, current, thoughts = ag._extract_models_from_session(session_result, context_window=200000)
        self.assertEqual(current, 'gemini-4-neon')
        self.assertEqual(thoughts, ['low', 'high'])
        self.assertEqual([m['id'] for m in models], ['gemini-4-neon', 'gemini-4-pro'])
        self.assertEqual(models[0]['context_window'], 200000)
        self.assertEqual(ag._extract_tier_name(session_result), 'Pro')

    def test_split_model_and_effort(self):
        valid_models = {'gemini-4-neon', 'gemini-4-pro'}
        valid_efforts = {'low', 'medium', 'high', 'xhigh'}
        self.assertEqual(
            ag._split_model_and_effort('gemini-4-neon-xhigh', valid_models, valid_efforts),
            ('gemini-4-neon', 'xhigh'),
        )
        self.assertEqual(
            ag._split_model_and_effort('gemini-4-pro', valid_models, valid_efforts),
            ('gemini-4-pro', None),
        )

    def test_mcp_config_to_acp_servers(self):
        servers = ag.mcp_config_to_acp_servers({
            'mcp_servers': {
                'ucheba': {
                    'command': '/usr/local/bin/python',
                    'args': ['/app/mcp.py', '/tmp/tools.sock'],
                    'env': {'FOO': 'bar'},
                },
            }
        })
        self.assertEqual(len(servers), 1)
        self.assertEqual(servers[0]['name'], 'ucheba')
        self.assertEqual(servers[0]['env'], [{'name': 'FOO', 'value': 'bar'}])


class AntigravityAcpRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_readonly_agent_denies_all_non_mcp_tools(self):
        client = ag.AcpClient(label='Ameba', allow_shell=False, writable=False)
        client.set_active_adapter(_FakeAdapter(['propose_plan', 'get_task_details']))

        # MCP-инструмент Ucheba разрешён
        self.assertTrue(client._should_allow_permission({'name': 'mcp_ucheba_propose_plan', 'kind': 'other'}))
        self.assertTrue(client._should_allow_permission({'name': 'ucheba__get_task_details', 'kind': 'read'}))

        # Любые не-MCP инструменты (включая read/search/other/execute) запрещены
        for kind in ('read', 'search', 'other', 'execute', 'edit', 'delete', 'move', 'fetch'):
            self.assertFalse(
                client._should_allow_permission({'name': f'builtin_{kind}', 'kind': kind}),
                f'Expected kind={kind} to be denied for readonly agent',
            )

        # Writable агент без shell запрещает только execute
        writable_client = ag.AcpClient(label='Arrodes', allow_shell=False, writable=True)
        self.assertTrue(writable_client._should_allow_permission({'name': 'edit_file', 'kind': 'edit'}))
        self.assertFalse(writable_client._should_allow_permission({'name': 'run_shell', 'kind': 'execute'}))

    async def test_apply_model_and_effort_rejects_unknown_model(self):
        client = ag.AcpClient(label='Test')
        client.request = AsyncMock(return_value={})
        thread = ag.AcpThread(
            client,
            'sess-1',
            model='gemini-4-neon',
            config_options=[
                {
                    'id': 'model',
                    'options': [
                        {'value': 'gemini-4-neon'},
                        {'value': 'gemini-4-pro'},
                    ],
                },
                {
                    'id': 'thought_level',
                    'options': [{'value': 'low'}, {'value': 'high'}],
                },
            ],
        )

        # Неизвестная модель должна вызывать AntigravityError(400), а не молча игнорироваться
        with self.assertRaises(ag.AntigravityError) as ctx:
            await thread.apply_model_and_effort(model='non-existent-model')
        self.assertEqual(ctx.exception.status_code, 400)
        client.request.assert_not_awaited()

        # Валидная модель с суффиксом effort переключает и модель, и thought_level
        await thread.apply_model_and_effort(model='gemini-4-pro-high')
        self.assertEqual(thread.model, 'gemini-4-pro')
        self.assertEqual(thread.current_effort, 'high')
        self.assertEqual(client.request.await_count, 2)

    async def test_incoming_permission_request_sends_reject_for_readonly_non_mcp(self):
        client = ag.AcpClient(label='Monocle', allow_shell=False, writable=False)
        client.set_active_adapter(_FakeAdapter(['save_context']))
        fake_stdin = _FakeStdin()
        client.proc = types.SimpleNamespace(stdin=fake_stdin, returncode=None)

        await client._handle_incoming_request({
            'id': 7,
            'method': 'session/request_permission',
            'params': {
                'toolCall': {'name': 'read_local_file', 'kind': 'read'},
                'options': [
                    {'optionId': 'allow-1', 'kind': 'allow_once'},
                    {'optionId': 'deny-1', 'kind': 'reject_once'},
                ],
            },
        })
        self.assertEqual(len(fake_stdin.written), 1)
        self.assertEqual(fake_stdin.written[0]['id'], 7)
        self.assertEqual(
            fake_stdin.written[0]['result']['outcome'],
            {'outcome': 'selected', 'optionId': 'deny-1'},
        )

    async def test_run_acp_turn_hides_thought_chunks_from_ui_and_returns_text(self):
        client = ag.AcpClient(label='Ameba', allow_shell=False, writable=False)
        thread = ag.AcpThread(client, 'sess-42', model='gemini-4-neon')
        client._sessions['sess-42'] = thread
        progress = _FakeProgress()
        adapter = _FakeAdapter(['propose_plan'])

        async def fake_request(method, params=None, *, timeout=None):
            self.assertEqual(method, 'session/prompt')
            client._handle_notification({
                'method': 'session/update',
                'params': {
                    'sessionId': 'sess-42',
                    'update': {
                        'sessionUpdate': 'agent_thought_chunk',
                        'messageId': 'm1',
                        'content': {'type': 'text', 'text': 'internal hidden chain-of-thought'},
                    },
                },
            })
            client._handle_notification({
                'method': 'session/update',
                'params': {
                    'sessionId': 'sess-42',
                    'update': {
                        'sessionUpdate': 'agent_message_chunk',
                        'messageId': 'm2',
                        'content': {'type': 'text', 'text': 'Итоговый ответ'},
                    },
                },
            })
            return {
                'stopReason': 'end_turn',
                'usage': {'inputTokens': 120, 'outputTokens': 30},
            }

        client.request = fake_request

        @dataclass
        class _TurnOutcome:
            text: str
            completed: bool
            status: str = 'completed'
            error_detail: str | None = None
            usage: dict | None = None
            terminal_result: object = None
            last_usage: dict | None = None
            context_window: int | None = None
            compacted: bool = False
            error_kind: str | None = None

        harness_stub = types.ModuleType('common.codex_harness')
        harness_stub.BUSY_IDLE_TIMEOUT = 600
        harness_stub.TURN_IDLE_TIMEOUT = 300
        harness_stub.TurnOutcome = _TurnOutcome
        harness_stub.record_runtime_context_limit = lambda *a, **kw: None

        progress_stub = types.ModuleType('common.progress')
        progress_stub.timestamp = lambda: '2026-12-25T08:00:00Z'

        with patch.dict(sys.modules, {'common.codex_harness': harness_stub, 'common.progress': progress_stub}):
            outcome = await ag.run_acp_turn(
                thread,
                'Привет',
                label='Ameba',
                progress=progress,
                adapter=adapter,
                client=client,
            )

        self.assertTrue(outcome.completed)
        self.assertEqual(outcome.text, 'Итоговый ответ')
        self.assertEqual(outcome.usage, {'input_tokens': 120, 'output_tokens': 30})
        # Скрытые рассуждения (agent_thought_chunk) не должны уходить в UI через reasoning_delta
        self.assertEqual(progress.reasoning_calls, [])

    async def test_complete_cli_login_keeps_authorized_when_catalog_probe_fails(self):
        token = current_user_id.set(42)
        try:
            proc = _FakeLoginProc(returncode=0)
            ag._pending_cli_logins[(42, 'st-1')] = {'proc': proc, 'created_at': 10**12}
            with (
                patch.object(ag, '_require_agy', return_value=None),
                patch.object(ag, '_cleanup_pending_logins', new=AsyncMock()),
                patch.object(ag, 'cli_version', new=AsyncMock(return_value='1.2.3')),
                patch.object(
                    ag,
                    'acp_probe_catalog',
                    new=AsyncMock(side_effect=ag.AntigravityError('Таймаут опроса каталога', status_code=504)),
                ),
            ):
                res = await ag.complete_cli_login('http://127.0.0.1:9999/cb?code=ok&state=1', state='st-1')

            self.assertTrue(res['ok'])
            self.assertTrue(res['authorized'])
            self.assertFalse(res['catalog_accessible'])
            self.assertEqual(res['models'], [])
            self.assertEqual(res['cli_version'], '1.2.3')
            self.assertIn('Таймаут', res['catalog_error'])
        finally:
            ag._pending_cli_logins.pop((42, 'st-1'), None)
            current_user_id.reset(token)

    async def test_complete_cli_login_raises_if_catalog_probe_reports_auth_expired(self):
        token = current_user_id.set(43)
        try:
            proc = _FakeLoginProc(returncode=0)
            ag._pending_cli_logins[(43, 'st-2')] = {'proc': proc, 'created_at': 10**12}
            with (
                patch.object(ag, '_require_agy', return_value=None),
                patch.object(ag, '_cleanup_pending_logins', new=AsyncMock()),
                patch.object(
                    ag,
                    'acp_probe_catalog',
                    new=AsyncMock(side_effect=ag.AntigravityAuthError('Не авторизовано', status_code=401, auth_expired=True)),
                ),
            ):
                with self.assertRaises(ag.AntigravityAuthError):
                    await ag.complete_cli_login('http://127.0.0.1:9999/cb?code=ok&state=2', state='st-2')
        finally:
            ag._pending_cli_logins.pop((43, 'st-2'), None)
            current_user_id.reset(token)


if __name__ == '__main__':
    unittest.main()
