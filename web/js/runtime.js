/**
 * Live model runtime status and memory unload widget.
 */

import { API_BASE, elements } from './state.js';

const PROVIDER_LABELS = { omlx: 'oMLX', ollama: 'Ollama', offline: 'Offline' };

function setRuntimeNote(message, classSuffix = '') {
  if (!elements.runtimeStatusNote) return;
  elements.runtimeStatusNote.textContent = message;
  elements.runtimeStatusNote.className = classSuffix
    ? `runtime-status-note small ${classSuffix}`
    : 'runtime-status-note small';
}

function setRuntimeIdleState(badgeText, modelText) {
  elements.runtimeProviderLabel.textContent = 'Runtime';
  elements.runtimeStatusDot.className = 'status-dot idle';
  elements.runtimeResidencyBadge.textContent = badgeText;
  elements.runtimeResidencyBadge.className = 'runtime-state-badge';
  elements.runtimeModelName.textContent = modelText;
}

function resolveRuntimeVisualState(data) {
  if (data.reindexing) {
    return { dotClass: 'status-dot busy', badgeText: 'reindexing', badgeClass: 'runtime-state-badge is-busy' };
  }
  if (Number(data.active_operations || 0) > 0) {
    return { dotClass: 'status-dot busy', badgeText: 'busy', badgeClass: 'runtime-state-badge is-busy' };
  }
  if (data.residency === 'loaded') {
    return { dotClass: 'status-dot online', badgeText: 'loaded', badgeClass: 'runtime-state-badge is-loaded' };
  }
  return { dotClass: 'status-dot idle', badgeText: 'idle', badgeClass: 'runtime-state-badge' };
}

export function applyRuntimeStatusView(data) {
  const rawProvider = String(data.provider || '').toLowerCase();
  elements.runtimeProviderLabel.textContent = PROVIDER_LABELS[rawProvider] || data.provider || 'Runtime';

  const visual = resolveRuntimeVisualState(data);
  elements.runtimeStatusDot.className = visual.dotClass;
  elements.runtimeResidencyBadge.textContent = visual.badgeText;
  elements.runtimeResidencyBadge.className = visual.badgeClass;

  const defaultModel = rawProvider === 'offline' ? 'Subword CPU (offline)' : 'Idle / not loaded';
  const modelName = data.model || defaultModel;
  elements.runtimeModelName.textContent = modelName;
  elements.runtimeModelName.title = modelName;
  if (elements.btnUnloadModel) {
    elements.btnUnloadModel.disabled = rawProvider === 'offline';
  }
}

export async function loadRuntimeStatus({ clearNote = false } = {}) {
  if (!elements.runtimeProviderLabel || !elements.runtimeStatusDot) return;
  if (clearNote) setRuntimeNote('');
  try {
    const res = await fetch(`${API_BASE}/api/v1/models/status`);
    let data = {};
    try { data = await res.json(); } catch { data = {}; }
    if (!res.ok) {
      setRuntimeIdleState('unavailable', data.error || `HTTP ${res.status}`);
      return;
    }
    if (!data || typeof data !== 'object' || Object.keys(data).length === 0) {
      setRuntimeIdleState('idle', 'Status unavailable');
      return;
    }
    applyRuntimeStatusView(data);
  } catch {
    setRuntimeIdleState('offline', 'Status unavailable');
  }
}

async function handleUnloadResponse(res, data) {
  if (res.status === 409 || data.busy) {
    setRuntimeNote(data.error || 'Model is busy; unload skipped.', 'is-busy');
    await loadRuntimeStatus();
    return;
  }
  if (!res.ok) {
    setRuntimeNote(data.error || `Unload failed (HTTP ${res.status})`, 'is-error');
    return;
  }
  const released = Boolean(data?.unloaded?.embedding_unloaded);
  setRuntimeNote(released ? 'Model unloaded from memory.' : 'Model already idle.');
  await loadRuntimeStatus();
}

export async function unloadRuntimeModels() {
  if (!elements.btnUnloadModel || elements.btnUnloadModel.disabled) return;
  elements.btnUnloadModel.disabled = true;
  setRuntimeNote('Releasing model...');
  try {
    const res = await fetch(`${API_BASE}/api/v1/models/unload`, { method: 'POST' });
    let data = {};
    try { data = await res.json(); } catch { data = {}; }
    await handleUnloadResponse(res, data);
  } catch (err) {
    setRuntimeNote(`Unload failed: ${err.message}`, 'is-error');
  } finally {
    if (elements.btnUnloadModel) {
      elements.btnUnloadModel.disabled = false;
    }
  }
}

export function setupRuntimeListeners() {
  if (elements.btnRefreshRuntime) {
    elements.btnRefreshRuntime.addEventListener('click', () => loadRuntimeStatus({ clearNote: true }));
  }
  if (elements.btnUnloadModel) {
    elements.btnUnloadModel.addEventListener('click', unloadRuntimeModels);
  }
}
