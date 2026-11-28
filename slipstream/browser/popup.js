"use strict";

const api = globalThis.browser ?? chrome;
const automatic = document.querySelector("#automatic");
const media = document.querySelector("#media");
const status = document.querySelector("#status");

async function initialize() {
  if (!api.downloads?.onCreated) automatic.parentElement.lastChild.textContent = " Handle download links";
  automatic.checked = (await api.storage.local.get("automatic")).automatic ?? false;
  automatic.addEventListener("change", () => api.storage.local.set({ automatic: automatic.checked }));
  const cookies = document.querySelector("#cookies");
  const permission = { permissions: ["cookies"] };
  cookies.checked = await api.permissions.contains(permission);
  cookies.addEventListener("change", async () => {
    try {
      if (cookies.checked) cookies.checked = await api.permissions.request(permission);
      else await api.permissions.remove(permission);
    } catch (error) {
      cookies.checked = await api.permissions.contains(permission);
      status.textContent = error.message;
    }
  });
  const result = await api.runtime.sendMessage({ type: "list" });
  if (result.error) throw new Error(result.error);
  if (!result.media.length) media.textContent = "No downloadable media detected.";
  for (const item of result.media) {
    const url = new URL(item.url);
    const button = document.createElement("button");
    button.textContent = url.pathname.split("/").pop() || url.hostname;
    button.title = item.url;
    button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        const response = await api.runtime.sendMessage({ type: "send", entries: [item] });
        if (response.error) throw new Error(response.error);
        status.textContent = "Sent to Slipstream.";
      } catch (error) {
        status.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    });
    media.append(button);
  }
}

initialize().catch(error => { status.textContent = error.message; });
