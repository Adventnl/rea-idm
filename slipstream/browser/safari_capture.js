"use strict";

let automatic = false;
browser.storage.local.get("automatic").then(value => { automatic = value.automatic === true; });
browser.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && changes.automatic) automatic = changes.automatic.newValue === true;
});

const fileSuffix = /\.(7z|bz2|deb|dmg|exe|gz|iso|msi|pkg|rar|tar|xz|zip)$/i;
window.addEventListener("click", async event => {
  if (!automatic || browser.extension?.inIncognitoContext || !event.isTrusted || !event.cancelable || event.defaultPrevented
      || event.button !== 0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  const link = event.composedPath().find(node => node instanceof HTMLAnchorElement);
  if (!link?.href || (link.target && link.target.toLowerCase() !== "_self") || link.hasAttribute("ping")) return;
  const url = new URL(link.href);
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password
      || ["127.0.0.1", "localhost", "[::1]"].includes(url.hostname)
      || (!link.hasAttribute("download") && !fileSuffix.test(url.pathname))) return;

  const fallback = link.cloneNode(false);
  fallback.removeAttribute("onclick");
  fallback.href = url.href;
  event.preventDefault();
  try {
    const reply = await browser.runtime.sendMessage({
      type: "capture-link", url: url.href, name: link.download, private: browser.extension?.inIncognitoContext,
      referrer: !link.relList.contains("noreferrer") && link.referrerPolicy !== "no-referrer",
    });
    if (reply?.ids?.length) return;
  } catch {
    // Safari still owns the download when handoff fails.
  }
  document.body.append(fallback);
  fallback.click();
  fallback.remove();
});
