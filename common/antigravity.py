"""Официальный клиент Google Antigravity CLI / Agent Client Protocol (agy acp)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import tempfile
import time
from typing import Any

from common.identity import user_id

WORKER_BIN = '/usr/local/bin/codex-worker'
AGY_BIN = '/usr/local/bin/agy'
ACP_PROTOCOL_VERSION = 1

_LOGIN_TTL_SECONDS = 900
_LOGIN_URL_TIMEOUT = 20
_LOGIN_COMPLETE_TIMEOUT = 45
_CLI_CHECK_TIMEOUT = 10
_ACP_RPC_TIMEOUT = 45
_ACP_CLOSE_TIMEOUT = 5
_CATALOG_CACHE_TTL = 120.0

_OAUTH_URL_RE = re.compile(r'https://accounts\.google\.com/o/oauth2/(?:v2/)?auth\S+')
_SECRET_MSG_RE = re.compile(
    r'(Bearer\s+[A-Za-z0-9._~+/=-]+|Authorization:\s*[^\s,;]+|ya29\.[0-9A-Za-z_-]+|AIza[0-9A-Za-z_-]{16,}|sk-[A-Za-z0-9_-]{16,}|[?&](?:code|state|token|refresh_token)=[^&\s]+)',
    re.I,
)
_CTX_ERROR_MARKERS = (
    'context_length_exceeded',
    'context length',
    'context window',
    'maximum context',
    'too many tokens',
    'prompt is too long',
    'input exceeds',
    'token limit',
)
_AUTH_ERROR_MARKERS = (
    'auth_required',
    'authentication required',
    'not authenticated',
    'unauthenticated',
    'not logged in',
    'sign in',
    'login required',
    'invalid_grant',
    'unauthorized',
)
_QUOTA_ERROR_MARKERS = (
    'resource_exhausted',
    'quota',
    'rate limit',
    '429',
    'too many requests',
    'usage limit',
)

_EFFORT_SUFFIXES = ('-xhigh', '-high', '-medium', '-low')

_pending_cli_logins: dict[tuple[int, str], dict[str, Any]] = {}
_catalog_cache: dict[int, tuple[float, dict[str, Any]]] = {}
_log = logging.getLogger('uvicorn.error')


class AntigravityError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_kind: str | None = None,
        auth_expired: bool = False,
        quota_exceeded: bool = False,
    ):
        super().__init__(message)
        self.user_message = message
        self.status_code = status_code
        self.error_kind = error_kind
        self.auth_expired = auth_expired
        self.quota_exceeded = quota_exceeded


class AntigravityAuthError(AntigravityError):
    pass


def _sanitize_text(raw: str, *, limit: int = 220) -> str:
    text = ' '.join((raw or '').split())
    if not text:
        return ''
    text = _SECRET_MSG_RE.sub('[redacted]', text)
    text = re.sub(r'(https?://[^\s?]+)\?[^\s]*', r'\1', text)
    return text[:limit]


def _classify_acp_error(raw_message: str, code: int | None = None) -> tuple[str, int, str | None, bool, bool]:
    safe = _sanitize_text(raw_message)
    lower = safe.lower()
    if code in (-32000, 401) and any(m in lower for m in _AUTH_ERROR_MARKERS):
        return (
            'Требуется вход в Google Antigravity в разделе «Подключения AI».',
            401,
            'unauthorized',
            True,
            False,
        )
    if any(m in lower for m in _AUTH_ERROR_MARKERS):
        return (
            'Сессия Google Antigravity не авторизована или истекла. Выполните вход в разделе «Подключения AI».',
            401,
            'unauthorized',
            True,
            False,
        )
    if any(m in lower for m in _CTX_ERROR_MARKERS):
        return (
            'Превышен лимит контекста модели.',
            413,
            'contextWindowExceeded',
            False,
            False,
        )
    if any(m in lower for m in _QUOTA_ERROR_MARKERS):
        suffix = f': {safe}' if safe else ''
        return (
            f'Превышен лимит запросов или квота Google Antigravity{suffix}',
            429,
            'usageLimitExceeded',
            False,
            True,
        )
    if safe:
        return safe, 502, None, False, False
    return 'Google Antigravity ACP вернул ошибку.', 502, None, False, False


def _ensure_user_dirs() -> Path:
    from common.codex_harness import prepare_codex_user, user_home

    prepare_codex_user()
    home = user_home()
    uid = 10000 + user_id()
    for rel in ('.config', '.local', '.local/share', '.cache', '.gemini'):
        folder = home / rel
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chown(folder, uid, uid)
            folder.chmod(0o700)
        except PermissionError:
            pass
    return home


def _agy_binary_path() -> str | None:
    if os.path.isfile(AGY_BIN) and os.access(AGY_BIN, os.X_OK):
        return AGY_BIN
    found = shutil.which('agy')
    return found if found and os.access(found, os.X_OK) else None


def _worker_supports_agy() -> bool:
    if not (os.path.isfile(WORKER_BIN) and os.access(WORKER_BIN, os.X_OK)):
        return False
    try:
        content = Path(WORKER_BIN).read_text(encoding='utf-8', errors='ignore')
    except OSError:
        return False
    return '/usr/local/bin/agy' in content


def agy_available() -> bool:
    return bool(_agy_binary_path()) and _worker_supports_agy()


def _require_agy() -> None:
    if not agy_available():
        raise AntigravityError(
            'Официальный CLI agy не установлен в контейнере агента. Пересоберите образы сервисов агентов.',
            status_code=503,
        )


def _worker_cmd(*args: str) -> list[str]:
    _require_agy()
    return [WORKER_BIN, str(user_id()), 'antigravity', *args]


def _worker_login_cmd() -> list[str]:
    """Внешний OAuth-вход agy-manager (classic token slots) от имени пользователя."""
    _require_agy()
    return [WORKER_BIN, str(user_id()), 'antigravity-login']


async def _kill_process(proc: asyncio.subprocess.Process | None) -> None:
    if proc is None or proc.returncode is not None:
        return
    try:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
            return
        except TimeoutError:
            pass
        proc.kill()
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:
        pass


async def _cleanup_pending_logins(owner: int | None = None, *, kill_all_for_owner: bool = False) -> None:
    now = time.monotonic()
    expired_keys = [
        k for k, v in _pending_cli_logins.items()
        if (now - v['created_at'] > _LOGIN_TTL_SECONDS)
        or (v['proc'].returncode is not None)
        or (kill_all_for_owner and owner is not None and k[0] == owner)
    ]
    for key in expired_keys:
        item = _pending_cli_logins.pop(key, None)
        if item:
            await _kill_process(item.get('proc'))


def clear_catalog_cache(owner: int | None = None) -> None:
    if owner is None:
        _catalog_cache.clear()
    else:
        _catalog_cache.pop(owner, None)
    try:
        from common.codex_harness import clear_model_capability_cache
        clear_model_capability_cache(owner)
    except Exception:
        pass


async def cli_version() -> str:
    if not agy_available():
        return ''
    home = _ensure_user_dirs()
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *_worker_cmd('--version'),
            cwd=str(home),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=_CLI_CHECK_TIMEOUT)
        if proc.returncode == 0:
            return (out.decode(errors='replace').strip().splitlines() or [''])[0][:64]
    except Exception:
        await _kill_process(proc)
    return ''


async def cli_auth_status() -> dict[str, Any]:
    if not agy_available():
        return {
            'cli_available': False,
            'cli_version': '',
            'authorized': False,
        }
    home = _ensure_user_dirs()
    ver = await cli_version()
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *_worker_cmd('login', '--status'),
            cwd=str(home),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=_CLI_CHECK_TIMEOUT)
        return {
            'cli_available': True,
            'cli_version': ver,
            'authorized': proc.returncode == 0,
        }
    except TimeoutError:
        await _kill_process(proc)
        raise AntigravityError('Превышено время проверки статуса авторизации agy CLI.', status_code=502) from None
    except OSError as exc:
        await _kill_process(proc)
        raise AntigravityError(f'Не удалось запустить agy CLI ({type(exc).__name__}).', status_code=502) from None


async def start_cli_login() -> dict[str, Any]:
    _require_agy()
    owner = user_id()
    await _cleanup_pending_logins(owner, kill_all_for_owner=True)
    home = _ensure_user_dirs()
    proc = await asyncio.create_subprocess_exec(
        *_worker_login_cmd(),
        cwd=str(home),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    buf = ''
    auth_url = ''
    try:
        async with asyncio.timeout(_LOGIN_URL_TIMEOUT):
            while True:
                if proc.stdout is None:
                    break
                chunk = await proc.stdout.read(4096)
                if not chunk:
                    break
                buf += chunk.decode(errors='replace')
                match = _OAUTH_URL_RE.search(buf)
                if match:
                    auth_url = match.group(0).rstrip('.,;)')
                    if 'Enter' in buf or 'callback' in buf or 'code' in buf.lower():
                        break
                    # Даём CLI дописать приглашение ввода, но не блокируемся бесконечно.
                    try:
                        extra = await asyncio.wait_for(proc.stdout.read(1024), timeout=0.5)
                        if extra:
                            buf += extra.decode(errors='replace')
                    except TimeoutError:
                        pass
                    break
    except TimeoutError:
        await _kill_process(proc)
        raise AntigravityError(
            'Помощник входа agy-manager не выдал ссылку авторизации Google за 20 секунд.',
            status_code=502,
        ) from None

    if not auth_url or proc.returncode is not None:
        await _kill_process(proc)
        detail = ''
        if proc.stderr is not None:
            try:
                raw = await asyncio.wait_for(proc.stderr.read(), timeout=1.0)
                detail = _sanitize_text(raw.decode(errors='replace'))
            except Exception:
                detail = ''
        raise AntigravityError(
            detail or 'Не удалось получить ссылку авторизации Google от agy-manager.',
            status_code=502,
        )

    login_id = secrets.token_urlsafe(18)
    _pending_cli_logins[(owner, login_id)] = {
        'proc': proc,
        'created_at': time.monotonic(),
    }
    return {
        'auth_url': auth_url,
        'state': login_id,
        'expires_in': _LOGIN_TTL_SECONDS,
    }


async def complete_cli_login(callback_input: str, state: str | None = None) -> dict[str, Any]:
    _require_agy()
    owner = user_id()
    await _cleanup_pending_logins()
    raw = (callback_input or '').strip()
    if not raw or '\n' in raw or '\r' in raw:
        raise AntigravityError(
            'Вставьте одной строкой полный URL перенаправления из браузера или код авторизации Google.',
            status_code=422,
        )

    key = (owner, state) if state and (owner, state) in _pending_cli_logins else None
    if key is None:
        owned = [
            (v['created_at'], k)
            for k, v in _pending_cli_logins.items()
            if k[0] == owner and v['proc'].returncode is None
        ]
        if owned:
            key = max(owned, key=lambda item: item[0])[1]

    if key is None:
        raise AntigravityAuthError(
            'Сессия входа устарела или не найдена. Нажмите «Войти через Google» заново.',
            status_code=400,
            auth_expired=True,
        )

    entry = _pending_cli_logins.pop(key)
    proc: asyncio.subprocess.Process = entry['proc']
    if proc.returncode is not None or proc.stdin is None:
        await _kill_process(proc)
        raise AntigravityAuthError(
            'Процесс входа Google завершился до ввода кода. Начните вход заново.',
            status_code=400,
            auth_expired=True,
        )

    try:
        proc.stdin.write((raw + '\n').encode('utf-8'))
        await proc.stdin.drain()
        try:
            proc.stdin.write_eof()
        except Exception:
            proc.stdin.close()
        stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=_LOGIN_COMPLETE_TIMEOUT)
    except TimeoutError:
        await _kill_process(proc)
        raise AntigravityError(
            'agy-manager не завершил обмен кода авторизации за 45 секунд. Попробуйте войти заново.',
            status_code=504,
        ) from None
    except Exception as exc:
        await _kill_process(proc)
        raise AntigravityError(
            f'Ошибка завершения входа через agy-manager ({type(exc).__name__}).',
            status_code=502,
        ) from None

    if proc.returncode != 0:
        err_text = _sanitize_text(
            (stderr_bytes or b'').decode(errors='replace') or (stdout_bytes or b'').decode(errors='replace')
        )
        _log.warning('agy-manager login failed for owner=%s (rc=%s)', owner, proc.returncode)
        if 'agy-manager не найден' in err_text or 'файловым хранилищем' in err_text:
            raise AntigravityError(err_text, status_code=503)
        if 'Не удалось распознать URL' in err_text:
            raise AntigravityError(
                'Не удалось распознать URL перенаправления или код авторизации.',
                status_code=422,
            )
        msg = 'Google отклонил код авторизации или вход не был завершён. Попробуйте начать вход заново.'
        if err_text and 'invalid_grant' in err_text.lower():
            msg = 'Код авторизации устарел или уже использован. Начните вход заново.'
        raise AntigravityAuthError(msg, status_code=400, auth_expired=True)

    clear_catalog_cache(owner)
    try:
        catalog = await acp_probe_catalog(force_refresh=True)
        return {
            'ok': True,
            'authorized': True,
            'catalog_accessible': bool(catalog.get('models')),
            **catalog,
        }
    except AntigravityError as exc:
        if exc.auth_expired:
            raise
        _log.warning('agy ACP catalog probe after login failed for owner=%s (%s)', owner, exc.status_code or '-')
        return {
            'ok': True,
            'authorized': True,
            'catalog_accessible': False,
            'models': [],
            'default_model': '',
            'subscription_tier': '',
            'cli_available': True,
            'cli_version': await cli_version(),
            'catalog_error': exc.user_message,
            'checked_at': datetime.now(timezone.utc).isoformat(),
        }


async def cli_logout() -> dict[str, Any]:
    owner = user_id()
    await _cleanup_pending_logins(owner, kill_all_for_owner=True)
    clear_catalog_cache(owner)
    if not agy_available():
        return {'ok': True}
    home = _ensure_user_dirs()
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *_worker_cmd('logout'),
            cwd=str(home),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=15)
    except Exception:
        await _kill_process(proc)
    return {'ok': True}


def _extract_models_from_session(result: dict[str, Any], *, context_window: int | None = None) -> tuple[list[dict[str, Any]], str, list[str]]:
    config_options = result.get('configOptions') if isinstance(result.get('configOptions'), list) else []
    models_block = result.get('models') if isinstance(result.get('models'), dict) else {}
    available_models = models_block.get('availableModels') if isinstance(models_block.get('availableModels'), list) else []

    model_opt = next(
        (opt for opt in config_options if isinstance(opt, dict) and (opt.get('id') == 'model' or opt.get('category') == 'model')),
        None,
    )
    thought_opt = next(
        (opt for opt in config_options if isinstance(opt, dict) and (opt.get('id') == 'thought_level' or opt.get('category') == 'thought_level')),
        None,
    )
    thought_levels = [
        str(item.get('value')).strip()
        for item in (thought_opt.get('options') if isinstance(thought_opt, dict) and isinstance(thought_opt.get('options'), list) else [])
        if isinstance(item, dict) and item.get('value')
    ]

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    current_model = ''

    if isinstance(model_opt, dict) and isinstance(model_opt.get('options'), list) and model_opt['options']:
        current_model = str(model_opt.get('currentValue') or '').strip()
        for opt in model_opt['options']:
            if not isinstance(opt, dict):
                continue
            # Поддержка как плоского списка опций, так и группированного формата ACP.
            nested = opt.get('options') if isinstance(opt.get('options'), list) else [opt]
            for item in nested:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get('value') or '').strip()
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                entry: dict[str, Any] = {
                    'id': mid,
                    'name': str(item.get('name') or mid).strip(),
                    'available': True,
                }
                if item.get('description'):
                    entry['description'] = str(item['description']).strip()
                if context_window and mid == current_model:
                    entry['context_window'] = context_window
                if thought_levels:
                    entry['thought_levels'] = list(thought_levels)
                entries.append(entry)
    elif available_models:
        current_model = str(models_block.get('currentModelId') or '').strip()
        for item in available_models:
            if not isinstance(item, dict):
                continue
            mid = str(item.get('modelId') or item.get('id') or '').strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            entry = {
                'id': mid,
                'name': str(item.get('name') or mid).strip(),
                'available': True,
            }
            if context_window and mid == current_model:
                entry['context_window'] = context_window
            entries.append(entry)

    return entries, current_model, thought_levels


def _extract_tier_name(result: dict[str, Any]) -> str:
    meta = result.get('_meta') if isinstance(result.get('_meta'), dict) else {}
    ag = meta.get('antigravity') if isinstance(meta.get('antigravity'), dict) else {}
    tier = ag.get('tier')
    if isinstance(tier, dict):
        return str(tier.get('name') or tier.get('id') or '').strip()
    if isinstance(tier, str):
        return tier.strip()
    return ''


def _split_model_and_effort(model_id: str, valid_models: set[str], valid_efforts: set[str]) -> tuple[str, str | None]:
    clean = (model_id or '').strip()
    if not clean:
        return '', None
    if clean in valid_models:
        return clean, None
    for suffix in _EFFORT_SUFFIXES:
        if clean.endswith(suffix):
            base = clean[:-len(suffix)]
            eff = suffix[1:]
            if base in valid_models:
                return base, (eff if eff in valid_efforts else None)
    return clean, None


def _prompt_input_to_text(prompt_input: Any) -> str:
    if isinstance(prompt_input, str):
        return prompt_input
    content = getattr(prompt_input, 'content', None)
    tool_name = getattr(prompt_input, 'tool_name', None)
    if isinstance(content, str):
        if isinstance(tool_name, str) and tool_name.strip():
            return f'[{tool_name.strip()}]\n{content}'
        return content
    if isinstance(prompt_input, dict):
        return json.dumps(prompt_input, ensure_ascii=False, default=str)
    return str(prompt_input or '')


class AcpThread:
    """Обёртка ACP-сессии с тем же минимальным интерфейсом, что и thread Codex."""

    def __init__(
        self,
        client: 'AcpClient',
        session_id: str,
        *,
        model: str = '',
        config_options: list[dict[str, Any]] | None = None,
        available_models: list[dict[str, Any]] | None = None,
        tier: str = '',
        context_window: int | None = None,
    ):
        self.client = client
        self.id = session_id
        self.session_id = session_id
        self.model = model
        self.config_options = list(config_options or [])
        self.available_models = list(available_models or [])
        self.tier = tier
        self.context_window = context_window
        self.current_effort: str = ''
        self._update_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    def _option_values(self, config_id: str) -> set[str]:
        opt = next(
            (o for o in self.config_options if isinstance(o, dict) and (o.get('id') == config_id or o.get('category') == config_id)),
            None,
        )
        if not isinstance(opt, dict):
            return set()
        vals: set[str] = set()
        for item in opt.get('options') or ():
            if not isinstance(item, dict):
                continue
            nested = item.get('options') if isinstance(item.get('options'), list) else [item]
            for sub in nested:
                if isinstance(sub, dict) and sub.get('value'):
                    vals.add(str(sub['value']).strip())
        return vals

    async def apply_model_and_effort(self, model: str | None = None, effort: str | None = None) -> None:
        valid_models = self._option_values('model')
        valid_efforts = self._option_values('thought_level')
        target_model = (model or '').strip()
        target_effort = (effort or '').strip().lower()

        if target_model:
            base_model, inferred_effort = _split_model_and_effort(target_model, valid_models, valid_efforts)
            if inferred_effort and not target_effort:
                target_effort = inferred_effort
            available_ids = {
                str(m.get('modelId') or m.get('id') or '').strip()
                for m in self.available_models
                if isinstance(m, dict) and str(m.get('modelId') or m.get('id') or '').strip()
            }
            if base_model and (base_model in valid_models or (not valid_models and not available_ids)):
                if base_model != self.model:
                    res = await self.client.request(
                        'session/set_config_option',
                        {'sessionId': self.session_id, 'configId': 'model', 'value': base_model},
                    )
                    if isinstance(res, dict) and isinstance(res.get('configOptions'), list):
                        self.config_options = res['configOptions']
                        valid_efforts = self._option_values('thought_level')
                    self.model = base_model
            elif target_model in available_ids or base_model in available_ids:
                chosen_id = target_model if target_model in available_ids else base_model
                if chosen_id != self.model:
                    await self.client.request(
                        'session/set_model',
                        {'sessionId': self.session_id, 'modelId': chosen_id},
                    )
                    self.model = chosen_id
            else:
                raise AntigravityError(
                    f'Модель «{target_model}» недоступна в текущей сессии agy ACP.',
                    status_code=400,
                )

        if target_effort and target_effort in valid_efforts and target_effort != self.current_effort:
            res = await self.client.request(
                'session/set_config_option',
                {'sessionId': self.session_id, 'configId': 'thought_level', 'value': target_effort},
            )
            if isinstance(res, dict) and isinstance(res.get('configOptions'), list):
                self.config_options = res['configOptions']
            self.current_effort = target_effort

    async def cancel(self) -> None:
        await self.client.notify('session/cancel', {'sessionId': self.session_id})

    async def close_session(self) -> None:
        try:
            await self.client.request('session/close', {'sessionId': self.session_id}, timeout=5)
        except Exception:
            pass

    async def run(self, prompt_text: str) -> str:
        """Простой одиночный запрос (используется проверкой подключения Arrodes)."""
        chunks: list[str] = []
        prompt_task = asyncio.create_task(
            self.client.request(
                'session/prompt',
                {
                    'sessionId': self.session_id,
                    'prompt': [{'type': 'text', 'text': _prompt_input_to_text(prompt_text)}],
                },
                timeout=90,
            )
        )
        try:
            while not prompt_task.done():
                try:
                    upd = await asyncio.wait_for(self._update_queue.get(), timeout=0.25)
                except TimeoutError:
                    continue
                if upd.get('sessionUpdate') == 'agent_message_chunk':
                    content = upd.get('content')
                    if isinstance(content, dict) and content.get('type') == 'text' and isinstance(content.get('text'), str):
                        chunks.append(content['text'])
            await prompt_task
            while not self._update_queue.empty():
                upd = self._update_queue.get_nowait()
                if upd.get('sessionUpdate') == 'agent_message_chunk':
                    content = upd.get('content')
                    if isinstance(content, dict) and content.get('type') == 'text' and isinstance(content.get('text'), str):
                        chunks.append(content['text'])
            return ''.join(chunks).strip()
        except Exception:
            if not prompt_task.done():
                await self.cancel()
                prompt_task.cancel()
                await asyncio.gather(prompt_task, return_exceptions=True)
            raise


class AcpClient:
    """Асинхронный JSON-RPC 2.0 клиент поверх официального `agy acp --stdio`."""

    def __init__(
        self,
        *,
        label: str = 'Antigravity',
        allow_shell: bool = False,
        writable: bool = False,
        cwd: str | Path | None = None,
    ):
        self.label = label
        self.allow_shell = allow_shell
        self.writable = writable
        self.cwd = str(cwd) if cwd else None
        self.proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._stderr_tail: list[str] = []
        self._write_lock = asyncio.Lock()
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._sessions: dict[str, AcpThread] = {}
        self._active_adapter = None
        self.agent_info: dict[str, Any] = {}
        self.agent_capabilities: dict[str, Any] = {}
        self.auth_methods: list[dict[str, Any]] = []
        self._closed = False

    def set_active_adapter(self, adapter) -> None:
        self._active_adapter = adapter

    async def start(self) -> None:
        _require_agy()
        home = _ensure_user_dirs()
        run_cwd = self.cwd or str(home)
        self.proc = await asyncio.create_subprocess_exec(
            *_worker_cmd('acp', '--stdio', '--disable-telemetry'),
            cwd=run_cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
        )
        self._reader_task = asyncio.create_task(self._reader_loop())
        self._stderr_task = asyncio.create_task(self._stderr_loop())
        init = await self.request(
            'initialize',
            {
                'protocolVersion': ACP_PROTOCOL_VERSION,
                'clientCapabilities': {},
                'clientInfo': {'name': 'ucheba', 'version': '1.0'},
            },
            timeout=25,
        )
        if isinstance(init, dict):
            self.agent_info = init.get('agentInfo') if isinstance(init.get('agentInfo'), dict) else {}
            self.agent_capabilities = init.get('agentCapabilities') if isinstance(init.get('agentCapabilities'), dict) else {}
            self.auth_methods = init.get('authMethods') if isinstance(init.get('authMethods'), list) else []

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for sid, thread in list(self._sessions.items()):
            await thread.close_session()
            self._sessions.pop(sid, None)
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(AntigravityError('Соединение с agy ACP закрыто.', status_code=502))
        self._pending.clear()
        proc = self.proc
        if proc is not None and proc.stdin is not None:
            try:
                proc.stdin.close()
            except Exception:
                pass
        await _kill_process(proc)
        for task in (self._reader_task, self._stderr_task):
            if task and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in (self._reader_task, self._stderr_task) if t),
            return_exceptions=True,
        )

    async def _send_json(self, payload: dict[str, Any]) -> None:
        if self.proc is None or self.proc.stdin is None or self.proc.returncode is not None:
            raise AntigravityError(f'{self.label}: процесс agy ACP не запущен или завершился.', status_code=502)
        raw = (json.dumps(payload, ensure_ascii=False) + '\n').encode('utf-8')
        async with self._write_lock:
            self.proc.stdin.write(raw)
            await self.proc.stdin.drain()

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {'jsonrpc': '2.0', 'method': method}
        if params is not None:
            msg['params'] = params
        try:
            await self._send_json(msg)
        except Exception:
            pass

    async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = _ACP_RPC_TIMEOUT) -> Any:
        self._next_id += 1
        req_id = self._next_id
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending[req_id] = fut
        msg: dict[str, Any] = {'jsonrpc': '2.0', 'id': req_id, 'method': method}
        if params is not None:
            msg['params'] = params
        try:
            await self._send_json(msg)
            if timeout is None:
                return await fut
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            self._pending.pop(req_id, None)
            raise TimeoutError() from None
        except Exception:
            self._pending.pop(req_id, None)
            raise

    async def _stderr_loop(self) -> None:
        if self.proc is None or self.proc.stderr is None:
            return
        try:
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    break
                text = _sanitize_text(line.decode(errors='replace'), limit=180)
                if text:
                    self._stderr_tail.append(text)
                    if len(self._stderr_tail) > 12:
                        self._stderr_tail.pop(0)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def _reader_loop(self) -> None:
        if self.proc is None or self.proc.stdout is None:
            return
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                raw = line.strip()
                if not raw:
                    continue
                try:
                    frame = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                has_id = 'id' in frame and frame['id'] is not None
                has_method = isinstance(frame.get('method'), str)
                if has_id and not has_method:
                    req_id = frame['id']
                    fut = self._pending.pop(req_id, None)
                    if fut is None or fut.done():
                        continue
                    if 'error' in frame and frame['error'] is not None:
                        err = frame['error'] if isinstance(frame['error'], dict) else {'message': str(frame['error'])}
                        err_msg = str(err.get('message') or '')
                        data = err.get('data')
                        if isinstance(data, str) and data and data not in err_msg:
                            err_msg = f'{err_msg}: {data}' if err_msg else data
                        elif isinstance(data, dict) and isinstance(data.get('message'), str):
                            err_msg = f'{err_msg}: {data["message"]}' if err_msg else data['message']
                        msg, status_code, kind, auth_exp, quota_exc = _classify_acp_error(err_msg, err.get('code'))
                        exc_cls = AntigravityAuthError if auth_exp else AntigravityError
                        fut.set_exception(
                            exc_cls(
                                msg,
                                status_code=status_code,
                                error_kind=kind,
                                auth_expired=auth_exp,
                                quota_exceeded=quota_exc,
                            )
                        )
                    else:
                        fut.set_result(frame.get('result'))
                elif has_id and has_method:
                    asyncio.create_task(self._handle_incoming_request(frame))
                elif has_method:
                    self._handle_notification(frame)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            _log.warning('%s ACP reader failed: %s', self.label, type(exc).__name__)
        finally:
            detail = self._stderr_tail[-1] if self._stderr_tail else ''
            msg, status_code, kind, auth_exp, quota_exc = _classify_acp_error(detail)
            if not detail:
                msg = f'{self.label}: процесс agy ACP неожиданно завершился.'
            exc_cls = AntigravityAuthError if auth_exp else AntigravityError
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(
                        exc_cls(
                            msg,
                            status_code=status_code,
                            error_kind=kind,
                            auth_expired=auth_exp,
                            quota_exceeded=quota_exc,
                        )
                    )
            self._pending.clear()

    def _handle_notification(self, frame: dict[str, Any]) -> None:
        if frame.get('method') != 'session/update':
            return
        params = frame.get('params')
        if not isinstance(params, dict):
            return
        sid = str(params.get('sessionId') or '')
        upd = params.get('update')
        if not isinstance(upd, dict):
            return
        thread = self._sessions.get(sid)
        if thread is None:
            return
        kind = upd.get('sessionUpdate')
        if kind == 'usage_update':
            size = upd.get('size')
            if type(size) is int and size >= 4096:
                thread.context_window = size
        elif kind == 'config_option_update' and isinstance(upd.get('configOptions'), list):
            thread.config_options = upd['configOptions']
        thread._update_queue.put_nowait(upd)

    def _is_ucheba_mcp_tool(self, tool_call: dict[str, Any]) -> bool:
        adapter = self._active_adapter
        schemas = getattr(adapter, 'schemas', None) if adapter is not None else None
        if not isinstance(schemas, dict) or not schemas:
            return False
        candidates = [
            str(tool_call.get('name') or '').strip(),
            str(tool_call.get('title') or '').strip(),
        ]
        for raw in candidates:
            if not raw:
                continue
            if raw in schemas:
                return True
            for sep in ('__', ':', '/', '.'):
                if sep in raw and raw.rsplit(sep, 1)[-1] in schemas:
                    return True
            if raw.startswith('mcp_ucheba_') and raw[len('mcp_ucheba_'):] in schemas:
                return True
        return False

    def _should_allow_permission(self, tool_call: dict[str, Any]) -> bool:
        if self._is_ucheba_mcp_tool(tool_call):
            return True
        if not self.writable and not self.allow_shell:
            return False
        kind = str(tool_call.get('kind') or 'other').strip().lower()
        if not self.allow_shell and kind == 'execute':
            return False
        return True

    async def _handle_incoming_request(self, frame: dict[str, Any]) -> None:
        req_id = frame['id']
        method = frame['method']
        params = frame.get('params') if isinstance(frame.get('params'), dict) else {}
        if method == 'session/request_permission':
            options = params.get('options') if isinstance(params.get('options'), list) else []
            tool_call = params.get('toolCall') if isinstance(params.get('toolCall'), dict) else {}
            allow = self._should_allow_permission(tool_call)
            preferred_kinds = ('allow_once', 'allow_always') if allow else ('reject_once', 'reject_always')
            chosen = None
            for want in preferred_kinds:
                for opt in options:
                    if isinstance(opt, dict) and opt.get('kind') == want and opt.get('optionId'):
                        chosen = str(opt['optionId'])
                        break
                if chosen:
                    break
            if chosen:
                outcome: dict[str, Any] = {'outcome': 'selected', 'optionId': chosen}
            else:
                outcome = {'outcome': 'cancelled'}
            try:
                await self._send_json({'jsonrpc': '2.0', 'id': req_id, 'result': {'outcome': outcome}})
            except Exception:
                pass
            return

        try:
            await self._send_json({
                'jsonrpc': '2.0',
                'id': req_id,
                'error': {'code': -32601, 'message': f'Method not supported: {method}'},
            })
        except Exception:
            pass

    async def start_session(
        self,
        *,
        cwd: str,
        mcp_servers: list[dict[str, Any]] | None = None,
        developer_instructions: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        resume_id: str | None = None,
    ) -> AcpThread:
        mcp_list = list(mcp_servers or [])
        meta: dict[str, Any] | None = None
        if developer_instructions and developer_instructions.strip():
            meta = {'antigravity': {'systemPrompt': {'append': developer_instructions.strip()}}}

        result: dict[str, Any] | None = None
        if resume_id:
            resume_params: dict[str, Any] = {
                'sessionId': resume_id,
                'cwd': cwd,
                'mcpServers': mcp_list,
            }
            if meta is not None:
                resume_params['_meta'] = meta
            for method_name in ('session/resume', 'session/load'):
                try:
                    res = await self.request(method_name, resume_params, timeout=30)
                    if isinstance(res, dict):
                        result = dict(res, sessionId=res.get('sessionId') or resume_id)
                        break
                except AntigravityError:
                    continue

        if result is None:
            new_params: dict[str, Any] = {
                'cwd': cwd,
                'mcpServers': mcp_list,
            }
            if meta is not None:
                new_params['_meta'] = meta
            raw = await self.request('session/new', new_params, timeout=30)
            if not isinstance(raw, dict) or not raw.get('sessionId'):
                raise AntigravityError(f'{self.label}: agy ACP не вернул sessionId.', status_code=502)
            result = raw

        sid = str(result['sessionId'])
        models_block = result.get('models') if isinstance(result.get('models'), dict) else {}
        available = models_block.get('availableModels') if isinstance(models_block.get('availableModels'), list) else []
        config_options = result.get('configOptions') if isinstance(result.get('configOptions'), list) else []
        _, current_model, _ = _extract_models_from_session(result)
        tier = _extract_tier_name(result)

        thread = AcpThread(
            self,
            sid,
            model=current_model,
            config_options=config_options,
            available_models=available,
            tier=tier,
        )
        self._sessions[sid] = thread

        # Забираем начальный usage_update, если сервер прислал его сразу после session/new.
        await self._drain_initial_metadata(thread, wait_sec=0.15)
        if model or effort:
            await thread.apply_model_and_effort(model=model, effort=effort)
            await self._drain_initial_metadata(thread, wait_sec=0.15)
        return thread

    async def _drain_initial_metadata(self, thread: AcpThread, *, wait_sec: float = 0.15) -> None:
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline and thread.context_window is None:
            remaining = max(0.01, deadline - time.monotonic())
            try:
                upd = await asyncio.wait_for(thread._update_queue.get(), timeout=remaining)
            except TimeoutError:
                break
            if upd.get('sessionUpdate') == 'usage_update':
                size = upd.get('size')
                if type(size) is int and size >= 4096:
                    thread.context_window = size
                    break


def mcp_config_to_acp_servers(config: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(config, dict):
        return []
    raw_servers = config.get('mcp_servers')
    if not isinstance(raw_servers, dict):
        return []
    servers: list[dict[str, Any]] = []
    for name, cfg in raw_servers.items():
        if not isinstance(cfg, dict) or not cfg.get('command'):
            continue
        raw_env = cfg.get('env')
        env_list: list[dict[str, str]] = []
        if isinstance(raw_env, dict):
            env_list = [{'name': str(k), 'value': str(v)} for k, v in raw_env.items()]
        elif isinstance(raw_env, list):
            env_list = [e for e in raw_env if isinstance(e, dict) and 'name' in e and 'value' in e]
        servers.append({
            'name': str(name),
            'command': str(cfg['command']),
            'args': [str(a) for a in (cfg.get('args') or [])],
            'env': env_list,
        })
    return servers


async def acp_probe_catalog(*, force_refresh: bool = False) -> dict[str, Any]:
    _require_agy()
    owner = user_id()
    now = time.monotonic()
    cached = _catalog_cache.get(owner)
    if not force_refresh and cached is not None and cached[0] > now:
        return dict(cached[1])

    auth = await cli_auth_status()
    if not auth['authorized']:
        clear_catalog_cache(owner)
        raise AntigravityAuthError(
            'Подключите аккаунт Google Antigravity в разделе «Подключения AI».',
            status_code=401,
            auth_expired=True,
        )

    client = AcpClient(label='Antigravity', allow_shell=False, writable=False)
    with tempfile.TemporaryDirectory(prefix='agy-probe-') as tmpdir:
        os.chmod(tmpdir, 0o755)
        try:
            await client.start()
            new_res = await client.request(
                'session/new',
                {'cwd': tmpdir, 'mcpServers': []},
                timeout=25,
            )
            if not isinstance(new_res, dict) or not new_res.get('sessionId'):
                raise AntigravityError('agy ACP не вернул данные сессии.', status_code=502)
            sid = str(new_res['sessionId'])
            thread = AcpThread(client, sid)
            client._sessions[sid] = thread
            await client._drain_initial_metadata(thread, wait_sec=0.3)
            models, default_model, _ = _extract_models_from_session(new_res, context_window=thread.context_window)
            tier = _extract_tier_name(new_res)
            cli_ver = str(client.agent_info.get('version') or auth['cli_version'] or '').strip()
        except TimeoutError:
            raise AntigravityError('Превышено время опроса каталога моделей agy ACP.', status_code=504) from None
        finally:
            await client.close()

    result = {
        'models': models,
        'default_model': default_model,
        'subscription_tier': tier,
        'cli_available': True,
        'cli_version': cli_ver,
        'context_window': thread.context_window,
        'checked_at': datetime.now(timezone.utc).isoformat(),
    }
    _catalog_cache[owner] = (time.monotonic() + _CATALOG_CACHE_TTL, result)
    try:
        from common.codex_harness import cache_provider_models
        cache_provider_models('antigravity-acp', models, source_kind='antigravity', auth_mode='antigravity')
    except Exception:
        pass
    return result


async def fetch_live_catalog(*, force_refresh: bool = False, include_internal: bool | None = None) -> dict[str, Any]:
    return await acp_probe_catalog(force_refresh=force_refresh)


async def acp_test_generation(*, model: str = '') -> dict[str, Any]:
    _require_agy()
    auth = await cli_auth_status()
    if not auth['authorized']:
        raise AntigravityAuthError(
            'Подключите аккаунт Google Antigravity в разделе «Подключения AI».',
            status_code=401,
            auth_expired=True,
        )

    client = AcpClient(label='Antigravity', allow_shell=False, writable=False)
    with tempfile.TemporaryDirectory(prefix='agy-test-') as tmpdir:
        os.chmod(tmpdir, 0o755)
        try:
            await client.start()
            thread = await client.start_session(
                cwd=tmpdir,
                mcp_servers=[],
                model=model or None,
                effort='low',
            )
            sample = await asyncio.wait_for(thread.run('Ответь только OK.'), timeout=60)
            return {
                'ok': True,
                'model': thread.model or model or 'default',
                'sample_text': (sample or 'OK')[:200],
                'subscription_tier': thread.tier,
                'context_window': thread.context_window,
                'cli_version': str(client.agent_info.get('version') or auth['cli_version'] or ''),
                'checked_at': datetime.now(timezone.utc).isoformat(),
            }
        except TimeoutError:
            raise AntigravityError('Тестовая генерация через agy ACP превысила время ожидания (60 с).', status_code=504) from None
        finally:
            await client.close()


async def run_acp_turn(
    thread: AcpThread,
    prompt_input: Any,
    *,
    label: str,
    progress,
    adapter=None,
    effort: str | None = None,
    output_schema: dict | None = None,
    client: AcpClient | None = None,
    idle_timeout: int | float | None = 300,
    capability_scope: tuple[str, str, str] | None = None,
):
    from common.codex_harness import (
        BUSY_IDLE_TIMEOUT,
        TURN_IDLE_TIMEOUT,
        TurnOutcome,
        record_runtime_context_limit,
    )
    from common.progress import timestamp

    acp_client = client if isinstance(client, AcpClient) else thread.client
    acp_client.set_active_adapter(adapter)
    progress.begin_response()

    if effort:
        try:
            await thread.apply_model_and_effort(effort=effort)
        except AntigravityError as exc:
            _log.warning('%s: failed to set ACP effort=%s (%s)', label, effort, type(exc).__name__)

    active_model = thread.model or (
        capability_scope[2] if capability_scope and len(capability_scope) >= 3 else ''
    )
    if active_model:
        progress.update(model=active_model)
        progress.add(f'Запускает генерацию через ACP ({active_model})', current=False)

    prompt_text = _prompt_input_to_text(prompt_input)
    if output_schema is not None:
        schema_str = json.dumps(output_schema, ensure_ascii=False, separators=(',', ':'))
        prompt_text = (
            f'{prompt_text}\n\n'
            'Верни итоговый ответ строго в виде одного валидного JSON-объекта без markdown-обёртки '
            f'и пояснений, соответствующего JSON Schema:\n{schema_str}'
        )

    message_buffers: dict[str, list[str]] = {}
    message_order: list[str] = []
    active_tools: set[str] = set()
    usage = {'input_tokens': 0, 'output_tokens': 0}
    last_usage: dict[str, int] | None = None
    runtime_context_window: int | None = thread.context_window
    compacted = False
    completed = False
    turn_status = ''
    error_detail: str | None = None
    error_kind: str | None = None

    if runtime_context_window is not None:
        progress.update(model_context_window=runtime_context_window)

    loop = asyncio.get_running_loop()
    idle_since = loop.time()
    timeout_limit = idle_timeout if idle_timeout is not None else TURN_IDLE_TIMEOUT
    cancel_requested = False

    prompt_task = asyncio.create_task(
        acp_client.request(
            'session/prompt',
            {
                'sessionId': thread.session_id,
                'prompt': [{'type': 'text', 'text': prompt_text}],
            },
            timeout=None,
        )
    )

    def _handle_update(upd: dict[str, Any]) -> None:
        nonlocal idle_since, compacted, runtime_context_window, last_usage
        kind = upd.get('sessionUpdate')
        if kind == 'agent_message_chunk':
            content = upd.get('content')
            if isinstance(content, dict) and content.get('type') == 'text':
                delta = content.get('text') or ''
                if delta:
                    idle_since = loop.time()
                    progress.update(last_activity_at=timestamp(), model_waiting=False)
                    msg_id = str(upd.get('messageId') or '_default')
                    if msg_id not in message_buffers:
                        message_buffers[msg_id] = []
                        message_order.append(msg_id)
                    message_buffers[msg_id].append(delta)
                    preview = ''.join(message_buffers[msg_id]).strip()
                    if preview and not preview.startswith('{'):
                        progress.update(stream_preview=preview[-320:])
        elif kind == 'agent_thought_chunk':
            content = upd.get('content')
            if isinstance(content, dict) and content.get('type') == 'text':
                delta = content.get('text') or ''
                if delta:
                    idle_since = loop.time()
                    progress.update(last_activity_at=timestamp(), model_waiting=True)
        elif kind in ('tool_call', 'tool_call_update'):
            idle_since = loop.time()
            progress.update(last_activity_at=timestamp(), model_waiting=False)
            call_id = str(upd.get('toolCallId') or '')
            status = str(upd.get('status') or '').lower()
            if call_id:
                if status in ('completed', 'failed', 'cancelled'):
                    active_tools.discard(call_id)
                    progress.update(model_waiting=True)
                else:
                    active_tools.add(call_id)
            if kind == 'tool_call' and not acp_client._is_ucheba_mcp_tool(upd):
                tool_kind = str(upd.get('kind') or '').lower()
                kind_labels = {
                    'execute': 'Выполняет команду',
                    'edit': 'Изменяет файлы',
                    'delete': 'Удаляет файлы',
                    'move': 'Перемещает файлы',
                    'search': 'Ищет информацию',
                    'fetch': 'Загружает данные',
                }
                if tool_kind in kind_labels:
                    progress.add(kind_labels[tool_kind])
        elif kind == 'usage_update':
            size = upd.get('size')
            used = upd.get('used')
            if type(size) is int and size >= 4096:
                runtime_context_window = size
                thread.context_window = size
                progress.update(model_context_window=size)
                if capability_scope is not None:
                    record_runtime_context_limit(
                        capability_scope[0],
                        capability_scope[1],
                        capability_scope[2],
                        size,
                        source='runtime',
                        tighten_only=True,
                    )
                if adapter is not None:
                    adapter.context_window = size
            if type(used) is int and used >= 0:
                last_usage = {'input_tokens': used, 'output_tokens': 0, 'total_tokens': used}
                if adapter is not None:
                    adapter.last_usage = dict(last_usage)
                    if callable(adapter.on_token_usage):
                        adapter.on_token_usage(
                            last_usage=last_usage,
                            total_usage=usage,
                            context_window=runtime_context_window,
                        )
        elif kind == 'compaction_update':
            compacted = True
            idle_since = loop.time()
            progress.update(current_action='Сжимает контекст диалога')
            if adapter is not None:
                adapter.compaction_count += 1
                if callable(adapter.on_compaction):
                    adapter.on_compaction()

    try:
        while not prompt_task.done():
            if adapter is not None and not cancel_requested and (
                adapter.fatal_error is not None or adapter.terminal_result is not None
            ):
                cancel_requested = True
                await thread.cancel()

            waiting_for_user = bool(adapter is not None and adapter.waiting_for_user)
            if waiting_for_user:
                idle_since = loop.time()
            elif timeout_limit is not None:
                busy = bool(active_tools or (adapter is not None and adapter.active_calls > 0))
                limit_now = max(timeout_limit, BUSY_IDLE_TIMEOUT) if busy else timeout_limit
                if loop.time() - idle_since >= limit_now:
                    error_detail = f'{label}: agy ACP не передавал новых данных слишком долго'
                    turn_status = 'interrupted'
                    await thread.cancel()
                    try:
                        await asyncio.wait_for(prompt_task, timeout=5)
                    except Exception:
                        prompt_task.cancel()
                        await asyncio.gather(prompt_task, return_exceptions=True)
                    break

            try:
                upd = await asyncio.wait_for(thread._update_queue.get(), timeout=0.25)
                _handle_update(upd)
            except TimeoutError:
                continue

        while not thread._update_queue.empty():
            _handle_update(thread._update_queue.get_nowait())

        if prompt_task.done() and not prompt_task.cancelled():
            exc = prompt_task.exception()
            if exc is not None:
                if isinstance(exc, AntigravityError):
                    error_detail = f'{label}: {exc.user_message}'
                    error_kind = exc.error_kind
                else:
                    error_detail = f'{label}: ошибка agy ACP ({type(exc).__name__})'
                turn_status = 'failed'
            else:
                res = prompt_task.result()
                res_dict = res if isinstance(res, dict) else {}
                stop_reason = str(res_dict.get('stopReason') or 'end_turn')

                # Извлекаем usage из PromptResponse или _meta.antigravity.turnUsage
                raw_usage = res_dict.get('usage')
                if not isinstance(raw_usage, dict):
                    meta = res_dict.get('_meta') if isinstance(res_dict.get('_meta'), dict) else {}
                    ag_meta = meta.get('antigravity') if isinstance(meta.get('antigravity'), dict) else {}
                    raw_usage = ag_meta.get('turnUsage') if isinstance(ag_meta.get('turnUsage'), dict) else None
                if isinstance(raw_usage, dict):
                    in_tok = raw_usage.get('inputTokens') or raw_usage.get('input_tokens') or 0
                    out_tok = raw_usage.get('outputTokens') or raw_usage.get('output_tokens') or 0
                    if isinstance(in_tok, int) and isinstance(out_tok, int):
                        usage = {'input_tokens': max(0, in_tok), 'output_tokens': max(0, out_tok)}
                        progress.update(token_usage=dict(usage), current_usage_known=True)
                        last_usage = {
                            'input_tokens': usage['input_tokens'],
                            'output_tokens': usage['output_tokens'],
                            'total_tokens': usage['input_tokens'] + usage['output_tokens'],
                        }

                if stop_reason == 'end_turn':
                    completed = True
                    turn_status = 'completed'
                elif stop_reason == 'cancelled':
                    if adapter is not None and adapter.terminal_result is not None and adapter.fatal_error is None:
                        completed = True
                        turn_status = 'completed'
                    else:
                        turn_status = 'interrupted'
                elif stop_reason == 'max_tokens':
                    turn_status = 'incomplete'
                else:
                    completed = True
                    turn_status = 'completed'
    except asyncio.CancelledError:
        await thread.cancel()
        prompt_task.cancel()
        await asyncio.gather(prompt_task, return_exceptions=True)
        raise
    finally:
        progress.update(model_waiting=False, stream_preview=None, active_tool=None)

    if adapter is not None and adapter.fatal_error is not None:
        raise adapter.fatal_error

    final_text = ''
    if message_order:
        # Берём последнее непустое текстовое сообщение агента (или объединяем, если одно).
        non_empty = [''.join(message_buffers[mid]).strip() for mid in message_order]
        non_empty = [t for t in non_empty if t]
        if non_empty:
            final_text = non_empty[-1]

    terminal_result = adapter.terminal_result if adapter is not None else None
    if terminal_result is not None and adapter is not None and adapter.fatal_error is None:
        completed = True
        turn_status = 'completed'

    return TurnOutcome(
        text=final_text,
        completed=completed,
        status=turn_status or ('completed' if completed else 'failed'),
        error_detail=error_detail,
        usage=usage,
        terminal_result=terminal_result,
        last_usage=last_usage,
        context_window=runtime_context_window,
        compacted=compacted,
        error_kind=error_kind,
    )
