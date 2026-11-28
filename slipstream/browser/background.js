"use strict";

const api = globalThis.browser ?? chrome;
const host = "com.slipstream.downloads";
const mediaByTab = new Map();

function downloadable(url) {
  try {
    return ["https:", "http:", "ftp:", "ftps:", "mms:"].includes(new URL(url).protocol);
  } catch {
    return false;
  }
}

async function handoff(entries, tab) {
  if (await api.permissions.contains({ permissions: ["cookies"] })) {
    const stores = api.cookies.getAllCookieStores ? await api.cookies.getAllCookieStores() : [];
    const storeId = stores.find(store => store.tabIds.includes(tab?.id))?.id;
    await Promise.all(entries.map(async entry => {
      if (entry.media || !/^https?:/.test(entry.url)) return;
      try {
        const cookies = await api.cookies.getAll({ url: entry.url, ...(storeId && { storeId }) });
        entry.cookie = cookies.filter(cookie => !cookie.partitionKey && !cookie.firstPartyDomain)
          .map(cookie => cookie.name + "=" + cookie.value).join("; ").slice(0, 8192);
      } catch {
        // Permission can change while a handoff is in progress.
      }
    }));
  }
  const response = await api.runtime.sendNativeMessage(host, { entries });
  if (response.error) throw new Error(response.error);
  return response;
}

api.runtime.onInstalled.addListener(() => {
  api.contextMenus.create({ id: "link", title: "Download with Slipstream", contexts: ["link", "image", "audio", "video"] });
  api.contextMenus.create({ id: "all", title: "Download links with Slipstream", contexts: ["page"] });
});

function status(tab, label, title) {
  if (tab?.id == null) return;
  api.action.setBadgeText({ tabId: tab.id, text: label });
  api.action.setTitle({ tabId: tab.id, title });
}

async function pageLinks(tab) {
  const [{ result }] = await api.scripting.executeScript({
    target: { tabId: tab.id },
    func: () => ({
      links: [...new Set([...document.querySelectorAll("a[href], area[href]")].map(link => link.href))].slice(0, 300),
      streams: [...new Set([...document.querySelectorAll("video, audio, video source, audio source")]
        .map(media => media.currentSrc || media.src).filter(Boolean))].slice(0, 40),
    }),
  });
  return result;
}

api.contextMenus.onClicked.addListener(async (info, tab) => {
  try {
    const links = info.menuItemId === "all" ? (await pageLinks(tab)).links : [info.linkUrl || info.srcUrl];
    const entries = links.filter(downloadable).map(url => ({ url, referer: info.pageUrl }));
    if (!entries.length) throw new Error("No supported download links on this page.");
    await handoff(entries, tab);
    status(tab, "✓", "Sent to Slipstream");
  } catch (error) {
    status(tab, "!", error.message);
  }
});

api.downloads?.onCreated?.addListener(async item => {
  if (!downloadable(item.url) || item.incognito || item.state !== "in_progress"
    || ["127.0.0.1", "localhost", "[::1]"].includes(new URL(item.url).hostname)) return;
  const { automatic } = await api.storage.local.get("automatic");
  if (!automatic) return;
  try {
    await api.downloads.pause(item.id);
  } catch {
    return;
  }
  try {
    const path = (item.filename || "").split(/[\\/]/).pop();
    await handoff([{ url: item.finalUrl || item.url, name: path || "", referer: item.referrer || "", automatic: true }]);
    await api.downloads.cancel(item.id);
  } catch {
    await api.downloads.resume(item.id).catch(() => {});
  }
});

api.runtime.onMessage.addListener((message, sender, reply) => {
  if (sender.id !== api.runtime.id) return;
  if (message.type === "capture-link" && !api.downloads?.onCreated) {
    async function captureLink() {
      if (sender.tab?.id == null || sender.tab.incognito || message.private || !downloadable(message.url)
          || !/^https?:/.test(sender.url || "") || !/^https?:/.test(message.url)) {
        throw new Error("Safari could not hand off this link.");
      }
      const { automatic } = await api.storage.local.get("automatic");
      if (!automatic) throw new Error("Automatic handoff is off.");
      const referrer = new URL(sender.url);
      const target = new URL(message.url);
      referrer.hash = "";
      const referer = message.referrer && referrer.origin === target.origin ? referrer.href : "";
      return handoff([{ url: target.href, name: message.name || "", referer, automatic: true }], sender.tab);
    }
    captureLink().then(reply, error => reply({ error: error.message }));
    return true;
  }
  if (!sender.url?.startsWith(api.runtime.getURL(""))) return;
  async function answer() {
    const [tab] = await api.tabs.query({ active: true, currentWindow: true });
    if (message.type === "send") return handoff(message.entries, tab);
    const media = new Map(mediaByTab.get(tab?.id));
    try {
      for (const url of (await pageLinks(tab)).streams.filter(downloadable)) {
        if (!media.has(url)) media.set(url, /\.(m3u8|mpd)$/i.test(new URL(url).pathname));
      }
    } catch {
      // Browser-owned pages do not permit content scripts.
    }
    return { media: [...media].map(([url, stream]) => ({ url, media: stream, referer: tab?.url || "" })) };
  }
  answer().then(reply, error => reply({ error: error.message }));
  return true;
});

api.tabs.onRemoved.addListener(id => mediaByTab.delete(id));
api.webRequest?.onBeforeRequest?.addListener(event => mediaByTab.delete(event.tabId),
  { urls: ["http://*/*", "https://*/*"], types: ["main_frame"] });
api.webRequest?.onHeadersReceived?.addListener(event => {
  if (event.tabId < 0 || event.statusCode >= 300) return;
  const type = (event.responseHeaders || []).find(header => header.name.toLowerCase() === "content-type")?.value || "";
  const path = new URL(event.url).pathname;
  if (!/^(audio|video)\//i.test(type) && !/mpegurl|dash\+xml/i.test(type)
      && !/\.(m3u8|mpd)$/i.test(path)) return;
  if (/\.(ts|m4s|cmfv|cmfa)$/i.test(path)) return;
  const media = mediaByTab.get(event.tabId) || new Map();
  if (media.size < 40) media.set(event.url, /mpegurl|dash\+xml/i.test(type) || /\.(m3u8|mpd)$/i.test(path));
  mediaByTab.set(event.tabId, media);
}, { urls: ["http://*/*", "https://*/*"] }, ["responseHeaders"]);
