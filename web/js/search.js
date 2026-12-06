/**
 * Hybrid vector + BM25 search payload builder, result renderer, and event handlers.
 */

import { loadRuntimeStatus } from './runtime.js';
import { API_BASE, buildScopeRequestPayload, elements, state } from './state.js';
import { copyTextWithFeedback, escapeHtml, renderAlertBanner, renderDrawerButton } from './ui.js';

export function buildHybridSearchPayload(query) {
  const scopePayload = buildScopeRequestPayload();
  const payload = {
    query,
    ...scopePayload,
    top_k: parseInt(elements.searchTopK?.value || '12', 10) || 12
  };
  const rerankVal = elements.searchRerank?.value || '';
  if (rerankVal === 'true' || rerankVal === 'false') {
    payload.rerank = rerankVal === 'true';
  }
  if (elements.searchDiversify?.checked) {
    payload.diversify = true;
  }
  const rawBudget = elements.searchTokenBudget?.value?.trim() || '';
  if (rawBudget) {
    const parsedBudget = Number(rawBudget);
    if (Number.isInteger(parsedBudget) && parsedBudget > 0) {
      payload.token_budget = parsedBudget;
    }
  }
  return payload;
}

function renderResultCallersRow(callers, defaultRepoId) {
  if (callers.length === 0) return '';
  const items = callers.map(caller => {
    const lineNo = caller.line_number || 1;
    const repo = caller.source_repo || defaultRepoId;
    const label = `${repo}:${caller.source_symbol || caller.source_file}:${lineNo}`;
    return caller.source_file
      ? renderDrawerButton(repo, caller.source_file, lineNo, lineNo, label, 'meta-pill-btn')
      : `<span class="badge-chip badge-kind">${escapeHtml(label)}</span>`;
  }).join('');
  return `<div class="result-meta-row"><span class="result-meta-label">Callers:</span>${items}</div>`;
}

function renderResultCoChangedRow(coChanged, defaultRepoId) {
  if (coChanged.length === 0) return '';
  const items = coChanged.map(cf => {
    const targetRepo = cf.repo_id || defaultRepoId;
    const pct = typeof cf.coupling_strength === 'number' ? ` (${Math.round(cf.coupling_strength * 100)}%)` : '';
    const prefix = cf.cross_repo && targetRepo ? `${targetRepo}:` : '';
    const label = `${prefix}${cf.file_path || ''}${pct}`;
    return renderDrawerButton(targetRepo, cf.file_path, 1, 1, label, 'meta-chip-btn');
  }).join('');
  return `<div class="result-meta-row"><span class="result-meta-label">Co-changed:</span>${items}</div>`;
}

function renderResultHeader(result, chunk, index, hasRaw) {
  const startLine = chunk.start_line || 1;
  const endLine = chunk.end_line || startLine;
  const lineLabel = `${chunk.file_path || ''}:L${startLine}-L${endLine}`;
  const isExpanded = result.repo_relation === 'expanded';
  const scoreText = typeof result.score === 'number' ? result.score.toFixed(4) : String(result.score ?? '');
  const expandedBadge = isExpanded
    ? `<span class="badge-expanded">⚡ Expanded (${escapeHtml(result.relation_direction || 'rel')}, ${escapeHtml(result.relation_hops || 1)}h)</span>`
    : '';
  const copyBtn = hasRaw
    ? `<button type="button" class="btn btn-ghost btn-xs btn-copy-snippet" data-result-index="${index}">Copy snippet</button>`
    : '';

  return `
    <div class="search-result-header">
      <div class="search-result-meta-group">
        <strong>#${index + 1}</strong>
        <span>[${escapeHtml(chunk.repo_id || '')}]</span>
        ${renderDrawerButton(chunk.repo_id, chunk.file_path, startLine, endLine, lineLabel)}
        ${chunk.language ? `<span class="badge-chip badge-lang">${escapeHtml(chunk.language)}</span>` : ''}
        ${chunk.chunk_type ? `<span class="badge-chip badge-kind">${escapeHtml(chunk.chunk_type)}</span>` : ''}
        ${chunk.symbol_name ? `<span class="badge-chip badge-symbol">${escapeHtml(chunk.symbol_name)}</span>` : ''}
        ${expandedBadge}
      </div>
      <div class="search-result-actions">
        <div class="search-result-score">Score: ${escapeHtml(scoreText)}</div>
        ${copyBtn}
      </div>
    </div>
  `;
}

export function renderSearchResultCard(result, index) {
  const chunk = result.chunk || {};
  const isExpanded = result.repo_relation === 'expanded';
  const callers = Array.isArray(result.related_callers) ? result.related_callers : [];
  const coChanged = Array.isArray(result.co_changed_files) ? result.co_changed_files : [];
  const hasRaw = typeof chunk.raw_content === 'string' && chunk.raw_content.length > 0;
  const codeBlock = hasRaw
    ? `<pre class="search-result-code"><code>${escapeHtml(chunk.raw_content)}</code></pre>`
    : '<div class="text-muted small">Already displayed earlier in this search session.</div>';

  return `
    <div class="search-result-item ${isExpanded ? 'citation-expanded' : ''}">
      ${renderResultHeader(result, chunk, index, hasRaw)}
      ${renderResultCallersRow(callers, chunk.repo_id)}
      ${renderResultCoChangedRow(coChanged, chunk.repo_id)}
      ${codeBlock}
    </div>
  `;
}

function renderSearchFailure(res, data) {
  const msg = data.error || `Search request failed (HTTP ${res.status})`;
  if (res.status === 503 || data.reindexing) {
    renderAlertBanner(
      elements.hybridResultsList,
      'Dense Index Reindexing In Progress (HTTP 503)',
      `${msg} Please retry once indexing completes.`,
      'busy'
    );
    return;
  }
  renderAlertBanner(elements.hybridResultsList, `Search Failed (HTTP ${res.status})`, msg, 'error');
}

export async function handleHybridSearch() {
  const query = elements.hybridSearchInput.value.trim();
  if (!query) return;

  try {
    elements.hybridResultsList.innerHTML = '<div class="text-muted text-center py-4">Running hybrid vector + BM25 search...</div>';
    const payload = buildHybridSearchPayload(query);
    const res = await fetch(`${API_BASE}/api/v1/search`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    let data = {};
    try { data = await res.json(); } catch { data = {}; }

    if (!res.ok) {
      renderSearchFailure(res, data);
      return;
    }

    const results = Array.isArray(data.results) ? data.results : [];
    state.lastSearchResults = results;

    if (results.length === 0) {
      elements.hybridResultsList.innerHTML = '<div class="text-muted text-center py-4">No matching code chunks found.</div>';
      return;
    }
    elements.hybridResultsList.innerHTML = results.map(renderSearchResultCard).join('');
  } catch (err) {
    renderAlertBanner(elements.hybridResultsList, 'Search Error', err.message || 'Unknown error', 'error');
  } finally {
    await loadRuntimeStatus();
  }
}

export function setupSearchListeners() {
  elements.btnHybridSearch.addEventListener('click', handleHybridSearch);
  elements.hybridSearchInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      handleHybridSearch();
    }
  });
  document.addEventListener('click', (event) => {
    const copyBtn = event.target.closest('.btn-copy-snippet');
    if (!copyBtn) return;
    const idx = parseInt(copyBtn.dataset.resultIndex || '-1', 10);
    const item = idx >= 0 ? state.lastSearchResults[idx] : null;
    copyTextWithFeedback(item?.chunk?.raw_content || '', copyBtn);
  });
}
