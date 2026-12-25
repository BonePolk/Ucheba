#!/usr/bin/env python3
"""Внешний OAuth-вход Google Antigravity через agy-manager.

Запускается от имени пользователя Ucheba (через common/codex-worker), поэтому
классические файлы токенов создаются в его HOME. Протокол с вызывающим процессом:

1. печатает в stdout ссылку авторизации Google (одна строка);
2. читает из stdin полный URL перенаправления или код авторизации;
3. обменивает код и сохраняет токен в классические слоты agy.
"""
from __future__ import annotations

import os
import sys

# Скрипт лежит в common/, где есть модули с именами stdlib (например, http.py).
# Убираем его каталог из sys.path, чтобы не перекрывать стандартную библиотеку.
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path[:] = [entry for entry in sys.path if entry not in ('', '.', _SCRIPT_DIR)]
sys.dont_write_bytecode = True

import importlib.util
from pathlib import Path
import secrets

_MANAGER_PATH = (
    Path(__file__).resolve().parent
    / 'vendor'
    / 'eligibility-antigravity-patcher'
    / 'manager.py'
)


class LoginHelperError(RuntimeError):
    pass


def _load_manager():
    override = os.environ.get('UCHEBA_AGY_MANAGER', '').strip()
    candidates = [Path(override)] if override else []
    candidates.append(_MANAGER_PATH)
    for path in candidates:
        if not path.is_file():
            continue
        spec = importlib.util.spec_from_file_location('ucheba_agy_manager', path)
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    raise LoginHelperError('agy-manager не найден в образе агента — пересоберите образы сервисов агентов.')


def main() -> int:
    manager = None
    try:
        manager = _load_manager()
        if manager._login_storage() != 'file':
            raise LoginHelperError('Вход через agy-manager поддерживается только с файловым хранилищем токенов.')

        state = secrets.token_urlsafe(32)
        verifier, challenge = manager._login_pkce()
        callback = manager._LoginCallback(0, state)
        callback.start()
        try:
            print(manager._login_auth_url(callback.redirect_uri, state, challenge), flush=True)
            line = sys.stdin.readline()
            if not line:
                print('Вход отменён: не получен URL перенаправления или код авторизации.', file=sys.stderr)
                return 1
            code, error = manager._login_paste(line, state)
            if error:
                print('Google не завершил вход. Начните вход заново.', file=sys.stderr)
                return 1
            if not code:
                print('Не удалось распознать URL перенаправления или код авторизации.', file=sys.stderr)
                return 1
            grant = manager._login_exchange(code, callback.redirect_uri, verifier)
            blob, _email = manager._login_credential(grant)
            manager._login_store_file(blob)
        finally:
            try:
                callback.close()
            except Exception:  # noqa: BLE001 - токен уже мог быть сохранён
                pass
    except KeyboardInterrupt:
        print('Вход отменён.', file=sys.stderr)
        return 1
    except LoginHelperError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - не выводим traceback и возможные секреты
        if manager is not None and isinstance(exc, manager.UsageError):
            print(str(exc), file=sys.stderr)
        elif isinstance(exc, OSError):
            print('Не удалось сохранить токен входа в профиль пользователя.', file=sys.stderr)
        else:
            print(f'Ошибка входа через agy-manager ({type(exc).__name__}).', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
