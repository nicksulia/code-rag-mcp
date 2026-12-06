/**
 * Project configuration export and dry-run/committed import flow.
 */

import { loadGroups, renderGroupFilterList, renderGroupsModal } from './groups.js';
import { loadRepositories, renderRepositories } from './repositories.js';
import {
  API_BASE,
  persistScope,
  pruneScopeAgainstLiveData,
  renderScopeSummary,
  repositoryOperations,
  transfer,
  transferElements
} from './state.js';
import { checkedJSON, transferStatus } from './ui.js';

export function resetProjectImport() {
  if (transfer.importing) return;
  transfer.generation++;
  transfer.text = null;
  transfer.preview = null;
  transferElements.file.value = '';
  transferElements.preview.replaceChildren();
  transferElements.confirm.disabled = true;
  transferStatus(transferElements.status, '');
}

export async function exportProjects() {
  if (transferElements.export.disabled) return;
  transferElements.export.disabled = true;
  transferStatus(transferElements.hubStatus, 'Exporting configuration...');
  let objectURL;
  try {
    const response = await fetch(`${API_BASE}/api/v1/projects/export`);
    if (!response.ok) {
      const data = await response.json();
      throw new Error(data.error || `Export failed (${response.status})`);
    }
    const blob = await response.blob();
    objectURL = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = objectURL;
    anchor.download = 'projects.json';
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    transferStatus(transferElements.hubStatus, 'Configuration exported as projects.json. Keep private names and paths secure.');
  } catch (error) {
    transferStatus(transferElements.hubStatus, `Export failed: ${error.message}`, true);
  } finally {
    if (objectURL) setTimeout(() => URL.revokeObjectURL(objectURL), 0);
    transferElements.export.disabled = false;
  }
}

function appendTransferCategory(title, entries) {
  const heading = document.createElement('h4');
  heading.textContent = `${title} (${entries.length})`;
  transferElements.preview.append(heading);
  const list = document.createElement('ul');
  for (const entry of entries) {
    const item = document.createElement('li');
    item.textContent = entry;
    list.append(item);
  }
  transferElements.preview.append(list);
}

export function renderTransferSummary(summary) {
  transferElements.preview.replaceChildren();
  appendTransferCategory('New repositories', summary.additions.repositories.ids);
  appendTransferCategory('New groups', summary.additions.groups.names);
  appendTransferCategory('New memberships', summary.additions.memberships.entries.map(entry => `${entry.group}: ${entry.repo_id}`));
  appendTransferCategory('New dependencies', summary.additions.dependencies.entries.map(entry => `${entry.repo_id} -> ${entry.depends_on_repo_id}`));
  appendTransferCategory('Unchanged repositories', summary.unchanged_repositories);
  appendTransferCategory('Conflicts', summary.conflicts.map(entry => `${entry.repo_id}: differing ${entry.fields.join(', ')}`));
  appendTransferCategory('Local-path warnings', summary.warnings.map(entry => `${entry.repo_id}: machine-specific path; review with Edit / Branch before Sync.`));
}

export function projectImportRequest(text, dryRun) {
  // Embed the original JSON so duplicate keys reach authoritative server validation.
  return checkedJSON(`${API_BASE}/api/v1/projects/import`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: `{"document":${text},"dry_run":${dryRun}}`
  });
}

export async function previewProjectFile() {
  if (transfer.importing) return;
  const generation = ++transfer.generation;
  const file = transferElements.file.files[0];
  transfer.text = null;
  transfer.preview = null;
  transferElements.confirm.disabled = true;
  transferElements.preview.replaceChildren();
  transferStatus(transferElements.status, '');
  if (!file) return;
  if (file.size > 1_048_576) {
    transferStatus(transferElements.status, 'File exceeds the 1 MiB (1048576-byte) limit.', true);
    return;
  }
  transferStatus(transferElements.status, 'Validating configuration and preparing preview...');
  try {
    const text = await file.text();
    if (generation !== transfer.generation) return;
    const preview = await projectImportRequest(text, true);
    if (generation !== transfer.generation) return;
    transfer.text = text;
    transfer.preview = preview;
    renderTransferSummary(preview);
    transferElements.confirm.disabled = !preview.can_import;
    transferStatus(
      transferElements.status,
      preview.can_import
        ? 'Preview ready. Confirm Import to add this configuration without indexing.'
        : 'Repository conflicts block the entire import. Adjust the file and select it again.',
      !preview.can_import
    );
  } catch (error) {
    if (generation !== transfer.generation) return;
    transferStatus(transferElements.status, `Preview failed: ${error.message}`, true);
  }
}

async function refreshHubAfterImport() {
  await loadGroups({ strict: true });
  await loadRepositories({ strict: true });
  pruneScopeAgainstLiveData();
  persistScope();
  renderRepositories();
  renderGroupFilterList();
  renderGroupsModal();
  renderScopeSummary();
}

export async function confirmProjectImport() {
  if (repositoryOperations.busy || transfer.importing || !transfer.preview?.can_import || transfer.text === null) return;
  transfer.importing = true;
  transferElements.confirm.disabled = true;
  const lockControls = [transferElements.file, transferElements.cancel, transferElements.close];
  for (const control of lockControls) control.disabled = true;
  transferStatus(transferElements.status, 'Importing configuration...');
  let persisted = false;
  try {
    const summary = await projectImportRequest(transfer.text, false);
    persisted = true;
    transfer.text = null;
    transfer.preview = null;
    renderTransferSummary(summary);
    const additions = summary.additions;
    const message = `Configuration saved: ${additions.repositories.count} repositories, ${additions.groups.count} groups, ${additions.memberships.count} memberships, ${additions.dependencies.count} dependencies added. Import does not index code. Review local paths with Edit / Branch, then use Sync.`;
    transferStatus(transferElements.status, message);
    transferStatus(transferElements.hubStatus, message);
    await refreshHubAfterImport();
  } catch (error) {
    // A failed refresh must not suggest that a committed import was rolled back.
    const message = persisted
      ? `Configuration was saved, but refreshing the hub failed: ${error.message}. Reload the page to view it; do not repeat the import just to refresh.`
      : `Import request failed: ${error.message}. Preview the file again before retrying.`;
    transfer.text = null;
    transfer.preview = null;
    transferStatus(transferElements.status, message, true);
    transferStatus(transferElements.hubStatus, message, true);
  } finally {
    transfer.importing = false;
    for (const control of lockControls) control.disabled = false;
  }
}

export function setupTransferListeners() {
  transferElements.export.addEventListener('click', exportProjects);
  transferElements.open.addEventListener('click', () => {
    if (repositoryOperations.busy || transfer.importing) return;
    resetProjectImport();
    transferElements.modal.classList.remove('hidden');
  });
  const cancelImport = () => {
    if (transfer.importing) return;
    resetProjectImport();
    transferElements.modal.classList.add('hidden');
  };
  transferElements.cancel.addEventListener('click', cancelImport);
  transferElements.close.addEventListener('click', cancelImport);
  transferElements.file.addEventListener('change', previewProjectFile);
  transferElements.confirm.addEventListener('click', confirmProjectImport);
}
