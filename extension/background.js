const DEFAULT_PORTS = [8000, 8001, 8080, 3000];
let DISTILLERY_URL = 'http://localhost:8000';
let distilleryTabId = null;
let _detectedUrl = null;
let _lastDetectionTime = 0;
const DETECTION_CACHE_MS = 30000;

async function detectDistilleryBinary() {
  if (_detectedUrl && (Date.now() - _lastDetectionTime) < DETECTION_CACHE_MS) {
    console.log('[Distillery] Using cached server URL:', _detectedUrl);
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 1000);
    try {
      const response = await fetch(`${_detectedUrl}/health`, { signal: controller.signal, mode: 'cors' });
      if (response.ok) return _detectedUrl;
    } catch {}
    finally { clearTimeout(timeout); }
    _detectedUrl = null;
  }

  console.log('[Distillery] Scanning for server on ports:', DEFAULT_PORTS);
  const checks = [];
  for (const port of DEFAULT_PORTS) {
    for (const host of ['127.0.0.1', 'localhost']) {
      const url = `http://${host}:${port}`;
      checks.push((async () => {
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 1500);
        try {
          const response = await fetch(`${url}/health`, { signal: controller.signal, mode: 'cors' });
          if (response.ok) return url;
        } catch {}
        finally { clearTimeout(timeout); }
        return null;
      })());
    }
  }

  const results = await Promise.allSettled(checks);
  for (const r of results) {
    if (r.status === 'fulfilled' && r.value) {
      _detectedUrl = r.value;
      _lastDetectionTime = Date.now();
      console.log('[Distillery] Found server at', r.value);
      return r.value;
    }
  }
  console.log('[Distillery] No server found');
  return null;
}

async function initDistilleryUrl() {
  const result = await chrome.storage.sync.get(['distilleryUrl']);
  const detected = await detectDistilleryBinary();
  if (detected) {
    DISTILLERY_URL = detected;
    chrome.storage.sync.set({ distilleryUrl: detected, autoDetected: true });
  } else if (result.distilleryUrl) {
    DISTILLERY_URL = result.distilleryUrl;
  }
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({
    id: 'send-to-distillery',
    title: 'Send to Distillery',
    contexts: ['link', 'page']
  });
  initDistilleryUrl();
});

self.addEventListener('activate', () => {
  initDistilleryUrl();
});

async function openOrFocusDistilleryTab(baseUrl, encodedUrl) {
  const distilleryUrl = `${baseUrl}/#url=${encodedUrl}&queue=1`;
  if (distilleryTabId !== null) {
    try {
      await chrome.tabs.get(distilleryTabId);
      await chrome.tabs.update(distilleryTabId, { url: distilleryUrl, active: true });
      const tab = await chrome.tabs.get(distilleryTabId);
      await chrome.windows.update(tab.windowId, { focused: true });
      return;
    } catch {}
  }
  const tab = await chrome.tabs.create({ url: distilleryUrl });
  distilleryTabId = tab.id;
}

async function sendToDistillery(info) {
  const url = info.linkUrl || info.pageUrl;
  if (!url || url.startsWith('chrome://') || url.startsWith('chrome-extension://')) {
    return;
  }

  const detected = await detectDistilleryBinary();
  if (detected) {
    DISTILLERY_URL = detected;
    chrome.storage.sync.set({ distilleryUrl: detected, autoDetected: true });
  }
  const baseUrl = detected || DISTILLERY_URL;

  if (!detected) {
    chrome.notifications.create({
      type: 'basic',
      iconUrl: 'icons/icon48.png',
      title: 'Distillery',
      message: `Server not found. Make sure Distillery is running on ${baseUrl}.`
    });
  }

  const encodedUrl = encodeURIComponent(url);

  openOrFocusDistilleryTab(baseUrl, encodedUrl);

  try {
    const response = await fetch(`${baseUrl}/queue`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url })
    });
    if (response.ok) {
      const data = await response.json();
      console.log('[Distillery] Queued:', data.title);
    }
  } catch (err) {
    console.log('[Distillery] /queue call failed (non-fatal):', err.message);
  }
}

chrome.contextMenus.onClicked.addListener((info, tab) => {
  if (info.menuItemId === 'send-to-distillery') {
    sendToDistillery(info);
  }
});

// Listen for URL updates from options page
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message.type === 'updateUrl') {
    DISTILLERY_URL = message.url;
    chrome.storage.sync.set({ distilleryUrl: message.url });
    sendResponse({ success: true });
  }
});
