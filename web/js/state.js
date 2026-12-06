/**
 * Application state, theme/scope persistence, and shared DOM element registries.
 */

export const API_BASE = window.location.origin;

export function resolveInitialTheme() {
  const saved = localStorage.getItem('theme');
  if (saved === 'light' || saved === 'dark') return saved;
  if (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) {
    return 'light';
  }
  return 'dark';
}

export function loadPersistedScope() {
  const defaults = { repoIds: new Set(), groupNames: new Set(), expand: 'none', expandDepth: 1 };
  try {
    const raw = localStorage.getItem('scope');
    if (!raw) return defaults;
    const parsed = JSON.parse(raw);
    return {
      repoIds: new Set(Array.isArray(parsed.repoIds) ? parsed.repoIds : []),
      groupNames: new Set(Array.isArray(parsed.groupNames) ? parsed.groupNames : []),
      expand: parsed.expand || 'none',
      expandDepth: parsed.expandDepth || 1
    };
  } catch (err) {
    console.error('Failed to load persisted scope:', err);
    return defaults;
  }
}

export const state = {
  repos: [],
  groups: [],
  repoRelations: Object.create(null), // repo_id -> { groups: [], dependencies: [], dependents: [] }
  activeTab: 'tab-search',
  theme: resolveInitialTheme(),
  scope: loadPersistedScope(),
  crossRepoLinks: [],
  lastSearchResults: [],
  repoMapLoaded: false,
  lastRepoMap: null,
  drawer: { repoId: '', filePath: '', startLine: 1, endLine: 1, lines: [], content: '' }
};

export const transfer = { generation: 0, text: null, preview: null, importing: false };
export const repositoryOperations = { busy: false, results: [], refreshErrors: [], controls: new Map(), savedAddId: null };
export const sshKeys = { profiles: [], loaded: false, generation: 0, error: null };

export const elements = {
  statRepos: document.getElementById('stat-repos'),
  statFiles: document.getElementById('stat-files'),
  statChunks: document.getElementById('stat-chunks'),
  statSymbols: document.getElementById('stat-symbols'),
  navTabs: document.querySelectorAll('.nav-tab'),
  tabPanes: document.querySelectorAll('.tab-pane'),
  repoFilterList: document.getElementById('repo-filter-list'),
  btnSelectAllRepos: document.getElementById('btn-select-all-repos'),
  groupFilterList: document.getElementById('group-filter-list'),
  expandSelect: document.getElementById('scope-expand-select'),
  expandDepthSelect: document.getElementById('scope-expand-depth'),
  scopeSummary: document.getElementById('scope-summary'),
  reposGrid: document.getElementById('repos-grid'),
  btnSyncAll: document.getElementById('btn-sync-all'),
  modalAddRepo: document.getElementById('modal-add-repo'),
  btnOpenAddRepo: document.getElementById('btn-open-add-repo'),
  btnAddRepoHub: document.getElementById('btn-add-repo-hub'),
  btnCloseModal: document.getElementById('btn-close-modal'),
  btnCancelModal: document.getElementById('btn-cancel-modal'),
  addRepoForm: document.getElementById('add-repo-form'),
  btnThemeToggle: document.getElementById('btn-theme-toggle'),
  codeDrawer: document.getElementById('code-drawer'),
  btnCloseDrawer: document.getElementById('btn-close-drawer'),
  btnCopyDrawerPath: document.getElementById('btn-copy-drawer-path'),
  btnCopyDrawerSelection: document.getElementById('btn-copy-drawer-selection'),
  drawerRepoBadge: document.getElementById('drawer-repo-badge'),
  drawerFilePath: document.getElementById('drawer-file-path'),
  drawerCodeContent: document.getElementById('drawer-code-content'),
  crossRepoFilterType: document.getElementById('cross-repo-filter-type'),
  crossRepoApiTbody: document.getElementById('cross-repo-api-tbody'),
  symbolSearchInput: document.getElementById('symbol-search-input'),
  btnSearchSymbol: document.getElementById('btn-search-symbol'),
  symbolDetailView: document.getElementById('symbol-detail-view'),
  impactTargetInput: document.getElementById('impact-target-input'),
  impactDepthSelect: document.getElementById('impact-depth-select'),
  btnTraceImpact: document.getElementById('btn-trace-impact'),
  impactDetailView: document.getElementById('impact-detail-view'),
  repomapQueryInput: document.getElementById('repomap-query-input'),
  repomapBudgetSelect: document.getElementById('repomap-budget-select'),
  btnLoadRepomap: document.getElementById('btn-load-repomap'),
  repomapResults: document.getElementById('repomap-results'),
  hybridSearchInput: document.getElementById('hybrid-search-input'),
  btnHybridSearch: document.getElementById('btn-hybrid-search'),
  searchRerank: document.getElementById('search-rerank'),
  searchDiversify: document.getElementById('search-diversify'),
  searchTokenBudget: document.getElementById('search-token-budget'),
  searchTopK: document.getElementById('search-top-k'),
  hybridResultsList: document.getElementById('hybrid-results-list'),
  runtimeStatusDot: document.getElementById('runtime-status-dot'),
  runtimeProviderLabel: document.getElementById('runtime-provider-label'),
  runtimeResidencyBadge: document.getElementById('runtime-residency-badge'),
  runtimeModelName: document.getElementById('runtime-model-name'),
  btnRefreshRuntime: document.getElementById('btn-refresh-runtime'),
  btnUnloadModel: document.getElementById('btn-unload-model'),
  runtimeStatusNote: document.getElementById('runtime-status-note'),
  modalManageGroups: document.getElementById('modal-manage-groups'),
  btnOpenGroupsModal: document.getElementById('btn-open-groups-modal'),
  btnCloseGroupsModal: document.getElementById('btn-close-groups-modal'),
  createGroupForm: document.getElementById('create-group-form'),
  newGroupName: document.getElementById('new-group-name'),
  groupsListContainer: document.getElementById('groups-list-container'),
  modalAddDependency: document.getElementById('modal-add-dependency'),
  btnCloseDepModal: document.getElementById('btn-close-dep-modal'),
  btnCancelDepModal: document.getElementById('btn-cancel-dep-modal'),
  addDepForm: document.getElementById('add-dep-form'),
  depSourceRepo: document.getElementById('dep-source-repo'),
  depSourceRepoDisplay: document.getElementById('dep-source-repo-display'),
  depTargetRepo: document.getElementById('dep-target-repo'),
  btnSubmitDep: document.getElementById('btn-submit-dep')
};

export const transferElements = {
  export: document.getElementById('btn-export-projects'),
  open: document.getElementById('btn-import-projects'),
  modal: document.getElementById('modal-import-projects'),
  file: document.getElementById('import-projects-file'),
  close: document.getElementById('btn-close-import'),
  cancel: document.getElementById('btn-cancel-import'),
  confirm: document.getElementById('btn-confirm-import'),
  status: document.getElementById('import-projects-status'),
  hubStatus: document.getElementById('project-transfer-status'),
  preview: document.getElementById('import-projects-preview')
};

export function persistScope() {
  localStorage.setItem('scope', JSON.stringify({
    repoIds: Array.from(state.scope.repoIds),
    groupNames: Array.from(state.scope.groupNames),
    expand: state.scope.expand,
    expandDepth: state.scope.expandDepth
  }));
}

export function pruneScopeAgainstLiveData() {
  const liveRepoIds = new Set(state.repos.map(r => r.repo_id));
  const liveGroupNames = new Set(state.groups.map(g => g.name));
  for (const id of Array.from(state.scope.repoIds)) {
    if (!liveRepoIds.has(id)) state.scope.repoIds.delete(id);
  }
  for (const name of Array.from(state.scope.groupNames)) {
    if (!liveGroupNames.has(name)) state.scope.groupNames.delete(name);
  }
}

export function renderScopeSummary() {
  if (!elements.scopeSummary) return;

  const repoIds = state.scope.repoIds;
  const groupNames = Array.from(state.scope.groupNames);
  const groupMemberIds = new Set();
  groupNames.forEach(name => {
    const group = state.groups.find(g => g.name === name);
    if (group && Array.isArray(group.members)) {
      group.members.forEach(m => groupMemberIds.add(m));
    }
  });

  const primarySet = new Set([...repoIds, ...groupMemberIds]);
  const usingAllRepos = repoIds.size === 0 && groupNames.length === 0;

  let summaryText;
  if (usingAllRepos) {
    summaryText = `All repositories (${state.repos.length})`;
  } else {
    const parts = [];
    if (repoIds.size > 0) parts.push(`${repoIds.size} repo${repoIds.size === 1 ? '' : 's'}`);
    if (groupNames.length > 0) parts.push(`${groupNames.length} group${groupNames.length === 1 ? '' : 's'}`);
    summaryText = `${parts.join(' ∪ ')} (${primarySet.size} total)`;
  }

  if (state.scope.expand !== 'none') {
    summaryText += ` + ${state.scope.expand} deps (depth ${state.scope.expandDepth}) — resolved at query time`;
  }

  elements.scopeSummary.textContent = summaryText;
}

export function buildScopeRequestPayload() {
  const repoIds = Array.from(state.scope.repoIds);
  const groupNames = Array.from(state.scope.groupNames);
  return {
    repo_ids: repoIds.length > 0 ? repoIds : null,
    groups: groupNames.length > 0 ? groupNames : null,
    expand: state.scope.expand,
    expand_depth: state.scope.expandDepth
  };
}
