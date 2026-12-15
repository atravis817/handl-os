// Background: live sync of every open CRM/mail tab. Bearer API key, no cookies.

const CRM_HINTS = /salesforce|hubspot|service.?titan|jobnimbus|roofr|pipedrive|close\.com|zoho|dynamics|accu|onedraw|lightreach|outlook|office\.com|mail\.google|gmail/i;

function handlConfig() {
  return new Promise((resolve) => {
    chrome.storage.sync.get(['handlApiBase', 'handlApiKey'], (cfg) => resolve({
      base: (cfg.handlApiBase || '').replace(/\/+$/, ''),
      key: cfg.handlApiKey || '',
    }));
  });
}

async function postRows(payload) {
  const { base, key } = await handlConfig();
  if (!base || !key) return false;
  const res = await fetch(base + '/import/page', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'Authorization': 'Bearer ' + key,
    },
    body: JSON.stringify(payload),
  }).catch(() => null);
  return res && res.ok;
}

async function scrapeTab(tab) {
  if (!tab || tab.id == null) return { rows: [], url: tab && tab.url, title: tab && tab.title };
  const payload = await chrome.tabs.sendMessage(tab.id, { type: 'handl-extract' }).catch(() => null);
  return payload || { rows: [], url: tab.url, title: tab.title };
}

async function syncTab(tab) {
  if (!tab || !tab.url || !CRM_HINTS.test(tab.url)) return 0;
  if (/handl-os-production/.test(tab.url)) return 0;
  const payload = await scrapeTab(tab);
  if (!payload.rows.length) return 0;
  payload.captured_at = new Date().toISOString();
  return (await postRows(payload)) ? payload.rows.length : 0;
}

async function syncAllOpen() {
  const tabs = await chrome.tabs.query({});
  let total = 0;
  for (const tab of tabs) total += await syncTab(tab);
  return total;
}

async function sendActiveToHandl() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const n = await syncTab(tab);
  chrome.action.setBadgeText({ text: n ? '✓' : '0' });
  chrome.action.setBadgeBackgroundColor({ color: n ? '#10b981' : '#6366f1' });
  setTimeout(() => chrome.action.setBadgeText({ text: '' }), 1800);
}

chrome.action.onClicked.addListener(sendActiveToHandl);

// Live: whenever a CRM/mail tab finishes loading or becomes active
chrome.tabs.onUpdated.addListener((tabId, info, tab) => {
  if (info.status === 'complete') syncTab(tab);
});
chrome.tabs.onActivated.addListener(async ({ tabId }) => {
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  syncTab(tab);
});

// Fallback sweep
chrome.alarms.create('handl-autosync', { periodInMinutes: 5 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === 'handl-autosync') syncAllOpen();
});
