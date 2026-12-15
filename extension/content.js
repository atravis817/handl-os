// Handl Sync — live capture from whatever is open in the OS browser.
// Tables/list views stream to Handl as they change. No CSV.

function extractRows() {
  const rows = [];
  const tables = document.querySelectorAll('table');
  tables.forEach((table) => {
    const headers = Array.from(table.querySelectorAll('thead th, tr:first-child th, tr:first-child td'))
      .map((th) => (th.innerText || '').trim());
    if (!headers.length) return;
    table.querySelectorAll('tbody tr, tr').forEach((tr) => {
      const cells = Array.from(tr.querySelectorAll('td')).map((td) => (td.innerText || '').trim());
      if (!cells.length || cells.length < 2) return;
      const obj = {};
      headers.forEach((h, i) => {
        if (h) obj[h] = cells[i] || '';
      });
      rows.push(obj);
    });
  });
  if (!rows.length) {
    document.querySelectorAll('[role="row"], .list-view-row, .data-grid-row, .slds-truncate').forEach((r) => {
      const cells = Array.from(r.querySelectorAll('[role="gridcell"], [role="cell"], td'))
        .map((c) => (c.innerText || '').trim())
        .filter(Boolean);
      if (cells.length >= 2) rows.push({ row: cells.join(' | ') });
    });
  }
  return rows;
}

function postToHandl(payload) {
  try {
    chrome.storage.sync.get(['handlApiBase', 'handlApiKey'], (cfg) => {
      const base = (cfg.handlApiBase || '').replace(/\/+$/, '');
      const key = cfg.handlApiKey || '';
      if (!base || !key) return;
      fetch(base + '/import/page', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Authorization': 'Bearer ' + key,
        },
        body: JSON.stringify(payload),
      }).catch(() => {});
    });
  } catch (e) {}
}

let __lastSig = '';
let __debounce = null;

function syncNow() {
  const rows = extractRows().slice(0, 500);
  if (!rows.length) return;
  const sig = rows.length + ':' + JSON.stringify(rows[0] || {}).slice(0, 120);
  if (sig === __lastSig) return;
  __lastSig = sig;
  postToHandl({
    id: 'browser_session',
    source_url: location.href,
    source_title: document.title,
    rows,
    captured_at: new Date().toISOString(),
  });
}

// Live: keep whatever is open in sync as the user works
const mo = new MutationObserver(() => {
  clearTimeout(__debounce);
  __debounce = setTimeout(syncNow, 1200);
});
mo.observe(document.documentElement, { childList: true, subtree: true });
window.addEventListener('focus', syncNow);
setTimeout(syncNow, 1500);

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg && msg.type === 'handl-extract') {
    const rows = extractRows().slice(0, 500);
    sendResponse({ title: document.title, url: location.href, rows });
  }
  return true;
});
