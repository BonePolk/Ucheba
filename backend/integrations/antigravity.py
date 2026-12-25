"""Управление официальной интеграцией Google Antigravity (agy CLI / ACP) в backend."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import time
import uuid

from fastapi import HTTPException
import httpx

from common.accounts import features
from common.identity import user_id
from common.rpc import call
from common.settings import public_settings, read_settings, read_system_setting, report, save_settings, save_system_setting

_PENDING_TTL_SECONDS = 900
_pending_login_services: dict[tuple[int, str], tuple[str, float]] = {}
_log = logging.getLogger('uvicorn.error')


def _cleanup_pending(owner: int | None = None) -> None:
    cutoff = time.monotonic() - _PENDING_TTL_SECONDS
    for key in [k for k, (_, ts) in _pending_login_services.items() if ts < cutoff]:
        _pending_login_services.pop(key, None)
    if owner is not None:
        owned = sorted(
            ((ts, k) for k, (_, ts) in _pending_login_services.items() if k[0] == owner),
            key=lambda item: item[0],
        )
        for _, key in owned[:-5]:
            _pending_login_services.pop(key, None)


def _pick_agent_service() -> str:
    enabled = features()
    service = next((name for name in ('arrodes', 'monocle', 'ameba', 'straus') if enabled.get(name)), None)
    if not service:
        raise HTTPException(403, 'Все AI-агенты отключены администратором')
    return service


async def _broadcast_cache_clear(*, exclude: str | None = None) -> None:
    enabled = features()
    targets = [name for name in ('arrodes', 'monocle', 'ameba', 'straus') if enabled.get(name) and name != exclude]
    if not targets:
        return
    await asyncio.gather(
        *(call(svc, '/antigravity/cache/clear', {}, timeout=5) for svc in targets),
        return_exceptions=True,
    )


def read_global_config() -> dict:
    sys_cfg, _ = read_system_setting('antigravity')
    return {
        'enabled': bool(sys_cfg.get('enabled', True)),
        'mode': 'acp',
    }


async def public_global_config() -> dict:
    cfg = read_global_config()
    cli_available = None
    cli_version = ''
    try:
        service = _pick_agent_service()
        res = await call(service, '/antigravity/status', {'live': False}, timeout=12)
        if isinstance(res, dict):
            cli_available = bool(res.get('cli_available'))
            cli_version = str(res.get('cli_version') or '')
    except Exception:
        pass
    return {
        **cfg,
        'cli_available': cli_available,
        'cli_version': cli_version,
    }


async def save_global_config(patch: dict) -> dict:
    config_update: dict = {}
    if 'enabled' in patch and patch['enabled'] is not None:
        config_update['enabled'] = bool(patch['enabled'])
    if config_update:
        save_system_setting('antigravity', config=config_update)
    return await public_global_config()


def _require_enabled() -> None:
    if not read_global_config()['enabled']:
        raise HTTPException(403, 'Google Antigravity отключён администратором')


async def start_login() -> dict:
    _require_enabled()
    owner = user_id()
    _cleanup_pending(owner)
    service = _pick_agent_service()
    try:
        res = await call(service, '/antigravity/login/start', {}, timeout=30)
    except HTTPException:
        raise
    except httpx.HTTPError:
        raise HTTPException(502, 'Не удалось связаться с сервисом агента для запуска входа через agy-manager') from None
    state = str(res.get('state') or '')
    if state:
        _pending_login_services[(owner, state)] = (service, time.monotonic())
    return res


async def complete_login(callback_url: str, state: str | None = None) -> dict:
    _require_enabled()
    owner = user_id()
    _cleanup_pending()
    service = None
    if state and (owner, state) in _pending_login_services:
        service, _ = _pending_login_services.pop((owner, state))
    else:
        owned = sorted(
            ((ts, k, svc) for k, (svc, ts) in _pending_login_services.items() if k[0] == owner),
            key=lambda item: item[0],
        )
        if owned:
            _, key, service = owned[-1]
            _pending_login_services.pop(key, None)
    if not service:
        service = _pick_agent_service()

    try:
        res = await call(
            service,
            '/antigravity/login/complete',
            {'callback_url': callback_url, 'state': state},
            timeout=65,
        )
    except HTTPException as exc:
        report('antigravity', error=str(exc.detail))
        raise
    except httpx.HTTPError:
        msg = 'Не удалось завершить вход через agy-manager'
        report('antigravity', error=msg)
        raise HTTPException(502, msg) from None

    checked_at = res.get('checked_at') or datetime.now(timezone.utc).isoformat()
    models = res.get('models') if isinstance(res.get('models'), list) else []
    catalog_error = str(res.get('catalog_error') or '').strip()
    catalog_accessible = bool(res.get('catalog_accessible', bool(models)))
    save_settings(
        'antigravity',
        config={
            'connection_id': uuid.uuid4().hex[:16],
            'authorized': True,
            'cli_available': True,
            'cli_version': str(res.get('cli_version') or ''),
            'default_model': str(res.get('default_model') or ''),
            'subscription_tier': str(res.get('subscription_tier') or ''),
            'catalog_accessible': catalog_accessible,
            'catalog_checked_at': checked_at,
            'cached_models': models,
            'generation_verified': False,
            'generation_verified_at': None,
            'generation_verified_model': '',
        },
        secrets={},
    )
    if catalog_error:
        report('antigravity', error=catalog_error)
    else:
        report('antigravity', error=None, success=True)
    await _broadcast_cache_clear(exclude=service)
    return await status(live=False)


async def logout() -> dict:
    owner = user_id()
    for key in [k for k in _pending_login_services if k[0] == owner]:
        _pending_login_services.pop(key, None)
    logged_out_service = None
    try:
        logged_out_service = _pick_agent_service()
        await call(logged_out_service, '/antigravity/logout', {}, timeout=20)
    except (HTTPException, httpx.HTTPError):
        pass
    await _broadcast_cache_clear(exclude=logged_out_service)
    save_settings(
        'antigravity',
        config={
            'connection_id': '',
            'authorized': False,
            'default_model': '',
            'subscription_tier': '',
            'catalog_accessible': False,
            'catalog_checked_at': None,
            'cached_models': [],
            'generation_verified': False,
            'generation_verified_at': None,
            'generation_verified_model': '',
        },
        secrets={},
    )
    report('antigravity', error=None)
    return {'ok': True}


async def test_generation(model: str = '') -> dict:
    _require_enabled()
    target_model = (model or '').strip()
    service = _pick_agent_service()
    try:
        res = await call(service, '/antigravity/test-generation', {'model': target_model}, timeout=75)
    except HTTPException as exc:
        save_settings('antigravity', config={'generation_verified': False})
        report('antigravity', error=str(exc.detail))
        raise
    except httpx.HTTPError:
        msg = 'Не удалось выполнить тестовую генерацию через agy ACP'
        save_settings('antigravity', config={'generation_verified': False})
        report('antigravity', error=msg)
        raise HTTPException(502, msg) from None

    checked_at = res.get('checked_at') or datetime.now(timezone.utc).isoformat()
    used_model = str(res.get('model') or target_model or 'default')
    update = {
        'authorized': True,
        'generation_verified': True,
        'generation_verified_at': checked_at,
        'generation_verified_model': used_model,
    }
    if res.get('subscription_tier'):
        update['subscription_tier'] = str(res['subscription_tier'])
    if res.get('cli_version'):
        update['cli_version'] = str(res['cli_version'])
    save_settings('antigravity', config=update)
    report('antigravity', error=None, success=True)
    return {**res, 'status': await status(live=False)}


async def status(*, live: bool = False, force_refresh: bool = False) -> dict:
    g = read_global_config()
    cfg, _ = read_settings('antigravity', apply_feature=False)
    pub = public_settings()['antigravity']

    authorized = bool(cfg.get('authorized'))
    cli_available = bool(cfg.get('cli_available', True))
    cli_ver = str(cfg.get('cli_version') or '')
    models = cfg.get('cached_models') if isinstance(cfg.get('cached_models'), list) else []

    result = {
        'mode': 'acp',
        'system_enabled': bool(g['enabled']),
        'system_configured': cli_available,
        'cli_available': cli_available,
        'cli_version': cli_ver,
        'connection_id': str(cfg.get('connection_id') or '') if authorized else '',
        'oauth_authorized': authorized,
        'authorized': authorized,
        'default_model': str(cfg.get('default_model') or ''),
        'subscription_tier': str(cfg.get('subscription_tier') or ''),
        'catalog_accessible': bool(cfg.get('catalog_accessible')) and authorized,
        'generation_verified': bool(cfg.get('generation_verified')) and authorized,
        'generation_verified_at': cfg.get('generation_verified_at') if authorized else None,
        'generation_verified_model': str(cfg.get('generation_verified_model') or '') if authorized else '',
        'models': models if authorized else [],
        'checked_at': cfg.get('catalog_checked_at'),
        'oauth_error': None,
        'quota_error': None,
        'transport_error': None,
        'error': pub.get('last_error'),
        'last_success': pub.get('last_success'),
    }

    if (live or force_refresh) and g['enabled']:
        try:
            service = _pick_agent_service()
            probe = await call(
                service,
                '/antigravity/status',
                {'live': True, 'force_refresh': bool(force_refresh)},
                timeout=45,
            )
        except HTTPException as exc:
            _log.warning('Antigravity ACP status check failed: HTTP %s', exc.status_code)
            result['transport_error'] = str(exc.detail)
            result['error'] = str(exc.detail)
            return result
        except httpx.HTTPError:
            msg = 'Не удалось связаться с сервисом агента для проверки Google Antigravity ACP'
            result['transport_error'] = msg
            result['error'] = msg
            return result

        cli_ok = bool(probe.get('cli_available'))
        cli_ver = str(probe.get('cli_version') or cli_ver)
        live_auth = bool(probe.get('authorized'))
        result['cli_available'] = cli_ok
        result['system_configured'] = cli_ok
        result['cli_version'] = cli_ver
        result['authorized'] = live_auth
        result['oauth_authorized'] = live_auth

        if not cli_ok:
            msg = 'Официальный CLI agy не установлен в контейнерах агентов. Пересоберите образы агентов.'
            save_settings('antigravity', config={'cli_available': False, 'cli_version': ''})
            result['error'] = msg
            return result

        if not live_auth:
            save_settings(
                'antigravity',
                config={
                    'cli_available': True,
                    'cli_version': cli_ver,
                    'authorized': False,
                    'catalog_accessible': False,
                    'cached_models': [],
                    'generation_verified': False,
                },
            )
            result['catalog_accessible'] = False
            result['generation_verified'] = False
            result['models'] = []
            if probe.get('error'):
                result['oauth_error'] = str(probe['error'])
                result['error'] = str(probe['error'])
            else:
                result['error'] = None
            return result

        if probe.get('catalog_accessible'):
            live_models = probe.get('models') if isinstance(probe.get('models'), list) else []
            checked_at = probe.get('checked_at') or datetime.now(timezone.utc).isoformat()
            tier = str(probe.get('subscription_tier') or result['subscription_tier'])
            def_model = str(probe.get('default_model') or result['default_model'])
            conn_id = result['connection_id'] or uuid.uuid4().hex[:16]
            save_settings(
                'antigravity',
                config={
                    'connection_id': conn_id,
                    'cli_available': True,
                    'cli_version': cli_ver,
                    'authorized': True,
                    'default_model': def_model,
                    'subscription_tier': tier,
                    'catalog_accessible': True,
                    'catalog_checked_at': checked_at,
                    'cached_models': live_models,
                },
            )
            report('antigravity', error=None, success=True)
            result['connection_id'] = conn_id
            result['models'] = live_models
            result['default_model'] = def_model
            result['subscription_tier'] = tier
            result['checked_at'] = checked_at
            result['catalog_accessible'] = True
            result['error'] = None
        else:
            err = str(probe.get('error') or 'Не удалось получить каталог моделей agy ACP')
            save_settings(
                'antigravity',
                config={
                    'cli_available': True,
                    'cli_version': cli_ver,
                    'authorized': True,
                    'catalog_accessible': False,
                },
            )
            result['catalog_accessible'] = False
            if probe.get('quota_exceeded'):
                result['quota_error'] = err
            elif probe.get('auth_expired'):
                result['oauth_error'] = err
            result['error'] = err

    return result
