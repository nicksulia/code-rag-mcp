/**
 * Repository sync/save request validation, locking, failure reporting, and coordination.
 */

import { loadCrossRepoLinks } from './graph.js';
import { loadRuntimeStatus } from './runtime.js';
import { API_BASE, elements, renderScopeSummary, repositoryOperations, transfer } from './state.js';
import { transferStatus } from './ui.js';

const SYNC_NUMERIC_FIELDS = [
  'added_files', 'modified_files', 'deleted_files',
  'total_chunks', 'total_symbols', 'embedding_dimension', 'elapsed_seconds'
];
const REPO_NUMERIC_FIELDS = ['total_files', 'total_chunks', 'total_symbols'];
const LOCKED_CONTROLS_SELECTOR = [
  '#btn-sync-all', '#btn-open-add-repo', '#btn-add-repo-hub',
  '#btn-submit-repo', '#btn-submit-edit-repo', '#btn-import-projects', '#btn-confirm-import',
  '#input-repo-ssh-key', '#edit-repo-ssh-key', '#btn-register-ssh-key', '#btn-refresh-ssh-keys',
  '#ssh-key-form input', '.ssh-key-action', '.ssh-key-rename-form input',
  '.btn-sync-repo', '.btn-index-local', '.btn-edit-repo', '.btn-del-repo', '.btn-connect-first'
].join(', ');

const repoOpsHooks = {
  loadRepositories: async () => {},
  loadSSHKeys: async () => {},
  refreshSSHSelectors: () => {}
};

export function configureRepoOperations(hooks = {}) {
  Object.assign(repoOpsHooks, hooks);
}

export class RepositoryRequestError extends Error {
  constructor(message, confirmed = false, data = {}) {
    super(message);
    this.confirmed = confirmed;
    this.data = data;
  }
}

function hasNonNegativeNumbers(obj, fields) {
  return fields.every(field => typeof obj[field] === 'number' && Number.isFinite(obj[field]) && obj[field] >= 0);
}

function isValidSyncResult(result) {
  return Boolean(
    result
    && typeof result.repo_id === 'string'
    && ['synced', 'indexed_local'].includes(result.status)
    && hasNonNegativeNumbers(result, SYNC_NUMERIC_FIELDS)
  );
}

function isValidRepoRecord(repo) {
  return Boolean(
    repo
    && typeof repo.repo_id === 'string'
    && ['ready', 'indexing', 'error', 'dirty'].includes(repo.status)
    && hasNonNegativeNumbers(repo, REPO_NUMERIC_FIELDS)
  );
}

function isValidOperationResult(kind, data) {
  if (kind === 'sync') return isValidSyncResult(data);
  if (kind === 'add') return isValidRepoRecord(data.repository);
  return isValidRepoRecord(data.repo) && (data.sync_result === null || isValidSyncResult(data.sync_result));
}

function buildRepositoryError(response, data) {
  if (typeof data.error !== 'string' || data.status !== response.status || typeof data.code !== 'string') {
    return new RepositoryRequestError('Outcome unconfirmed: invalid error response. Check the catalog before retrying.');
  }
  const safe = { error: data.error.slice(0, 512), code: data.code };
  for (const field of ['phase', 'repo_id']) {
    if (typeof data[field] === 'string') safe[field] = data[field];
  }
  if (typeof data.config_saved === 'boolean') safe.config_saved = data.config_saved;
  return new RepositoryRequestError(safe.error, true, safe);
}

export async function repositoryRequest(path, payload, kind = 'sync', method = 'POST') {
  let response;
  let data;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    data = await response.json();
  } catch {
    throw new RepositoryRequestError('Outcome unconfirmed: no valid server response. Refresh and check the catalog before retrying, especially before repeating registration.');
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new RepositoryRequestError('Outcome unconfirmed: invalid server response. Check the catalog before retrying.');
  }
  if (!response.ok) {
    throw buildRepositoryError(response, data);
  }
  if (!isValidOperationResult(kind, data)) {
    throw new RepositoryRequestError('Outcome unconfirmed: invalid operation result. Check the catalog before retrying.');
  }
  return data;
}

export function lockRepositoryControls() {
  if (!repositoryOperations.busy) return;
  document.querySelectorAll(LOCKED_CONTROLS_SELECTOR).forEach(control => {
    if (!repositoryOperations.controls.has(control)) {
      repositoryOperations.controls.set(control, control.disabled);
    }
    control.disabled = true;
  });
}

export function beginRepositoryOperation() {
  if (repositoryOperations.busy || transfer.importing) return false;
  repositoryOperations.busy = true;
  repositoryOperations.results = [];
  repositoryOperations.refreshErrors = [];
  lockRepositoryControls();
  renderRepositoryResults();
  return true;
}

export function endRepositoryOperation() {
  repositoryOperations.busy = false;
  repositoryOperations.controls.forEach((disabled, control) => { control.disabled = disabled; });
  repositoryOperations.controls.clear();
  repoOpsHooks.refreshSSHSelectors();
}

export function renderRepositoryResults() {
  const results = repositoryOperations.results;
  const counts = { succeeded: 0, failed: 0, unconfirmed: 0 };
  const list = document.getElementById('repo-operation-results');
  list.replaceChildren();
  for (const result of results) {
    counts[result.outcome]++;
    const item = document.createElement('li');
    item.textContent = `${result.repoId}: ${result.message}`;
    item.classList.toggle('is-error', result.outcome !== 'succeeded');
    list.append(item);
  }
  const summarySuffix = repositoryOperations.busy ? ' Working...' : '';
  document.getElementById('repo-operation-summary').textContent = results.length
    ? `${counts.succeeded} succeeded, ${counts.failed} failed, ${counts.unconfirmed} unconfirmed.${summarySuffix}`
    : repositoryOperations.busy ? 'Repository operation in progress...' : '';
  document.getElementById('repo-operation-refresh').textContent = repositoryOperations.refreshErrors.join(' ');
}

export function recordRepositoryFailure(repoId, error) {
  const confirmed = error instanceof RepositoryRequestError && error.confirmed;
  const data = error instanceof RepositoryRequestError ? error.data : {};
  let message = error instanceof RepositoryRequestError
    ? error.message
    : 'Outcome unconfirmed. Check the catalog before retrying.';
  if (data.config_saved === true) {
    message = `Configuration saved; sync/update failed. ${message} Correct the saved entry; do not register it again.`;
  }
  if (data.config_saved === false) {
    message = `Configuration was not saved. ${message}`;
  }
  if (data.code) {
    message += ` [${data.code}${data.phase ? ` / ${data.phase}` : ''}]`;
  }
  repositoryOperations.results.push({ repoId, outcome: confirmed ? 'failed' : 'unconfirmed', message, data });
  renderRepositoryResults();
  return message;
}

export async function refreshRepositoryOperation() {
  const loaders = [
    ['Repository', repoOpsHooks.loadRepositories],
    ['Graph', loadCrossRepoLinks],
    ['SSH key', repoOpsHooks.loadSSHKeys]
  ];
  for (const [label, loader] of loaders) {
    try {
      await loader({ strict: true });
    } catch {
      repositoryOperations.refreshErrors.push(`${label} refresh failed. Known operation results are unchanged; reload to view current state.`);
    }
  }
  renderScopeSummary();
  renderRepositoryResults();
}

export async function syncRepositories(repos, localOnly = false) {
  if (!beginRepositoryOperation()) return;
  const snapshot = repos.map(repo => ({ repo_id: repo.repo_id }));
  try {
    for (const repo of snapshot) {
      try {
        const result = await repositoryRequest(
          `/api/v1/repos/${encodeURIComponent(repo.repo_id)}/sync`,
          localOnly ? { local_only: true } : {}
        );
        const message = result.status === 'indexed_local'
          ? 'Existing checkout indexed; no remote update performed.'
          : 'Sync complete.';
        repositoryOperations.results.push({ repoId: repo.repo_id, outcome: 'succeeded', message, data: result });
        renderRepositoryResults();
      } catch (error) {
        recordRepositoryFailure(repo.repo_id, error);
      }
    }
    await refreshRepositoryOperation();
    await loadRuntimeStatus();
  } finally {
    endRepositoryOperation();
    renderRepositoryResults();
  }
}

export function setAddRepoReadonlyState(readonly) {
  document.getElementById('input-repo-id').readOnly = readonly;
  elements.addRepoForm.querySelectorAll('[name="source_type"]').forEach(radio => {
    radio.disabled = readonly;
  });
}

export function resetSavedAddState() {
  elements.addRepoForm.reset();
  document.getElementById('input-repo-ssh-key').dataset.assignment = '';
  repositoryOperations.savedAddId = null;
  setAddRepoReadonlyState(false);
}

async function finalizeRepositorySave(kind, status, succeeded) {
  await refreshRepositoryOperation();
  await loadRuntimeStatus();
  if (repositoryOperations.refreshErrors.length) {
    status.textContent += ` ${repositoryOperations.refreshErrors.join(' ')}`;
    return;
  }
  if (!succeeded) return;
  document.getElementById(kind === 'add' ? 'modal-add-repo' : 'modal-edit-repo').classList.add('hidden');
  if (kind === 'add') {
    resetSavedAddState();
  }
}

export async function saveRepositoryOperation(kind, repoId, payload) {
  if (!beginRepositoryOperation()) return;
  const status = document.getElementById(kind === 'add' ? 'add-repo-status' : 'edit-repo-status');
  transferStatus(status, 'Saving configuration and preparing the repository...');
  const savedAddId = kind === 'add' ? repositoryOperations.savedAddId : null;
  const operationKind = savedAddId ? 'edit' : kind;
  const id = savedAddId || repoId;
  let succeeded = false;
  try {
    const path = operationKind === 'add' ? '/api/v1/repos' : `/api/v1/repos/${encodeURIComponent(id)}`;
    const result = await repositoryRequest(path, payload, operationKind, operationKind === 'add' ? 'POST' : 'PUT');
    succeeded = true;
    const message = 'Configuration saved; requested repository operation completed.';
    repositoryOperations.results.push({ repoId: id, outcome: 'succeeded', message, data: result });
    transferStatus(status, message);
  } catch (error) {
    const message = recordRepositoryFailure(id, error);
    transferStatus(status, message, true);
    if (kind === 'add' && error instanceof RepositoryRequestError && error.data.config_saved === true) {
      repositoryOperations.savedAddId = error.data.repo_id || id;
      setAddRepoReadonlyState(true);
    }
  } finally {
    try {
      await finalizeRepositorySave(kind, status, succeeded);
    } finally {
      endRepositoryOperation();
      document.getElementById('btn-submit-repo').textContent = repositoryOperations.savedAddId ? 'Save & Retry' : 'Index & Register';
      renderRepositoryResults();
    }
  }
}
