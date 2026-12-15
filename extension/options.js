function load() {
  chrome.storage.sync.get(['handlApiBase', 'handlApiKey'], (cfg) => {
    document.getElementById('apiBase').value = cfg.handlApiBase || '';
    document.getElementById('apiKey').value = cfg.handlApiKey || '';
  });
}

document.getElementById('save').addEventListener('click', () => {
  const apiBase = document.getElementById('apiBase').value.trim().replace(/\/+$/, '');
  const apiKey = document.getElementById('apiKey').value.trim();
  chrome.storage.sync.set({ handlApiBase: apiBase, handlApiKey: apiKey }, () => {
    document.getElementById('status').textContent = 'Saved.';
  });
});

load();
