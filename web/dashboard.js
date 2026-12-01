"use strict";

const byId = (id) => document.getElementById(id);
const token = document.querySelector('meta[name="codex-token"]').content;
const platform = navigator.userAgentData?.platform || navigator.platform || "";
const terminalCommand = /^win/i.test(platform) ? "py -3 codex_accounts.py" : "python3 codex_accounts.py";
const state = {
  profiles: [], active: null, selected: null, quota: new Map(), pending: new Set(),
  refreshing: false, action: null, busy: false,
};
const dialog = byId("action-dialog");

function element(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  node.append(...children);
  return node;
}

function button(label, action, style = "secondary") {
  return element("button", {type: "button", class: "button " + style, "data-action": action}, label);
}

async function request(path, {body, type = "application/json", headers = {}, binary = false} = {}) {
  const options = {headers: {"X-Codex-Token": token, ...headers}};
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = type;
    options.body = type === "application/json" ? JSON.stringify(body) : body;
  }
  const response = await fetch("/api/" + path, options);
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    throw new Error(payload.error || "Codex Accounts could not complete the request.");
  }
  return binary ? response : response.json();
}

function notice(message = "", error = false) {
  const node = byId("notice");
  node.hidden = !message;
  node.classList.toggle("error", error);
  node.textContent = message;
}

async function loadDashboard(preferred) {
  const dashboard = await request("dashboard");
  state.profiles = dashboard.profiles;
  state.active = dashboard.active;
  const name = preferred || state.selected;
  state.selected = state.profiles.some((profile) => profile.name === name)
    ? name : state.active?.name || state.profiles[0]?.name || null;
  render();
}

function showView(view) {
  const accounts = view === "accounts";
  byId("accounts-view").hidden = !accounts;
  byId("transfer-view").hidden = accounts;
  byId("breadcrumb").textContent = accounts ? "Accounts" : "Backup & transfer";
  document.querySelectorAll("nav [data-view]").forEach((tab) => {
    if (tab.dataset.view === view) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  });
  notice();
}

function avatar(name) {
  return element("span", {class: "avatar", "aria-hidden": "true"}, name.slice(0, 2).toUpperCase());
}

function percent(value) {
  return typeof value === "number" ? `${Math.round(value)}%` : "—";
}

function renderProfiles() {
  const query = byId("search").value.trim().toLowerCase();
  const filtered = state.profiles.filter((profile) =>
    [profile.name, profile.email, profile.plan].some((value) => value.toLowerCase().includes(query)));
  const list = byId("profile-list");
  if (filtered.length === 0) {
    const message = state.profiles.length ? "No profiles match your search." :
      "Save the active Codex account or import a backup to get started.";
    list.replaceChildren(element("p", {class: "empty-state"}, message));
    return;
  }

  const table = element("table", {"aria-label": "Saved profiles"});
  const headings = ["Profile", "5-hour left", "Weekly left"].map((label) => element("th", {scope: "col"}, label));
  table.append(element("thead", {}, element("tr", {}, ...headings)));
  const rows = element("tbody");
  for (const profile of filtered) {
    const selected = profile.name === state.selected;
    const label = element("span", {class: "profile-label"}, element("strong", {}, profile.name),
      element("small", {}, profile.active ? "Active session" : profile.email || profile.plan || "Saved profile"));
    const control = element("button", {type: "button", class: "profile-button",
      "data-profile": profile.name, "aria-pressed": String(selected)}, avatar(profile.name), label);
    const quota = state.quota.get(profile.name);
    const values = [quota?.five_hour?.remaining, quota?.weekly?.remaining].map((value) =>
      element("td", {class: typeof value === "number" ? "value" : "value muted"}, percent(value)));
    rows.append(element("tr", {class: selected ? "selected" : ""}, element("td", {}, control), ...values));
  }
  table.append(rows);
  list.replaceChildren(table);
}

function quotaWindow(label, window) {
  const remaining = window?.remaining;
  const info = element("div", {},
    element("div", {class: "quota-line"}, element("span", {}, label), element("strong", {}, percent(remaining))));
  if (remaining !== null && remaining !== undefined) {
    info.append(element("progress", {max: "100", value: remaining, "aria-label": label,
      class: remaining <= 30 ? "low" : ""}));
    if (window.reset) {
      const now = new Date();
      const reset = new Date(window.reset * 1000);
      const sameDay = now.toDateString() === reset.toDateString();
      const options = sameDay ? {timeStyle: "short"} : {dateStyle: "medium", timeStyle: "short"};
      info.append(element("small", {class: "quota-reset"}, "Resets " + reset.toLocaleString(undefined, options)));
    }
  }
  return info;
}

function renderDetails() {
  const detail = byId("detail");
  const profile = state.profiles.find((item) => item.name === state.selected);
  if (!profile) {
    detail.replaceChildren(element("p", {class: "empty-state"}, "Profile details will appear here."));
    return;
  }
  const identity = element("div", {class: "detail-identity"}, avatar(profile.name),
    element("div", {}, element("h2", {}, profile.name), element("p", {}, profile.email || "Saved Codex profile")));
  const tags = element("div", {class: "detail-status"});
  if (profile.active) tags.append(element("span", {class: "pill"}, "Active"));
  if (profile.plan) tags.append(element("span", {class: "pill"}, profile.plan));

  const check = element("button", {type: "button", class: "text-button", "data-action": "quota"}, "Check now");
  check.disabled = state.pending.has(profile.name) || state.refreshing;
  const quota = element("div", {class: "quota-section"}, element("div", {class: "quota-title"}, "Usage limits", check));
  const result = state.quota.get(profile.name);
  if (state.pending.has(profile.name)) {
    quota.append(element("p", {class: "quota-note", role: "status"}, "Checking limits…"));
  } else if (result?.error) {
    quota.append(element("p", {class: "quota-note"}, result.error));
  } else {
    quota.append(quotaWindow("5-hour capacity", result?.five_hour), quotaWindow("Weekly capacity", result?.weekly));
    if (result?.credits !== null && result?.credits !== undefined) {
      quota.append(element("div", {class: "quota-line"}, "Reset credits", element("strong", {}, String(result.credits))));
    }
  }

  const switchButton = button(profile.active ? "Active profile" : "Switch to profile", "switch", "primary");
  switchButton.disabled = profile.active;
  const actions = element("div", {class: "detail-actions"}, switchButton,
    button("Export ZIP", "export"), button("Remove", "remove"));
  detail.replaceChildren(element("p", {class: "detail-kicker"}, "Profile details"), identity, tags, quota, actions);
}

function render() {
  byId("profile-count").textContent = state.profiles.length;
  byId("active-name").textContent = state.active?.name || (state.active ? "Unsaved profile" : "No active session");
  byId("active-description").textContent = state.active
    ? [state.active.email, state.active.plan].filter(Boolean).join(" · ") || "Signed in on this device"
    : "Sign in to Codex to save your active account.";
  byId("sign-out").hidden = !state.active;
  document.querySelector('[data-action="save"]').disabled = !state.active;
  byId("export-all").disabled = !state.profiles.length;
  byId("refresh").disabled = state.refreshing || !state.profiles.length;
  renderProfiles();
  renderDetails();
}

async function checkQuota(name) {
  if (state.pending.has(name)) return;
  state.pending.add(name);
  renderDetails();
  try {
    state.quota.set(name, await request("quota", {body: {name}}));
  } catch (error) {
    state.quota.set(name, {error: error.message});
  } finally {
    state.pending.delete(name);
    renderProfiles();
    renderDetails();
  }
}

async function refreshLimits() {
  if (state.refreshing) return;
  state.refreshing = true;
  byId("refresh").textContent = "Refreshing…";
  render();
  try {
    for (const profile of state.profiles) await checkQuota(profile.name);
  } finally {
    state.refreshing = false;
    byId("refresh").textContent = "↻ Refresh limits";
    render();
  }
}

function nameField(value = "") {
  const input = element("input", {name: "name", maxlength: "40", required: "", autocomplete: "off",
    placeholder: "e.g. personal", pattern: "[A-Za-z0-9][A-Za-z0-9_\\-]{0,39}"});
  input.value = value;
  return input;
}

function field(label, input) {
  return element("label", {class: "dialog-field"}, label, input);
}

function setDialogError(message = "") {
  byId("dialog-error").textContent = message;
  byId("dialog-error").hidden = !message;
}

function openDialog(action) {
  const name = state.selected;
  const settings = {
    save: ["Save active profile", "Store this device’s current Codex sign-in in your local library.", "Save profile"],
    import: ["Import profiles", "Choose a ZIP exported from Codex Accounts.", "Import ZIP"],
    switch: [`Switch to ${name}?`, "Save your work first. Codex clients and VS Code may close during the switch.", "Switch profile"],
    remove: [`Remove ${name}?`, "A recovery copy will be kept locally. Your current Codex sign-in stays active.", "Remove profile"],
    "sign-out": ["Sign out locally?", "Save your work first. Codex clients and VS Code may close. Your saved profiles remain available.", "Sign out"],
    terminal: ["Terminal mode", "Run this command from the Codex Accounts folder.", "Copy command"],
  };
  const [title, description, submit] = settings[action];
  state.action = {type: action, name};
  byId("dialog-title").textContent = title;
  byId("dialog-description").textContent = description;
  byId("dialog-submit").textContent = submit;
  byId("dialog-submit").className = ["remove", "sign-out"].includes(action) ? "button danger" : "button primary";
  const fields = byId("dialog-fields");
  fields.replaceChildren();
  setDialogError();
  if (action === "save") fields.append(field("Profile name", nameField(state.active?.name || "")));
  if (action === "import") {
    const type = element("select", {name: "package_type"},
      element("option", {value: "single"}, "Single profile"), element("option", {value: "group"}, "All profiles"));
    const label = field("Profile name", nameField());
    const input = label.querySelector("input");
    type.addEventListener("change", () => {
      label.hidden = type.value === "group";
      input.disabled = label.hidden;
    });
    fields.append(field("ZIP type", type),
      field("Package", element("input", {name: "package", type: "file", accept: ".zip,application/zip", required: ""})),
      label);
  }
  if (action === "terminal") fields.append(element("code", {}, terminalCommand));
  dialog.showModal();
  (fields.querySelector("input, select") || dialog.querySelector(".dialog-actions [data-action]")).focus();
}

async function download(name = "") {
  try {
    const response = await request("export", {body: {name}, binary: true});
    const url = URL.createObjectURL(await response.blob());
    const filename = response.headers.get("Content-Disposition")?.match(/filename="([^"]+)"/)?.[1];
    const link = element("a", {href: url, download: filename || "codex-accounts.zip"});
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
    notice("ZIP downloaded. Keep it private.");
  } catch (error) {
    notice(error.message, true);
  }
}

function dialogBusy(busy) {
  state.busy = busy;
  dialog.querySelectorAll("button").forEach((control) => { control.disabled = busy; });
}

byId("action-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (state.busy) return;
  const {type, name} = state.action;
  const fields = new FormData(event.currentTarget);
  setDialogError();
  dialogBusy(true);
  try {
    if (type === "terminal") {
      await navigator.clipboard.writeText(terminalCommand);
      dialog.close();
      notice("Terminal command copied.");
      return;
    }
    let result;
    if (type === "import") {
      const file = fields.get("package");
      if (file.size > 32 * 1024 * 1024) throw new Error("Choose a ZIP smaller than 32 MB.");
      const label = fields.get("package_type") === "single" ? fields.get("name").trim().toLowerCase() : "";
      result = await request("import", {body: file, type: "application/zip", headers: {"X-Profile-Name": label}});
      state.quota.clear();
    } else {
      result = await request(type, {body: {name: type === "save" ? fields.get("name") : (name || "")}});
      if (type === "switch" || type === "sign-out" || type === "save") state.quota.clear();
      if (type === "remove") state.quota.delete(name);
    }
    dialog.close();
    notice(result.message);
    await loadDashboard(type === "save" ? fields.get("name").trim().toLowerCase() : undefined);
  } catch (error) {
    if (dialog.open) setDialogError(error.message);
    else notice(error.message, true);
  } finally {
    dialogBusy(false);
  }
});

dialog.addEventListener("cancel", (event) => { if (state.busy) event.preventDefault(); });
byId("search").addEventListener("input", renderProfiles);
document.addEventListener("click", async (event) => {
  const target = event.target.closest("button");
  if (!target || target.disabled) return;
  const {view, profile, action} = target.dataset;
  if (view) showView(view);
  if (profile) {
    state.selected = profile;
    renderProfiles();
    renderDetails();
    [...document.querySelectorAll(".profile-button")].find((item) => item.dataset.profile === profile)?.focus();
  }
  if (["save", "import", "remove", "switch", "sign-out", "terminal"].includes(action)) openDialog(action);
  if (action === "close-dialog") dialog.close();
  if (action === "quota") await checkQuota(state.selected);
  if (action === "refresh") await refreshLimits();
  if (action === "export" || action === "export-all") {
    target.disabled = true;
    try {
      await download(action === "export" ? state.selected : "");
    } finally {
      target.disabled = false;
    }
  }
});

render();
loadDashboard().catch((error) => notice(error.message, true));
