/**
 * Единая нормализация клиентского состояния подключения Google Antigravity (agy ACP)
 * для AiConnections, AgentSettings, ModelPicker, Integrations и ArrodesWorkspace.
 */

export function formatSafeDateTime(raw, { timeOnly = false } = {}) {
  if (!raw || typeof raw !== 'string') return null;
  const parsed = new Date(raw);
  if (Number.isNaN(parsed.getTime())) return null;
  return timeOnly ? parsed.toLocaleTimeString() : parsed.toLocaleString();
}

export function normalizeAntigravityState({ data = null, stateQuery = null } = {}) {
  const status = stateQuery?.data ?? null;
  const hasAnySnapshot = Boolean(status || data);
  const isFetching = Boolean(stateQuery?.isFetching);
  const isPending = Boolean(stateQuery?.isPending) && !hasAnySnapshot;
  const queryError = stateQuery?.error?.message || null;

  const systemEnabled = hasAnySnapshot ? Boolean((status?.system_enabled ?? data?.system_enabled) !== false) : false;
  const cliAvailable = hasAnySnapshot
    ? Boolean((status?.cli_available ?? data?.cli_available ?? status?.system_configured ?? data?.system_configured) !== false)
    : false;
  const cliVersion = String(status?.cli_version || data?.cli_version || '');
  const hasSession = Boolean(
    status?.authorized
    ?? status?.oauth_authorized
    ?? data?.authorized
    ?? data?.oauth_authorized,
  );
  const catalogAccessible = Boolean(status ? status.catalog_accessible : data?.catalog_accessible);
  const generationVerified = Boolean(status ? status.generation_verified : data?.generation_verified);
  const verifiedModel = status?.generation_verified_model || data?.generation_verified_model || '';
  const verifiedAt = status?.generation_verified_at || data?.generation_verified_at || null;
  const connectionId = String(status?.connection_id ?? data?.connection_id ?? '');
  const defaultModel = String(status?.default_model || data?.default_model || '');
  const tier = String(status?.subscription_tier || data?.subscription_tier || '');
  const models = Array.isArray(status?.models)
    ? status.models
    : (Array.isArray(data?.cached_models) ? data.cached_models : []);

  const oauthError = status?.oauth_error || null;
  const transportError = status?.transport_error || queryError || null;
  const quotaError = status?.quota_error || null;
  const serverError = (!oauthError && !transportError && !quotaError)
    ? (status?.error || data?.last_error || null)
    : null;

  let phase = 'loading';
  let badgeVariant = 'outline';
  let badgeText = 'Проверка…';

  if (isPending) {
    phase = 'loading';
    badgeVariant = 'outline';
    badgeText = 'Проверка…';
  } else if (!systemEnabled) {
    phase = 'disabled';
    badgeVariant = 'warning';
    badgeText = 'Отключён админом';
  } else if (!cliAvailable) {
    phase = 'cli_missing';
    badgeVariant = 'warning';
    badgeText = 'Нужна пересборка';
  } else if (!hasSession) {
    phase = 'disconnected';
    badgeVariant = 'outline';
    badgeText = 'Не подключён';
  } else if (isFetching && !status) {
    phase = 'loading';
    badgeVariant = 'outline';
    badgeText = 'Проверка…';
  } else if (oauthError) {
    phase = 'oauth_error';
    badgeVariant = 'warning';
    badgeText = 'Требуется вход';
  } else if (transportError) {
    phase = 'transport_error';
    badgeVariant = 'warning';
    badgeText = 'Ошибка соединения';
  } else if (quotaError) {
    phase = 'quota_error';
    badgeVariant = 'warning';
    badgeText = 'Лимит квоты';
  } else if (generationVerified) {
    phase = 'verified';
    badgeVariant = 'success';
    badgeText = 'Подтверждён (ACP)';
  } else if (catalogAccessible) {
    phase = 'catalog_ok';
    badgeVariant = 'success';
    badgeText = 'Подключён (ACP)';
  } else {
    phase = 'connected';
    badgeVariant = 'outline';
    badgeText = 'Вход выполнен';
  }

  const canUseCatalog = Boolean(
    hasAnySnapshot
    && !isPending
    && systemEnabled
    && cliAvailable
    && hasSession
    && !oauthError,
  );

  const canRunAgent = Boolean(
    canUseCatalog
    && !transportError
    && !quotaError,
  );

  const primaryError = oauthError || transportError || quotaError || serverError || null;

  return {
    phase,
    isLoading: isPending || Boolean(isFetching && !status && hasSession),
    hasSnapshot: hasAnySnapshot,
    systemEnabled,
    systemConfigured: cliAvailable,
    cliAvailable,
    cliVersion,
    oauthAuthorized: hasSession,
    catalogAccessible,
    generationVerified,
    verifiedModel,
    verifiedAt,
    connectionId,
    defaultModel,
    tier,
    models,
    checkedAt: status?.checked_at || data?.catalog_checked_at || null,
    lastSuccess: status?.last_success || data?.last_success || null,
    oauthError,
    transportError,
    quotaError,
    serverError,
    primaryError,
    badgeVariant,
    badgeText,
    canUseCatalog,
    canRunAgent,
  };
}

export function getModelAvailability(models, modelId, { catalogLoaded = false, generationVerified = false, verifiedModel = '' } = {}) {
  const target = (modelId || '').trim();
  if (!target) {
    return {
      selected: false,
      knownInCatalog: false,
      available: true,
      generationVerifiedForModel: Boolean(generationVerified),
      warning: null,
      meta: null,
    };
  }
  const list = Array.isArray(models) ? models : [];
  const found = list.find((m) => m && m.id === target) || null;
  const knownInCatalog = Boolean(found);
  const available = found ? found.available !== false : true;
  const generationVerifiedForModel = Boolean(generationVerified && (!verifiedModel || verifiedModel === target));

  let warning = null;
  if (found && found.available === false) {
    warning = `Модель «${target}» сейчас недоступна в вашем аккаунте Antigravity.`;
  } else if (!found && catalogLoaded) {
    warning = `Модель «${target}» не найдена в списке моделей agy ACP — будет использована модель по умолчанию или указанный ID.`;
  }

  return {
    selected: true,
    knownInCatalog,
    available,
    generationVerifiedForModel,
    warning,
    meta: found,
  };
}
