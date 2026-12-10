// Background: one click → scrape tab → POST to Handl import.

const HANDL_ORIGIN = 'https://handl-os-production.up.railway.app';

async function sendToHandl() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab || tab.id == null) return;

  const payload = await chrome.tabs.sendMessage(tab.id, { type: 'handl-extract' }).catch(() => null);
  if (!payload || !payload.rows || !payload.rows.length) {
    chrome.action.setBadgeText({ text: '0' });
    return;
  }

  const res = await fetch(HANDL_ORIGIN + '/import/page', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'include',
    body: JSON.stringify({
      id: 'browser_session',
      source_url: payload.url,
      source_title: payload.title,
      rows: payload.rows,
    }),
  }).catch(() => null);

  const ok = res && res.ok;
  chrome.action.setBadgeText({ text: ok ? '✓' : '!' });
  chrome.action.setBadgeBackgroundColor({ color: ok ? '#10b981' : '#ef4444' });
  setTimeout(() => chrome.action.setBadgeText({ text: '' }), 2500);
}

chrome.action.onClicked.addListener(sendToHandl);
