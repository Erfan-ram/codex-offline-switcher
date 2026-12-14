"use strict";

const byId = (id) => document.getElementById(id);
const token = document.querySelector('meta[name="codex-token"]').content;
const state = {
  profiles: [], active: null, selected: null, quota: new Map(), pending: new Set(),
  refreshing: false, action: null, busy: false, quotaTasks: new Map(),
  autoRefresh: true, refreshTimer: null, restarting: false, updateChecking: false, autoReopen: true,
};
const dialog = byId("action-dialog");
const locale = "fa-IR";
const quotaIntervalMs = 60_000;
const autoRefreshKey = "codex-accounts-auto-refresh";
const numberFormat = new Intl.NumberFormat(locale);
const percentFormat = new Intl.NumberFormat(locale, {style: "percent", maximumFractionDigits: 0});

function element(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  node.append(...children);
  return node;
}

function icon(name) {
  const paths = {
    accounts: "M4 4h6v6H4z M14 4h6v6h-6z M4 14h6v6H4z M14 14h6v6h-6z",
    terminal: "m5 7 5 5-5 5 M13 17h6",
    transfer: "M4 8h15m-4-4 4 4-4 4 M20 16H5m4-4-4 4 4 4",
    refresh: "M20 7v5h-5 M4 17v-5h5 M6 7a7 7 0 0 1 12-1l2 3 M4 15l2 3a7 7 0 0 0 12-1",
    import: "M12 3v12m-4-4 4 4 4-4 M4 16v4h16v-4",
    export: "M12 15V3m-4 4 4-4 4 4 M4 16v4h16v-4",
    plus: "M12 5v14 M5 12h14",
    search: "M10.5 3a7.5 7.5 0 1 0 0 15 7.5 7.5 0 0 0 0-15 M16 16l5 5",
  };
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "ui-icon");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(svg.namespaceURI, "path");
  path.setAttribute("d", paths[name] || paths.accounts);
  svg.append(path);
  return svg;
}

function button(label, action, style = "secondary") {
  return element("button", {type: "button", class: "button " + style, "data-action": action}, label);
}

function profileAction(label, action, name, style = "secondary") {
  const control = button(label, action, style);
  control.setAttribute("data-target-profile", name);
  return control;
}

function selectProfile(name) {
  if (state.busy || !state.profiles.some((item) => item.name === name)) return;
  state.selected = name;
  renderProfiles();
  renderDetails();
}

async function request(path, {body, type = "application/json", headers = {}, binary = false} = {}) {
  const options = {headers: {"X-Codex-Token": token, ...headers}};
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = type;
    options.body = type === "application/json" ? JSON.stringify(body) : body;
  }
  let response;
  try {
    response = await fetch("/api/" + path, options);
  } catch {
    throw new Error("ارتباط با داشبورد محلی قطع شده. بررسی کن که برنامه هنوز در حال اجرا باشه.");
  }
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    throw new Error(payload.error || "انجام درخواست ممکن نشد. دوباره تلاش کن.");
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
  byId("breadcrumb").textContent = accounts ? "حساب‌ها" : "پشتیبان‌گیری و انتقال";
  document.querySelectorAll("nav [data-view]").forEach((tab) => {
    if (tab.dataset.view === view) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  });
  notice();
}

function avatar(name) {
  let hue = 0;
  for (const letter of name) hue = (hue * 31 + letter.codePointAt(0)) % 360;
  const badge = element("span", {class: "avatar", "aria-hidden": "true"}, name.slice(0, 2).toUpperCase());
  badge.style.setProperty("--avatar-hue", String(hue));
  return badge;
}

function percent(value) {
  return typeof value === "number" ? percentFormat.format(value / 100) : "—";
}

function quotaTone(value) {
  if (value > 90) return "full";
  if (value > 60) return "healthy";
  if (value > 30) return "moderate";
  if (value > 10) return "low";
  return "critical";
}

function resetCountdown(reset, weekly = false, now = Date.now(), compact = false) {
  if (!Number.isFinite(reset) || reset <= 0) return "";
  const minutes = Math.max(0, Math.ceil((reset * 1000 - now) / 60000));
  if (!minutes) return compact ? "آمادهٔ بازنشانی" : "زمان بازنشانی رسیده";
  const days = Math.floor(minutes / 1440);
  const hours = Math.floor(minutes / 60) % 24;
  const parts = [];
  if (weekly && days) parts.push(numberFormat.format(days) + " روز");
  const totalHours = weekly ? hours : Math.floor(minutes / 60);
  if (totalHours) parts.push(numberFormat.format(totalHours) + " ساعت");
  if ((!weekly && minutes % 60) || !parts.length) parts.push(numberFormat.format(minutes % 60) + " دقیقه");
  return (compact ? "↻ " : "") + parts.join(" و ") + (compact ? "" : " تا بازنشانی");
}

function resetBadge(name) {
  const credits = state.quota.get(name)?.credits;
  return typeof credits === "number" && credits > 0
    ? element("button", {type: "button", class: "reset-badge", "data-reset-profile": name,
      title: "مصرف یک اعتبار و بازنشانی سهمیه پس از تأیید"},
      icon("refresh"), numberFormat.format(credits) + " ریست آماده")
    : null;
}

function resetCell(name) {
  const badge = resetBadge(name);
  if (badge) return badge;
  const credits = state.quota.get(name)?.credits;
  return element("span", {class: "reset-empty"}, credits === 0 ? "ندارد" : "—");
}

function quotaCell(name, key) {
  const quota = state.quota.get(name);
  const value = quota?.[key]?.remaining;
  if (typeof value === "number") {
    const window = quota[key];
    const cell = element("div", {class: "table-quota quota-" + quotaTone(value)},
      element("strong", {}, percent(value)),
      element("progress", {max: "100", value, "aria-label": key === "five_hour" ? "ماندهٔ پنج‌ساعته" : "ماندهٔ هفتگی"}));
    const countdown = resetCountdown(window.reset, key === "weekly", Date.now(), true);
    if (countdown) cell.append(element("small", {class: "table-countdown",
      title: new Date(window.reset * 1000).toLocaleString(locale)}, countdown));
    return cell;
  }
  const text = state.pending.has(name) ? "در حال بررسی…" : quota?.auth_status === "login_required"
    ? "نیاز به لاگین مجدد اکانت" : quota?.error ? "نیاز به بررسی" : quota ? "سرویس گزارش نکرده" : "بررسی نشده";
  const label = element("span", {class: "quota-status", title: quota?.error || text}, text);
  if (quota?.auth_status === "login_required") return element("span", {class: "quota-login-required", title: quota.error}, text);
  if (quota?.error) return element("button", {type: "button", class: "quota-retry",
    [quota.refresh_available ? "data-refresh-profile" : "data-check-profile"]: name,
    title: quota.error}, quota.refresh_available ? "تازه‌سازی ورود" : label);
  return label;
}

function renderProfiles() {
  const query = byId("search").value.trim().toLowerCase();
  const filtered = state.profiles.filter((profile) =>
    [profile.name, profile.email, profile.plan].some((value) => value.toLowerCase().includes(query)));
  const list = byId("profile-list");
  if (filtered.length === 0) {
    const message = state.profiles.length ? "پروفایلی مطابق جست‌وجو پیدا نشد." :
      "حساب فعال رو ذخیره کن یا یک فایل پشتیبان وارد کن.";
    list.replaceChildren(element("p", {class: "empty-state"}, message));
    return;
  }

  const table = element("table", {"aria-label": "پروفایل‌های ذخیره‌شده"});
  const headings = ["پروفایل", "ماندهٔ ۵ ساعته", "ماندهٔ هفتگی", "ریست"].map((label) => element("th", {scope: "col"}, label));
  table.append(element("thead", {}, element("tr", {}, ...headings)));
  const rows = element("tbody");
  for (const profile of filtered) {
    const selected = profile.name === state.selected;
    const label = element("span", {class: "profile-label"}, element("strong", {dir: "auto"}, profile.name),
      element("small", {dir: "auto"}, profile.active ? "حساب فعال" : profile.email || profile.plan || "پروفایل ذخیره‌شده"));
    const badge = resetBadge(profile.name);
    const control = element("button", {type: "button", class: "profile-button",
      "data-profile": profile.name, "aria-pressed": String(selected)}, avatar(profile.name), label);
    const quota = state.quota.get(profile.name);
    const values = ["five_hour", "weekly"].map((key) => {
      const value = quota?.[key]?.remaining;
      return element("td", {class: typeof value === "number" ? "value" : "value muted", "data-quota": key},
        quotaCell(profile.name, key));
    });
    rows.append(element("tr", {"data-row-profile": profile.name,
      class: [selected ? "selected" : "", badge ? "has-reset" : ""].join(" ")},
      element("td", {}, element("div", {class: "profile-row-actions"}, element("button", {type: "button", class: "row-warmup",
        "data-warmup-profile": profile.name, "aria-label": "وارم‌آپ " + profile.name,
        title: "ارسال درخواست کوتاه پس از تأیید و تازه‌سازی سهمیه"}, icon("refresh"), "وارم‌آپ"), control)), ...values,
      element("td", {class: "reset-cell"}, resetCell(profile.name))));
  }
  table.append(rows);
  list.replaceChildren(table);
}

function quotaWindow(label, window) {
  const remaining = window?.remaining;
  const info = element("div", {class: typeof remaining === "number" ? "quota-" + quotaTone(remaining) : ""},
    element("div", {class: "quota-line"}, element("span", {}, label), element("strong", {}, percent(remaining))));
  if (remaining !== null && remaining !== undefined) {
    info.append(element("progress", {max: "100", value: remaining, "aria-label": label,
      }));
    if (window.reset) {
      const now = new Date();
      const reset = new Date(window.reset * 1000);
      const sameDay = now.toDateString() === reset.toDateString();
      const options = sameDay ? {timeStyle: "short"} : {dateStyle: "medium", timeStyle: "short"};
      info.append(element("small", {class: "quota-reset"}, "بازنشانی: " + reset.toLocaleString(locale, options)));
      info.append(element("small", {class: "quota-reset"}, resetCountdown(window.reset, label.includes("هفتگی"))));
    }
  }
  return info;
}

function quotaDetails(name) {
  const result = state.quota.get(name);
  if (!result && state.pending.has(name)) {
    return [element("p", {class: "quota-note", role: "status"}, "در حال بررسی سهمیه…")];
  }
  if (result?.error) return [element("p", {class: "quota-note"}, result.error)];

  const rows = [quotaWindow("سهمیهٔ ۵ ساعته", result?.five_hour), quotaWindow("سهمیهٔ هفتگی", result?.weekly)];
  if (result?.credits !== null && result?.credits !== undefined) {
    rows.push(element("div", {class: "quota-line"}, "اعتبار بازنشانی",
      element("strong", {}, numberFormat.format(result.credits))));
  }
  return rows;
}

function renderDetails() {
  const detail = byId("detail");
  const profile = state.profiles.find((item) => item.name === state.selected);
  detail.classList.toggle("has-reset", (state.quota.get(state.selected)?.credits || 0) > 0);
  if (!profile) {
    detail.replaceChildren(element("p", {class: "empty-state"}, "جزئیات پروفایل انتخاب‌شده اینجا نمایش داده می‌شه."));
    renderQuotaControls();
    return;
  }
  const identity = element("div", {class: "detail-identity"}, avatar(profile.name),
    element("div", {}, element("h2", {dir: "auto"}, profile.name), element("p", {dir: "auto"}, profile.email || "پروفایل کدکس")));
  const tags = element("div", {class: "detail-status"});
  if (profile.active) tags.append(element("span", {class: "pill"}, "فعال"));
  if (profile.plan) tags.append(element("span", {class: "pill"}, profile.plan));
  const badge = resetBadge(profile.name);
  if (badge) tags.append(badge);

  const check = element("button", {type: "button", class: "text-button", "data-action": "quota",
    "data-target-profile": profile.name}, "بررسی سهمیه");
  const quota = element("div", {class: "quota-section"}, element("div", {class: "quota-title"}, "سهمیه‌ها", check),
    element("div", {class: "quota-data", id: "quota-data"}, ...quotaDetails(profile.name)));

  const switchButton = profileAction(profile.active ? "پروفایل فعال" : "فعال کردن پروفایل", "switch", profile.name, "primary");
  switchButton.disabled = profile.active;
  const actions = element("div", {class: "detail-actions"}, switchButton,
    profileAction("تازه‌سازی ورود", "refresh-auth", profile.name), profileAction("وارم‌آپ", "warmup", profile.name),
    profileAction("خروجی ZIP", "export", profile.name), profileAction("حذف «" + profile.name + "»", "remove", profile.name));
  detail.replaceChildren(element("p", {class: "detail-kicker"}, "جزئیات پروفایل"), identity, tags, quota, actions);
  renderQuotaControls();
}

function renderQuotaControls() {
  const refresh = byId("refresh");
  refresh.disabled = state.refreshing || state.pending.size > 0 || !state.profiles.length;
  const label = state.refreshing ? "در حال بررسی…" : "↻ به‌روزرسانی سهمیه‌ها";
  if (refresh.textContent.trim() !== label) refresh.textContent = label;
  const check = document.querySelector('[data-action="quota"]');
  if (check) check.disabled = state.refreshing || state.pending.has(state.selected);
}

function renderQuota(name) {
  for (const row of byId("profile-list").querySelectorAll("tbody tr")) {
    if (row.querySelector("[data-profile]").dataset.profile !== name) continue;
    row.classList.toggle("has-reset", (state.quota.get(name)?.credits || 0) > 0);
    row.querySelector(".reset-cell").replaceChildren(resetCell(name));
    for (const cell of row.querySelectorAll("[data-quota]")) {
      const value = state.quota.get(name)?.[cell.dataset.quota]?.remaining;
      cell.replaceChildren(quotaCell(name, cell.dataset.quota));
      cell.classList.toggle("muted", typeof value !== "number");
    }
    break;
  }
  if (name === state.selected) byId("quota-data")?.replaceChildren(...quotaDetails(name));
  if (name === state.selected) {
    byId("detail").classList.toggle("has-reset", (state.quota.get(name)?.credits || 0) > 0);
    const tags = document.querySelector("#detail .detail-status");
    tags?.querySelector(".reset-badge")?.remove();
    const badge = resetBadge(name);
    if (badge && tags) tags.append(badge);
  }
  renderQuotaControls();
}

function render() {
  byId("profile-count").textContent = numberFormat.format(state.profiles.length);
  byId("active-name").textContent = state.active?.name || (state.active ? "حساب ذخیره‌نشده" : "حساب فعالی وجود نداره");
  byId("active-description").textContent = state.active
    ? [state.active.email, state.active.plan].filter(Boolean).join(" · ") || "در این دستگاه وارد شدی"
    : state.profiles.length
      ? "برای فعال‌سازی دوباره، یک پروفایل ذخیره‌شده رو انتخاب کن."
      : "برای ذخیرهٔ اولین حساب، در کدکس وارد شو.";
  byId("sign-out").hidden = !state.active;
  document.querySelectorAll('[data-action="save"]').forEach((control) => { control.disabled = !state.active; });
  byId("save-unsaved").hidden = !state.active || Boolean(state.active.name);
  byId("export-all").disabled = !state.profiles.length;
  renderProfiles();
  renderDetails();
}

function checkQuota(name) {
  if (state.pending.has(name)) return state.quotaTasks.get(name);
  if (state.busy || state.restarting) return;
  const profile = state.profiles.find((item) => item.name === name);
  if (!profile) return;
  state.pending.add(name);
  renderQuota(name);
  const task = (async () => {
    let result;
    try {
      result = await request("quota", {body: {name}});
    } catch (error) {
      result = {error: error.message};
    } finally {
      state.pending.delete(name);
      state.quotaTasks.delete(name);
    }
    if (state.profiles.some((item) => item.name === name)) state.quota.set(name, result);
    renderQuota(name);
  })();
  state.quotaTasks.set(name, task);
  return task;
}

async function refreshActionQuota(name) {
  // Wait for a read started before the operation, then fetch a fresh result.
  await state.quotaTasks.get(name);
  await checkQuota(name);
}

function setAutoRefresh(enabled, persist = true) {
  state.autoRefresh = enabled;
  if (state.refreshTimer !== null) clearInterval(state.refreshTimer);
  state.refreshTimer = enabled ? setInterval(refreshLimits, quotaIntervalMs) : null;
  byId("auto-refresh").setAttribute("aria-checked", String(enabled));
  byId("auto-refresh-status").textContent = enabled ? "روشن" : "خاموش";
  if (persist) {
    try { localStorage.setItem(autoRefreshKey, String(enabled)); } catch { /* Keep working without browser storage. */ }
  }
}

async function refreshLimits() {
  if (state.busy || state.restarting || state.refreshing || state.pending.size || !state.profiles.length) return;
  state.refreshing = true;
  renderQuotaControls();
  try {
    for (const profile of state.profiles) await checkQuota(profile.name);
  } finally {
    state.refreshing = false;
    renderQuotaControls();
  }
}

function nameField(value = "") {
  const input = element("input", {name: "name", dir: "ltr", maxlength: "40", required: "", autocomplete: "off",
    placeholder: "مثلاً personal", pattern: "[A-Za-z0-9][A-Za-z0-9_\\-]{0,39}"});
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

async function loadResetOptions(action) {
  const fields = byId("dialog-fields");
  const submit = byId("dialog-submit");
  submit.disabled = true;
  fields.replaceChildren(element("p", {role: "status"}, "در حال دریافت اعتبارهای ریست…"));
  try {
    const {credits} = await request("reset-options", {body: {name: action.name}});
    if (!dialog.open || state.action !== action) return;
    if (!credits.length) {
      fields.replaceChildren(element("p", {role: "status"}, "اعتبار قابل استفاده‌ای برای این حساب پیدا نشد."));
      return;
    }
    const options = credits.map((credit, index) => {
      const title = credit.title || `اعتبار ریست ${numberFormat.format(index + 1)}`;
      const expires = credit.expires_at ? new Date(credit.expires_at) : null;
      const expiration = expires && Number.isFinite(expires.getTime())
        ? " · انقضا: " + expires.toLocaleString(locale, {dateStyle: "medium", timeStyle: "short"}) : "";
      return element("option", {value: credit.id}, title + expiration);
    });
    fields.replaceChildren(field("اعتبار ریست", element("select", {name: "credit"}, ...options)));
    submit.disabled = false;
  } catch (error) {
    if (!dialog.open || state.action !== action) return;
    fields.replaceChildren();
    setDialogError(error.message);
  }
}

function openDialog(action, targetName = state.selected) {
  const name = targetName;
  const settings = {
    update: ["به‌روزرسانی برنامه", "در حال بررسی آخرین نسخهٔ گیت‌هاب…", "نصب نسخهٔ جدید"],
    "refresh-auth": ["ورود «" + name + "» تازه شود؟", "مجوز ورود مستقیماً از سرویس OpenAI تازه می‌شود؛ نصب Codex CLI لازم نیست و پیام مدل ارسال نمی‌شود. کدکس این حساب را روی دستگاه‌های دیگر ببند. ورود فعال این دستگاه بازنویسی نمی‌شود؛ برای آن فقط آخرین نسخهٔ ورود فعلی ذخیره می‌شود. فقط اگر سرویس مجوز را قطعاً نامعتبر اعلام کند، پیام نیاز به لاگین مجدد نمایش داده می‌شود.", "تازه‌سازی و بررسی دسترسی"],
    warmup: ["وارم‌آپ «" + name + "» انجام شود؟", "فقط یک درخواست با مدل gpt-6.2-sol و ابزار واقعی جست‌وجوی وب ارسال می‌شود؛ یک موضوع عمومی در منابع رسمی بررسی می‌شود. این درخواست از سهمیه مصرف می‌کند. نتیجهٔ اجرای جست‌وجو و درصد قبل و بعد نمایش داده می‌شود. کاهش دقیق ۱٪ تضمینی نیست و درخواست تکراری ارسال نمی‌شود.", "وارم‌آپ با جست‌وجوی وب · یک درخواست"],
    reset: ["سهمیهٔ «" + name + "» ریست شود؟", "با تأیید، یک اعتبار ریست این اکانت مصرف می‌شود و بازه‌های واجد شرایط بازنشانی می‌شوند.", "مصرف یک اعتبار و ریست"],
    save: ["ذخیرهٔ پروفایل فعال", "حساب فعال کدکس رو روی همین دستگاه ذخیره کن.", "ذخیرهٔ پروفایل"],
    import: ["وارد کردن پروفایل‌ها", "فایل ZIP را انتخاب کن یا روی صفحه بینداز. ابتدا مشخصات حساب‌ها را بررسی کن.", "تأیید و ذخیره"],
    switch: [`پروفایل «${name}» فعال بشه؟`, "اول کارهایت را ذخیره کن؛ ChatGPT/Codex Desktop در ویندوز کامل و اجباری بسته می‌شود. " + (state.autoReopen ? "فقط برنامه‌هایی که باز بودند پس از سوییچ دوباره باز می‌شوند." : "بازکردن خودکار خاموش است؛ برنامه‌ها بسته می‌مانند."), "تعویض حساب"],
    remove: [`پروفایل «${name}» حذف بشه؟`, "اگر سهمیه در دسترس نیست، اول «تازه‌سازی ورود» را امتحان کن؛ شاید فقط توکن منقضی شده باشد. در صورت حذف، یک نسخه برای بازیابی روی دستگاه می‌ماند.", "حذف «" + name + "»"],
    "sign-out": [name ? `حساب «${name}» روی این دستگاه غیرفعال بشه؟` : "حساب فعال روی این دستگاه غیرفعال بشه؟",
      "آخرین اطلاعات ورود در پروفایل ذخیره می‌شه تا بتونی دوباره فعالش کنی. اول کارهات رو ذخیره کن؛ ممکنه کدکس و VS Code بسته بشن.",
      "غیرفعال‌کردن روی این دستگاه"],
  };
  const [title, description, submit] = settings[action];
  state.action = {type: action, name, attempts: action === "reset" ? new Map() : undefined};
  byId("dialog-title").textContent = title;
  byId("dialog-description").textContent = description;
  byId("dialog-submit").textContent = submit;
  byId("dialog-submit").className = ["remove", "sign-out", "reset"].includes(action) ? "button danger" : "button primary";
  const fields = byId("dialog-fields");
  fields.replaceChildren();
  setDialogError();
  if (["remove", "switch", "warmup", "refresh-auth"].includes(action)) {
    const profile = state.profiles.find((item) => item.name === name);
    fields.append(element("div", {class: "import-identity"}, element("strong", {dir: "auto"}, name),
      element("span", {dir: "auto"}, profile?.email || "ایمیل در پروفایل موجود نیست"),
      element("small", {}, [profile?.plan, profile?.active ? "حساب فعال این دستگاه" : ""].filter(Boolean).join(" · "))));
  }
  if (action === "save") fields.append(field("نام پروفایل", nameField(state.active?.name || "")));
  if (action === "save" && state.active) {
    fields.prepend(element("p", {class: "import-identity", dir: "auto"},
      [state.active.email, state.active.plan].filter(Boolean).join(" · ") || "حساب واردشدهٔ این دستگاه"));
  }
  if (action === "import") {
    const name = nameField();
    name.required = false;
    name.placeholder = "برای فایل تک‌پروفایل";
    fields.append(element("p", {class: "quota-note"}, "تا قبل از تأیید، پروفایلی ذخیره نمی‌شود."),
      field("فایل ZIP", element("input", {name: "package", type: "file", accept: ".zip,application/zip", required: ""})),
      field("نام پروفایل برای فایل تکی", name));
    fields.querySelector('[name="package"]').addEventListener("change", (event) => previewImport(event.target.files[0]));
    byId("dialog-submit").disabled = true;
  } else {
    byId("dialog-submit").disabled = false;
  }
  dialog.showModal();
  (fields.querySelector("input, select") || dialog.querySelector(".dialog-actions [data-action]")).focus();
  if (action === "reset") loadResetOptions(state.action);
}

async function previewImport(file) {
  const action = state.action;
  if (state.busy || action?.type !== "import") return;
  action.file = file;
  action.preview = null;
  byId("dialog-submit").disabled = true;
  byId("dialog-fields").querySelector(".import-preview")?.remove();
  setDialogError();
  if (!file) return;
  try {
    if (!file.name.toLowerCase().endsWith(".zip") || !file.size || file.size > 32 * 1024 * 1024) {
      throw new Error("یک فایل ZIP معتبر و کوچک‌تر از ۳۲ مگابایت انتخاب کن.");
    }
    byId("dialog-description").textContent = "در حال بررسی فایل و صحت اطلاعات…";
    const result = await request("import-preview", {body: file, type: "application/zip"});
    if (state.action !== action || action.file !== file || !dialog.open) return;
    action.preview = result;
    const preview = element("div", {class: "import-preview"});
    preview.append(element("strong", {}, result.kind === "group"
      ? numberFormat.format(result.profiles.length) + " پروفایل در بستهٔ گروهی" : "بستهٔ تک‌پروفایل"));
    for (const profile of result.profiles) {
      preview.append(element("div", {class: "import-identity"},
        element("strong", {dir: "auto"}, profile.name || profile.existing || "حساب جدید"),
        element("span", {dir: "auto"}, profile.email || "ایمیل در فایل موجود نیست"),
        element("small", {}, [profile.plan, profile.existing ? "ذخیره‌شده با نام " + profile.existing : "پروفایل جدید"].filter(Boolean).join(" · "))));
    }
    byId("dialog-fields").append(preview);
    const name = byId("dialog-fields").querySelector('[name="name"]');
    name.disabled = result.kind === "group";
    name.closest("label").hidden = name.disabled;
    if (!name.disabled && !name.value) {
      const profile = result.profiles[0];
      name.value = profile.existing || (profile.email || "account").split("@")[0].toLowerCase()
        .replace(/[^a-z0-9_-]/g, "-").slice(0, 40);
    }
    byId("dialog-description").textContent = "مشخصات را بررسی کن و برای ذخیره، تأیید را بزن.";
    byId("dialog-submit").disabled = false;
  } catch (error) {
    if (state.action === action && action.file === file) {
      setDialogError(error.message);
      byId("dialog-description").textContent = "بررسی فایل موفق نبود؛ فایل دیگری انتخاب کن.";
    }
  }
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
    notice("فایل ZIP دانلود شد. اون رو خصوصی نگه دار.");
  } catch (error) {
    notice(error.message, true);
  }
}

function dialogBusy(busy) {
  state.busy = busy;
  dialog.querySelectorAll("button, select").forEach((control) => { control.disabled = busy; });
}

function renderUpdateAvailability(version) {
  const available = Boolean(version.available);
  byId("app-update-badge").hidden = !available;
  byId("app-update-banner").hidden = !available;
  const title = version.installable === false ? "به‌روزرسانی نسخهٔ توسعه از طریق Git" :
    available ? "نسخهٔ جدید " + version.latest.slice(0, 7) + " آمادهٔ نصب است" : "برنامه به‌روز است";
  byId("app-update-button").setAttribute("title", title);
}

async function pollAppUpdate() {
  if (state.updateChecking || state.busy || state.restarting || document.hidden) return;
  state.updateChecking = true;
  try {
    const version = await request("update/check", {body: {}});
    renderUpdateAvailability(version);
  } catch { /* Keep the previous badge on a temporary network failure. */ }
  finally { state.updateChecking = false; }
}

async function checkAppUpdate() {
  if (state.busy || state.restarting) return;
  openDialog("update");
  const action = state.action;
  dialogBusy(true);
  try {
    const version = await request("update/check", {body: {}});
    renderUpdateAvailability(version);
    if (state.action !== action) return;
    action.version = version;
    if (version.installable === false) {
      byId("dialog-description").textContent = "این نسخه از مخزن Git اجرا شده. برای به‌روزرسانی از git pull استفاده کن و برنامه را دوباره اجرا کن.";
      return;
    }
    byId("dialog-fields").append(element("div", {class: "import-identity"},
      element("span", {}, "نسخهٔ فعلی: " + (version.current?.slice(0, 7) || "ثبت نشده")),
      element("strong", {}, "آخرین نسخه: " + version.latest.slice(0, 7)),
      element("small", {dir: "auto"}, version.summary)));
    byId("dialog-description").textContent = version.available
      ? "نسخهٔ شاخهٔ main از گیت‌هاب نصب می‌شود. ابتدا فایل‌های برنامه بکاپ می‌شوند؛ حساب‌ها و داده‌های محلی حفظ می‌شوند. پس از نصب، داشبورد دوباره باز می‌شود."
      : "برنامه همین حالا آخرین نسخه است.";
  } catch (error) { setDialogError(error.message); }
  finally {
    dialogBusy(false);
    byId("dialog-submit").disabled = !action.version?.available;
  }
}

async function reconnectAfterUpdate() {
  state.restarting = true;
  notice("نسخهٔ جدید نصب شد؛ منتظر راه‌اندازی دوبارهٔ داشبورد…");
  for (let attempt = 0; attempt < 45; attempt++) {
    try {
      const response = await fetch("/", {cache: "no-store"});
      if (response.ok) {
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        const next = page.querySelector('meta[name="codex-token"]')?.content;
        if (next && next !== token) { location.reload(); return; }
      }
    } catch { /* The old server is releasing the port. */ }
    await new Promise((resolve) => setTimeout(resolve, 700));
  }
  notice("فایل‌ها نصب شدند ولی اتصال دوباره تأیید نشد. میان‌بر Codex Accounts روی دسکتاپ را باز کن و صفحه را تازه کن.", true);
}

byId("action-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (state.busy || byId("dialog-submit").disabled) return;
  const {type, name, attempts} = state.action;
  const fields = new FormData(event.currentTarget);
  setDialogError();
  dialogBusy(true);
  try {
    let result;
    if (type === "update") {
      if (!state.action.version?.available) throw new Error("ابتدا نسخهٔ جدید را بررسی کن.");
      result = await request("update/apply", {body: {commit: state.action.version.latest}});
      dialog.close();
      if (result.updated) await reconnectAfterUpdate();
      else notice(result.message);
      return;
    } else if (type === "reset") {
      const credit = fields.get("credit");
      if (!credit) throw new Error("اعتبار ریست رو انتخاب کن.");
      if (!attempts.has(credit)) attempts.set(credit, crypto.randomUUID());
      result = await request("reset", {body: {name, credit, request_id: attempts.get(credit)}});
    } else if (type === "import") {
      const file = state.action.file;
      if (!state.action.preview) throw new Error("اول منتظر بررسی فایل بمان.");
      if (!file?.size) throw new Error("یک فایل ZIP انتخاب کن.");
      if (file.size > 32 * 1024 * 1024) throw new Error("یک فایل ZIP کوچک‌تر از ۳۲ مگابایت انتخاب کن.");
      const label = state.action.preview.kind === "group" ? "" : (fields.get("name") || "").trim().toLowerCase();
      if (state.action.preview.kind === "single" && !label) throw new Error("نام پروفایل را وارد کن.");
      result = await request("import", {body: file, type: "application/zip", headers: {"X-Profile-Name": label}});
    } else {
      result = await request(type, {body: {name: type === "save" ? fields.get("name") : (name || ""),
        ...(type === "switch" ? {auto_reopen: state.autoReopen} : {})}});
      if (type === "remove") state.quota.delete(name);
    }
    dialog.close();
    notice(type === "import" ? `${numberFormat.format(result.imported)} پروفایل وارد شد.` : result.message);
    const preferred = type === "save" ? fields.get("name").trim().toLowerCase() :
      type === "sign-out" ? name : undefined;
    await loadDashboard(preferred);
  } catch (error) {
    if (dialog.open) setDialogError(error.message);
    else notice(error.message, true);
  } finally {
    dialogBusy(false);
    if (state.action?.type === "import" && !state.action.preview) byId("dialog-submit").disabled = true;
    // Action updates work even when automatic polling is turned off.
    if (["warmup", "reset", "refresh-auth"].includes(type)) await refreshActionQuota(name);
    else if (type !== "sign-out" && type !== "update") for (const profile of state.profiles) checkQuota(profile.name);
  }
});

dialog.addEventListener("cancel", (event) => { if (state.busy) event.preventDefault(); });
document.addEventListener("dragover", (event) => {
  if (!Array.from(event.dataTransfer?.types || []).includes("Files")) return;
  event.preventDefault();
  if (!state.busy) document.body.classList.add("file-drag");
});
document.addEventListener("dragleave", (event) => {
  if (!event.relatedTarget) document.body.classList.remove("file-drag");
});
document.addEventListener("drop", (event) => {
  event.preventDefault();
  document.body.classList.remove("file-drag");
  if (state.busy) return;
  const files = Array.from(event.dataTransfer?.files || []);
  if (files.length !== 1) { notice("هر بار یک فایل ZIP تکی یا گروهی بینداز.", true); return; }
  if (dialog.open) dialog.close();
  openDialog("import");
  previewImport(files[0]);
});
byId("search").addEventListener("input", renderProfiles);
byId("auto-refresh").addEventListener("click", () => setAutoRefresh(!state.autoRefresh));
function setAutoReopen(enabled) {
  state.autoReopen = enabled;
  byId("auto-reopen").setAttribute("aria-checked", String(enabled));
  byId("auto-reopen-status").textContent = enabled ? "روشن" : "خاموش";
}
try { setAutoReopen(localStorage.getItem("codex-accounts-auto-reopen") !== "false"); } catch { setAutoReopen(true); }
byId("auto-reopen").addEventListener("click", () => {
  setAutoReopen(!state.autoReopen);
  try { localStorage.setItem("codex-accounts-auto-reopen", String(state.autoReopen)); } catch { }
});
document.addEventListener("click", async (event) => {
  const target = event.target.closest("button");
  const row = event.target.closest("[data-row-profile]");
  if (row && !target) { selectProfile(row.dataset.rowProfile); return; }
  if (!target || target.disabled) return;
  const {view, profile, action} = target.dataset;
  const actionName = target.dataset.targetProfile || state.selected;
  if (target.dataset.warmupProfile) {
    if (!state.busy) openDialog("warmup", target.dataset.warmupProfile);
    return;
  }
  if (target.dataset.resetProfile) {
    if (!state.busy) openDialog("reset", target.dataset.resetProfile);
    return;
  }
  if (target.dataset.refreshProfile) {
    if (!state.busy) openDialog("refresh-auth", target.dataset.refreshProfile);
    return;
  }
  if (target.dataset.checkProfile) await checkQuota(target.dataset.checkProfile);
  if (action === "update") { await checkAppUpdate(); return; }
  if (view) showView(view);
  if (profile) {
    selectProfile(profile);
    [...document.querySelectorAll(".profile-button")].find((item) => item.dataset.profile === profile)?.focus();
  }
  if (action === "sign-out") openDialog(action, state.active?.name ?? null);
  if (["save", "import", "remove", "switch", "warmup", "refresh-auth"].includes(action)) openDialog(action, actionName);
  if (action === "terminal") {
    target.disabled = true;
    try {
      const result = await request("terminal", {body: {}});
      notice(result.message);
    } catch (error) {
      notice(error.message, true);
    } finally {
      target.disabled = false;
    }
  }
  if (action === "close-dialog") dialog.close();
  if (action === "quota") await checkQuota(actionName);
  if (action === "refresh") await refreshLimits();
  if (action === "export" || action === "export-all") {
    target.disabled = true;
    try {
      await download(action === "export" ? actionName : "");
    } finally {
      target.disabled = false;
    }
  }
});

document.querySelectorAll(".brand-icon, .nav-icon, .summary-icon, .search-field > span, [data-action='save'] > span").forEach((node) => {
  const control = node.closest("[data-view], [data-action]");
  const name = node.matches(".brand-icon, .terminal-icon") ? "terminal"
    : node.closest(".search-field") ? "search"
    : control?.dataset.view === "transfer" ? "transfer"
    : control?.dataset.action === "save" ? "plus" : control?.dataset.action === "update" ? "refresh"
    : node.textContent.trim() === "↓" ? "export"
    : node.textContent.trim() === "↑" ? "import" : "accounts";
  node.replaceChildren(icon(name));
});
document.querySelectorAll("[data-action='export-all'], [data-action='import']").forEach((control) => {
  control.prepend(icon(control.dataset.action === "import" ? "import" : "export"));
});
render();
try { state.autoRefresh = localStorage.getItem(autoRefreshKey) !== "false"; } catch { /* Default to enabled. */ }
setAutoRefresh(state.autoRefresh, false);
loadDashboard().then(() => {
  refreshLimits();
}).catch((error) => notice(error.message, true));
pollAppUpdate();
setInterval(pollAppUpdate, 5 * 60_000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) pollAppUpdate(); });
