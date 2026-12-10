// Handl Sync — scrape list/table rows from the active tab and POST to Handl.
// Uses the user's own browser session. No API keys.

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
  // list-view fallback: role=gridrow / common CRM list rows
  if (!rows.length) {
    document.querySelectorAll('[role="row"], .list-view-row, .data-grid-row').forEach((r) => {
      const cells = Array.from(r.querySelectorAll('[role="gridcell"], [role="cell"], td'))
        .map((c) => (c.innerText || '').trim())
        .filter(Boolean);
      if (cells.length >= 2) rows.push({ row: cells.join(' | ') });
    });
  }
  return rows;
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg && msg.type === 'handl-extract') {
    sendResponse({
      title: document.title,
      url: location.href,
      rows: extractRows().slice(0, 500),
    });
  }
  return true;
});
