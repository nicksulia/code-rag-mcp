/**
 * Repository catalog loading, card/filter rendering, stats, and add/edit/delete listeners.
 */

import { loadCrossRepoLinks } from './graph.js';
import { openAddDependencyModal, removeDependencyEdge } from './groups.js';
import {
  beginRepositoryOperation,
  endRepositoryOperation,
  lockRepositoryControls,
  resetSavedAddState,
  saveRepositoryOperation,
  syncRepositories
} from './repo-ops.js';
import { loadSSHKeys, refreshSSHSelectors, repositorySSHAssignment } from './ssh-keys.js';
import {
  API_BASE,
  elements,
  persistScope,
  renderScopeSummary,
  repositoryOperations,
  sshKeys,
  state,
  transfer
} from './state.js';
import { checkedJSON, escapeHtml, transferStatus } from './ui.js';

async function fetchRepositoryRelations(repo, relations, strict) {
  try {
    const relRes = await fetch(`${API_BASE}/api/v1/repos/${encodeURIComponent(repo.repo_id)}/relations`);
    const relData = await relRes.json();
    if (!relRes.ok) throw new Error(relData.error || 'Failed to load repository relations');
    relations[repo.repo_id] = relData;
  } catch (err) {
    if (strict) throw err;
    console.error(`Failed to load relations for ${repo.repo_id}:`, err);
  }
}

export async function loadRepositories({ strict = false } = {}) {
  try {
    const res = await fetch(`${API_BASE}/api/v1/repos`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'Failed to load repositories');
    const repos = data.repositories || [];
    const relations = Object.create(null);

    await Promise.all(repos.map(repo => fetchRepositoryRelations(repo, relations, strict)));
    state.repos = repos;
    state.repoRelations = relations;

    renderRepositories();
    updateStats();
  } catch (err) {
    if (strict) throw err;
    console.error('Failed to load repositories:', err);
  }
}

export function updateStats() {
  elements.statRepos.textContent = state.repos.length;
  elements.statFiles.textContent = state.repos.reduce((sum, r) => sum + (r.total_files || 0), 0);
  elements.statChunks.textContent = state.repos.reduce((sum, r) => sum + (r.total_chunks || 0), 0);
  elements.statSymbols.textContent = state.repos.reduce((sum, r) => sum + (r.total_symbols || 0), 0);
}

export function renderRepoFilterList() {
  if (state.repos.length === 0) {
    elements.repoFilterList.innerHTML = '<div class="text-muted small">No repositories indexed yet.</div>';
    return;
  }
  elements.repoFilterList.innerHTML = state.repos.map(r => {
    const checked = state.scope.repoIds.size === 0 || state.scope.repoIds.has(r.repo_id) ? 'checked' : '';
    return `
      <label class="repo-filter-item">
        <input type="checkbox" value="${escapeHtml(r.repo_id)}" ${checked}>
        <span></span>
      </label>
    `;
  }).join('');

  elements.repoFilterList.querySelectorAll('input').forEach((cb, index) => {
    cb.nextElementSibling.textContent = state.repos[index].name || state.repos[index].repo_id;
    cb.addEventListener('change', () => {
      if (cb.checked) {
        state.scope.repoIds.add(cb.value);
      } else {
        state.scope.repoIds.delete(cb.value);
      }
      persistScope();
      renderScopeSummary();
    });
  });
}

export function renderEmptyReposState() {
  elements.reposGrid.innerHTML = `
    <div class="welcome-card welcome-card-full">
      <h3>No Code Repositories Connected</h3>
      <p>Connect your first local codebase or remote Git repo to enable multi-repository RAG.</p>
      <button type="button" class="btn btn-primary btn-connect-first">+ Connect Repository</button>
    </div>
  `;
  elements.reposGrid.querySelector('.btn-connect-first').addEventListener('click', () => {
    if (repositoryOperations.busy || transfer.importing) return;
    elements.modalAddRepo.classList.remove('hidden');
  });
  lockRepositoryControls();
}

function buildRepoRelationsHtml(repoId, relations) {
  const escapedId = escapeHtml(repoId);
  const groupTags = relations.groups.map(() => '<span class="tag-group-item"></span>').join('');
  const depTags = relations.dependencies.map(d => `
    <span class="tag-dep-item">
      ${escapeHtml(d)}
      <button class="btn-tag-remove btn-remove-dependency" data-source="${escapedId}" data-target="${escapeHtml(d)}">✕</button>
    </span>
  `).join('');
  const dependentsRow = relations.dependents.length > 0 ? `
    <div class="repo-relation-row">
      <span class="relation-label">👥 Dependents:</span>
      ${relations.dependents.map(dp => `<span class="tag-dep-item">${escapeHtml(dp)}</span>`).join('')}
    </div>
  ` : '';

  return `
    <div class="repo-relation-section">
      <div class="repo-relation-row">
        <span class="relation-label">🏷️ Groups:</span>
        ${relations.groups.length === 0 ? '<span class="text-muted small">None</span>' : ''}
        ${groupTags}
      </div>
      <div class="repo-relation-row">
        <span class="relation-label">🔗 Depends On:</span>
        ${relations.dependencies.length === 0 ? '<span class="text-muted small">None</span>' : ''}
        ${depTags}
        <button class="btn-add-inline btn-add-dependency" data-source="${escapedId}">+ Add</button>
      </div>
      ${dependentsRow}
    </div>
  `;
}

export function buildRepoCardHtml(repo) {
  const relations = state.repoRelations[repo.repo_id] || { groups: [], dependencies: [], dependents: [] };
  const escapedId = escapeHtml(repo.repo_id);
  const indexLocalBtn = repo.source_type === 'git'
    ? `<button class="btn btn-secondary btn-sm btn-index-local" data-id="${escapedId}" title="Index the existing checkout only. No remote update or branch switch.">Index existing checkout</button>`
    : '';

  return `
    <div class="repo-card">
      <div class="repo-card-header">
        <div>
          <div class="repo-card-title"></div>
          <div class="repo-card-path"></div>
          ${repo.branch ? '<div class="repo-branch-tag">🌿 <code></code></div>' : ''}
        </div>
        <span class="badge-openspec"></span>
      </div>
      <div class="repo-operation-status">
        <div class="repo-status-text"></div>
        <div class="repo-sync-time text-muted small"></div>
        <div class="repo-error-text is-error"></div>
        <div class="repo-ssh-label text-muted small"></div>
      </div>
      <div class="repo-metrics">
        <div class="repo-metric-item"><span class="text-muted small">Files</span><span class="repo-metric-num">${repo.total_files}</span></div>
        <div class="repo-metric-item"><span class="text-muted small">Chunks</span><span class="repo-metric-num">${repo.total_chunks}</span></div>
        <div class="repo-metric-item"><span class="text-muted small">Symbols</span><span class="repo-metric-num">${repo.total_symbols}</span></div>
      </div>
      ${buildRepoRelationsHtml(repo.repo_id, relations)}
      <div class="repo-card-actions">
        <button class="btn btn-secondary btn-sm btn-edit-repo" data-id="${escapedId}">⚙️ Edit / Branch</button>
        <button class="btn btn-secondary btn-sm btn-sync-repo" data-id="${escapedId}">🔄 Sync</button>
        ${indexLocalBtn}
        <button class="btn btn-ghost btn-sm text-muted btn-del-repo" data-id="${escapedId}">🗑️</button>
      </div>
    </div>
  `;
}

function formatRepoSshLabel(repo) {
  if (repo.source_type !== 'git') return 'Local source (no SSH authentication)';
  if (!repo.ssh_key_id) return 'SSH authentication: System SSH';
  const match = sshKeys.profiles.find(profile => profile.key_id === repo.ssh_key_id);
  return `SSH authentication: ${match?.name || `Unavailable profile (${repo.ssh_key_id})`}`;
}

function formatRepoSyncTime(repo) {
  const prefix = repo.source_type === 'git' ? 'Last remote sync' : 'Last indexed';
  return repo.last_synced_at
    ? `${prefix}: ${new Date(repo.last_synced_at * 1000).toLocaleString()}`
    : `${prefix}: never`;
}

export function populateRepoCard(card, repo) {
  card.dataset.repoId = repo.repo_id;
  card.querySelector('.repo-card-title').textContent = repo.name || repo.repo_id;
  const path = card.querySelector('.repo-card-path');
  path.textContent = repo.url_or_path;
  path.title = repo.url_or_path;
  if (repo.branch) card.querySelector('.repo-branch-tag code').textContent = repo.branch;
  card.querySelector('.badge-openspec').textContent = repo.source_type;
  card.querySelector('.repo-status-text').textContent = `Index status: ${repo.status}`;
  card.querySelector('.repo-error-text').textContent = repo.error_message || '';
  card.querySelector('.repo-ssh-label').textContent = formatRepoSshLabel(repo);
  card.querySelector('.repo-sync-time').textContent = formatRepoSyncTime(repo);

  const groups = state.repoRelations[repo.repo_id]?.groups || [];
  card.querySelectorAll('.tag-group-item').forEach((tag, groupIndex) => {
    tag.textContent = groups[groupIndex];
  });
}

function openEditRepoModal(repoId) {
  if (repositoryOperations.busy || transfer.importing) return;
  const repo = state.repos.find(x => x.repo_id === repoId);
  if (!repo) return;
  document.getElementById('edit-repo-id').value = repo.repo_id;
  document.getElementById('edit-repo-id-display').value = repo.repo_id;
  document.getElementById('edit-repo-name').value = repo.name || repo.repo_id;
  document.getElementById('edit-repo-branch').value = repo.branch || 'main';
  document.getElementById('edit-repo-path').value = repo.url_or_path || '';
  document.getElementById('edit-repo-status').textContent = '';
  document.getElementById('edit-repo-ssh-key').dataset.assignment = repo.ssh_key_id || '';
  document.getElementById('modal-edit-repo').classList.remove('hidden');
  refreshSSHSelectors();
  loadSSHKeys();
}

async function handleDeleteRepo(repoId) {
  if (repositoryOperations.busy || transfer.importing) return;
  if (!confirm(`Are you sure you want to remove '${repoId}' and delete its index?`)) return;
  if (!beginRepositoryOperation()) return;
  try {
    await checkedJSON(`${API_BASE}/api/v1/repos/${encodeURIComponent(repoId)}`, { method: 'DELETE' });
    await loadRepositories();
    await loadCrossRepoLinks();
  } catch (err) {
    alert(`Delete failed: ${err.message}`);
  } finally {
    endRepositoryOperation();
  }
}

export function bindRepoCardActions() {
  elements.reposGrid.querySelectorAll('.btn-remove-dependency').forEach(button => {
    button.addEventListener('click', () => removeDependencyEdge(button.dataset.source, button.dataset.target));
  });
  elements.reposGrid.querySelectorAll('.btn-add-dependency').forEach(button => {
    button.addEventListener('click', () => openAddDependencyModal(button.dataset.source));
  });
  elements.reposGrid.querySelectorAll('.btn-edit-repo').forEach(btn => {
    btn.addEventListener('click', () => openEditRepoModal(btn.dataset.id));
  });
  elements.reposGrid.querySelectorAll('.btn-sync-repo, .btn-index-local').forEach(btn => {
    btn.addEventListener('click', () => {
      const repo = state.repos.find(entry => entry.repo_id === btn.dataset.id);
      if (repo) return syncRepositories([repo], btn.classList.contains('btn-index-local'));
    });
  });
  elements.reposGrid.querySelectorAll('.btn-del-repo').forEach(btn => {
    btn.addEventListener('click', () => handleDeleteRepo(btn.dataset.id));
  });
  lockRepositoryControls();
}

export function renderRepositories() {
  renderRepoFilterList();
  if (state.repos.length === 0) {
    renderEmptyReposState();
    return;
  }
  elements.reposGrid.innerHTML = state.repos.map(buildRepoCardHtml).join('');
  elements.reposGrid.querySelectorAll('.repo-card').forEach((card, index) => {
    populateRepoCard(card, state.repos[index]);
  });
  bindRepoCardActions();
}

function openAddRepoModal() {
  if (repositoryOperations.busy || transfer.importing) return;
  if (repositoryOperations.savedAddId) {
    resetSavedAddState();
    document.getElementById('btn-submit-repo').textContent = 'Index & Register';
  }
  document.getElementById('add-repo-status').textContent = '';
  elements.modalAddRepo.classList.remove('hidden');
  refreshSSHSelectors();
  loadSSHKeys();
}

async function handleEditRepoSubmit(event) {
  event.preventDefault();
  const repoId = document.getElementById('edit-repo-id').value;
  const payload = {
    name: document.getElementById('edit-repo-name').value.trim(),
    branch: document.getElementById('edit-repo-branch').value.trim(),
    url_or_path: document.getElementById('edit-repo-path').value.trim(),
    auto_sync: document.getElementById('edit-auto-sync').checked
  };
  try {
    repositorySSHAssignment('edit', payload);
    await saveRepositoryOperation('edit', repoId, payload);
  } catch (error) {
    transferStatus(document.getElementById('edit-repo-status'), error.message, true);
  }
}

async function handleAddRepoSubmit(event) {
  event.preventDefault();
  const payload = {
    repo_id: document.getElementById('input-repo-id').value.trim(),
    name: document.getElementById('input-repo-name').value.trim(),
    source_type: elements.addRepoForm.querySelector('[name="source_type"]:checked').value,
    url_or_path: document.getElementById('input-repo-path').value.trim(),
    branch: document.getElementById('input-repo-branch').value.trim() || 'main',
    auto_sync: true
  };
  try {
    repositorySSHAssignment('add', payload);
    await saveRepositoryOperation('add', payload.repo_id, payload);
  } catch (error) {
    transferStatus(document.getElementById('add-repo-status'), error.message, true);
  }
}

export function setupRepositoryListeners() {
  const closeAddModal = () => {
    if (!repositoryOperations.busy) elements.modalAddRepo.classList.add('hidden');
  };
  elements.btnOpenAddRepo.addEventListener('click', openAddRepoModal);
  elements.btnAddRepoHub.addEventListener('click', openAddRepoModal);
  elements.btnCloseModal.addEventListener('click', closeAddModal);
  elements.btnCancelModal.addEventListener('click', closeAddModal);

  const modalEditRepo = document.getElementById('modal-edit-repo');
  const btnCloseEditModal = document.getElementById('btn-close-edit-modal');
  const btnCancelEditModal = document.getElementById('btn-cancel-edit-modal');
  const editRepoForm = document.getElementById('edit-repo-form');
  const closeEditModal = () => {
    if (!repositoryOperations.busy) modalEditRepo.classList.add('hidden');
  };
  if (btnCloseEditModal) btnCloseEditModal.addEventListener('click', closeEditModal);
  if (btnCancelEditModal) btnCancelEditModal.addEventListener('click', closeEditModal);
  if (editRepoForm) editRepoForm.addEventListener('submit', handleEditRepoSubmit);

  elements.addRepoForm.addEventListener('submit', handleAddRepoSubmit);
  elements.btnSyncAll.addEventListener('click', () => syncRepositories(state.repos));
}
