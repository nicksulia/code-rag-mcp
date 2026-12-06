/**
 * Architectural Repo Map (Personalized PageRank) parser, renderer, and loader.
 */

import { API_BASE, buildScopeRequestPayload, elements, state } from './state.js';
import { copyTextWithFeedback, escapeHtml, renderAlertBanner, renderDrawerButton } from './ui.js';

export function parseRepoMapText(repoMapText) {
  const repos = [];
  let currentRepo = null;
  let currentFile = null;

  for (const line of String(repoMapText || '').split('\n')) {
    if (line.startsWith('# Repo: ')) {
      currentRepo = { repoId: line.slice('# Repo: '.length).trim(), files: [] };
      repos.push(currentRepo);
      currentFile = null;
      continue;
    }
    if (line.startsWith('## ')) {
      if (!currentRepo) {
        currentRepo = { repoId: 'unknown', files: [] };
        repos.push(currentRepo);
      }
      currentFile = { filePath: line.slice('## '.length).trim(), symbols: [] };
      currentRepo.files.push(currentFile);
      continue;
    }
    if (line.trim() && currentFile) {
      const match = line.match(/^\s*L(\d+)\s+(.*)$/);
      currentFile.symbols.push(
        match
          ? { lineNumber: parseInt(match[1], 10) || 1, summary: match[2] }
          : { lineNumber: 1, summary: line.trim() }
      );
    }
  }
  return repos;
}

function renderRepoMapSummary(data, budget) {
  const repoCount = (data.repos || []).length;
  const copyBtn = data.repo_map
    ? '<button type="button" id="btn-copy-repomap" class="btn btn-secondary btn-xs">Copy Map</button>'
    : '';
  return `
    <div class="repomap-summary-bar">
      <div class="repomap-summary-pills">
        <span class="badge-chip badge-lang">${escapeHtml(repoCount)} repos</span>
        <span class="badge-chip badge-symbol">${escapeHtml(data.included_symbols ?? 0)} / ${escapeHtml(data.total_symbols ?? 0)} symbols</span>
        <span class="badge-chip badge-kind">~${escapeHtml(data.estimated_tokens ?? 0)} / ${escapeHtml(data.token_budget ?? budget)} tokens</span>
        <span class="badge-chip badge-kind">${data.seeded ? 'Query-seeded PPR' : 'Architectural centrality'}</span>
      </div>
      ${copyBtn}
    </div>
  `;
}

function renderRepoMapFileCard(repoId, file) {
  const symbolsHtml = file.symbols.map(sym => `
    <div class="repomap-symbol-row">
      ${renderDrawerButton(repoId, file.filePath, sym.lineNumber, sym.lineNumber, `L${sym.lineNumber}`, 'meta-pill-btn')}
      <span>${escapeHtml(sym.summary)}</span>
    </div>
  `).join('');

  return `
    <div class="repomap-file-card">
      <div class="repomap-file-header">
        ${renderDrawerButton(repoId, file.filePath, 1, 1, file.filePath)}
        <span class="text-muted small">${file.symbols.length} symbols</span>
      </div>
      <div class="repomap-symbol-list">${symbolsHtml}</div>
    </div>
  `;
}

export function renderRepoMap(data, budget) {
  const repoSections = parseRepoMapText(data.repo_map);
  const summaryHtml = renderRepoMapSummary(data, budget);

  if (!data.repo_map || repoSections.length === 0) {
    elements.repomapResults.innerHTML = `
      ${summaryHtml}
      <div class="text-muted text-center py-4">No symbols matched the selected repository/group scope.</div>
    `;
    return;
  }

  const sectionsHtml = repoSections.map(repo => `
    <div class="repomap-repo-section">
      <div class="repomap-repo-title"># Repo: ${escapeHtml(repo.repoId)}</div>
      ${repo.files.map(file => renderRepoMapFileCard(repo.repoId, file)).join('')}
    </div>
  `).join('');
  elements.repomapResults.innerHTML = `${summaryHtml}${sectionsHtml}`;
}

export async function loadRepoMap() {
  if (!elements.repomapResults) return;
  const scopePayload = buildScopeRequestPayload();
  const query = elements.repomapQueryInput ? elements.repomapQueryInput.value.trim() : '';
  const budget = parseInt(elements.repomapBudgetSelect?.value || '2000', 10) || 2000;

  const params = new URLSearchParams();
  if (scopePayload.repo_ids && scopePayload.repo_ids.length > 0) {
    params.set('repos', scopePayload.repo_ids.join(','));
  }
  if (scopePayload.groups && scopePayload.groups.length > 0) {
    params.set('groups', scopePayload.groups.join(','));
  }
  if (query) {
    params.set('query', query);
  }
  params.set('token_budget', String(budget));

  try {
    elements.repomapResults.innerHTML = '<div class="text-muted text-center py-4">Computing Personalized PageRank repo map...</div>';
    const res = await fetch(`${API_BASE}/api/v1/repo-map?${params.toString()}`);
    let data = {};
    try { data = await res.json(); } catch { data = {}; }
    if (!res.ok) {
      renderAlertBanner(elements.repomapResults, `Repo Map Failed (HTTP ${res.status})`, data.error || 'Unable to compute repository map.');
      return;
    }

    state.repoMapLoaded = true;
    state.lastRepoMap = data;
    renderRepoMap(data, budget);
  } catch (err) {
    renderAlertBanner(elements.repomapResults, 'Repo Map Error', err.message || 'Unknown error');
  }
}

export function setupRepoMapListeners() {
  if (elements.btnLoadRepomap) {
    elements.btnLoadRepomap.addEventListener('click', loadRepoMap);
  }
  if (elements.repomapBudgetSelect) {
    elements.repomapBudgetSelect.addEventListener('change', loadRepoMap);
  }
  if (elements.repomapQueryInput) {
    elements.repomapQueryInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        loadRepoMap();
      }
    });
  }
  document.addEventListener('click', (event) => {
    const copyMapBtn = event.target.closest('#btn-copy-repomap');
    if (copyMapBtn && state.lastRepoMap) {
      copyTextWithFeedback(state.lastRepoMap.repo_map || '', copyMapBtn);
    }
  });
}
