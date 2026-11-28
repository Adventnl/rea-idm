"use strict";

const $ = selector => document.querySelector(selector);
const $$ = selector => [...document.querySelectorAll(selector)];
const translate = window.slipstreamTranslate;
const toolbar = [
  ["add", "plus", "Add URL"], ["resume", "down", "Resume"], ["stop", "stop", "Stop"],
  ["stop-all", "stop-all", "Stop all"], ["delete", "trash", "Delete"], ["clear", "clear", "Clear completed"],
  ["options", "settings", "Options"], ["scheduler", "clock", "Scheduler"], ["start-queue", "layers", "Start queue"],
  ["stop-queue", "layers", "Stop queue"], ["grabber", "globe", "Grabber"], ["share", "share", "Tell a friend"],
];
const columns = {
  name: "File name", queue: "Queue", size: "Size", status: "Status",
  left: "Time left", rate: "Transfer rate", updated: "Last attempt", description: "Description",
};
const statusLabels = {
  queued: "Queued", scheduled: "Scheduled", downloading: "Downloading", pausing: "Stopping",
  saving: "Saving", paused: "Stopped", completed: "Completed", failed: "Failed",
};
const completions = [
  ["none", "Do nothing"], ["open_folder", "Open download folder"], ["disconnect", "Disconnect"], ["shutdown", "Shut down"],
];
const categoryIcons = { Archives: "archive", Documents: "file", Music: "music", Programs: "program", Video: "video", Images: "image" };

const template = document.createElement("template");
const dialog = $("#dialog");
const rows = new Map();
const exportsById = new Map();
const preferences = readPreferences();
const systemTheme = matchMedia("(prefers-color-scheme: dark)");
const projectUrl = "https://github.com/Adventnl/rea-idm";
let state;
let online = false;
let currentView = "all";
let currentId;
let inspectorTab = "status";
let direction = -1;
let order = "updated";
let noticeTimer;
let navigationSignature = "";
let columnsSignature = "";
let pollId = 0;
let drawId = 0;
let dragDepth = 0;
let lastError = "";
let checkingUpdate = false;
let loadedAppearance = false;
let notifiedUpdate;

const fragment = location.hash.slice(1);
if (fragment) {
  sessionStorage.setItem("slipstream-key", fragment);
  history.replaceState(null, "", "/");
}
const token = sessionStorage.getItem("slipstream-key") ?? "";

function readPreferences() {
  try {
    return JSON.parse(localStorage.getItem("slipstream-appearance")) || {};
  } catch {
    return {};
  }
}

function t(value) { return translate(value, preferences.language); }

function glyph(icon) { return `<svg aria-hidden="true"><use href="#${icon}"/></svg>`; }

function node(tag, className, value) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (value != null) element.textContent = value;
  return element;
}

function button(label, className = "button", callback) {
  const element = node("button", className, t(label));
  element.type = "button";
  if (callback) element.addEventListener("click", callback);
  return element;
}

function fromHTML(html) {
  template.innerHTML = html;
  return template.content.cloneNode(true);
}

const originalText = new WeakMap();
function localize(root) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const item = walker.currentNode;
    const original = originalText.get(item) ?? item.nodeValue;
    const value = original.trim();
    if (!value || item.parentElement.closest(".record-list, .update-notes")) continue;
    originalText.set(item, original);
    item.nodeValue = original.replace(value, () => t(value));
  }
  for (const element of root.querySelectorAll("[placeholder], [aria-label], [title]")) {
    for (const attribute of ["placeholder", "aria-label", "title"]) {
      const current = element.getAttribute(attribute);
      if (!current) continue;
      const key = "original" + attribute.replace("-", "");
      element.dataset[key] ??= current;
      element.setAttribute(attribute, t(element.dataset[key]));
    }
  }
}

function normalizeOrder(saved, keys) {
  const valid = [...new Set((saved || keys).filter(key => keys.includes(key)))];
  return [...valid, ...keys.filter(key => !valid.includes(key))];
}

function applyAppearance() {
  const root = document.documentElement;
  const theme = preferences.theme || "system";
  root.lang = preferences.language || "en";
  root.dataset.theme = theme === "system" ? (systemTheme.matches ? "dark" : "light") : theme;
  root.dataset.skin = preferences.skin || "icons";
  $("#categories").hidden = preferences.hideCategories === true;
  localize(document.body);
  $("#more-actions").replaceChildren(...toolbar.map(([key, icon, label]) => {
    const control = button(label, "");
    control.dataset.command = key;
    return control;
  }));
  const toolMap = new Map(toolbar.map(row => [row[0], row]));
  $("#toolbar").replaceChildren(...normalizeOrder(preferences.toolbar, [...toolMap.keys()])
    .filter(key => !preferences.hiddenTools?.includes(key)).map(key => {
      const [, icon, label] = toolMap.get(key);
      const element = button(label, "tool");
      element.dataset.command = key;
      element.prepend(fromHTML(glyph(icon)));
      return element;
    }));
  navigationSignature = "";
  columnsSignature = "";
  render();
}

async function request(path, body, timeout = 7500) {
  const headers = { "X-Slipstream-Key": token };
  if (body) headers["Content-Type"] = "application/json";
  let response;
  try {
    response = await fetch(path, {
      method: body ? "POST" : "GET", headers, body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(timeout),
    });
  } catch (error) {
    throw new Error(t(error.name === "TimeoutError" ? "The request timed out." : "Connection lost. Reopen Slipstream from its launcher."));
  }
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}

function flash(message, error = false, persistent = false) {
  const notice = $("#notice");
  clearTimeout(noticeTimer);
  notice.textContent = t(message);
  notice.title = notice.textContent;
  notice.dataset.error = String(error);
  notice.hidden = false;
  if (!persistent) noticeTimer = setTimeout(() => { notice.hidden = true; }, 4500);
}

function bytes(amount) {
  if (amount == null) return "—";
  const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
  let index = 0;
  while (amount >= 1024 && index < units.length - 1) {
    amount /= 1024;
    index++;
  }
  return new Intl.NumberFormat(preferences.language, { maximumFractionDigits: index && amount < 100 ? 1 : 0 }).format(amount) + " " + units[index];
}

function date(number) {
  return number ? new Intl.DateTimeFormat(preferences.language, { dateStyle: "short", timeStyle: "short" }).format(number * 1000) : "—";
}

function shortDate(number) {
  return number ? new Intl.DateTimeFormat(preferences.language, {
    month: "numeric", day: "numeric", hour: "numeric", minute: "2-digit", hourCycle: "h23",
  }).format(number * 1000) : "—";
}

function formDate(number) {
  if (!number) return "";
  const stamp = new Date(number * 1000);
  return new Date(stamp.getTime() - stamp.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

function timestamp(value) { return value ? new Date(value).getTime() / 1000 : null; }

function remaining(job) {
  return job.rate && job.size != null ? Math.max(0, Math.ceil((job.size - job.received) / job.rate)) : null;
}

function duration(seconds) {
  if (seconds == null) return "—";
  if (seconds < 60) return seconds + " " + t("sec");
  if (seconds < 3600) return Math.ceil(seconds / 60) + " " + t("min");
  return Math.floor(seconds / 3600) + " " + t("hr") + " " + Math.floor(seconds % 3600 / 60) + " " + t("min");
}

function displayState(job) {
  return job.state === "queued" && job.start_at > Date.now() / 1000 ? "scheduled" : job.state;
}

function busy(job) { return job && ["downloading", "pausing", "saving"].includes(job.state); }

function selected() { return state?.jobs.find(job => job.id === currentId); }

function queueName(id) { return t(state.queues.find(queue => queue.id === id)?.name || "Main queue"); }

function definitions() {
  const cats = [...Object.keys(state.settings.categories), "Other"];
  return [
    ["all", "All downloads", "files", false],
    ...cats.map(name => ["cat:" + name, name, categoryIcons[name] || "file", true]),
    ["unfinished", "Unfinished", "down", false], ["completed", "Finished", "done", false],
    ["projects", "Grabber projects", "globe", false], ["queues", "Queues", "layers", false],
    ...state.queues.map(queue => ["queue:" + queue.id, queue.name, "layers", true]),
  ];
}

function matchView(job, view) {
  if (view === "all") return true;
  if (view === "unfinished") return job.state !== "completed";
  if (view === "projects") return Boolean(job.project);
  if (view === "queues") return Boolean(job.queue);
  if (view.startsWith("cat:")) return job.category === view.slice(4);
  if (view.startsWith("queue:")) return job.queue === view.slice(6);
  return job.state === view;
}

function drawViews(views) {
  const signature = JSON.stringify(views);
  if (navigationSignature !== signature) {
    navigationSignature = signature;
    $("#views").replaceChildren(...views.flatMap(([key, name, icon, inset]) => {
      const item = button(name, "category" + (inset ? " child" : ""));
      item.dataset.view = key;
      item.replaceChildren(fromHTML(glyph(icon)), node("span", "category-name", t(name)), node("span", "count"));
      item.title = t(name);
      return ["unfinished", "projects"].includes(key) ? [node("div", "category-divider"), item] : [item];
    }));
  }
  for (const item of $$("#views button")) {
    const key = item.dataset.view;
    if (key === currentView) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
    item.lastElementChild.textContent = key === "projects" ? state.projects.length :
      key === "queues" ? state.queues.length : state.jobs.filter(job => matchView(job, key)).length;
  }
}

function visibleColumns() {
  return normalizeOrder(preferences.columns, Object.keys(columns)).filter(key => key === "name" || !preferences.hiddenColumns?.includes(key));
}

function drawColumns(keys) {
  const signature = JSON.stringify(keys);
  if (columnsSignature !== signature) {
    columnsSignature = signature;
    $("#columns").replaceChildren(...keys.map(key => {
      const label = columns[key];
      const th = node("th");
      th.scope = "col";
      const control = button(label, "");
      control.dataset.sort = key;
      control.replaceChildren(node("span", "", t(label)));
      th.append(control);
      return th;
    }));
    $("#columns").closest("table").dataset.columns = keys.length;
    for (const row of rows.values()) row.remove();
    rows.clear();
  }
  for (const th of $("#columns").children) {
    const key = th.firstElementChild.dataset.sort;
    if (key === order) th.setAttribute("aria-sort", direction < 0 ? "descending" : "ascending");
    else th.removeAttribute("aria-sort");
  }
}

function sortValue(job, key) {
  if (key === "queue") return queueName(job.queue);
  if (key === "status") return t(statusLabels[displayState(job)]);
  if (key === "left") return remaining(job);
  if (key === "updated") return job.updated || job.created;
  return job[key];
}

function displayValue(job, key, fullStatus = false) {
  if (key === "size") return bytes(job.size);
  if (key === "left") return duration(remaining(job));
  if (key === "rate") return job.rate ? bytes(job.rate) + "/s" : "—";
  if (key === "updated") return shortDate(job.updated);
  if (key === "status") {
    const percent = job.size ? Math.min(100, Math.floor(job.received / job.size * 100)) : 0;
    const label = t(statusLabels[displayState(job)]);
    if (job.state === "downloading" && job.size) return fullStatus ? label + " · " + percent + "%" : percent + "%";
    return label;
  }
  return sortValue(job, key) || "—";
}

function rowFor(job, keys) {
  if (rows.has(job.id)) return rows.get(job.id);
  const row = node("tr");
  row.dataset.id = job.id;
  for (const key of keys) {
    const cell = node("td", key === "status" ? "state" : "");
    cell.dataset.column = key;
    if (key === "name") {
      const group = node("div", "file-cell");
      const name = button(job.name, "file-name");
      name.setAttribute("aria-controls", "inspector");
      group.append(fromHTML(glyph("file")), name);
      cell.append(group);
    }
    row.append(cell);
  }
  rows.set(job.id, row);
  return row;
}

function drawRows(jobs, keys) {
  const body = $("#download-rows");
  const present = new Set(jobs.map(job => job.id));
  for (const [id, row] of rows) {
    if (!present.has(id)) {
      row.remove();
      rows.delete(id);
      exportsById.delete(id);
    }
  }
  let position = body.firstElementChild;
  for (const job of jobs) {
    const row = rowFor(job, keys);
    if (row !== position) body.insertBefore(row, position);
    position = row.nextElementSibling;
    row.setAttribute("aria-selected", String(job.id === currentId));
    for (const cell of row.children) {
      const key = cell.dataset.column;
      const value = displayValue(job, key);
      const element = key === "name" ? cell.querySelector("button") : cell;
      if (key === "status") cell.dataset.state = job.state;
      if (element.textContent !== value) {
        element.textContent = value;
        element.title = key === "updated" ? date(job.updated) :
          key === "status" ? displayValue(job, "status", true) : value;
      }
      if (key === "name") {
        element.draggable = job.state === "completed";
        element.setAttribute("aria-expanded", String(job.id === currentId));
      }
    }
  }
}

function fillFacts(list, facts) {
  const signature = JSON.stringify(facts);
  if (list.dataset.facts === signature) return;
  list.dataset.facts = signature;
  list.replaceChildren(...facts.flatMap(([label, value]) => [node("dt", "", t(label)), node("dd", "", value)]));
}

function fillInspector(job) {
  const panel = $("#inspector");
  panel.hidden = !job;
  if (!job) return;
  $("#transfer-heading").textContent = job.name;
  $("#transfer-url").textContent = job.url;
  $("#transfer-url").title = job.url;
  fillFacts($("#transfer-stats"), [
    ["Status", displayValue(job, "status", true)], ["File size", bytes(job.size)],
    ["Downloaded", bytes(job.received)], ["Time left", duration(remaining(job))],
    ["Transfer rate", displayValue(job, "rate")], ["Resume capability", t(job.resumable ? "Available" : "Unavailable")],
  ]);
  const progress = $("#transfer-progress");
  if (job.state === "downloading" && job.size == null) progress.removeAttribute("value");
  else progress.value = job.state === "completed" ? 100 : Math.min(100, job.size ? job.received / job.size * 100 : 0);
  const extra = [["Queue", queueName(job.queue)], ["Download folder", job.folder]];
  $("#transfer-error").textContent = job.error || "";
  $("#transfer-error").hidden = !job.error;
  if (job.target) extra.push(["Saved as", job.target]);
  if (job.start_at) extra.push(["Start at", date(job.start_at)]);
  if (job.description) extra.push(["Description", job.description]);
  fillFacts($("#transfer-extra"), extra);
  if (job.id !== panel.dataset.id) {
    panel.dataset.id = job.id;
    $("#speed-form").elements.rate_limit.value = job.rate_limit;
    fillOptions($("#completion-form").elements.completion, completions, job.completion);
  }
}

function enableActions(job) {
  const enabled = {
    resume: online && job && ["paused", "failed", "queued"].includes(job.state),
    stop: online && job && ["queued", "downloading"].includes(job.state),
    "stop-all": online && state.jobs.some(job => ["queued", "downloading"].includes(job.state)),
    delete: online && job && !busy(job),
    clear: online && state.jobs.some(job => job.state === "completed"),
    open: online && job?.state === "completed",
    reveal: online && job?.state === "completed",
    details: Boolean(job),
    "cancel-transfer": online && job && !["completed", "saving", "pausing"].includes(job.state),
  };
  for (const [command, value] of Object.entries(enabled)) {
    for (const control of $$("[data-command='" + command + "']")) {
      if (!value && control === document.activeElement) rows.get(job?.id)?.querySelector(".file-name")?.focus();
      control.disabled = !value;
      if (control.closest(".inspector-footer")) control.hidden = !value;
    }
  }
}

function render() {
  if (!state) return;
  const views = definitions();
  if (!views.some(([key]) => key === currentView)) currentView = "all";
  drawViews(views);
  const input = $("#query").value.trim().toLowerCase();
  const jobs = state.jobs.filter(job => matchView(job, currentView)
      && (job.name + " " + job.url + " " + job.description).toLowerCase().includes(input));
  jobs.sort((a, b) => {
    const left = sortValue(a, order);
    const right = sortValue(b, order);
    if (left == null || right == null) return left == null ? Number(right != null) : -1;
    return direction * (typeof left === "string" ? left.localeCompare(right, preferences.language) : left - right);
  });
  if (currentId && !jobs.some(job => job.id === currentId)) currentId = undefined;
  const keys = visibleColumns();
  drawColumns(keys);
  drawRows(jobs, keys);
  $("#title").textContent = t(views.find(([key]) => key === currentView)[1]);
  $("#view-count").textContent = jobs.length;
  $("#empty").hidden = jobs.length > 0;
  $("#empty-title").textContent = t(input ? "No matches" : currentView === "all" ? "No downloads yet" : "No downloads in this view");
  $("#empty-description").textContent = t(input ? "Try a different file name or URL." : "Add a URL or drop a link here.");
  $("#empty [data-command='add']").hidden = Boolean(input);
  const job = selected();
  fillInspector(job);
  enableActions(job);
  const running = state.jobs.filter(busy).length;
  const summary = [jobs.length + " " + t(jobs.length === 1 ? "download" : "downloads")];
  if (running) summary.push(running + " " + t("active"));
  const speed = state.jobs.reduce((total, job) => total + job.rate, 0);
  $("#summary").textContent = online ? summary.join(" · ") : t("Disconnected");
  $("#overall-speed").textContent = speed ? bytes(speed) + "/s" : "";
}

async function refresh() {
  const id = ++pollId;
  try {
    const latest = await request("/api/state");
    if (id < drawId) return;
    state = latest;
    drawId = id;
    if (!online && lastError) $("#notice").hidden = true;
    online = true;
    lastError = "";
    render();
    if (!loadedAppearance) {
      loadedAppearance = true;
      Object.assign(preferences, latest.appearance);
      applyAppearance();
    }
    if (latest.release?.available && latest.release.version !== notifiedUpdate) {
      notifiedUpdate = latest.release.version;
      flash(t("An update is available.") + " " + notifiedUpdate);
    }
  } catch (error) {
    if (id < drawId) return;
    drawId = id;
    online = false;
    if (error.message !== lastError) flash(error.message, true, true);
    lastError = error.message;
    $("#summary").textContent = t("Disconnected");
    render();
  }
}

function selectJob(id) {
  if (currentId !== id) {
    currentId = id;
    selectTab("status");
    $("#transfer-extra").hidden = true;
    updateDetailLabel();
  }
  render();
}

function selectTab(tab) {
  inspectorTab = tab;
  for (const control of $$("[data-tab]")) control.setAttribute("aria-pressed", String(control.dataset.tab === tab));
  for (const panel of $$("[data-tab-panel]")) panel.hidden = panel.dataset.tabPanel !== tab;
}

function updateDetailLabel() {
  const control = $("[data-command='more-details']");
  const open = !$("#transfer-extra").hidden;
  control.textContent = t(open ? "Hide details" : "Show details");
  control.setAttribute("aria-expanded", String(open));
}

function openDialog(title, content) {
  $("#dialog-title").textContent = t(title);
  const container = $("#dialog-content");
  container.replaceChildren(fromHTML(content));
  localize(container);
  if (!dialog.open) dialog.showModal();
  else dialog.scrollTop = 0;
  return container;
}

function fillOptions(element, options, value) {
  element.replaceChildren(...options.map(([key, label]) => new Option(t(label), key, false, key === value)));
}

function queueOptions(element, value = "main") {
  fillOptions(element, state.queues.map(queue => [queue.id, queue.name]), value);
}

function categoryOptions(element, value = "") {
  fillOptions(element, [["", "Automatic"], ...Object.keys(state.settings.categories).map(name => [name, name])], value);
}

function values(form) {
  return Object.fromEntries([...form.elements].filter(element => element.name).map(element => {
    let value = element.value;
    if (element.type === "checkbox") value = element.checked;
    if (element.type === "number") value = element.valueAsNumber || 0;
    if (element.type === "datetime-local") value = timestamp(value);
    return [element.name, value];
  }));
}

function populate(form, initial) {
  for (const [name, value] of Object.entries(initial)) {
    const field = form.elements[name];
    if (!field) continue;
    if (field.type === "checkbox") field.checked = Boolean(value);
    else if (field.type === "datetime-local") field.value = formDate(value);
    else field.value = value ?? "";
  }
}

function bindForm(form, handler) {
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const submit = event.submitter || form.querySelector("[type='submit']");
    const errorBox = form.querySelector(".form-error");
    if (submit?.disabled) return;
    if (submit) submit.disabled = true;
    if (errorBox) errorBox.hidden = true;
    try {
      await handler(values(form), submit);
    } catch (error) {
      if (errorBox) {
        errorBox.textContent = t(error.message);
        errorBox.hidden = false;
      } else flash(error.message, true);
    } finally {
      if (submit) submit.disabled = false;
    }
  });
}

const formError = '<p class="form-error" role="alert" hidden></p>';
const cancelButton = '<button class="button" type="button" data-command="close-dialog">Cancel</button>';
const footer = label => `<div class="form-actions">${cancelButton}<button class="button primary" type="submit">${label}</button></div>`;
const queueField = '<label>Queue<select name="queue"></select></label>';
const categoryField = '<label>Category<select name="category"></select></label>';
const startField = '<label>Start at<input name="start_at" type="datetime-local"></label>';
const stopField = '<label>Stop at<input name="stop_at" type="datetime-local"></label>';
const repeatField = '<label>Repeat every (minutes)<input name="repeat" type="number" min="0" max="525600" placeholder="0"></label>';
const credentialsFields = '<div class="fields"><label>Username<input name="username" autocomplete="username"></label>'
  + '<label>Password<input name="password" type="password" autocomplete="current-password"></label></div>';
const selectedQueue = () => currentView.startsWith("queue:") ? currentView.slice(6) : "main";

function showAdd(url = "") {
  if (!state) return;
  const container = openDialog("Add URL", `<form class="stack">
    <label>Download URL<input name="url" type="url" required maxlength="8192" placeholder="https://example.com/file.zip" spellcheck="false"></label>
    <div class="fields"><label>File name<input name="name" maxlength="512" placeholder="Use the server’s file name"></label>${queueField}</div>
    <details class="form-section"><summary>Download options</summary><div class="stack">
      <label>Download folder<input name="folder" placeholder="Use the default folder"></label>
      <div class="fields">${categoryField}${startField}</div>
      <label>Description<input name="description" maxlength="1000"></label>
      <label>Authentication<select name="auth"><option value="basic">Basic</option><option value="ntlm">NTLM</option><option value="negotiate">Negotiate / Kerberos</option></select></label>
      ${credentialsFields}
      <label><input name="media" type="checkbox"> Save as a media stream</label>
    </div></details>
    ${formError}
    <div class="form-actions">${cancelButton}<button class="button" type="submit" value="hold">Download later</button><button class="button primary" type="submit">Add to queue</button></div>
  </form>`);
  const form = container.querySelector("form");
  form.elements.url.value = url;
  queueOptions(form.elements.queue, selectedQueue());
  categoryOptions(form.elements.category);
  form.elements.url.focus();
  bindForm(form, async (data, submit) => {
    if (/\.(m3u8|mpd)(?:\?|#|$)/i.test(data.url)) data.media = true;
    data.hold = submit.value === "hold";
    const { id } = await request("/api/downloads", data);
    dialog.close();
    await showAdded(id);
  });
}

async function showAdded(id) {
  $("#query").value = "";
  currentView = "all";
  currentId = id;
  selectTab("status");
  $("#transfer-extra").hidden = true;
  updateDetailLabel();
  await refresh();
  if (id) rows.get(id)?.scrollIntoView({ block: "nearest" });
}

function showBatch(prefill = []) {
  if (!state) return;
  const container = openDialog("Add multiple URLs", `<form class="stack">
    <label>One URL per line<textarea name="urls" rows="6" required spellcheck="false"></textarea></label>
    ${queueField}${formError}${footer("Add to queue")}
  </form>`);
  const form = container.querySelector("form");
  form.elements.urls.value = prefill.join("\n");
  queueOptions(form.elements.queue, selectedQueue());
  bindForm(form, async data => {
    const urls = [...new Set(data.urls.split(/\r?\n/).map(line => line.trim()).filter(Boolean))];
    const { ids } = await request("/api/batch", { entries: urls.map(url => ({ url, queue: data.queue })) });
    dialog.close();
    await showAdded(ids.length === 1 ? ids[0] : undefined);
  });
}

async function jobAction(action, job = selected()) {
  await request("/api/action", { action, id: job?.id });
  await refresh();
}

async function remove(clear = false) {
  const job = selected();
  if (clear) {
    if (confirm(t("Clear all completed entries from history?"))) await jobAction("remove_completed");
  } else if (job && (job.state === "completed" || confirm(t("Delete this download and its partial data?")))) {
    await jobAction("remove", job);
  }
}

async function cancelTransfer() {
  const job = selected();
  if (!job || !confirm(t("Cancel this download and discard its partial data?"))) return;
  await request("/api/action", { action: "cancel", id: job.id });
  await refresh();
}

function confirmCompletion(action) {
  return action !== "shutdown" || confirm(t("Allow Slipstream to shut down this computer when the downloads finish?"));
}

function jobProperties() {
  const job = selected();
  if (!job) return;
  const container = openDialog("Properties", `<form class="stack">
    <div class="fields">${queueField}${categoryField}</div>
    <label>Description<input name="description" maxlength="1000"></label>
    <details class="form-section"><summary>Sign-in details</summary><div>${credentialsFields}</div></details>
    ${formError}${footer("Save")}
  </form>`);
  const form = container.querySelector("form");
  queueOptions(form.elements.queue, job.queue);
  categoryOptions(form.elements.category, job.category_manual || "");
  populate(form, job);
  if (!job.category_manual) form.elements.category.value = "";
  bindForm(form, async data => {
    await request("/api/job", { id: job.id, ...data });
    dialog.close();
    await refresh();
  });
}

function recordList(container, records, summary, edit, action, kind) {
  const list = container.querySelector(".record-list");
  for (const record of records) {
    const item = node("li");
    const text = node("span", "", t(record.name));
    const detail = summary(record);
    if (detail) text.append(node("small", "", detail));
    const actions = node("div");
    actions.append(button("Start", "button", () => action("start", record.id)),
      button("Stop", "button", () => action("stop", record.id)),
      button("Edit", "button", () => edit(record)));
    if (kind === "project" || record.id !== "main") {
      actions.append(button("Delete", "button", () => {
        if (confirm(t(kind === "project" ? "Delete this Grabber project?" : "Delete this queue?"))) action("delete", record.id);
      }));
    }
    item.append(text, actions);
    list.append(item);
  }
  if (!records.length) list.append(node("li", "", t("No Grabber projects")));
}

function scheduler(record) {
  if (!state) return;
  const panel = openDialog("Scheduler", `<div class="stack"><ul class="record-list"></ul>
  <form class="stack settings-group">
    <label>Queue name<input name="name" maxlength="60" required></label>
    <div class="fields">${startField}${stopField}${repeatField}<label>When the queue finishes<select name="completion"></select></label></div>
    <label><input type="checkbox" name="enabled"> Queue enabled</label>
    <label><input type="checkbox" name="sync"> Synchronize completed downloads</label>
    ${formError}${footer(record ? "Save queue" : "Add queue")}
  </form></div>`);
  const form = panel.querySelector("form");
  fillOptions(form.elements.completion, completions, record?.completion || "none");
  populate(form, record || { enabled: true, repeat: 0 });
  async function act(action, id) {
    try {
      await request("/api/queues", { action, id });
      await refresh();
      scheduler();
    } catch (error) {
      flash(error.message, true);
      const box = form.querySelector(".form-error");
      box.textContent = error.message;
      box.hidden = false;
    }
  }
  recordList(panel, state.queues, queue => [t(queue.enabled ? "Enabled" : "Stopped"),
    queue.start_at && date(queue.start_at), queue.error].filter(Boolean).join(" · "), scheduler, act, "queue");
  bindForm(form, async data => {
    if (!confirmCompletion(data.completion)) return;
    await request("/api/queues", { action: "save", id: record?.id || "", ...data });
    await refresh();
    scheduler();
  });
}

function chooseQueue(action) {
  if (!state) return;
  const panel = openDialog(action === "start" ? "Start queue" : "Stop queue", `<form class="stack">
    ${queueField}${formError}${footer(action === "start" ? "Start" : "Stop")}
  </form>`);
  const form = panel.querySelector("form");
  queueOptions(form.elements.queue, selectedQueue());
  bindForm(form, async data => {
    await request("/api/queues", { id: data.queue, action });
    currentView = "queue:" + data.queue;
    dialog.close();
    await refresh();
  });
}

function grabber(record) {
  if (!state) return;
  const panel = openDialog("Grabber", `<div class="stack">
    <div class="form-actions"><button type="button" class="button" data-command="download-all">Download all links</button></div>
    <ul class="record-list"></ul>
    <form class="stack settings-group">
      <div class="fields"><label>Project name<input name="name" maxlength="60"></label>${queueField}</div>
      <label>Page URL<input name="url" type="url" required placeholder="https://example.com/"></label>
      <div class="fields"><label>File extensions<input name="extensions" placeholder="jpg pdf zip"></label>
      <label>Page depth<input name="depth" type="number" min="0" max="3" value="0"></label></div>
      <label><input type="checkbox" name="mirror"> Save pages for offline browsing</label>
      <div class="fields">${startField}${stopField}${repeatField}</div>
      ${formError}
      <div class="form-actions">${cancelButton}<button class="button" type="submit" value="run">Run now</button>
        <button class="button primary" type="submit">Save project</button></div>
    </form>
  </div>`);
  const form = panel.querySelector("form");
  queueOptions(form.elements.queue, record?.queue || selectedQueue());
  populate(form, record || { repeat: 0 });
  async function act(action, id) {
    try {
      await request("/api/projects", { action, id });
      await refresh();
      grabber();
    } catch (error) {
      const box = form.querySelector(".form-error");
      box.textContent = error.message;
      box.hidden = false;
    }
  }
  recordList(panel, state.projects, project => [
    project.error || t({ scheduled: "Scheduled", scanning: "Scanning", queued: "Queued", paused: "Stopped", failed: "Failed", completed: "Completed" }[project.state]),
    project.start_at && date(project.start_at),
    project.count != null && project.count + " " + t("links"),
  ].filter(Boolean).join(" · "), grabber, act, "project");
  bindForm(form, async (data, submit) => {
    const result = await request("/api/projects", { action: "save", id: record?.id || "", ...data });
    if (submit.value === "run") await request("/api/projects", { action: "start", id: result.id });
    await refresh();
    grabber();
  });
}

function downloadAll() {
  if (!state) return;
  const panel = openDialog("Download all links", `<form class="stack">
    <label>Page URL<input name="url" type="url" required></label>
    <label>File extensions<input name="extensions" placeholder="jpg pdf zip"></label>
    ${formError}${footer("Find links")}
  </form>`);
  bindForm(panel.querySelector("form"), async data => {
    const { links } = await request("/api/discover", data, 30000);
    if (!links.length) throw new Error("No matching links found.");
    chooseLinks(links);
  });
}

function chooseLinks(links) {
  const panel = openDialog("Select downloads", `<form class="stack">
    <label><input type="checkbox" data-select-all checked> Select all</label><div class="check-list"></div>
    ${queueField}${formError}${footer("Add to queue")}
  </form>`);
  const list = panel.querySelector(".check-list");
  for (const { url } of links) {
    const label = node("label");
    const input = node("input");
    input.type = "checkbox";
    input.value = url;
    input.checked = true;
    label.append(input, node("span", "", url));
    list.append(label);
  }
  const all = panel.querySelector("[data-select-all]");
  const choices = [...list.querySelectorAll("input")];
  all.addEventListener("change", () => choices.forEach(input => { input.checked = all.checked; }));
  list.addEventListener("change", () => {
    const checked = choices.filter(input => input.checked).length;
    all.checked = checked === choices.length;
    all.indeterminate = checked > 0 && !all.checked;
  });
  const form = panel.querySelector("form");
  queueOptions(form.elements.queue, selectedQueue());
  bindForm(form, async data => {
    const entries = choices.filter(input => input.checked).map(input => ({ url: input.value, queue: data.queue }));
    if (!entries.length) throw new Error("Select at least one link.");
    await request("/api/batch", { entries });
    dialog.close();
    await showAdded();
  });
}

function showOptions() {
  if (!state) return;
  const panel = openDialog("Options", `<form class="stack">
    <label>Download folder<input name="folder" required></label>
    <div class="fields">
      <label>Simultaneous downloads<input name="jobs" type="number" min="1" max="4" required></label>
      <label>Connections per download<input name="connections" type="number" min="1" max="8" required></label>
      <label>Speed limit (KiB/s)<input name="rate" type="number" min="0" max="2000000"></label>
      <label>Hourly quota (MiB)<input name="quota" type="number" min="0" max="2000000"></label>
    </div>
    <details class="form-section"><summary>Network and updates</summary><div class="stack">
      <label>Proxy URL<input name="proxy" placeholder="http://proxy.example.com:8080"></label>
      <label>Release feed (HTTPS)<input name="update_feed" type="url"></label>
      <div><button class="button" type="button" data-command="setup">Browser setup</button></div>
    </div></details>
    ${["darwin", "win32"].includes(state.platform) ? `<details class="form-section"${state.capture_error ? " open" : ""}>
      <summary>Download capture</summary><div class="stack">
        <label>Watch folder<input name="capture_folder" placeholder="Absolute folder path"></label>
        <small>Add completed downloads from other apps. Leave blank to turn off.</small>
        ${state.capture_error ? "<p>Check access to the watch folder and try again.</p>" : ""}
      </div></details>` : ""}
    <details class="form-section"><summary>Categories</summary><div class="stack">
      <label>Category and extensions<textarea name="categories" rows="6" placeholder="Archives = zip rar 7z"></textarea></label>
      <small>Use one category per line, with extensions after an equals sign.</small>
    </div></details>
    <details class="form-section"><summary>Scanner and completion commands</summary><div class="stack">
      <label>Antivirus command<input name="scanner" placeholder='["clamscan", "{file}"]'></label>
      <label>Disconnect command<input name="disconnect" placeholder='["command", "argument"]'></label>
    </div></details>
    ${formError}${footer("Save options")}
  </form>`);
  const form = panel.querySelector("form");
  populate(form, { ...state.settings,
    scanner: state.settings.scanner.length ? JSON.stringify(state.settings.scanner) : "",
    disconnect: state.settings.disconnect.length ? JSON.stringify(state.settings.disconnect) : "",
    categories: Object.entries(state.settings.categories).map(([key, value]) => key + " = " + value).join("\n"),
  });
  bindForm(form, async data => {
    for (const key of ["scanner", "disconnect"]) {
      try {
        data[key] = data[key] ? JSON.parse(data[key]) : [];
        if (!Array.isArray(data[key])) throw new Error();
      } catch {
        throw new Error("Enter commands as JSON arrays of arguments.");
      }
    }
    const categories = {};
    for (const line of data.categories.split(/\r?\n/).filter(line => line.trim())) {
      const pair = line.split("=");
      if (pair.length !== 2 || !pair[0].trim()) throw new Error("Enter categories as Name = extensions.");
      Object.defineProperty(categories, pair[0].trim(), { value: pair[1].trim(), enumerable: true, configurable: true });
    }
    data.categories = categories;
    await request("/api/settings", data);
    dialog.close();
    await refresh();
  });
}

function orderList(element, items, hidden, fixed) {
  for (const [key, label] of items) {
    const group = node("div");
    group.dataset.key = key;
    const checkbox = node("input");
    checkbox.type = "checkbox";
    checkbox.checked = !hidden?.includes(key);
    checkbox.disabled = fixed.includes(key);
    const name = node("label");
    name.append(checkbox, document.createTextNode(" " + t(label)));
    const up = button(t("Up"), "button", () => {
      if (group.previousElementSibling) element.insertBefore(group, group.previousElementSibling);
    });
    const down = button(t("Down"), "button", () => {
      if (group.nextElementSibling) element.insertBefore(group.nextElementSibling, group);
    });
    up.setAttribute("aria-label", t("Move up") + " " + t(label));
    down.setAttribute("aria-label", t("Move down") + " " + t(label));
    group.append(name, up, down);
    element.append(group);
  }
}

function appearance() {
  const panel = openDialog("Customize interface", `<form class="stack">
    <div class="fields">
      <label>Theme<select name="theme"><option value="system">System</option><option value="light">Light</option><option value="dark">Dark</option></select></label>
      <label>Toolbar style<select name="skin"><option value="icons">Icons and labels</option><option value="compact">Compact</option><option value="text">Labels only</option></select></label>
    </div>
    <label>Language<select name="language"><option value="en">English</option><option value="es">Español</option><option value="fr">Français</option><option value="zh-CN">简体中文</option></select></label>
    <details class="form-section"><summary>Toolbar buttons</summary><div class="setting-order" id="tool-order"></div></details>
    <details class="form-section"><summary>Download columns</summary><div class="setting-order" id="column-order"></div></details>
    <div><button class="button" type="button" id="import-layout">Import layout</button>
    <button class="button" type="button" id="export-layout">Export layout</button>
    <input type="file" accept=".json,application/json" id="layout-file" hidden></div>
    ${formError}${footer("Save appearance")}
  </form>`);
  const form = panel.querySelector("form");
  const toolLabels = Object.fromEntries(toolbar.map(([key, , label]) => [key, label]));
  const columnLabels = columns;
  const items = (order, labels) => normalizeOrder(order, Object.keys(labels)).map(key => [key, labels[key]]);
  orderList($("#tool-order"), items(preferences.toolbar, toolLabels), preferences.hiddenTools, []);
  orderList($("#column-order"), items(preferences.columns, columnLabels), preferences.hiddenColumns, ["name"]);
  populate(form, preferences);
  function layout(data) {
    const tools = [...$("#tool-order").children];
    const cols = [...$("#column-order").children];
    const hidden = items => items.filter(item => !item.querySelector("input").checked).map(item => item.dataset.key);
    return {
      ...preferences, ...data,
      toolbar: tools.map(item => item.dataset.key), columns: cols.map(item => item.dataset.key),
      hiddenTools: hidden(tools), hiddenColumns: hidden(cols),
    };
  }

  function refreshAppearance() {
    for (const list of [$("#transfer-stats"), $("#transfer-extra")]) delete list.dataset.facts;
    delete $("#inspector").dataset.id;
    applyAppearance();
  }

  panel.querySelector("#export-layout").addEventListener("click", () => {
    const link = node("a");
    const blob = new Blob([JSON.stringify(layout(values(form)), null, 2)], { type: "application/json" });
    link.href = URL.createObjectURL(blob);
    link.download = "slipstream-layout.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  });
  const layoutFile = panel.querySelector("#layout-file");
  panel.querySelector("#import-layout").addEventListener("click", () => layoutFile.click());
  layoutFile.addEventListener("change", async () => {
    const file = layoutFile.files[0];
    if (!file) return;
    const errorBox = form.querySelector(".form-error");
    try {
      if (file.size > 16384) throw new Error();
      const data = JSON.parse(await file.text());
      if (!data || !Array.isArray(data.toolbar) || !Array.isArray(data.columns)) throw new Error();
      await saveAppearance(data);
      dialog.close();
      refreshAppearance();
    } catch {
      errorBox.textContent = t("Choose a Slipstream layout JSON file.");
      errorBox.hidden = false;
    } finally {
      layoutFile.value = "";
    }
  });
  bindForm(form, async data => {
    await saveAppearance(layout(data));
    dialog.close();
    refreshAppearance();
  });
}

async function saveAppearance(updated) {
  await request("/api/appearance", updated);
  for (const key of ["theme", "skin", "language", "toolbar", "columns", "hiddenTools", "hiddenColumns", "hideCategories"]) {
    if (Object.hasOwn(updated, key)) preferences[key] = updated[key];
  }
  localStorage.setItem("slipstream-appearance", JSON.stringify(preferences));
}

function setup() {
  const panel = openDialog("Browser setup", `<form class="stack">
    <label>Browser<select name="browser"><option value="chrome">Google Chrome</option>
    <option value="edge">Microsoft Edge</option><option value="firefox">Mozilla Firefox</option>
    <option value="chromium">Chromium</option><option value="opera">Opera</option>
    ${state?.platform === "darwin" ? '<option value="safari">Safari</option>' : ""}</select></label>
    ${formError}${footer("Prepare extension")}
  </form>`);
  bindForm(panel.querySelector("form"), async data => {
    const { folder } = await request("/api/browser-setup", data, data.browser === "safari" ? 120000 : 30000);
    if (data.browser === "safari") {
      const result = openDialog("Enable Slipstream in Safari", `<div class="stack">
        <p>In Safari Settings, enable web developer features in Advanced. Allow unsigned extensions in Developer, then enable Slipstream in Extensions.</p>
        <label>Safari app<input id="extension-path" readonly></label>
      </div>`);
      result.querySelector("#extension-path").value = folder;
      return;
    }
    const result = openDialog("Install the extension", `<div class="stack"><p id="extension-steps"></p>
      <label>Extension folder<input id="extension-path" readonly></label>
      <button type="button" class="button" id="copy-path">Copy folder path</button>
    </div>`);
    result.querySelector("#extension-path").value = folder;
    const menus = { chrome: "chrome://extensions", edge: "edge://extensions", chromium: "chrome://extensions", opera: "opera://extensions" };
    result.querySelector("#extension-steps").textContent = data.browser === "firefox" ?
      t("Open about:debugging, select This Firefox, then Load Temporary Add-on. Pick manifest.json in the extension folder.") :
      t("Enable Developer mode and choose Load unpacked. Select the extension folder.") + " " + menus[data.browser];
    const copyPath = result.querySelector("#copy-path");
    copyPath.addEventListener("click", async () => { if (await copy(folder)) copyPath.textContent = t("Copied."); });
  });
}

async function copy(value) {
  try {
    await navigator.clipboard.writeText(value);
    return true;
  } catch {
    const input = dialog.querySelector("input[readonly]");
    input?.select();
    return false;
  }
}

function share() {
  const panel = openDialog("Tell a friend", `<div class="stack"><label>Slipstream link<input id="share-url" readonly></label>
    <div class="form-actions"><button type="button" class="button" id="copy-link">Copy link</button>
    <a class="button" id="email-link">Share by email</a></div></div>`);
  panel.querySelector("#share-url").value = projectUrl;
  panel.querySelector("#email-link").href = "mailto:?subject=Slipstream&body=" + encodeURIComponent(projectUrl);
  const copyLink = panel.querySelector("#copy-link");
  copyLink.addEventListener("click", async () => { if (await copy(projectUrl)) copyLink.textContent = t("Copied."); });
}

function showRelease(info) {
  const panel = openDialog("Updates", '<div class="stack"><p id="release-status"></p><p class="update-notes" hidden></p><div class="form-actions"><a id="release-link" class="button primary" target="_blank" rel="noopener noreferrer" hidden>Open release</a></div></div>');
  panel.querySelector("#release-status").textContent = (info.available ? t("Available version") + " " + info.version : t("You’re up to date")) + " · " + t("Installed") + " " + info.current;
  if (info.available) {
    const link = panel.querySelector("#release-link");
    link.href = info.url;
    link.hidden = false;
    const notes = panel.querySelector(".update-notes");
    notes.textContent = info.notes;
    notes.hidden = !info.notes;
  }
}

async function updateCheck() {
  if (checkingUpdate) return;
  checkingUpdate = true;
  try {
    const info = await request("/api/updates", {}, 16000);
    notifiedUpdate = info.version;
    showRelease(info);
  } catch (error) {
    flash(error.message, true);
  } finally {
    checkingUpdate = false;
  }
}

const commands = {
  add: () => showAdd(), batch: () => showBatch(), "download-all": downloadAll,
  resume: () => jobAction("resume"), stop: () => jobAction("pause"), "stop-all": () => jobAction("pause_all"),
  delete: () => remove(), clear: () => remove(true), "cancel-transfer": cancelTransfer,
  open: () => jobAction("open"), reveal: () => jobAction("reveal"), folder: () => request("/api/folder", {}),
  options: showOptions, scheduler: () => scheduler(), "start-queue": () => chooseQueue("start"),
  "stop-queue": () => chooseQueue("stop"), grabber: () => grabber(), share, setup,
  updates: () => updateCheck(), appearance, "edit-job": jobProperties,
  details: () => selectTab("status"),
  "toggle-categories": async () => {
    await saveAppearance({ ...preferences, hideCategories: !preferences.hideCategories });
    $("#categories").hidden = preferences.hideCategories;
    if (preferences.hideCategories) $(".menu-bar details:nth-child(3) summary").focus();
  },
  "next-categories": () => {
    const rail = $("#views");
    const end = rail.scrollLeft + rail.clientWidth >= rail.scrollWidth - 5;
    rail.scrollTo({ left: end ? 0 : rail.scrollLeft + rail.clientWidth * 0.8 });
  },
  "close-dialog": () => dialog.close(),
  "close-inspector": () => {
    const id = currentId;
    currentId = undefined;
    render();
    rows.get(id)?.querySelector(".file-name").focus();
  },
  "more-details": () => {
    if (inspectorTab !== "status") selectTab("status");
    $("#transfer-extra").hidden = !$("#transfer-extra").hidden;
    updateDetailLabel();
  },
};

document.addEventListener("click", async event => {
  const menu = event.target.closest(".menu-bar details, .toolbar-more");
  for (const open of $$(".menu-bar details[open], .toolbar-more[open]")) if (open !== menu) open.open = false;
  const control = event.target.closest("[data-command]");
  if (control && !control.disabled) {
    if (menu) menu.open = false;
    try {
      await commands[control.dataset.command]?.();
    } catch (error) {
      flash(error.message, true);
    }
    return;
  }
  const category = event.target.closest("[data-view]");
  if (category) {
    currentView = category.dataset.view;
    render();
    return;
  }
  const th = event.target.closest("[data-sort]");
  if (th) {
    const key = th.dataset.sort;
    direction = order === key ? -direction : key === "updated" ? -1 : 1;
    order = key;
    render();
    return;
  }
  const tab = event.target.closest("[data-tab]");
  if (tab) selectTab(tab.dataset.tab);
  const row = event.target.closest("tr[data-id]");
  if (row) selectJob(row.dataset.id);
});

$("#download-rows").addEventListener("dblclick", event => {
  const row = event.target.closest("tr[data-id]");
  if (!row) return;
  selectJob(row.dataset.id);
  if (selected()?.state === "completed") jobAction("open").catch(error => flash(error.message, true));
});

document.addEventListener("keydown", event => {
  if (event.key === "Escape") for (const menu of $$(".menu-bar details[open], .toolbar-more[open]")) menu.open = false;
  if (event.altKey && event.key.toLowerCase() === "n" && !dialog.open) {
    event.preventDefault();
    showAdd();
  }
  if (event.key === "Delete" && event.target.closest("tr[data-id]") && selected() && !busy(selected())) {
    event.preventDefault();
    remove().catch(error => flash(error.message, true));
  }
});

$("#query").addEventListener("input", render);
bindForm($("#speed-form"), async data => {
  if (!selected()) return;
  await request("/api/job", { id: currentId, ...data });
  flash("Saved.");
  await refresh();
});
bindForm($("#completion-form"), async data => {
  if (!selected() || !confirmCompletion(data.completion)) return;
  await request("/api/job", { id: currentId, ...data });
  flash("Saved.");
  await refresh();
});

function incoming(event) {
  const types = event.dataTransfer.types;
  return types.includes("text/uri-list") || types.includes("text/plain");
}
document.addEventListener("dragenter", event => {
  if (!incoming(event)) return;
  event.preventDefault();
  dragDepth++;
  if (!dialog.open) $("#drop-target").hidden = false;
});
document.addEventListener("dragover", event => {
  if (incoming(event)) event.preventDefault();
});
document.addEventListener("dragleave", () => {
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) $("#drop-target").hidden = true;
});
document.addEventListener("drop", event => {
  dragDepth = 0;
  $("#drop-target").hidden = true;
  if (!incoming(event)) return;
  event.preventDefault();
  const text = event.dataTransfer.getData("text/uri-list") || event.dataTransfer.getData("text/plain");
  const urls = text.split(/\r?\n/).map(line => line.trim()).filter(line => /^(https?|ftps?|mms|mmsh|mmst):\/\//i.test(line));
  if (urls.length === 1) showAdd(urls[0]);
  if (urls.length > 1) showBatch(urls);
});

async function prepareExport(button) {
  const id = button.closest("tr").dataset.id;
  const existing = exportsById.get(id);
  if (existing && existing.until > Date.now()) return;
  const { path } = await request("/api/export", { id });
  exportsById.set(id, { path, until: Date.now() + 240000 });
}

for (const type of ["pointerover", "focusin"]) {
  $("#download-rows").addEventListener(type, event => {
    const control = event.target.closest(".file-name[draggable='true']");
    if (control) prepareExport(control).catch(() => {});
  });
}
$("#download-rows").addEventListener("dragstart", event => {
  const control = event.target.closest(".file-name[draggable='true']");
  if (!control) return;
  const id = control.closest("tr").dataset.id;
  const entry = exportsById.get(id);
  if (!entry || entry.until <= Date.now()) {
    event.preventDefault();
    prepareExport(control).then(() => flash("Ready to drag.")).catch(error => flash(error.message, true));
    return;
  }
  event.dataTransfer.setData("DownloadURL", "application/octet-stream:" + control.textContent.replace(/:/g, "_") + ":" + location.origin + entry.path);
  event.dataTransfer.effectAllowed = "copy";
});

systemTheme.addEventListener("change", applyAppearance);
applyAppearance();
refresh();
let polling = false;
setInterval(async () => {
  if (polling) return;
  polling = true;
  try { await refresh(); } finally { polling = false; }
}, 850);
