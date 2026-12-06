/**
 * Multi-Repository Code Search & Architecture Studio - Frontend ESM Entrypoint.
 */

import { loadCrossRepoLinks, setupGraphListeners } from './js/graph.js';
import {
  addMemberToGroup,
  deleteGroup,
  loadGroups,
  openAddDependencyModal,
  removeDependencyEdge,
  removeMemberFromGroup,
  renderGroupFilterList,
  setupGroupListeners
} from './js/groups.js';
import { configureRepoOperations, saveRepositoryOperation, syncRepositories } from './js/repo-ops.js';
import { loadRepoMap, setupRepoMapListeners } from './js/repomap.js';
import { loadRepositories, renderRepositories, setupRepositoryListeners } from './js/repositories.js';
import { loadRuntimeStatus, setupRuntimeListeners } from './js/runtime.js';
import { setupSearchListeners } from './js/search.js';
import { loadSSHKeys, mutateSSHKey, refreshSSHSelectors, setupSSHKeyListeners } from './js/ssh-keys.js';
import {
  elements,
  persistScope,
  pruneScopeAgainstLiveData,
  renderScopeSummary,
  repositoryOperations,
  sshKeys,
  state,
  transfer
} from './js/state.js';
import { resetProjectImport, setupTransferListeners } from './js/transfer.js';
import { setupDrawerListeners } from './js/ui.js';

export function switchTab(tabId) {
  state.activeTab = tabId;
  elements.navTabs.forEach(t => {
    const selected = t.dataset.tab === tabId;
    t.classList.toggle('active', selected);
    t.setAttribute('aria-selected', selected ? 'true' : 'false');
  });
  elements.tabPanes.forEach(p => p.classList.toggle('active', p.id === tabId));
  if (tabId === 'tab-ssh-keys') loadSSHKeys();
  if (tabId === 'tab-repomap' && !state.repoMapLoaded) loadRepoMap();
}

function setupThemeListeners() {
  elements.btnThemeToggle.addEventListener('click', () => {
    state.theme = state.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', state.theme);
    localStorage.setItem('theme', state.theme);
  });
  if (!window.matchMedia) return;
  window.matchMedia('(prefers-color-scheme: light)').addEventListener('change', (event) => {
    if (localStorage.getItem('theme') === null) {
      state.theme = event.matches ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', state.theme);
    }
  });
}

function setupScopeListeners() {
  if (elements.btnSelectAllRepos) {
    elements.btnSelectAllRepos.addEventListener('click', () => {
      state.scope.repoIds.clear();
      state.scope.groupNames.clear();
      persistScope();
      renderRepositories();
      renderGroupFilterList();
      renderScopeSummary();
    });
  }
  if (elements.expandSelect) {
    elements.expandSelect.value = state.scope.expand;
    elements.expandSelect.addEventListener('change', () => {
      state.scope.expand = elements.expandSelect.value;
      persistScope();
      renderScopeSummary();
    });
  }
  if (elements.expandDepthSelect) {
    elements.expandDepthSelect.value = String(state.scope.expandDepth);
    elements.expandDepthSelect.addEventListener('change', () => {
      state.scope.expandDepth = parseInt(elements.expandDepthSelect.value, 10);
      persistScope();
      renderScopeSummary();
    });
  }
}

function resolveNextTabIndex(key, index, total) {
  if (key === 'ArrowDown' || key === 'ArrowRight') return (index + 1) % total;
  if (key === 'ArrowUp' || key === 'ArrowLeft') return (index - 1 + total) % total;
  if (key === 'Home') return 0;
  if (key === 'End') return total - 1;
  return null;
}

function setupTabListeners() {
  const navTabsArray = Array.from(elements.navTabs);
  elements.navTabs.forEach((tab, index) => {
    tab.addEventListener('click', () => switchTab(tab.dataset.tab));
    tab.addEventListener('keydown', (e) => {
      const nextIndex = resolveNextTabIndex(e.key, index, navTabsArray.length);
      if (nextIndex === null) return;
      e.preventDefault();
      const nextTab = navTabsArray[nextIndex];
      switchTab(nextTab.dataset.tab);
      nextTab.focus();
    });
  });
}

function dismissOpenModal(modal) {
  if (modal.id === 'modal-import-projects') {
    if (!transfer.importing) {
      resetProjectImport();
      modal.classList.add('hidden');
    }
    return;
  }
  if (modal.id === 'modal-add-repo' || modal.id === 'modal-edit-repo') {
    if (!repositoryOperations.busy) modal.classList.add('hidden');
    return;
  }
  modal.classList.add('hidden');
}

function setupEscapeDismissal() {
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    if (elements.codeDrawer && !elements.codeDrawer.classList.contains('hidden')) {
      elements.codeDrawer.classList.add('hidden');
    }
    document.querySelectorAll('.modal-overlay:not(.hidden)').forEach(dismissOpenModal);
  });
}

export function setupEventListeners() {
  configureRepoOperations({ loadRepositories, loadSSHKeys, refreshSSHSelectors });
  setupThemeListeners();
  setupScopeListeners();
  setupTabListeners();
  setupEscapeDismissal();
  setupDrawerListeners();
  setupSSHKeyListeners({ onNavigateTab: switchTab, onRenderRepositories: renderRepositories });
  setupTransferListeners();
  setupGroupListeners({ onReloadRepositories: loadRepositories });
  setupRepositoryListeners();
  setupGraphListeners();
  setupRepoMapListeners();
  setupSearchListeners();
  setupRuntimeListeners();
}

export async function init() {
  document.documentElement.setAttribute('data-theme', state.theme);
  setupEventListeners();
  await loadGroups();
  await loadSSHKeys();
  await loadRepositories();
  await loadCrossRepoLinks();
  await loadRuntimeStatus();
  pruneScopeAgainstLiveData();
  persistScope();
  renderRepositories();
  renderGroupFilterList();
  renderScopeSummary();
}

Object.assign(window, {
  state,
  repositoryOperations,
  sshKeys,
  loadRepositories,
  syncRepositories,
  saveRepositoryOperation,
  loadSSHKeys,
  mutateSSHKey,
  refreshSSHSelectors,
  deleteGroup,
  addMemberToGroup,
  removeMemberFromGroup,
  openAddDependencyModal,
  removeDependencyEdge
});

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init);
} else {
  init();
}
