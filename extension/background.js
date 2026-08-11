// Service worker: the only place allowed to talk to the AJAP bridge.
// Content scripts are subject to the page's CORS policy; the service worker
// uses the extension's host_permissions instead, so localhost calls work on
// every ATS regardless of their headers — and the bridge does not have to
// grant CORS to the personal routes a web page must never read.

const DEFAULT_PORT = 38765;
let bridgeBase = null;     // "http://127.0.0.1:<port>", resolved lazily

// AJAP writes the port it bound to into bridge_port.json next to this file
// before it opens the browser, so changing the port in Settings needs no edit
// here. Re-read after any failed call: AJAP may have restarted on a new port.
async function base() {
  if (bridgeBase) return bridgeBase;
  let port = DEFAULT_PORT;
  try {
    const res = await fetch(chrome.runtime.getURL("bridge_port.json"),
                            { cache: "no-store" });
    if (res.ok) {
      const cfg = await res.json();
      if (cfg && Number(cfg.port) > 0) port = Number(cfg.port);
    }
  } catch (e) { /* no file yet: AJAP has never run; use the default */ }
  bridgeBase = "http://127.0.0.1:" + port;
  return bridgeBase;
}

async function request(path, init) {
  try {
    const res = await fetch((await base()) + path, init);
    if (!res.ok) throw new Error(path + " -> " + res.status);
    return res;
  } catch (e) {
    bridgeBase = null;
    throw e;
  }
}

async function call(path, body) {
  const res = await request(path, {
    method: body === undefined ? "GET" : "POST",
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return res.json();
}

// A document from the bridge, as base64 plus its name and type. A content
// script cannot read a local file, but it can build a File from bytes.
async function fetchFile(kind, listingId) {
  const q = listingId ? "?listing=" + encodeURIComponent(listingId) : "";
  const res = await request("/file/" + encodeURIComponent(kind) + q);
  const bytes = new Uint8Array(await res.arrayBuffer());
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000)
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return {
    name: res.headers.get("X-Filename") || kind,
    type: res.headers.get("Content-Type") || "application/octet-stream",
    data: btoa(binary),
  };
}

// Chrome serves an unpacked extension's cached scripts until the extension is
// reloaded by hand on chrome://extensions. So: the bridge reports the version
// sitting on disk, and the moment it differs from the version we were loaded
// with, we reload ourselves. Bumping manifest.json's "version" is all it takes
// to ship a content-script change. Throttled: every open tab polls /job, and
// one version check per poll per tab is pure noise.
const VERSION_CHECK_MS = 30000;
let lastVersionCheck = 0;

async function reloadIfStale() {
  if (Date.now() - lastVersionCheck < VERSION_CHECK_MS) return;
  lastVersionCheck = Date.now();
  try {
    const disk = await call("/ext/version");
    const running = chrome.runtime.getManifest().version;
    if (disk && disk.version && disk.version !== running) {
      console.log("AJAP: on-disk %s != running %s; reloading", disk.version, running);
      chrome.runtime.reload();
    }
  } catch (e) { /* AJAP not running is the normal case */ }
}

// A reload orphans the content scripts in every open tab: they keep running
// but can no longer reach this worker. Inject fresh copies so a tab that was
// mid-application (or parked for review) keeps answering.
async function reinjectOpenTabs() {
  let tabs = [];
  try {
    tabs = await chrome.tabs.query({ url: ["http://*/*", "https://*/*"] });
  } catch (e) { return; }
  for (const tab of tabs) {
    const target = { tabId: tab.id, allFrames: true };
    try {
      await chrome.scripting.executeScript({ target, files: ["guard_main.js"],
                                             world: "MAIN" });
      // The page half of "stay awake" too, or an open job's tab would be
      // told to stay awake with nobody there to hear it.
      await chrome.scripting.executeScript({ target, files: ["awake_main.js"],
                                             world: "MAIN" });
      // Lets the fresh copy past the once-per-page flag its orphaned
      // predecessor may have left in the shared isolated world.
      await chrome.scripting.executeScript({
        target, func: () => { window.__ajapReinject = true; } });
      await chrome.scripting.executeScript({ target, files: ["content.js"] });
    } catch (e) { /* chrome:// pages, the web store, discarded tabs */ }
  }
}

// Tabs of jobs AJAP is done with (submitted, skipped, archived, deleted):
// the bridge queues {host, key} targets and we close every tab on that host
// whose URL holds the key as a whole token ("5123" is not "/jobs/15123/").
// Checked on the poll every page already makes, so no timer has to outlive
// the worker. A window whose last tab goes closes with it.
const CLOSE_CHECK_MS = 3000;
let lastCloseCheck = 0;

function tabMatches(url, target) {
  let host;
  try { host = new URL(url).hostname.toLowerCase(); } catch (e) { return false; }
  const want = String(target.host || "").toLowerCase().replace(/^www\./, "");
  host = host.replace(/^www\./, "");
  if (!want || !(host === want || host.endsWith("." + want))) return false;
  const key = String(target.key || "");
  if (key.length < 4) return false;
  for (let i = url.indexOf(key); i >= 0; i = url.indexOf(key, i + 1)) {
    const before = url.charAt(i - 1), after = url.charAt(i + key.length);
    if (!/[A-Za-z0-9]/.test(before) && !/[A-Za-z0-9]/.test(after)) return true;
  }
  return false;
}

async function closeFinishedTabs() {
  if (Date.now() - lastCloseCheck < CLOSE_CHECK_MS) return;
  lastCloseCheck = Date.now();
  let targets = [];
  try {
    targets = ((await call("/ext/close", {})) || {}).targets || [];
  } catch (e) { return; }      // AJAP not running, or an older AJAP
  if (!targets.length) return;
  let tabs = [];
  try {
    tabs = await chrome.tabs.query({ url: ["http://*/*", "https://*/*"] });
  } catch (e) { return; }
  for (const tab of tabs) {
    if (!targets.some((t) => tabMatches(tab.url || "", t))) continue;
    try { await chrome.tabs.remove(tab.id); } catch (e) { /* already gone */ }
  }
}

// Service workers are torn down when idle, so this runs on each cold start
// rather than on a timer we would not be alive to service.
reloadIfStale();
chrome.runtime.onStartup.addListener(reloadIfStale);
chrome.runtime.onInstalled.addListener((details) => {
  if (details.reason === "install" || details.reason === "update") reinjectOpenTabs();
  reloadIfStale();
});

// Which tab (and frame) a message came from, and the tab that opened it.
// The bridge follows a job from page to page by tab rather than by URL: an
// Apply button that redirects to another site, or opens the employer's ATS in
// a new tab, is still the same application.
function where(sender) {
  const tab = (sender && sender.tab) || {};
  return { tab: tab.id == null ? -1 : tab.id,
           frame: sender && sender.frameId != null ? sender.frameId : -1,
           opener: tab.openerTabId == null ? -1 : tab.openerTabId };
}

// The URL each tab's current page load began at. onBeforeNavigate sees the
// address before server redirects; a client-side redirect (a script or meta
// refresh on the way) keeps the start of its chain. In session storage: the
// worker is torn down between events and would forget.
const pendingNav = {};
async function navStart(tab) {
  if (tab < 0 || !chrome.storage || !chrome.storage.session) return "";
  try {
    const key = "nav" + tab;
    return (await chrome.storage.session.get(key))[key] || "";
  } catch (e) { return ""; }
}
if (chrome.webNavigation) {
  chrome.webNavigation.onBeforeNavigate.addListener((d) => {
    if (d.frameId === 0) pendingNav[d.tabId] = d.url;
  });
  chrome.webNavigation.onCommitted.addListener(async (d) => {
    if (d.frameId !== 0 || !chrome.storage || !chrome.storage.session) return;
    const key = "nav" + d.tabId;
    const chained = (d.transitionQualifiers || []).includes("client_redirect");
    if (chained && await navStart(d.tabId)) return;
    try {
      await chrome.storage.session.set({ [key]: pendingNav[d.tabId] || d.url });
    } catch (e) { /* storage full or unavailable: only a lost hint */ }
    delete pendingNav[d.tabId];
  });
}

const ROUTES = {
  plan: (p) => call("/plan", p),
  report: (p) => call("/report", p),
  match: (p) => call("/match", p),
  job: async (_p, s) => {
    const w = where(s);
    const data = await call(`/job?tab=${w.tab}&frame=${w.frame}&opener=${w.opener}`);
    // Where this tab's page load started, before any redirect: a posting
    // link that redirects (boards.greenhouse.io -> the employer's site) is
    // still the job AJAP opened.
    if (data && w.frame === 0) data.origin = await navStart(w.tab);
    return data;
  },
  claim: (p, s) => call("/claim", Object.assign({}, p, where(s))),
  // A timer here is not throttled when the page is hidden; one in a
  // background tab can be held back for a minute (see content.js sleep).
  sleep: (p) => new Promise((resolve) =>
    setTimeout(() => resolve({}), Math.min(Number(p && p.ms) || 0, 30000))),
  command: (p) => call("/command?token=" + encodeURIComponent((p && p.token) || "")),
  command_result: (p) => call("/command_result", p),
  file: (p) => fetchFile(p.kind, p.listing_id),
  // What the tab looks like, for ajap/pilot.py. Only the tab in front of its
  // window can be captured; a job's window has just the one.
  screenshot: (_p, s) => new Promise((resolve) => {
    const tab = (s && s.tab) || {};
    if (tab.active === false) return resolve({ error: "the job's tab is not in front" });
    try {
      chrome.tabs.captureVisibleTab(tab.windowId, { format: "jpeg", quality: 55 }, (url) => {
        const err = chrome.runtime.lastError;
        resolve(err || !url ? { error: String((err && err.message) || "no image") }
                            : { image: url });
      });
    } catch (e) { resolve({ error: String(e) }); }
  }),
};

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.type === "job") {                 // the poll every page already makes
    reloadIfStale();
    closeFinishedTabs();
  }
  const route = ROUTES[msg.type];
  if (!route) {
    sendResponse({ ok: false, error: "unknown message" });
    return false;
  }
  route(msg.payload, sender)
    .then((data) => sendResponse({ ok: true, data }))
    // AJAP not running is the normal case on most pages; stay silent.
    .catch((e) => sendResponse({ ok: false, error: String(e) }));
  return true; // keep the channel open for the async reply
});
