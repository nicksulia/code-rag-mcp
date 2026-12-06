/**
 * Cross-repository contract table, symbol inspector, and impact tracer views.
 */

import { API_BASE, elements, state } from './state.js';
import { escapeHtml, renderAlertBanner, renderDrawerButton } from './ui.js';

export const CONTRACT_LABELS = {
  http_api: 'HTTP',
  async_event: 'Event',
  env_config: 'Env',
  db_table: 'DB',
  call: 'Call'
};

const IMPACT_EDGE_GROUPS = {
  CROSS_REPO_API: 'http_api',
  HANDLES_ENDPOINT: 'http_api',
  PUBLISHES_EVENT: 'async_event',
  CONSUMES_EVENT: 'async_event',
  READS_ENV: 'env_config',
  QUERIES_TABLE: 'db_table',
  SQL_FK: 'db_table'
};

const IMPACT_KIND_GROUPS = {
  api_endpoint: 'http_api',
  event_contract: 'async_event',
  env_config: 'env_config',
  sql_table: 'db_table',
  sql_view: 'db_table'
};

const IMPACT_GROUP_META = [
  ['http_api', 'HTTP API Contracts', 'HTTP'],
  ['async_event', 'Async Event Topics', 'EVENT'],
  ['env_config', 'Environment Config Wiring', 'ENV'],
  ['db_table', 'Database Table Lineage', 'DB_TABLE'],
  ['call', 'Code Calls & References', 'CALL']
];

export function classifyImpactContractType(edgeType, fallbackKind = '') {
  const normalized = String(edgeType || '').toUpperCase();
  if (normalized === 'CROSS_REPO_API' || normalized === 'HANDLES_ENDPOINT' || fallbackKind === 'api_endpoint') {
    return 'http_api';
  }
  return IMPACT_EDGE_GROUPS[normalized] || IMPACT_KIND_GROUPS[fallbackKind] || 'call';
}

function renderCrossRepoRow(link) {
  const ctype = link.contract_type || 'http_api';
  const clabel = CONTRACT_LABELS[ctype] || ctype;
  const route = link.api_route || link.endpoint_path || '';
  const clientLine = link.client_line || 1;
  const serverLine = link.server_line || 1;
  return `
    <tr>
      <td><strong>${escapeHtml(link.client_repo || '')}</strong></td>
      <td>${renderDrawerButton(link.client_repo, link.client_file, clientLine, clientLine)}</td>
      <td>
        <span class="contract-badge contract-${escapeHtml(ctype)}">${escapeHtml(clabel)}</span>
        <code>${escapeHtml(route)}</code>
      </td>
      <td><strong>${escapeHtml(link.server_repo || '')}</strong></td>
      <td>${renderDrawerButton(link.server_repo, link.server_file, serverLine, serverLine)}</td>
    </tr>
  `;
}

export function renderCrossRepoLinks() {
  if (!elements.crossRepoApiTbody) return;
  const allLinks = state.crossRepoLinks || [];
  const filterVal = elements.crossRepoFilterType ? elements.crossRepoFilterType.value : 'all';
  const filtered = filterVal === 'all'
    ? allLinks
    : allLinks.filter(l => (l.contract_type || 'http_api') === filterVal);

  if (allLinks.length === 0) {
    elements.crossRepoApiTbody.innerHTML = '<tr><td colspan="5" class="text-center text-muted py-4">No cross-repository API contracts discovered yet. Add frontend and backend repositories to trace contracts.</td></tr>';
    return;
  }
  if (filtered.length === 0) {
    elements.crossRepoApiTbody.innerHTML = '<tr><td colspan="5" class="text-center text-muted py-4">No contracts match the selected contract type filter.</td></tr>';
    return;
  }
  elements.crossRepoApiTbody.innerHTML = filtered.map(renderCrossRepoRow).join('');
}

export async function loadCrossRepoLinks({ strict = false } = {}) {
  try {
    const res = await fetch(`${API_BASE}/api/v1/graph/cross-repo`);
    let data = {};
    try { data = await res.json(); } catch { data = {}; }
    if (!res.ok) throw new Error(data.error || 'Failed to load cross-repository graph');
    state.crossRepoLinks = Array.isArray(data.cross_repo_links) ? data.cross_repo_links : [];
    renderCrossRepoLinks();
  } catch (err) {
    if (strict) throw err;
    console.error(err);
  }
}

function renderSymbolDefCard(def) {
  const loc = renderDrawerButton(def.repo_id, def.file_path, def.line_number, def.line_number);
  const sig = def.signature ? `<pre class="small symbol-sig"><code>${escapeHtml(def.signature)}</code></pre>` : '';
  return `
    <div class="symbol-def-card">
      <div class="symbol-def-header">
        <strong>${escapeHtml(def.name || '')}</strong>
        <span class="badge-openspec">${escapeHtml(def.kind || 'symbol')}</span>
      </div>
      <div class="small text-muted">${escapeHtml(def.repo_id || '')} :: ${loc}</div>
      ${sig}
    </div>
  `;
}

function renderSymbolCallerRow(caller) {
  const line = caller.line_number || 1;
  const location = caller.source_repo && caller.source_file
    ? renderDrawerButton(caller.source_repo, caller.source_file, line, line)
    : `<code>${escapeHtml(caller.source_file || '')}</code>`;
  const edgeBadge = caller.edge_type ? `<span class="badge-chip badge-kind">${escapeHtml(caller.edge_type)}</span>` : '';
  return `
    <div class="symbol-edge-row">
      <span>↳ <strong>${escapeHtml(caller.source_repo || '')}</strong>:</span>
      ${location}
      <span class="text-muted">(${escapeHtml(caller.source_symbol || '')})</span>
      ${edgeBadge}
    </div>
  `;
}

function renderSymbolCalleeRow(callee) {
  const line = callee.line_number || 1;
  const repoBadge = callee.target_repo ? `<span class="text-muted">[${escapeHtml(callee.target_repo)}]</span>` : '';
  const location = callee.target_repo && callee.target_file
    ? renderDrawerButton(callee.target_repo, callee.target_file, line, line)
    : `<span class="text-muted small">L${escapeHtml(line)}</span>`;
  const edgeBadge = callee.edge_type ? `<span class="badge-chip badge-kind">${escapeHtml(callee.edge_type)}</span>` : '';
  return `
    <div class="symbol-edge-row">
      <span>→ <strong>${escapeHtml(callee.target_symbol || '')}</strong></span>
      ${repoBadge}
      ${location}
      ${edgeBadge}
    </div>
  `;
}

function renderSymbolCoChangeRow(cf) {
  const pct = typeof cf.coupling_strength === 'number' ? `${Math.round(cf.coupling_strength * 100)}%` : '';
  const count = cf.co_change_count || cf.shared_ticket_count || 0;
  return `
    <div class="symbol-edge-row">
      <strong>${escapeHtml(cf.repo_id || '')}</strong>:
      ${renderDrawerButton(cf.repo_id, cf.file_path, 1, 1, cf.file_path)}
      ${pct ? `<span class="badge-chip badge-lang">${escapeHtml(pct)} coupling</span>` : ''}
      ${count ? `<span class="text-muted small">(${escapeHtml(count)} commits)</span>` : ''}
      ${cf.cross_repo ? '<span class="badge-chip badge-symbol">cross-repo</span>' : ''}
    </div>
  `;
}

function renderSymbolSection(title, items, emptyMessage, renderItem) {
  const body = items.length === 0
    ? `<div class="text-muted small">${emptyMessage}</div>`
    : items.map(renderItem).join('');
  return `<div class="symbol-section"><h4>${title} (${items.length})</h4>${body}</div>`;
}

export async function handleSymbolSearch() {
  const term = elements.symbolSearchInput.value.trim();
  if (!term) return;

  try {
    elements.symbolDetailView.innerHTML = '<div class="text-muted text-center py-4">Searching symbol graph...</div>';
    const res = await fetch(`${API_BASE}/api/v1/symbols/${encodeURIComponent(term)}`);
    let data = {};
    try { data = await res.json(); } catch { data = {}; }
    if (!res.ok) {
      renderAlertBanner(elements.symbolDetailView, `Symbol Lookup Failed (HTTP ${res.status})`, data.error || 'Unable to inspect symbol.');
      return;
    }

    const defs = Array.isArray(data.definitions) ? data.definitions : [];
    const callers = Array.isArray(data.callers) ? data.callers : [];
    const callees = Array.isArray(data.callees) ? data.callees : [];
    const coChanged = Array.isArray(data.co_changed_files) ? data.co_changed_files : [];

    elements.symbolDetailView.innerHTML = `
      <div class="symbol-sections">
        ${renderSymbolSection('Definitions', defs, 'No definition found for this identifier.', renderSymbolDefCard)}
        ${renderSymbolSection('Callers / Referrers', callers, 'No callers recorded in call graph.', renderSymbolCallerRow)}
        ${renderSymbolSection('Callees', callees, 'No outgoing callees recorded in call graph.', renderSymbolCalleeRow)}
        ${renderSymbolSection('Co-Changed Files', coChanged, 'No co-change history recorded for this symbol.', renderSymbolCoChangeRow)}
      </div>
    `;
  } catch (err) {
    renderAlertBanner(elements.symbolDetailView, 'Symbol Lookup Error', err.message || 'Unknown error');
  }
}

function buildImpactNodeLookup(nodes) {
  const lookup = new Map();
  nodes.forEach(n => {
    lookup.set(`${n.repo_id || ''}:${n.name || ''}`, n);
  });
  return lookup;
}

function groupImpactContracts(nodes, edges) {
  const groups = Object.fromEntries(
    IMPACT_GROUP_META.map(([key, label, badge]) => [key, { label, badge, edges: [], nodes: [] }])
  );
  edges.forEach(edge => {
    groups[classifyImpactContractType(edge.edge_type)].edges.push(edge);
  });
  nodes.forEach(node => {
    const ctype = classifyImpactContractType('', node.kind);
    if (ctype !== 'call' || groups.call.edges.length === 0) {
      groups[ctype].nodes.push(node);
    }
  });
  return groups;
}

function renderImpactEndpointLink(node, lineOverride, prefix) {
  if (!node?.repo_id || !node?.file_path) return '';
  const line = lineOverride || node.line_number || 1;
  return renderDrawerButton(node.repo_id, node.file_path, line, line, `${prefix}: ${node.file_path}:${line}`);
}

function renderImpactEdgeItem(edge, nodeLookup) {
  const srcNode = nodeLookup.get(`${edge.source_repo || ''}:${edge.source_symbol || ''}`);
  const dstNode = nodeLookup.get(`${edge.target_repo || ''}:${edge.target_symbol || ''}`);
  const srcBtn = renderImpactEndpointLink(srcNode, edge.line_number, 'src');
  const dstBtn = renderImpactEndpointLink(dstNode, null, 'dst');
  return `
    <div class="impact-edge-item">
      <div class="impact-edge-meta">
        <span class="badge-chip badge-kind">hop ${escapeHtml(edge.hop ?? 1)} · ${escapeHtml(edge.direction || 'downstream')}</span>
        <span class="badge-chip badge-symbol">${escapeHtml(edge.edge_type || 'CALLS')}</span>
      </div>
      <div>
        <strong>${escapeHtml(edge.source_repo || 'contract')}</strong>:<code>${escapeHtml(edge.source_symbol || '')}</code>
        →
        <strong>${escapeHtml(edge.target_repo || 'contract')}</strong>:<code>${escapeHtml(edge.target_symbol || '')}</code>
      </div>
      <div class="impact-edge-meta text-muted small">${srcBtn}${dstBtn}</div>
    </div>
  `;
}

function renderImpactNodeItem(node) {
  const btn = node.repo_id && node.file_path
    ? renderDrawerButton(node.repo_id, node.file_path, node.line_number || 1, node.line_number || 1)
    : '';
  return `
    <div class="impact-edge-item">
      <div>
        <strong>${escapeHtml(node.repo_id || 'contract')}</strong> · <code>${escapeHtml(node.name || '')}</code>
        <span class="badge-chip badge-kind">${escapeHtml(node.kind || 'node')}</span>
      </div>
      ${btn}
    </div>
  `;
}

function renderImpactGroupBlock(ctype, group, nodeLookup) {
  const itemsHtml = group.edges.length > 0
    ? group.edges.map(edge => renderImpactEdgeItem(edge, nodeLookup)).join('')
    : group.nodes.map(renderImpactNodeItem).join('');
  return `
    <div class="impact-group-block">
      <div class="impact-group-header">
        <span><span class="contract-badge contract-${escapeHtml(ctype)}">${escapeHtml(group.badge)}</span> ${escapeHtml(group.label)}</span>
        <span class="text-muted">${group.edges.length} edges / ${group.nodes.length} nodes</span>
      </div>
      ${itemsHtml}
    </div>
  `;
}

function renderImpactSummaryBar(data, target, depth, counts) {
  const affectedRepos = Array.isArray(data.affected_repos) ? data.affected_repos : [];
  const affectedHtml = affectedRepos.length === 0
    ? '<span class="text-muted">None</span>'
    : affectedRepos.map(r => `<span class="badge-chip badge-lang">${escapeHtml(r)}</span>`).join(' ');
  return `
    <div class="impact-summary-bar">
      <span><strong>Root:</strong> <code>${escapeHtml(data.root || target)}</code></span>
      <span><strong>Depth:</strong> ${escapeHtml(data.depth || depth)}</span>
      <span><strong>Matched Seeds:</strong> ${counts.seeds}</span>
      <span><strong>Nodes:</strong> ${counts.nodes}</span>
      <span><strong>Edges:</strong> ${counts.edges}</span>
      <span><strong>Affected Repos:</strong> ${affectedHtml}</span>
    </div>
  `;
}

function renderImpactSeedsSection(seeds) {
  if (seeds.length === 0) return '';
  const items = seeds.map(s => (s.repo_id && s.file_path
    ? renderDrawerButton(s.repo_id, s.file_path, s.line_number || 1, s.line_number || 1, `${s.repo_id}:${s.name} (${s.kind || 'symbol'})`, 'meta-pill-btn')
    : `<span class="badge-chip badge-symbol">${escapeHtml(s.repo_id || 'contract')}:${escapeHtml(s.name || '')}</span>`
  )).join('');
  return `<div class="symbol-section"><h4>Matched Seeds (${seeds.length})</h4><div class="result-meta-row">${items}</div></div>`;
}

function renderImpactCrossLinksSection(crossLinks) {
  if (crossLinks.length === 0) return '';
  const rows = crossLinks.map(l => `
    <div class="symbol-edge-row">
      <span class="contract-badge contract-${escapeHtml(l.contract_type || 'http_api')}">${escapeHtml(CONTRACT_LABELS[l.contract_type] || l.contract_type || 'HTTP')}</span>
      <strong>${escapeHtml(l.client_repo || '')}</strong>
      ${renderDrawerButton(l.client_repo, l.client_file, l.client_line || 1, l.client_line || 1)}
      → <code>${escapeHtml(l.api_route || '')}</code> →
      <strong>${escapeHtml(l.server_repo || '')}</strong>
      ${renderDrawerButton(l.server_repo, l.server_file, l.server_line || 1, l.server_line || 1)}
    </div>
  `).join('');
  return `<div class="symbol-section filter-header-spaced"><h4>Impacted Cross-Repo Contracts (${crossLinks.length})</h4>${rows}</div>`;
}

function renderImpactView(data, target, depth) {
  const seeds = Array.isArray(data.matched_seeds) ? data.matched_seeds : [];
  const nodes = Array.isArray(data.nodes) ? data.nodes : [];
  const edges = Array.isArray(data.edges) ? data.edges : [];
  const crossLinks = Array.isArray(data.cross_repo_links) ? data.cross_repo_links : [];

  if (seeds.length === 0 && nodes.length === 0 && edges.length === 0) {
    elements.impactDetailView.innerHTML = `<div class="text-muted text-center py-4">No matching symbol, endpoint, event topic, or table found for <code>${escapeHtml(target)}</code>.</div>`;
    return;
  }

  const nodeLookup = buildImpactNodeLookup(nodes);
  const contractGroups = groupImpactContracts(nodes, edges);
  const groupsHtml = Object.entries(contractGroups)
    .filter(([, group]) => group.edges.length > 0 || group.nodes.length > 0)
    .map(([ctype, group]) => renderImpactGroupBlock(ctype, group, nodeLookup))
    .join('');

  elements.impactDetailView.innerHTML = `
    ${renderImpactSummaryBar(data, target, depth, { seeds: seeds.length, nodes: nodes.length, edges: edges.length })}
    ${renderImpactSeedsSection(seeds)}
    <div class="impact-groups-grid">
      ${groupsHtml || '<div class="text-muted small">No traversal edges discovered within selected depth.</div>'}
    </div>
    ${renderImpactCrossLinksSection(crossLinks)}
  `;
}

export async function handleImpactTrace() {
  if (!elements.impactTargetInput || !elements.impactDetailView) return;
  const target = elements.impactTargetInput.value.trim();
  if (!target) return;
  const depth = parseInt(elements.impactDepthSelect?.value || '2', 10) || 2;

  try {
    elements.impactDetailView.innerHTML = '<div class="text-muted text-center py-4">Tracing cross-repository impact graph...</div>';
    const url = `${API_BASE}/api/v1/graph/impact?symbol_or_endpoint=${encodeURIComponent(target)}&depth=${encodeURIComponent(depth)}`;
    const res = await fetch(url);
    let data = {};
    try { data = await res.json(); } catch { data = {}; }
    if (!res.ok) {
      renderAlertBanner(elements.impactDetailView, `Impact Trace Failed (HTTP ${res.status})`, data.error || 'Failed to trace impact.');
      return;
    }
    renderImpactView(data, target, depth);
  } catch (err) {
    renderAlertBanner(elements.impactDetailView, 'Impact Trace Error', err.message || 'Unknown error');
  }
}

export function setupGraphListeners() {
  if (elements.crossRepoFilterType) {
    elements.crossRepoFilterType.addEventListener('change', renderCrossRepoLinks);
  }
  elements.btnSearchSymbol.addEventListener('click', handleSymbolSearch);
  elements.symbolSearchInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      handleSymbolSearch();
    }
  });
  if (elements.btnTraceImpact) {
    elements.btnTraceImpact.addEventListener('click', handleImpactTrace);
  }
  if (elements.impactTargetInput) {
    elements.impactTargetInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        handleImpactTrace();
      }
    });
  }
}
