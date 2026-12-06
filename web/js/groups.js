/**
 * Repository groups and dependency edge management UI and API actions.
 */

import { API_BASE, elements, persistScope, renderScopeSummary, state } from './state.js';
import { escapeHtml } from './ui.js';

const groupHooks = {
  onReloadRepositories: async () => {}
};

export async function loadGroups({ strict = false } = {}) {
  try {
    const res = await fetch(`${API_BASE}/api/v1/groups`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'Failed to load groups');
    state.groups = data.groups || [];
    renderGroupFilterList();
  } catch (err) {
    if (strict) throw err;
    console.error('Failed to load groups:', err);
  }
}

export function renderGroupFilterList() {
  if (!elements.groupFilterList) return;
  if (state.groups.length === 0) {
    elements.groupFilterList.innerHTML = '<div class="text-muted small">No groups created yet.</div>';
    return;
  }
  elements.groupFilterList.innerHTML = state.groups.map(() => `
    <label class="repo-filter-item">
      <input type="checkbox">
      <span></span>
    </label>
  `).join('');

  elements.groupFilterList.querySelectorAll('input').forEach((cb, index) => {
    const group = state.groups[index];
    cb.value = group.name;
    cb.checked = state.scope.groupNames.has(group.name);
    cb.nextElementSibling.textContent = `🏷️ ${group.name} (${group.members.length} repos)`;
    cb.addEventListener('change', () => {
      if (cb.checked) {
        state.scope.groupNames.add(cb.value);
      } else {
        state.scope.groupNames.delete(cb.value);
      }
      persistScope();
      renderScopeSummary();
    });
  });
}

export function buildGroupCardHtml(group) {
  const membersHtml = group.members.map(m => `
    <span class="tag-group-item">
      ${escapeHtml(m)}
      <button type="button" class="btn-tag-remove btn-remove-member" data-repo="${escapeHtml(m)}">✕</button>
    </span>
  `).join('');

  return `
    <div class="group-card">
      <div class="group-card-header">
        <strong class="group-name"></strong>
        <button type="button" class="btn btn-ghost btn-sm text-muted btn-delete-group" title="Delete Group">🗑️ Delete</button>
      </div>
      <div class="group-members-row">
        <span class="text-muted small">Members:</span>
        ${group.members.length === 0 ? '<span class="text-muted small">None</span>' : ''}
        ${membersHtml}
        <select class="select-sm select-add-member">
          <option value="">+ Add Repo...</option>
        </select>
      </div>
    </div>
  `;
}

function populateGroupCardControls(card, group) {
  card.querySelector('.group-name').textContent = `🏷️ ${group.name}`;
  card.querySelectorAll('button, select').forEach(control => { control.dataset.group = group.name; });
  const select = card.querySelector('.select-add-member');
  state.repos.filter(repo => !group.members.includes(repo.repo_id)).forEach(repo => {
    select.append(new Option(repo.name || repo.repo_id, repo.repo_id));
  });
}

function bindGroupCardActions() {
  elements.groupsListContainer.querySelectorAll('.btn-delete-group').forEach(button => {
    button.addEventListener('click', () => deleteGroup(button.dataset.group));
  });
  elements.groupsListContainer.querySelectorAll('.btn-remove-member').forEach(button => {
    button.addEventListener('click', () => removeMemberFromGroup(button.dataset.group, button.dataset.repo));
  });
  elements.groupsListContainer.querySelectorAll('.select-add-member').forEach(select => {
    select.addEventListener('change', () => {
      if (select.value) addMemberToGroup(select.dataset.group, select.value);
      select.value = '';
    });
  });
}

export function renderGroupsModal() {
  if (!elements.groupsListContainer) return;
  if (state.groups.length === 0) {
    elements.groupsListContainer.innerHTML = '<div class="text-muted text-center py-4">No groups created yet. Use the field above to create one.</div>';
    return;
  }

  elements.groupsListContainer.innerHTML = state.groups.map(buildGroupCardHtml).join('');
  Array.from(elements.groupsListContainer.children).forEach((card, index) => {
    populateGroupCardControls(card, state.groups[index]);
  });
  bindGroupCardActions();
}

async function refreshGroupsAndRepos() {
  await loadGroups();
  renderGroupsModal();
  await groupHooks.onReloadRepositories();
}

export async function deleteGroup(name) {
  if (!confirm(`Delete group '${name}'? (Repositories will not be deleted)`)) return;
  try {
    const res = await fetch(`${API_BASE}/api/v1/groups/${encodeURIComponent(name)}`, { method: 'DELETE' });
    if (!res.ok) throw new Error('Failed to delete group');
    await refreshGroupsAndRepos();
  } catch (err) {
    alert(`Error: ${err.message}`);
  }
}

export async function addMemberToGroup(groupName, repoId) {
  try {
    const res = await fetch(`${API_BASE}/api/v1/groups/${encodeURIComponent(groupName)}/members`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ repo_ids: [repoId] })
    });
    if (!res.ok) throw new Error('Failed to add member to group');
    await refreshGroupsAndRepos();
  } catch (err) {
    alert(`Error: ${err.message}`);
  }
}

export async function removeMemberFromGroup(groupName, repoId) {
  try {
    const res = await fetch(`${API_BASE}/api/v1/groups/${encodeURIComponent(groupName)}/members/${encodeURIComponent(repoId)}`, { method: 'DELETE' });
    if (!res.ok) throw new Error('Failed to remove member from group');
    await refreshGroupsAndRepos();
  } catch (err) {
    alert(`Error: ${err.message}`);
  }
}

export function openAddDependencyModal(sourceRepoId) {
  elements.depSourceRepo.value = sourceRepoId;
  elements.depSourceRepoDisplay.value = sourceRepoId;
  elements.depTargetRepo.replaceChildren(...state.repos
    .filter(r => r.repo_id !== sourceRepoId)
    .map(r => new Option(r.name || r.repo_id, r.repo_id)));
  elements.modalAddDependency.classList.remove('hidden');
}

export async function removeDependencyEdge(sourceRepo, targetRepo) {
  if (!confirm(`Remove dependency: ${sourceRepo} -> ${targetRepo}?`)) return;
  try {
    const res = await fetch(`${API_BASE}/api/v1/repos/${encodeURIComponent(sourceRepo)}/dependencies/${encodeURIComponent(targetRepo)}`, { method: 'DELETE' });
    if (!res.ok) throw new Error('Failed to remove dependency edge');
    await groupHooks.onReloadRepositories();
  } catch (err) {
    alert(`Error: ${err.message}`);
  }
}

async function handleCreateGroupSubmit(event) {
  event.preventDefault();
  const name = elements.newGroupName.value.trim();
  if (!name) return;
  try {
    const res = await fetch(`${API_BASE}/api/v1/groups`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, repo_ids: [] })
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'Failed to create group');
    elements.newGroupName.value = '';
    await refreshGroupsAndRepos();
  } catch (err) {
    alert(`Error creating group: ${err.message}`);
  }
}

async function handleAddDependencySubmit(event) {
  event.preventDefault();
  const sourceRepo = elements.depSourceRepo.value;
  const targetRepo = elements.depTargetRepo.value;
  if (!sourceRepo || !targetRepo) return;

  try {
    const res = await fetch(`${API_BASE}/api/v1/repos/${encodeURIComponent(sourceRepo)}/dependencies`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ depends_on: targetRepo })
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'Failed to add dependency');

    elements.modalAddDependency.classList.add('hidden');
    await groupHooks.onReloadRepositories();
  } catch (err) {
    alert(`Error adding dependency: ${err.message}`);
  }
}

export function setupGroupListeners({ onReloadRepositories } = {}) {
  if (typeof onReloadRepositories === 'function') {
    groupHooks.onReloadRepositories = onReloadRepositories;
  }
  if (elements.btnOpenGroupsModal) {
    elements.btnOpenGroupsModal.addEventListener('click', () => {
      elements.modalManageGroups.classList.remove('hidden');
      renderGroupsModal();
    });
  }
  if (elements.btnCloseGroupsModal) {
    elements.btnCloseGroupsModal.addEventListener('click', () => {
      elements.modalManageGroups.classList.add('hidden');
    });
  }
  if (elements.createGroupForm) {
    elements.createGroupForm.addEventListener('submit', handleCreateGroupSubmit);
  }
  const closeDepModal = () => elements.modalAddDependency.classList.add('hidden');
  if (elements.btnCloseDepModal) elements.btnCloseDepModal.addEventListener('click', closeDepModal);
  if (elements.btnCancelDepModal) elements.btnCancelDepModal.addEventListener('click', closeDepModal);
  if (elements.addDepForm) {
    elements.addDepForm.addEventListener('submit', handleAddDependencySubmit);
  }
}
