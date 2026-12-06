/**
 * SSH key profile validation, API CRUD operations, selector sync, and UI rendering.
 */

import {
  beginRepositoryOperation,
  endRepositoryOperation,
  lockRepositoryControls,
  refreshRepositoryOperation
} from './repo-ops.js';
import { API_BASE, elements, repositoryOperations, sshKeys, state } from './state.js';
import { transferStatus } from './ui.js';

const sshKeyCallbacks = {
  onNavigateTab: () => {},
  onRenderRepositories: () => {}
};

const SSH_PROFILE_FIELDS = ['key_id', 'name', 'private_key_path', 'fingerprint', 'algorithm', 'repo_ids'];

export function validSSHProfile(profile) {
  if (!profile || typeof profile !== 'object' || Array.isArray(profile)) return false;
  if (Object.keys(profile).length !== SSH_PROFILE_FIELDS.length) return false;
  const hasStrings = SSH_PROFILE_FIELDS.slice(0, -1).every(
    field => typeof profile[field] === 'string' && profile[field].length > 0
  );
  if (!hasStrings || !Array.isArray(profile.repo_ids)) return false;
  const validIds = profile.repo_ids.every(id => typeof id === 'string' && id.length > 0);
  return validIds && new Set(profile.repo_ids).size === profile.repo_ids.length;
}

function isValidSSHKeyResponse(method, keyId, data) {
  const fields = method === 'DELETE' ? ['success', 'deleted_key_id'] : [method === 'GET' ? 'ssh_keys' : 'ssh_key'];
  const exactShape = data && typeof data === 'object' && !Array.isArray(data)
    && Object.keys(data).length === fields.length
    && fields.every(field => Object.hasOwn(data, field));
  if (!exactShape) return false;
  if (method === 'GET') {
    return Array.isArray(data.ssh_keys)
      && data.ssh_keys.every(validSSHProfile)
      && new Set(data.ssh_keys.map(profile => profile.key_id)).size === data.ssh_keys.length;
  }
  if (method === 'DELETE') {
    return data.success === true && data.deleted_key_id === keyId;
  }
  return validSSHProfile(data.ssh_key);
}

export async function sshKeyRequest(method, keyId = null, payload = null) {
  let response;
  let data;
  try {
    const suffix = keyId === null ? '' : `/${encodeURIComponent(keyId)}`;
    const init = payload === null
      ? { method }
      : { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) };
    response = await fetch(`${API_BASE}/api/v1/ssh-keys${suffix}`, init);
    data = await response.json();
  } catch {
    throw new Error('Key request outcome unconfirmed. Refresh the key catalog before repeating registration.');
  }
  if (!response.ok) {
    throw new Error(typeof data?.error === 'string' ? data.error.slice(0, 512) : 'Key request failed with an invalid server response.');
  }
  if (!isValidSSHKeyResponse(method, keyId, data)) {
    throw new Error('Key request outcome unconfirmed: invalid metadata response. Refresh before retrying.');
  }
  return data;
}

export async function loadSSHKeys({ strict = false } = {}) {
  const generation = ++sshKeys.generation;
  sshKeys.loaded = false;
  refreshSSHSelectors();
  try {
    const data = await sshKeyRequest('GET');
    if (generation !== sshKeys.generation) {
      if (strict) throw new Error('Key refresh was superseded.');
      return;
    }
    sshKeys.profiles = data.ssh_keys;
    sshKeys.loaded = true;
    sshKeys.error = null;
    renderSSHKeys();
    sshKeyCallbacks.onRenderRepositories();
  } catch (error) {
    if (generation !== sshKeys.generation) {
      if (strict) throw error;
      return;
    }
    sshKeys.error = error.message;
    transferStatus(document.getElementById('ssh-key-status'), `SSH key management unavailable: ${error.message}`, true);
    if (strict) throw error;
  } finally {
    if (generation === sshKeys.generation) refreshSSHSelectors();
  }
}

export function eligibleSSHRemote(source, address) {
  if (source !== 'git' || /[\u0000-\u0020\u007f]/.test(address)) return false;
  if (address.startsWith('ssh://')) {
    try {
      const remote = new URL(address);
      return Boolean(remote.hostname && !remote.password && !remote.search && !remote.hash && remote.pathname.length > 1);
    } catch {
      return false;
    }
  }
  return !address.includes('://') && /^(?:[^@/:\\]+@)?[a-zA-Z0-9_.-]+:[^:][^\r\n]*$/.test(address);
}

function getSelectorSource(kind) {
  if (kind === 'add') {
    return elements.addRepoForm.querySelector('[name="source_type"]:checked')?.value;
  }
  const repoId = document.getElementById('edit-repo-id').value;
  return state.repos.find(repo => repo.repo_id === repoId)?.source_type;
}

function getSelectorGuidanceText(eligible, selected) {
  if (!sshKeys.loaded) {
    return 'Key catalog unavailable or loading. Existing assignments will not be cleared automatically.';
  }
  if (!eligible) {
    return selected
      ? 'This source is not SSH. Explicitly select System SSH to clear its assignment before saving.'
      : 'Profiles are available only for SSH Git remotes.';
  }
  return 'System SSH inherits the server agent/configuration. Selected keys never fall back to other target identities.';
}

function refreshSingleSSHSelector(kind) {
  const select = document.getElementById(kind === 'add' ? 'input-repo-ssh-key' : 'edit-repo-ssh-key');
  const selected = select.dataset.assignment || '';
  const source = getSelectorSource(kind);
  const address = document.getElementById(kind === 'add' ? 'input-repo-path' : 'edit-repo-path').value.trim();

  select.replaceChildren(new Option('System SSH (default)', ''));
  sshKeys.profiles.forEach(profile => select.add(new Option(profile.name, profile.key_id)));
  if (selected && !sshKeys.profiles.some(profile => profile.key_id === selected)) {
    select.add(new Option(`Unavailable profile (${selected})`, selected));
  }
  select.value = selected;

  const eligible = eligibleSSHRemote(source, address);
  select.disabled = repositoryOperations.busy || !sshKeys.loaded || (!eligible && !selected);
  document.getElementById(kind === 'add' ? 'add-ssh-key-guidance' : 'edit-ssh-key-guidance').textContent =
    getSelectorGuidanceText(eligible, selected);
}

export function refreshSSHSelectors() {
  for (const kind of ['add', 'edit']) {
    refreshSingleSSHSelector(kind);
  }
  lockRepositoryControls();
}

export function repositorySSHAssignment(kind, payload) {
  const select = document.getElementById(kind === 'add' ? 'input-repo-ssh-key' : 'edit-repo-ssh-key');
  const selected = select.dataset.assignment || '';
  const repo = kind === 'edit'
    ? state.repos.find(entry => entry.repo_id === document.getElementById('edit-repo-id').value)
    : null;
  const source = kind === 'add' ? payload.source_type : repo?.source_type;
  const remoteEligible = eligibleSSHRemote(source, payload.url_or_path || '');

  if (!sshKeys.loaded) {
    if (selected || repo?.ssh_key_id || remoteEligible) {
      throw new Error('The key catalog is unavailable or loading. Refresh keys before changing SSH configuration.');
    }
    return;
  }
  const knownSelected = sshKeys.profiles.some(profile => profile.key_id === selected);
  if (selected && (!remoteEligible || !knownSelected)) {
    throw new Error('Select an available key for an SSH Git remote, or explicitly select System SSH.');
  }
  payload.ssh_key_id = selected || null;
}

function createSSHAssociations(profile) {
  const associations = document.createElement('div');
  associations.textContent = profile.repo_ids.length ? 'Assigned repositories: ' : 'No assigned repositories.';
  profile.repo_ids.forEach(id => {
    const link = document.createElement('button');
    link.type = 'button';
    link.className = 'btn-link';
    link.textContent = state.repos.find(repo => repo.repo_id === id)?.name || id;
    link.addEventListener('click', () => {
      sshKeyCallbacks.onNavigateTab('tab-repos');
      [...document.querySelectorAll('.repo-card')].find(repo => repo.dataset.repoId === id)?.scrollIntoView();
    });
    associations.append(link);
  });
  return associations;
}

function createSSHRenameForm(profile) {
  const rename = document.createElement('form');
  rename.className = 'ssh-key-rename-form';
  const input = document.createElement('input');
  input.className = 'input-text';
  input.value = profile.name;
  input.maxLength = 160;
  input.required = true;
  input.setAttribute('aria-label', 'New reference name');
  const save = document.createElement('button');
  save.className = 'btn btn-secondary ssh-key-action';
  save.textContent = 'Rename';
  rename.append(input, save);
  rename.addEventListener('submit', event => {
    event.preventDefault();
    mutateSSHKey('PUT', profile.key_id, { name: input.value.trim() });
  });
  return rename;
}

export function createSSHKeyCard(profile) {
  const card = document.createElement('div');
  card.className = 'repo-card ssh-key-card';
  const title = document.createElement('h3');
  title.textContent = profile.name;
  card.append(title);

  for (const value of [profile.private_key_path, `${profile.algorithm} ${profile.fingerprint}`]) {
    const line = document.createElement('p');
    line.className = 'ssh-key-metadata';
    line.textContent = value;
    card.append(line);
  }

  const remove = document.createElement('button');
  remove.type = 'button';
  remove.className = 'btn btn-ghost ssh-key-action';
  remove.textContent = 'Remove reference';
  remove.addEventListener('click', () => {
    if (!repositoryOperations.busy && confirm('Remove this reference only? Your key files will not be deleted.')) {
      mutateSSHKey('DELETE', profile.key_id);
    }
  });

  card.append(createSSHAssociations(profile), createSSHRenameForm(profile), remove);
  return card;
}

export function renderSSHKeys() {
  const list = document.getElementById('ssh-key-list');
  list.replaceChildren();
  if (!sshKeys.profiles.length) {
    const empty = document.createElement('p');
    empty.className = 'text-muted';
    empty.textContent = 'No SSH key references registered.';
    list.append(empty);
  }
  sshKeys.profiles.forEach(profile => list.append(createSSHKeyCard(profile)));
  lockRepositoryControls();
}

export async function mutateSSHKey(method, keyId = null, payload = null) {
  if (!beginRepositoryOperation()) return;
  const status = document.getElementById('ssh-key-status');
  let saved = false;
  try {
    await sshKeyRequest(method, keyId, payload);
    saved = true;
    await loadSSHKeys({ strict: true });
    await refreshRepositoryOperation();
    const message = method === 'DELETE' ? 'Reference removed; your key files are unchanged.'
      : method === 'PUT' ? 'Reference renamed.' : 'Reference registered. Unlock encrypted keys outside this application.';
    const suffix = repositoryOperations.refreshErrors.length ? ` ${repositoryOperations.refreshErrors.join(' ')}` : '';
    transferStatus(status, message + suffix, repositoryOperations.refreshErrors.length > 0);
    if (method === 'POST') document.getElementById('ssh-key-form').reset();
  } catch (error) {
    transferStatus(status, `${saved ? 'Key metadata saved, but refresh failed. ' : ''}${error.message}`, true);
  } finally {
    endRepositoryOperation();
  }
}

function validSSHRegistrationInput(name, privateKeyPath) {
  if (!name || [...name].length > 80) return false;
  if (/[\u0000-\u001f\u007f-\u009f]/.test(name + privateKeyPath)) return false;
  if (new TextEncoder().encode(privateKeyPath).length > 4096) return false;
  return privateKeyPath.startsWith('/') || privateKeyPath.startsWith('~/');
}

export function setupSSHKeyListeners(options = {}) {
  if (typeof options === 'function') {
    sshKeyCallbacks.onNavigateTab = options;
  } else {
    if (typeof options.onNavigateTab === 'function') sshKeyCallbacks.onNavigateTab = options.onNavigateTab;
    if (typeof options.onRenderRepositories === 'function') sshKeyCallbacks.onRenderRepositories = options.onRenderRepositories;
  }

  document.getElementById('ssh-key-form').addEventListener('submit', event => {
    event.preventDefault();
    const name = document.getElementById('ssh-key-name').value.trim();
    const private_key_path = document.getElementById('ssh-key-path').value;
    if (!validSSHRegistrationInput(name, private_key_path)) {
      transferStatus(
        document.getElementById('ssh-key-status'),
        'Use a 1-80 character name and an absolute server-side or ~/ path of at most 4096 UTF-8 bytes, without controls.',
        true
      );
      return;
    }
    mutateSSHKey('POST', null, { name, private_key_path });
  });

  document.getElementById('btn-refresh-ssh-keys').addEventListener('click', () => {
    if (!repositoryOperations.busy) loadSSHKeys();
  });
  for (const id of ['input-repo-ssh-key', 'edit-repo-ssh-key']) {
    document.getElementById(id).addEventListener('change', event => {
      event.target.dataset.assignment = event.target.value;
      refreshSSHSelectors();
    });
  }
  for (const id of ['input-repo-path', 'edit-repo-path']) {
    document.getElementById(id).addEventListener('input', refreshSSHSelectors);
  }
  elements.addRepoForm.querySelectorAll('[name="source_type"]').forEach(radio => {
    radio.addEventListener('change', refreshSSHSelectors);
  });
}
