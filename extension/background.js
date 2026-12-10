// Background: click → scrape tab → POST. Optional hands-free auto-sync of open tabs.

const HANDL_ORIGIN = 'https://handl-os-production.up.railway.app';
const CRM_HINTS = /salesforce|hubspot|service.?titan|jobnimbus|roofr|pipedrive|close\.com|zoho|dynamics|accu|onedraw|lightreach/i;

async function postRows(payload) {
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
  return res && res.ok;
}

async function scrapeTab(tab) {
  if (!tab || tab.id == null) return { rows: [], url: tab && tab.url, title: tab && tab.title };
  const payload = await chrome.tabs.sendMessage(tab.id, { type: 'handl-extract' }).catch(() => null);
  return payload || { rows: [], url: tab.url, title: tab.title };
}

async function sendActiveToHandl() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const payload = await scrapeTab(tab);
  if (!payload.rows.length) {
    chrome.action.setBadgeText({ text: '0' });
    return;
  }
  const ok = await postRows(payload);
  chrome.action.setBadgeText({ text: ok ? '✓' : '!' });
  chrome.action.setBadgeBackgroundColor({ color: ok ? '#10b981' : '#ef4444' });
  setTimeout(() => chrome.action.setBadgeText({ text: '' }), 2500);
}

async function autoSyncOpenTabs() {
  const { handlAutoSync } = await chrome.storage.local.get('handlAutoSync');
  if (!handlAutoSync) return;
  const tabs = await chrome.tabs.query({});
  let total = 0;
  for (const tab of tabs) {
    if (!tab.url || !CRM_HINTS.test(tab.url)) continue;
    if (/handl-os-production/.test(tab.url)) continue;
    const payload = await scrapeTab(tab);
    if (!payload.rows.length) continue;
    if (await postRows(payload)) total += payload.rows.length;
  }
  if (total > 0) {
    chrome.action.setBadgeText({ text: '↻' });
    chrome.action.setBadgeBackgroundColor({ color: '#6366f1' });
    setTimeout(() => chrome.action.setBadgeText({ text: '' }), 2500);
  }
}

chrome.action.onClicked.addListener(sendActiveToHandl);

chrome.alarms.create('handl-autosync', { periodInMinutes: 10 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === 'handl-autosync') autoSyncOpenTabs();
});

// first install: default auto-sync on
chrome.runtime.onInstalled.addListener(() => {
  chrome.storage.local.get('handlAutoSync').then((s) => {
    if (s.handlAutoSync === undefined) chrome.storage.local.set({ handlAutoSync: true });
  });
});
