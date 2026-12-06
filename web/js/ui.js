/**
 * Shared UI helpers, safe HTML rendering, clipboard actions, and Code Drawer inspector.
 */

import { API_BASE, elements, state } from './state.js';

export function escapeHtml(str) {
  return String(str).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function normalizePositiveLine(value, fallback = 1) {
  const num = Number(value);
  return Number.isFinite(num) && num >= fallback ? Math.trunc(num) : fallback;
}

export function renderDrawerButton(repoId, filePath, startLine = 1, endLine = startLine, labelText = null, extraClass = '') {
  const safeStart = normalizePositiveLine(startLine, 1);
  const safeEnd = normalizePositiveLine(endLine, safeStart);
  const display = labelText !== null ? labelText : `${filePath}:${safeStart}`;
  const cls = extraClass ? `btn-link js-open-drawer ${extraClass}` : 'btn-link js-open-drawer';
  return `<button type="button" class="${cls}" data-repo-id="${escapeHtml(repoId || '')}" data-file-path="${escapeHtml(filePath || '')}" data-start-line="${safeStart}" data-end-line="${safeEnd}">${escapeHtml(display)}</button>`;
}

async function copyViaClipboardAPI(text) {
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    return false;
  }
  return false;
}

function copyViaExecCommand(text) {
  try {
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.className = 'sr-only';
    document.body.appendChild(area);
    area.select();
    const copied = document.execCommand('copy');
    area.remove();
    return copied;
  } catch {
    return false;
  }
}

function flashButtonLabel(buttonEl, successLabel) {
  const original = buttonEl.dataset.originalLabel || buttonEl.textContent;
  buttonEl.dataset.originalLabel = original;
  buttonEl.textContent = successLabel;
  if (buttonEl._copyTimer) clearTimeout(buttonEl._copyTimer);
  buttonEl._copyTimer = setTimeout(() => {
    buttonEl.textContent = original;
  }, 1500);
}

export async function copyTextWithFeedback(text, buttonEl = null, successLabel = 'Copied') {
  const copied = (await copyViaClipboardAPI(text)) || copyViaExecCommand(text);
  if (buttonEl && copied) {
    flashButtonLabel(buttonEl, successLabel);
  }
  return copied;
}

export function renderAlertBanner(container, title, message, variant = 'error') {
  if (!container) return;
  const cls = variant === 'busy' ? 'alert-banner alert-busy' : 'alert-banner alert-error';
  container.innerHTML = `
    <div class="${cls}" role="alert">
      <strong>${escapeHtml(title)}</strong>
      <span>${escapeHtml(message)}</span>
    </div>
  `;
}

export function transferStatus(target, message, error = false) {
  target.textContent = message;
  target.classList.toggle('is-error', error);
}

export async function checkedJSON(url, options) {
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}

function createCodeLineRow(lineText, lineNo, highlighted) {
  const row = document.createElement('div');
  row.className = highlighted ? 'code-line is-highlighted' : 'code-line';
  const numEl = document.createElement('span');
  numEl.className = 'code-line-num';
  numEl.textContent = String(lineNo);
  const textEl = document.createElement('span');
  textEl.className = 'code-line-text';
  textEl.textContent = lineText.length > 0 ? lineText : ' ';
  row.append(numEl, textEl);
  return row;
}

export function renderDrawerLines(lines, start, end) {
  const fragment = document.createDocumentFragment();
  let firstHighlighted = null;
  lines.forEach((lineText, idx) => {
    const lineNo = idx + 1;
    const highlighted = lineNo >= start && lineNo <= end;
    const row = createCodeLineRow(lineText, lineNo, highlighted);
    if (highlighted && !firstHighlighted) firstHighlighted = row;
    fragment.append(row);
  });
  elements.drawerCodeContent.replaceChildren(fragment);

  if (firstHighlighted && typeof firstHighlighted.scrollIntoView === 'function') {
    firstHighlighted.scrollIntoView({ block: 'center', behavior: 'smooth' });
  }
}

export async function openFileInDrawer(repoId, filePath, startLine = 1, endLine = 1) {
  const start = Math.max(1, parseInt(startLine, 10) || 1);
  const end = Math.max(start, parseInt(endLine, 10) || start);
  state.drawer = { repoId, filePath, startLine: start, endLine: end, lines: [], content: '' };

  try {
    elements.drawerRepoBadge.textContent = repoId;
    elements.drawerFilePath.textContent = `${filePath}:${start}-${end}`;
    elements.drawerFilePath.title = `${repoId}/${filePath}:${start}-${end}`;

    const loading = document.createElement('div');
    loading.className = 'text-muted text-center py-4';
    loading.textContent = 'Loading file content...';
    elements.drawerCodeContent.replaceChildren(loading);
    elements.codeDrawer.classList.remove('hidden');

    const res = await fetch(`${API_BASE}/api/v1/file?repo_id=${encodeURIComponent(repoId)}&path=${encodeURIComponent(filePath)}`);
    let data = {};
    try { data = await res.json(); } catch { data = {}; }
    if (!res.ok) throw new Error(data.error || `Failed to fetch file (HTTP ${res.status})`);

    const content = typeof data.content === 'string' ? data.content : '';
    const lines = content.split('\n');
    state.drawer.content = content;
    state.drawer.lines = lines;
    renderDrawerLines(lines, start, end);
  } catch (err) {
    const errDiv = document.createElement('div');
    errDiv.className = 'text-error';
    errDiv.textContent = `Error: ${err.message}`;
    elements.drawerCodeContent.replaceChildren(errDiv);
  }
}

function getDrawerSelectionText() {
  const selected = window.getSelection ? window.getSelection().toString() : '';
  if (selected) return selected;
  if (state.drawer.endLine > state.drawer.startLine && state.drawer.lines.length > 0) {
    return state.drawer.lines.slice(state.drawer.startLine - 1, state.drawer.endLine).join('\n');
  }
  return state.drawer.content;
}

export function setupDrawerListeners() {
  elements.btnCloseDrawer.addEventListener('click', () => {
    elements.codeDrawer.classList.add('hidden');
  });
  if (elements.btnCopyDrawerPath) {
    elements.btnCopyDrawerPath.addEventListener('click', () => {
      if (state.drawer.filePath) {
        copyTextWithFeedback(state.drawer.filePath, elements.btnCopyDrawerPath);
      }
    });
  }
  if (elements.btnCopyDrawerSelection) {
    elements.btnCopyDrawerSelection.addEventListener('click', () => {
      const textToCopy = getDrawerSelectionText();
      if (textToCopy) copyTextWithFeedback(textToCopy, elements.btnCopyDrawerSelection);
    });
  }
  document.addEventListener('click', (event) => {
    const drawerBtn = event.target.closest('.js-open-drawer');
    if (!drawerBtn) return;
    const repoId = drawerBtn.dataset.repoId;
    const filePath = drawerBtn.dataset.filePath;
    if (!repoId || !filePath) return;
    const startLine = parseInt(drawerBtn.dataset.startLine || '1', 10) || 1;
    const endLine = parseInt(drawerBtn.dataset.endLine || String(startLine), 10) || startLine;
    openFileInDrawer(repoId, filePath, startLine, endLine);
  });
}
