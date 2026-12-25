import assert from 'node:assert/strict';
import test from 'node:test';

import {
  formatSafeDateTime,
  getModelAvailability,
  normalizeAntigravityState,
} from '../frontend/src/lib/antigravity.js';

test('formatSafeDateTime rejects invalid dates and formats valid ISO timestamps', () => {
  assert.equal(formatSafeDateTime(null), null);
  assert.equal(formatSafeDateTime('not-a-date'), null);
  const formatted = formatSafeDateTime('2026-11-24T12:00:00Z');
  assert.equal(typeof formatted, 'string');
  assert.ok(formatted.length > 4);
});

test('normalizeAntigravityState distinguishes loading, disabled, cli_missing, disconnected, and oauth_error', () => {
  const loading = normalizeAntigravityState({ data: null, stateQuery: { isPending: true } });
  assert.equal(loading.phase, 'loading');
  assert.equal(loading.canRunAgent, false);
  assert.equal(loading.canUseCatalog, false);

  const disabled = normalizeAntigravityState({
    data: { system_enabled: false, cli_available: true },
  });
  assert.equal(disabled.phase, 'disabled');
  assert.equal(disabled.canRunAgent, false);
  assert.equal(disabled.canUseCatalog, false);

  const cliMissing = normalizeAntigravityState({
    data: { system_enabled: true, cli_available: false },
  });
  assert.equal(cliMissing.phase, 'cli_missing');
  assert.equal(cliMissing.canUseCatalog, false);
  assert.equal(cliMissing.canRunAgent, false);

  const disconnected = normalizeAntigravityState({
    data: { system_enabled: true, cli_available: true, authorized: false },
  });
  assert.equal(disconnected.phase, 'disconnected');
  assert.equal(disconnected.canRunAgent, false);
  assert.equal(disconnected.canUseCatalog, false);

  const oauthErr = normalizeAntigravityState({
    stateQuery: {
      data: {
        system_enabled: true,
        cli_available: true,
        authorized: true,
        oauth_error: 'Требуется повторный вход',
      },
    },
  });
  assert.equal(oauthErr.phase, 'oauth_error');
  assert.equal(oauthErr.canRunAgent, false);
  assert.equal(oauthErr.canUseCatalog, false);
  assert.equal(oauthErr.primaryError, 'Требуется повторный вход');
});

test('normalizeAntigravityState handles transport error, quota error, connected, catalog_ok, and verified', () => {
  const netErr = normalizeAntigravityState({
    stateQuery: {
      data: {
        system_enabled: true,
        cli_available: true,
        authorized: true,
        catalog_accessible: false,
        transport_error: 'Сеть недоступна',
      },
    },
  });
  assert.equal(netErr.phase, 'transport_error');
  assert.equal(netErr.canRunAgent, false);
  assert.equal(netErr.primaryError, 'Сеть недоступна');

  const quotaErr = normalizeAntigravityState({
    stateQuery: {
      data: {
        system_enabled: true,
        cli_available: true,
        authorized: true,
        catalog_accessible: true,
        quota_error: 'Квота исчерпана',
      },
    },
  });
  assert.equal(quotaErr.phase, 'quota_error');
  assert.equal(quotaErr.canRunAgent, false);
  assert.equal(quotaErr.primaryError, 'Квота исчерпана');

  const connected = normalizeAntigravityState({
    stateQuery: {
      data: {
        system_enabled: true,
        cli_available: true,
        authorized: true,
        catalog_accessible: false,
        generation_verified: false,
      },
    },
  });
  assert.equal(connected.phase, 'connected');
  assert.equal(connected.canRunAgent, true);

  const catOk = normalizeAntigravityState({
    stateQuery: {
      data: {
        system_enabled: true,
        cli_available: true,
        authorized: true,
        catalog_accessible: true,
        generation_verified: false,
        connection_id: 'conn-1',
        default_model: 'gemini-4-neon',
      },
    },
  });
  assert.equal(catOk.phase, 'catalog_ok');
  assert.equal(catOk.canRunAgent, true);
  assert.equal(catOk.generationVerified, false);

  const verified = normalizeAntigravityState({
    stateQuery: {
      data: {
        system_enabled: true,
        cli_available: true,
        authorized: true,
        catalog_accessible: true,
        generation_verified: true,
        generation_verified_model: 'gemini-4-neon-xhigh',
        connection_id: 'conn-2',
      },
    },
  });
  assert.equal(verified.phase, 'verified');
  assert.equal(verified.badgeVariant, 'success');
  assert.equal(verified.canRunAgent, true);
});

test('getModelAvailability handles empty selection, available/unavailable catalog models, and manual IDs', () => {
  const models = [
    { id: 'm-ok', available: true, context_window: 1000000 },
    { id: 'm-off', available: false },
  ];

  const empty = getModelAvailability(models, '', { catalogLoaded: true, generationVerified: true });
  assert.equal(empty.selected, false);
  assert.equal(empty.available, true);
  assert.equal(empty.warning, null);

  const ok = getModelAvailability(models, 'm-ok', {
    catalogLoaded: true,
    generationVerified: true,
    verifiedModel: 'm-ok',
  });
  assert.equal(ok.selected, true);
  assert.equal(ok.knownInCatalog, true);
  assert.equal(ok.available, true);
  assert.equal(ok.generationVerifiedForModel, true);
  assert.equal(ok.warning, null);

  const off = getModelAvailability(models, 'm-off', { catalogLoaded: true });
  assert.equal(off.knownInCatalog, true);
  assert.equal(off.available, false);
  assert.match(off.warning, /недоступна/);

  const manual = getModelAvailability(models, 'manual-custom-model', { catalogLoaded: true });
  assert.equal(manual.knownInCatalog, false);
  assert.equal(manual.available, true);
  assert.match(manual.warning, /не найдена в списке моделей agy ACP/);
});
