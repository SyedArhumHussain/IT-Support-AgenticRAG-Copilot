// IT Operations: staff dashboard (#ops-… addresses) and the requester's "My tickets".
// Every value shown comes from the API. Dynamic text is only ever inserted with textContent.
"use strict";

(function () {
  const { el, icon, chip, toast, openTicketForm } = window.LorivaUI;
  const $ = (id) => document.getElementById(id);
  const root = $("ops");
  const REFRESH_MS = 6000;
  const MY_REFRESH_MS = 20000;

  const PAGES = {
    overview: ["Overview", renderOverview],
    tickets: ["All Tickets", renderTickets],
    agent: ["Operations Agent", renderAgent],
    approvals: ["Pending Approvals", renderApprovals],
    executions: ["Execution History", renderExecutions],
    sla: ["SLA Monitoring", renderSla],
    activity: ["Activity Logs", renderActivity],
    settings: ["Settings", renderSettings],
  };
  const PRIORITY = { P1: "P1 – Critical", P2: "P2 – High", P3: "P3 – Medium", P4: "P4 – Low" };
  const ROLES = { admin: "Admin", it_support: "IT Support", approver: "Approver", viewer: "Viewer" };
  const STATUSES = ["open", "investigating", "awaiting_requester", "awaiting_approval", "approved", "executing",
    "verifying", "resolved", "escalated", "rejected", "failed", "cancelled"];
  // Tone is a hint only: the label always says the same thing.
  const TONES = {
    resolved: "good", succeeded: "good", passed: "good", completed: "good", on_track: "good", approved: "good",
    awaiting_requester: "warn", awaiting_approval: "warn", waiting_requester: "warn", waiting_approval: "warn",
    pending: "warn", at_risk: "warn", medium: "warn", changes_requested: "warn", uncertain: "warn",
    escalated: "bad", failed: "bad", breached: "bad", rejected: "bad", high: "bad", critical: "bad", blocked: "bad",
  };
  const STAGES = [
    ["Ticket received", ["receive_ticket"]],
    ["Investigation", ["investigate"]],
    ["Waiting for information", ["request_information", "analyze_response"]],
    ["Solution proposed", ["propose_action", "risk_assessment"]],
    ["Waiting for approval", ["human_approval"]],
    ["Executing action", ["execute_action"]],
    ["Verifying result", ["verify_result"]],
  ];
  const ACTIVE = ["queued", "running", "waiting_requester", "waiting_approval"];

  let session = null; // { user, permissions, csrf_token }: the cookie itself is HttpOnly
  let sessionRequest = null;
  let settingsRequest = null; // comes from the server's configuration, so it cannot change while open
  let renderId = 0;
  let shownAddress = "";
  const pageCache = new Map(); // address -> the elements last shown there
  let ticketQuery = { page: 1, sort: "created_at", order: "desc" };
  const pages = { agent: 1, executions: 1, sla: 1, activity: 1 };
  const filters = { executions: "", sla: "" };

  // ------------------------------------------------------------ who sees what
  // Only hides menus. The server checks every admin request itself.

  const ROLE_KEY = "loriva.role";
  let loginOff = false; // no database: there are no accounts to sign in with

  function applyAccess() {
    const allowed = {
      staff: Boolean(session),
      kb: loginOff || can("administer"),
      signout: !loginOff && (Boolean(session) || hasChosen()),
    };
    for (const node of document.querySelectorAll("[data-access]")) node.hidden = !allowed[node.dataset.access];
  }

  function chooseRole(role) {
    try { window.sessionStorage.setItem(ROLE_KEY, role); } catch (_) { /* ask again next time */ }
    $("role-dialog").close();
    applyAccess();
    if (role === "admin") window.location.hash = "ops-overview";
  }

  function hasChosen() {
    try { return Boolean(window.sessionStorage.getItem(ROLE_KEY)); } catch (_) { return false; }
  }

  // For staff this ends the session on the server. Users have no account, so it only goes back
  // to the first question. Reloading clears the chat and anything typed on the page.
  async function signOut() {
    if (session) {
      try {
        await api("POST", "/api/auth/logout");
      } catch (error) {
        if (error.status !== 401) {
          toast("You are still signed in", error.message, "error");
          return;
        }
      }
    }
    try { window.sessionStorage.removeItem(ROLE_KEY); } catch (_) { /* nothing was stored */ }
    window.history.replaceState(null, "", window.location.pathname);
    window.location.reload();
  }

  $("sign-out").addEventListener("click", signOut);

  async function welcome() {
    try {
      loginOff = !(await api("GET", "/api/ticket-options")).tracking;
      if (!loginOff) await loadSession();
    } catch (_) { /* not signed in, or the server is unreachable */ }
    applyAccess();
    if (!loginOff && !session && !route() && !hasChosen()) $("role-dialog").showModal();
  }

  $("role-user").addEventListener("click", () => chooseRole("user"));
  $("role-admin").addEventListener("click", () => chooseRole("admin"));

  // ------------------------------------------------------------ helpers

  const words = (value) => {
    if (value === "resolved") return "Completed"; // one name for it, for staff and requesters
    const text = String(value || "").replace(/_/g, " ").replace(/^waiting /, "waiting for ").replace(/\bsla\b/i, "SLA").replace(/\bvpn\b/i, "VPN");
    return text.charAt(0).toUpperCase() + text.slice(1);
  };
  const can = (permission) => Boolean(session && session.permissions.includes(permission));
  const date = (value) => value
    ? new Date(value).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "–";

  function duration(seconds) {
    if (seconds === null || seconds === undefined) return "–";
    const total = Math.round(Math.abs(seconds));
    const parts = [[86400, "d"], [3600, "h"], [60, "m"], [1, "s"]];
    const first = parts.findIndex(([size]) => total >= size);
    if (first === -1) return "0s";
    let rest = total;
    const shown = [];
    for (const [size, unit] of parts.slice(first, first + 2)) {
      const count = Math.floor(rest / size);
      rest -= count * size;
      if (count) shown.push(count + unit);
    }
    return shown.join(" ");
  }

  function add(parent, ...children) {
    parent.append(...children.filter((child) => child !== null && child !== undefined && child !== false));
    return parent;
  }

  function badge(value, label) {
    const node = el("span", "badge tone-" + (TONES[value] || "neutral"), label || words(value));
    if (value === "resolved") node.prepend(icon("check"));
    return node;
  }

  function button(label, variant, onClick, iconName) {
    const node = el("button", "button button-sm " + variant);
    node.type = "button";
    if (iconName) node.append(icon(iconName));
    node.append(el("span", "", label));
    if (onClick) node.addEventListener("click", onClick);
    return node;
  }

  function card(title, subtitle, ...children) {
    const node = el("section", "card ops-card");
    const header = el("header", "card-header");
    const text = el("div");
    add(text, el("h2", "card-title", title), subtitle && el("p", "card-subtitle", subtitle));
    header.append(text);
    const body = el("div", "ops-card-body");
    add(body, ...children);
    node.append(header, body);
    return node;
  }

  const empty = (text) => el("p", "ops-empty", text);

  function facts(entries) {
    const list = el("dl", "facts");
    for (const [name, value] of entries) {
      const row = el("div");
      const content = el("dd");
      content.append(value instanceof Node ? value : String(value === null || value === undefined || value === "" ? "–" : value));
      row.append(el("dt", "", name), content);
      list.append(row);
    }
    return list;
  }

  function ticketLink(id, text) {
    const link = el("a", "ops-link", text);
    link.href = "#ops-ticket-" + id;
    return link;
  }

  // columns: [heading, row => text or node, sort key?]
  function table(label, columns, rows, sorting) {
    const wrap = el("div", "table-wrap");
    wrap.tabIndex = 0;
    wrap.setAttribute("role", "region");
    wrap.setAttribute("aria-label", label);
    const node = el("table", "table");
    const head = el("tr");
    for (const [heading, , key] of columns) {
      const cell = el("th");
      cell.scope = "col";
      if (sorting && key) {
        const active = sorting.sort === key;
        const sorter = el("button", "sorter", heading + (active ? (sorting.order === "asc" ? " ↑" : " ↓") : ""));
        sorter.type = "button";
        sorter.addEventListener("click", () => sorting.onSort(key));
        if (active) cell.setAttribute("aria-sort", sorting.order === "asc" ? "ascending" : "descending");
        cell.append(sorter);
      } else {
        cell.textContent = heading;
      }
      head.append(cell);
    }
    const body = el("tbody");
    for (const row of rows) {
      const line = el("tr");
      for (const [, render] of columns) {
        const cell = el("td");
        const value = render(row);
        cell.append(value instanceof Node ? value : String(value === null || value === undefined ? "–" : value));
        line.append(cell);
      }
      body.append(line);
    }
    node.append(add(el("thead"), head), body);
    wrap.append(node);
    return wrap;
  }

  function pager(data, onPage) {
    const last = Math.max(1, Math.ceil(data.total / data.page_size));
    const bar = el("div", "pager");
    const previous = button("Previous", "button-ghost", () => onPage(data.page - 1));
    const next = button("Next", "button-ghost", () => onPage(data.page + 1));
    previous.disabled = data.page <= 1;
    next.disabled = data.page >= last;
    bar.append(el("span", "", data.total + (data.total === 1 ? " result" : " results") + " · page " + data.page + " of " + last), previous, next);
    return bar;
  }

  function select(label, options, value, onChange) {
    const node = el("select", "field field-sm");
    node.setAttribute("aria-label", label);
    for (const [key, text] of options) {
      const option = el("option", "", text);
      option.value = key;
      node.append(option);
    }
    node.value = value || "";
    if (onChange) node.addEventListener("change", () => onChange(node.value));
    return node;
  }

  // ------------------------------------------------------------ API

  class ApiError extends Error {
    constructor(status, message) {
      super(message);
      this.status = status;
    }
  }

  async function api(method, path, body, headers) {
    const options = { method, headers: { ...headers }, cache: "no-store" };
    // Requests with a ticket's own access code act as the requester, even if staff are signed in here.
    if (headers) options.credentials = "omit";
    if (body !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    if (method !== "GET" && session && !headers) options.headers["X-CSRF-Token"] = session.csrf_token;
    let response;
    try {
      response = await fetch(path, options);
    } catch (_) {
      throw new ApiError(0, "Could not reach the server.");
    }
    if (response.status === 204) return null;
    let data = {};
    try { data = await response.json(); } catch (_) { /* non-JSON error body */ }
    if (!response.ok) {
      throw new ApiError(response.status, typeof data.message === "string" ? data.message : "Request failed (HTTP " + response.status + ").");
    }
    return data;
  }

  // Run a change, report it, and redraw from the server's answer.
  async function change(work, done) {
    try {
      await work();
      if (done) toast(done, "", "success");
      await show();
      return true;
    } catch (error) {
      if (error.status === 401) { session = null; await show(); }
      toast("Not saved", error.message, "error");
      return false;
    }
  }

  // ------------------------------------------------------------ routing

  function route() {
    const hash = window.location.hash.slice(1);
    if (hash.startsWith("ops-ticket-")) return { page: "ticket", id: hash.slice(11) };
    if (hash.startsWith("ops-") && Object.hasOwn(PAGES, hash.slice(4))) return { page: hash.slice(4) };
    return null;
  }

  function setMode(current) {
    root.hidden = !current;
    $("chat-stats").hidden = Boolean(current);
    $("chat-workspace").hidden = Boolean(current);
    document.querySelector(".main").classList.toggle("is-ops", Boolean(current));
    $("page-title").textContent = !current ? "IT Support Copilot" : current.page === "ticket" ? "Ticket" : PAGES[current.page][0];
    if (!current) return;
    const target = "#ops-" + (current.page === "ticket" ? "tickets" : current.page);
    for (const link of document.querySelectorAll(".sidebar-nav .nav-item")) {
      const active = link.getAttribute("href") === target;
      link.classList.toggle("is-active", active);
      if (active) link.setAttribute("aria-current", "page"); else link.removeAttribute("aria-current");
    }
  }

  // Several parts of the page need these at the same moment: ask the server only once.
  function loadSession() {
    if (session) return session;
    sessionRequest ||= api("GET", "/api/auth/me")
      .then((found) => { session = found; })
      .finally(() => { sessionRequest = null; });
    return sessionRequest;
  }

  function loadSettings() {
    settingsRequest ||= api("GET", "/api/admin/settings").catch((error) => { settingsRequest = null; throw error; });
    return settingsRequest;
  }

  // `quiet` is the automatic refresh, which should not dim the page.
  async function show(quiet) {
    const current = route();
    setMode(current);
    const id = ++renderId;
    const address = window.location.hash;
    if (!current) { shownAddress = ""; return; }
    // Answer the click at once: the page as last seen, or a loading note, until fresh data arrives.
    const arriving = address !== shownAddress;
    const seen = session && arriving ? pageCache.get(address) : null;
    if (arriving) {
      shownAddress = address;
      const loading = empty("Loading…");
      loading.setAttribute("role", "status");
      root.replaceChildren(...(seen ? [userBar(), ...seen] : [loading]));
    }
    if (quiet !== true) root.classList.add("is-loading");
    try {
      await loadSession();
      const nodes = await (current.page === "ticket" ? renderTicket(current.id) : PAGES[current.page][1]());
      if (id !== renderId) return; // the person has moved on
      pageCache.delete(address);
      pageCache.set(address, nodes);
      if (pageCache.size > 20) pageCache.delete(pageCache.keys().next().value);
      root.classList.remove("is-loading");
      if (seen && isBusy()) return; // already working on the earlier copy: the next refresh updates it
      root.replaceChildren(userBar(), ...nodes);
      applyAccess();
    } catch (error) {
      if (id !== renderId) return;
      root.classList.remove("is-loading");
      if (error.status === 401) {
        session = null;
        settingsRequest = null;
        pageCache.clear();
        applyAccess();
        root.replaceChildren(loginCard());
      } else {
        const retry = button("Try again", "button-ghost", show);
        const problem = el("p", "alert alert-error", error.message || "Something went wrong.");
        problem.setAttribute("role", "alert");
        root.replaceChildren(card("This page could not be loaded", "", problem, retry));
      }
    }
  }

  // Never redraw under someone who is typing, choosing or reading a dialog.
  function isBusy() {
    if (document.querySelector("dialog[open]")) return true;
    if (root.contains(document.activeElement) && document.activeElement.matches("input, select, textarea")) return true;
    if (root.querySelector("details[open]")) return true;
    return Array.from(root.querySelectorAll("textarea")).some((node) => node.value.trim());
  }

  function userBar() {
    const bar = el("div", "ops-user");
    bar.append(el("span", "", session.user.name + " · " + ROLES[session.user.role]), button("Sign out", "button-ghost", signOut, "logout"));
    return bar;
  }

  function field(id, label, type, extra) {
    const wrap = el("div");
    const name = el("label", "field-label", label);
    name.htmlFor = id;
    const input = el(type === "textarea" ? "textarea" : "input", "field" + (type === "textarea" ? " field-area" : ""));
    input.id = id;
    if (type !== "textarea") input.type = type;
    Object.assign(input, extra || {});
    wrap.append(name, input);
    return { wrap, input };
  }

  function loginCard() {
    const form = el("form", "ops-login");
    form.noValidate = true;
    const email = field("ops-email", "Email", "email", { autocomplete: "username", required: true });
    const password = field("ops-password", "Password", "password", { autocomplete: "current-password", required: true });
    const problem = el("p", "alert alert-error");
    problem.setAttribute("role", "alert");
    problem.hidden = true;
    const submit = el("button", "button button-primary", "Sign in");
    submit.type = "submit";
    form.append(email.wrap, password.wrap, problem, submit);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      submit.disabled = true;
      problem.hidden = true;
      try {
        session = await api("POST", "/api/auth/login", { email: email.input.value, password: password.input.value });
        await show();
      } catch (error) {
        problem.textContent = error.message;
        problem.hidden = false;
        password.input.value = "";
        password.input.focus();
      } finally {
        submit.disabled = false;
      }
    });
    const back = el("a", "ops-link ops-back", "Continue as a user");
    back.href = "#chat";
    form.append(back);
    const node = card("Admin sign-in", "This area is for the IT team. To report a problem, use Support Ticket.", form);
    node.classList.add("ops-login-card");
    return node;
  }

  // ------------------------------------------------------------ dialog

  function openDialog({ title, text, body, confirm, variant, onConfirm }) {
    const dialog = $("ops-dialog");
    const form = el("form", "dialog-body");
    form.noValidate = true;
    const heading = el("h2", "dialog-title", title);
    heading.id = "ops-dialog-title";
    const problem = el("p", "alert alert-error");
    problem.setAttribute("role", "alert");
    problem.hidden = true;
    const submit = el("button", "button " + (variant || "button-primary"), confirm);
    submit.type = "submit";
    const cancel = el("button", "button button-ghost", "Cancel");
    cancel.type = "button";
    cancel.addEventListener("click", () => dialog.close());
    add(form, heading, text && el("p", "dialog-text", text), body, problem, add(el("div", "dialog-actions"), cancel, submit));
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      submit.disabled = true;
      problem.hidden = true;
      try {
        const message = await onConfirm();
        dialog.close();
        toast(message, "", "success");
        await show();
      } catch (error) {
        problem.textContent = error.message;
        problem.hidden = false;
      } finally {
        submit.disabled = false;
      }
    });
    dialog.replaceChildren(form);
    dialog.showModal();
  }

  // ------------------------------------------------------------ overview

  function stat(label, value, iconName, note) {
    const node = el("article", "stat-card");
    const head = el("div", "stat-head");
    head.append(chip(iconName), el("h2", "stat-label", label));
    add(node, head, el("p", "stat-value", String(value)), note && el("p", "stat-note", note));
    return node;
  }

  function bars(rows, label) {
    if (!rows.some((row) => row.count)) return empty("No tickets yet.");
    const max = Math.max(...rows.map((row) => row.count));
    const list = el("ul", "bars");
    for (const row of rows) {
      const item = el("li");
      const track = el("span", "bar-track");
      const fill = el("span", "bar-fill");
      fill.style.width = (row.count / max) * 100 + "%";
      track.append(fill);
      item.append(el("span", "bar-label", label(row.key)), track, el("span", "bar-value", String(row.count)));
      list.append(item);
    }
    return list;
  }

  function volumeChart(days) {
    if (!days.some((day) => day.count)) return empty("No tickets in the last 30 days.");
    const max = Math.max(...days.map((day) => day.count));
    const short = (key) => new Date(key + "T00:00:00").toLocaleDateString(undefined, { day: "numeric", month: "short" });
    const plot = el("div", "columns");
    plot.setAttribute("role", "img");
    plot.setAttribute("aria-label", "Tickets created per day over the last 30 days. The highest day has " + max + ".");
    const readout = el("p", "chart-readout", "Highest day: " + max + ". Point at a column for its value.");
    for (const day of days) {
      const slot = el("span", "column");
      const fill = el("span", "column-fill");
      fill.style.height = (day.count / max) * 100 + "%";
      slot.append(fill);
      slot.addEventListener("pointerenter", () => { readout.textContent = short(day.key) + ": " + day.count + (day.count === 1 ? " ticket" : " tickets"); });
      plot.append(slot);
    }
    const axis = el("div", "chart-axis");
    axis.append(el("span", "", short(days[0].key)), el("span", "", short(days[days.length - 1].key)));
    const details = el("details", "chart-table");
    details.append(el("summary", "", "Show as table"), table("Tickets per day", [["Day", (d) => short(d.key)], ["Tickets", (d) => d.count]], days.filter((d) => d.count)));
    return add(el("div"), readout, plot, axis, details);
  }

  async function renderOverview() {
    const [data, approvals, executions, activity] = await Promise.all([
      api("GET", "/api/admin/overview"),
      api("GET", "/api/admin/approvals"),
      api("GET", "/api/admin/executions?page_size=5"),
      api("GET", "/api/admin/activity?page_size=6"),
    ]);
    const t = data.totals;
    const stats = el("section", "stats ops-stats");
    stats.append(
      stat("Total tickets", t.total, "ticket"),
      stat("Open", t.open, "list"),
      stat("Investigating", t.investigating, "search"),
      stat("Awaiting requester", t.awaiting_requester, "chat"),
      stat("Pending approvals", t.pending_approvals, "shield"),
      stat("Actions executing", t.executing, "bolt"),
      stat("Completed", t.resolved, "check"),
      stat("Escalated", t.escalated, "alert"),
      stat("SLA breaches", t.sla_breaches, "clock"),
      stat("Avg. first response", duration(data.average_first_response_seconds), "send"),
      stat("Avg. resolution", duration(data.average_resolution_seconds), "history"),
      stat("Action success rate", data.execution_success_rate === null ? "–" : Math.round(data.execution_success_rate * 100) + "%", "activity",
        data.executions_finished + (data.executions_finished === 1 ? " action finished" : " actions finished")),
    );
    const grid = el("div", "ops-grid");
    grid.append(
      card("Tickets created", "Last 30 days, UTC", volumeChart(data.volume)),
      card("By status", "", bars(data.by_status, words)),
      card("By category", "", bars(data.by_category, (key) => key)),
      card("By priority", "", bars(data.by_priority, (key) => PRIORITY[key])),
      card("Waiting for approval", "", approvals.length
        ? table("Waiting for approval", [
          ["Ticket", (p) => ticketLink(p.ticket_id, p.ticket_number)],
          ["Action", (p) => words(p.action_type)],
          ["Risk", (p) => badge(p.risk_level)],
        ], approvals.slice(0, 5)) : empty("Nothing is waiting for approval.")),
      card("Latest actions", "", executions.items.length
        ? table("Latest actions", [
          ["Ticket", (e) => ticketLink(e.ticket_id, e.ticket_number)],
          ["Action", (e) => words(e.action_type)],
          ["Result", (e) => badge(e.execution_status)],
        ], executions.items) : empty("No actions have run yet.")),
    );
    const recent = card("Recent activity", "", activityList(activity.items));
    recent.classList.add("ops-wide");
    grid.append(recent);
    return [stats, grid];
  }

  // ------------------------------------------------------------ tickets

  function slaCell(sla) {
    const wrap = el("span", "sla-cell");
    const left = sla.remaining_seconds < 0 ? duration(sla.remaining_seconds) + " over" : duration(sla.remaining_seconds) + " left";
    wrap.append(badge(sla.status), el("span", "ops-muted", left));
    return wrap;
  }

  async function renderTickets() {
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries(ticketQuery)) if (value) query.set(key, value);
    const [settings, data] = await Promise.all([loadSettings(), api("GET", "/api/tickets?" + query)]);
    const update = (changes) => { ticketQuery = { ...ticketQuery, page: 1, ...changes }; show(); };

    const bar = el("form", "filters");
    const search = el("input", "field field-sm");
    search.type = "search";
    search.placeholder = "Ticket number or issue";
    search.setAttribute("aria-label", "Search tickets");
    search.value = ticketQuery.search || "";
    const go = el("button", "button button-sm button-dark", "Search");
    go.type = "submit";
    bar.addEventListener("submit", (event) => { event.preventDefault(); update({ search: search.value.trim() }); });
    const all = (label, values) => [["", label], ...values];
    bar.append(search, go,
      select("Category", all("All categories", settings.categories.map((c) => [c, c])), ticketQuery.category, (category) => update({ category })),
      select("Priority", all("All priorities", Object.entries(PRIORITY)), ticketQuery.priority, (priority) => update({ priority })),
      select("Status", all("All statuses", STATUSES.map((s) => [s, words(s)])), ticketQuery.status, (status) => update({ status })),
      select("SLA status", all("Any SLA status", ["on_track", "at_risk", "breached", "paused"].map((s) => [s, words(s)])), ticketQuery.sla_status, (sla_status) => update({ sla_status })),
    );
    if (["search", "category", "priority", "status", "sla_status"].some((key) => ticketQuery[key])) {
      bar.append(button("Clear", "button-ghost", () => { ticketQuery = { page: 1, sort: "created_at", order: "desc" }; show(); }));
    }
    const sorting = {
      sort: ticketQuery.sort, order: ticketQuery.order,
      onSort: (key) => update({ sort: key, order: ticketQuery.sort === key && ticketQuery.order === "asc" ? "desc" : "asc" }),
    };
    const rows = data.items.length ? table("Tickets", [
      ["Ticket", (t) => ticketLink(t.id, t.ticket_number), "ticket_number"],
      ["Issue", (t) => el("span", "clip", t.title), "title"],
      ["Category", (t) => t.category, "category"],
      ["Priority", (t) => t.priority, "priority"],
      ["Requester", (t) => t.requester_name, "requester_name"],
      ["Created", (t) => date(t.created_at), "created_at"],
      ["SLA", (t) => slaCell(t.sla), "sla_deadline"],
      ["Status", (t) => badge(t.status), "status"],
      ["Assigned", (t) => t.assigned_admin_name || "Nobody"],
      ["Actions", (t) => button("View", "button-ghost", () => { window.location.hash = "ops-ticket-" + t.id; })],
    ], data.items, sorting) : empty("No tickets match.");
    return [card("Tickets", "", bar, rows, pager(data, (page) => update({ page })))];
  }

  // ------------------------------------------------------------ ticket detail

  function stages(run, status) {
    const list = el("ol", "stages");
    const done = run.step_history.map((entry) => entry.step);
    const active = ACTIVE.includes(run.workflow_status);
    const item = (label, state, note) => {
      const node = el("li", "stage is-" + state);
      node.append(chip(state === "done" ? "check" : state === "current" ? "clock" : state === "bad" ? "alert" : "plus",
        state === "done" ? "" : state === "current" ? "chip-amber" : state === "bad" ? "chip-red" : "chip-neutral"));
      node.append(add(el("div"), el("p", "stage-label", label), el("p", "stage-note", note)));
      list.append(node);
    };
    for (const [index, [label, steps]] of STAGES.entries()) {
      const times = done.filter((step) => step === steps[steps.length - 1]).length;
      if (active && steps.includes(run.current_step)) {
        item(label, "current", run.workflow_status === "queued" ? "Waiting to continue" : run.workflow_status === "running" ? "In progress" : "Waiting for a person");
      } else if (done.some((step) => steps.includes(step))) {
        item(label, "done", times > 1 ? "Done " + times + " times" : "Done");
      } else {
        const passed = STAGES.slice(index + 1).some(([, later]) => done.some((step) => later.includes(step)));
        item(label, "todo", active && !passed ? "Not reached" : "Not needed");
      }
    }
    if (active) item("Outcome", "todo", "Not reached");
    else item(words(run.workflow_status === "completed" ? status : run.workflow_status), run.workflow_status === "completed" && status === "resolved" ? "done" : "bad", date(run.completed_at));
    return list;
  }

  function runNotes(run) {
    const notes = el("div", "ops-notes");
    if (run.error_message) {
      const retry = run.workflow_status === "queued" ? " Next try: " + date(run.next_attempt_at) + "." : "";
      notes.append(el("p", "alert alert-error", run.error_message + retry));
    }
    if (run.recoveries) notes.append(el("p", "ops-muted", "Recovered after an interruption " + run.recoveries + (run.recoveries === 1 ? " time." : " times.")));
    return notes;
  }

  function decide(ticketId, proposal, kind) {
    const texts = {
      approve: ["Approve this action?", "Approve and run", "button-primary", "Approved. The agent will run it now."],
      reject: ["Reject this action?", "Reject", "button-dark", "Rejected"],
      changes: ["Send back for more investigation?", "Send back", "button-dark", "Sent back to the agent"],
    }[kind];
    const comment = field("ops-comment", kind === "approve" ? "Comment (optional)" : "Reason", "textarea", { maxLength: 4000, rows: 3 });
    const body = el("div");
    body.append(facts([
      ["Action", proposal.action_description], ["Applies to", proposal.target],
      ["Risk", badge(proposal.risk_level)], ["Impact", proposal.impact], ["Risk rule", proposal.risk_reason],
    ]), comment.wrap);
    openDialog({
      title: texts[0], body, confirm: texts[1], variant: texts[2],
      onConfirm: async () => {
        const comments = comment.input.value.trim();
        if (kind !== "approve" && !comments) throw new Error("Give a reason.");
        const payload = { proposal_id: proposal.id, proposal_version: proposal.proposal_version, comments: comments || null };
        if (kind === "changes") payload.request_changes = true;
        await api("POST", "/api/tickets/" + ticketId + "/operations/" + (kind === "approve" ? "approve" : "reject"), payload);
        return texts[3];
      },
    });
  }

  function decisionButtons(proposal) {
    if (proposal.approval_status !== "pending") return null;
    if (!can(proposal.required_permission)) return el("p", "ops-muted", "Your role cannot decide on this action.");
    const bar = el("div", "button-row");
    bar.append(
      button("Approve", "button-primary", () => decide(proposal.ticket_id, proposal, "approve"), "check"),
      button("Reject", "button-ghost", () => decide(proposal.ticket_id, proposal, "reject"), "x"),
      button("Request more investigation", "button-ghost", () => decide(proposal.ticket_id, proposal, "changes"), "search"),
    );
    return bar;
  }

  function executionFacts(execution) {
    const list = facts([
      ["Execution", badge(execution.execution_status)],
      ["Check", execution.verification_status ? badge(execution.verification_status) : "Not done"],
      ["Started", date(execution.started_at)], ["Finished", date(execution.completed_at)],
      ["Result", execution.error_message || (execution.result_json ? JSON.stringify(execution.result_json) : "–")],
      ["Checked against", execution.verification_details ? JSON.stringify(execution.verification_details) : "–"],
      ["History", execution.history.map((h) => words(h.event) + (h.detail ? " (" + h.detail + ")" : "")).join(" → ")],
    ]);
    return list;
  }

  function proposalBlock(proposal) {
    const node = el("article", "proposal");
    const head = el("div", "proposal-head");
    head.append(el("h3", "", "Version " + proposal.proposal_version + ": " + words(proposal.action_type)), badge(proposal.risk_level, words(proposal.risk_level) + " risk"), badge(proposal.approval_status));
    add(node, head, facts([
      ["Problem", proposal.problem_summary], ["Findings", proposal.findings],
      ["Proposed action", proposal.action_description], ["Applies to", proposal.target],
      ["Why", proposal.reason], ["Expected result", proposal.expected_result],
      ["Impact", proposal.impact], ["Risk rule", proposal.risk_reason],
      ["Approval", "Required, from " + (proposal.required_permission === "approve_elevated" ? "an Admin" : "an Admin or Approver")],
      ["How it is checked", proposal.verification_plan], ["Action ID", proposal.id],
      ["Proposed", date(proposal.created_at)],
    ]));
    if (proposal.approval) {
      const a = proposal.approval;
      node.append(facts([["Decision", words(a.decision) + " by " + a.admin_name + ", " + date(a.created_at) + " (version " + a.approved_proposal_version + ")"], ["Comment", a.comments]]));
    }
    if (proposal.execution) node.append(executionFacts(proposal.execution));
    return add(node, decisionButtons(proposal));
  }

  const SENDERS = { requester: "Requester", staff: "IT staff", agent: "Operations Agent", system: "System" };

  function conversation(messages, requesterName) {
    if (!messages.length) return empty("No messages yet.");
    const list = el("ol", "thread");
    for (const m of messages) {
      const node = el("li", "thread-item from-" + m.sender_type + (m.is_internal ? " is-internal" : ""));
      const meta = el("p", "thread-meta");
      const sender = m.sender_type === "requester" && requesterName ? requesterName : m.sender_name || SENDERS[m.sender_type];
      add(meta, el("strong", "", sender), el("span", "", words(m.message_type) + " · " + date(m.created_at)), m.is_internal && badge("internal", "Staff only"));
      node.append(meta, el("p", "message-text", m.message));
      list.append(node);
    }
    return list;
  }

  function messageForm(id, label, buttonText, send, extra) {
    const form = el("form", "reply");
    const input = field(id, label, "textarea", { maxLength: 4000, rows: 3, required: true });
    const submit = el("button", "button button-sm button-primary", buttonText);
    submit.type = "submit";
    form.append(input.wrap, add(el("div", "button-row"), submit, extra));
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const text = input.input.value.trim();
      if (!text) { input.input.focus(); return; }
      submit.disabled = true;
      input.input.value = "";
      if (!(await send(text))) input.input.value = text;
      submit.disabled = false;
    });
    return form;
  }

  function activityList(items) {
    if (!items.length) return empty("Nothing has happened yet.");
    const list = el("ul", "timeline");
    for (const entry of items) {
      const node = el("li");
      const line = el("p");
      line.append(el("strong", "", words(entry.activity_type)), " · " + (entry.admin_name || "System or requester"));
      if (entry.ticket_id) line.append(" · ", ticketLink(entry.ticket_id, entry.ticket_number));
      const changes = entry.details.changes || {};
      const detail = Object.entries(changes)
        .map(([key, c]) => words(key) + (c && typeof c === "object" ? ": " + (key === "status" ? words(c.from) + " → " + words(c.to) : (c.from || "none") + " → " + (c.to || "none")) : ": " + c))
        .concat(entry.details.action_type ? [words(entry.details.action_type) + " (" + entry.details.risk_level + " risk)"] : [])
        .concat(entry.details.error ? [entry.details.error] : [])
        .concat(entry.details.user ? [entry.details.user] : []).join(", ");
      add(node, line, detail && !/assigned admin id/i.test(detail) && el("p", "ops-muted", detail), el("p", "ops-muted", date(entry.created_at)));
      list.append(node);
    }
    return list;
  }

  function manageCard(ticket, settings, staff) {
    const path = "/api/tickets/" + ticket.id;
    const save = (patch, done) => change(() => api("PATCH", path, patch), done);
    const node = el("div", "manage");
    const row = (label, control) => {
      const wrap = el("label", "manage-row");
      wrap.append(el("span", "", label), control);
      node.append(wrap);
    };
    row("Priority", select("Priority", Object.entries(PRIORITY), ticket.priority, (priority) => save({ priority }, "Priority changed")));
    if (ticket.recommended_priority && ticket.recommended_priority !== ticket.priority) {
      node.append(button("Use the agent's suggestion: " + ticket.recommended_priority, "button-ghost", () => save({ priority: ticket.recommended_priority }, "Priority changed")));
    }
    const categories = settings.categories.includes(ticket.category) ? settings.categories : [ticket.category, ...settings.categories];
    row("Category", select("Category", categories.map((c) => [c, c]), ticket.category, (category) => save({ category }, "Category changed")));
    row("Assigned to", select("Assigned to", [["", "Nobody"], ...staff.map((s) => [s.id, s.name])], ticket.assigned_admin_id, (id) => save({ assigned_admin_id: id || null }, "Assignment changed")));

    const bar = el("div", "button-row");
    bar.append(button("Edit title or department", "button-ghost", () => {
      const title = field("ops-edit-title", "Title", "text", { maxLength: 160, value: ticket.title });
      const department = field("ops-edit-department", "Department", "text", { maxLength: 80, value: ticket.department || "" });
      openDialog({
        title: "Edit ticket", body: add(el("div"), title.wrap, department.wrap), confirm: "Save",
        onConfirm: async () => {
          if (!title.input.value.trim()) throw new Error("Give the ticket a title.");
          await api("PATCH", path, { title: title.input.value.trim(), department: department.input.value.trim() || null });
          return "Ticket updated";
        },
      });
    }, "pen"));
    const status = (value, title, text, needsReason) => {
      const reason = needsReason && field("ops-resolution", "How was it resolved? The requester sees this.", "textarea", { maxLength: 4000, rows: 3 });
      openDialog({
        title, text, body: reason ? reason.wrap : null, confirm: title.replace("?", ""),
        onConfirm: async () => {
          const patch = { status: value };
          if (reason) {
            patch.resolution = reason.input.value.trim();
            if (!patch.resolution) throw new Error("Describe how it was resolved.");
          }
          await api("PATCH", path, patch);
          return "Ticket updated";
        },
      });
    };
    const stops = "The agent stops working on this ticket.";
    if (!["resolved", "cancelled"].includes(ticket.status)) {
      bar.append(button("Mark as completed", "button-primary", () => status("resolved", "Mark as completed?", stops, true), "check"));
      if (ticket.status !== "escalated") bar.append(button("Escalate", "button-ghost", () => status("escalated", "Escalate ticket?", stops)));
      bar.append(button("Cancel ticket", "button-ghost", () => status("cancelled", "Cancel ticket?", stops)));
    }
    if (["resolved", "cancelled", "escalated", "rejected", "failed"].includes(ticket.status)) {
      bar.append(button("Reopen", "button-ghost", () => status("open", "Reopen ticket?", "The SLA clock starts running again.")));
    }
    node.append(bar);
    return node;
  }

  async function renderTicket(id) {
    const path = "/api/tickets/" + encodeURIComponent(id);
    const [ticket, settings, staff] = await Promise.all([api("GET", path), loadSettings(), api("GET", "/api/admin/staff")]);
    const { run, pending_question: question } = ticket.operations;
    const manage = can("manage");
    $("page-title").textContent = ticket.ticket_number;

    const back = el("a", "ops-link", "← All tickets");
    back.href = "#ops-tickets";
    const summary = card(ticket.title, ticket.ticket_number + " · created " + date(ticket.created_at),
      add(el("div", "badge-row"), badge(ticket.status), badge("priority", PRIORITY[ticket.priority]), badge(ticket.sla.status, "SLA " + words(ticket.sla.status).toLowerCase())),
      el("p", "message-text ticket-text", ticket.description),
      ticket.resolution && el("p", "alert alert-success", ticket.resolution));

    const agent = card("Operations Agent", run ? words(run.workflow_status) + " · updated " + date(run.updated_at) : "Not started");
    const agentBody = agent.querySelector(".ops-card-body");
    if (run) agentBody.append(stages(run, ticket.status), runNotes(run));
    const active = run && ACTIVE.includes(run.workflow_status);
    if (manage && !active && !["resolved", "cancelled"].includes(ticket.status)) {
      const bar = el("div", "button-row");
      if (run && run.workflow_status === "failed") bar.append(button("Continue from last step", "button-primary", () => change(() => api("POST", path + "/operations/resume"), "Workflow resumed")));
      bar.append(button(run ? "Start a new investigation" : "Start the agent", run && run.workflow_status === "failed" ? "button-ghost" : "button-primary", () => change(() => api("POST", path + "/operations/start"), "Agent started"), "bolt"));
      agentBody.append(bar);
    }
    if (question) {
      const box = el("div", "question");
      box.append(el("p", "question-title", "The agent is asking"), el("p", "message-text", question.message));
      if (manage) {
        box.append(messageForm("ops-answer", "Answer for the requester", "Send answer", (answer) =>
          change(() => api("POST", path + "/operations/respond", { question_id: question.id, answer }), "Answer sent")));
      }
      agentBody.append(box);
    }

    const proposals = card("Proposed actions", "Every action needs approval. All actions are simulated for now.", ...(ticket.proposals.length ? ticket.proposals.map(proposalBlock) : [empty("No action has been proposed.")]));

    const thread = card("Conversation", "", conversation(ticket.messages, ticket.requester_name));
    if (manage) {
      const internal = el("input");
      internal.type = "checkbox";
      const toggle = el("label", "check");
      toggle.append(internal, " Staff only (hidden from the requester)");
      thread.querySelector(".ops-card-body").append(messageForm("ops-reply", "Add a reply or note", "Send", (message) =>
        change(() => api("POST", path + "/messages", { message, is_internal: internal.checked }), "Message added"), toggle));
    }

    const d = ticket.durations;
    const side = el("div", "ops-side");
    add(side,
      manage && card("Manage", "", manageCard(ticket, settings, staff)),
      card("Details", "", facts([
        ["Requester", ticket.requester_name], ["Email", ticket.requester_email], ["Department", ticket.department],
        ["Category", ticket.category], ["Assigned to", ticket.assigned_admin_name || "Nobody"], ["Last updated", date(ticket.updated_at)],
      ])),
      card("SLA", "", facts([
        ["Status", badge(ticket.sla.status)], ["Resolve by", date(ticket.sla.deadline)],
        [ticket.sla.remaining_seconds < 0 ? "Over by" : "Time left", duration(ticket.sla.remaining_seconds)],
        ["Paused for", duration(ticket.sla.paused_seconds)], ["Since creation", duration(ticket.sla.elapsed_seconds)],
        ["Respond by", date(ticket.sla.response_deadline)],
        ["First response", d.first_response_seconds === null ? (ticket.sla.response_breached ? "Overdue" : "Not yet") : duration(d.first_response_seconds) + (ticket.sla.response_breached ? " (late)" : "")],
        ["Investigation", duration(d.investigation_seconds)], ["Waiting for requester", duration(d.waiting_requester_seconds)],
        ["Waiting for approval", duration(d.waiting_approval_seconds)], ["Execution", duration(d.execution_seconds)],
        ["Total to resolve", duration(d.resolution_seconds)],
      ])),
      card("Activity", "", activityList(ticket.activity.map((entry) => ({ ...entry, ticket_id: null })))),
    );
    const main = add(el("div", "ops-main"), summary, agent, proposals, thread);
    return [back, add(el("div", "ops-detail"), main, side)];
  }

  // ------------------------------------------------------------ other pages

  const pageFor = (name) => (page) => { pages[name] = page; show(); };

  async function renderAgent() {
    const data = await api("GET", "/api/admin/runs?page_size=10&page=" + pages.agent);
    if (!data.items.length) return [card("Workflows", "", empty("The agent has not worked on any ticket yet."))];
    const cards = data.items.map((run) => {
      const node = card(run.ticket_title, run.ticket_number + " · " + words(run.workflow_status) + " · started " + date(run.started_at), stages(run, run.ticket_status), runNotes(run));
      node.querySelector(".card-header").append(button("Open", "button-ghost", () => { window.location.hash = "ops-ticket-" + run.ticket_id; }));
      return node;
    });
    return [...cards, pager(data, pageFor("agent"))];
  }

  async function renderApprovals() {
    const items = await api("GET", "/api/admin/approvals");
    if (!items.length) return [card("Pending approvals", "", empty("Nothing is waiting for approval."))];
    return [card("Pending approvals", "Oldest first", table("Pending approvals", [
      ["Ticket", (p) => ticketLink(p.ticket_id, p.ticket_number)],
      ["Issue", (p) => el("span", "clip", p.ticket_title)],
      ["Proposed action", (p) => words(p.action_type)],
      ["Risk", (p) => badge(p.risk_level)],
      ["Expected impact", (p) => el("span", "wrap-cell", p.impact)],
      ["Proposed", (p) => date(p.created_at)],
      ["Status", (p) => badge(p.approval_status)],
      ["Actions", (p) => {
        const bar = el("div", "button-row");
        bar.append(button("View", "button-ghost", () => { window.location.hash = "ops-ticket-" + p.ticket_id; }));
        if (can(p.required_permission)) {
          bar.append(
            button("Approve", "button-primary", () => decide(p.ticket_id, p, "approve")),
            button("Reject", "button-ghost", () => decide(p.ticket_id, p, "reject")),
            button("Investigate more", "button-ghost", () => decide(p.ticket_id, p, "changes")),
          );
        }
        return bar;
      }],
    ], items))];
  }

  async function renderExecutions() {
    const data = await api("GET", "/api/admin/executions?page=" + pages.executions + (filters.executions ? "&status=" + filters.executions : ""));
    const bar = el("div", "filters");
    bar.append(select("Execution status", [["", "All results"], ...["succeeded", "failed", "uncertain", "dispatching"].map((s) => [s, words(s)])], filters.executions, (value) => { filters.executions = value; pages.executions = 1; show(); }));
    return [card("Execution history", "“Uncertain” means the target system could not confirm the action, so a person must check it.", bar,
      data.items.length ? table("Executions", [
        ["Ticket", (e) => ticketLink(e.ticket_id, e.ticket_number)],
        ["Action", (e) => words(e.action_type)],
        ["Status", (e) => badge(e.execution_status)],
        ["Started", (e) => date(e.started_at)],
        ["Finished", (e) => date(e.completed_at)],
        ["Result", (e) => el("span", "wrap-cell", e.error_message || (e.result_json ? JSON.stringify(e.result_json) : "–"))],
        ["Check", (e) => e.verification_status ? badge(e.verification_status) : "–"],
        ["Retries and recovery", (e) => e.history.map((h) => words(h.event)).join(" → ")],
      ], data.items) : empty("No actions to show."), pager(data, pageFor("executions")))];
  }

  async function renderSla() {
    const data = await api("GET", "/api/admin/sla?page=" + pages.sla + (filters.sla ? "&sla_status=" + filters.sla : ""));
    const bar = el("div", "filters");
    bar.append(select("SLA status", [["", "Any SLA status"], ...["breached", "at_risk", "on_track", "paused"].map((s) => [s, words(s)])], filters.sla, (value) => { filters.sla = value; pages.sla = 1; show(); }));
    return [card("Open tickets by deadline", "Most urgent first", bar, data.items.length ? table("SLA", [
      ["Ticket", (t) => ticketLink(t.id, t.ticket_number)],
      ["Issue", (t) => el("span", "clip", t.title)],
      ["Priority", (t) => t.priority],
      ["SLA", (t) => badge(t.sla.status)],
      ["Deadline", (t) => date(t.sla.deadline)],
      ["Remaining", (t) => t.sla.remaining_seconds < 0 ? duration(t.sla.remaining_seconds) + " over" : duration(t.sla.remaining_seconds)],
      ["Elapsed", (t) => duration(t.sla.elapsed_seconds)],
      ["Paused", (t) => duration(t.sla.paused_seconds)],
      ["Status", (t) => badge(t.status)],
    ], data.items) : empty("No open tickets to show."), pager(data, pageFor("sla")))];
  }

  async function renderActivity() {
    const data = await api("GET", "/api/admin/activity?page=" + pages.activity);
    return [card("Activity", "Newest first", activityList(data.items), pager(data, pageFor("activity")))];
  }

  function newUserDialog() {
    const name = field("ops-user-name", "Name", "text", { maxLength: 120, autocomplete: "off" });
    const email = field("ops-user-email", "Email", "email", { maxLength: 254, autocomplete: "off" });
    const password = field("ops-user-password", "First password (at least 12 characters)", "password", { autocomplete: "new-password" });
    const role = select("Role", Object.entries(ROLES), "it_support");
    openDialog({
      title: "Add a staff account", confirm: "Add account",
      body: add(el("div"), name.wrap, email.wrap, password.wrap, el("p", "field-label", "Role"), role),
      onConfirm: async () => {
        await api("POST", "/api/admin/users", { name: name.input.value, email: email.input.value, password: password.input.value, role: role.value });
        return "Account added";
      },
    });
  }

  async function renderSettings() {
    const [settings, users] = await Promise.all([loadSettings(), can("administer") ? api("GET", "/api/admin/users") : null]);
    const yes = (value) => (value ? "Yes" : "No");
    const nodes = [];
    if (users) {
      const patch = (user, body, done) => change(() => api("PATCH", "/api/admin/users/" + user.id, body), done);
      const accounts = card("Staff accounts", "", table("Staff accounts", [
        ["Name", (u) => u.name], ["Email", (u) => u.email],
        ["Role", (u) => select("Role of " + u.name, Object.entries(ROLES), u.role, (role) => patch(u, { role }, "Role changed"))],
        ["Last sign-in", (u) => date(u.last_login_at)],
        ["Active", (u) => yes(u.is_active)],
        ["Actions", (u) => button(u.is_active ? "Disable" : "Enable", "button-ghost", () => openDialog({
          title: (u.is_active ? "Disable " : "Enable ") + u.name + "?",
          text: u.is_active ? "They are signed out at once and cannot sign in again." : "They can sign in again.",
          confirm: u.is_active ? "Disable" : "Enable",
          onConfirm: async () => { await api("PATCH", "/api/admin/users/" + u.id, { is_active: !u.is_active }); return "Account updated"; },
        }))],
      ], users));
      accounts.querySelector(".card-header").append(button("Add account", "button-primary", newUserDialog, "plus"));
      nodes.push(accounts);
    }
    nodes.push(
      card("SLA targets", "Set with the SLA_… environment variables. The clock runs 24 hours a day.", table("SLA targets", [
        ["Priority", (p) => PRIORITY[p.priority]], ["First response", (p) => duration(p.response_minutes * 60)], ["Resolution", (p) => duration(p.resolution_minutes * 60)],
      ], settings.sla_policies), facts([
        ["At risk after", settings.at_risk_percent + "% of the time"],
        ["Pause while waiting for the requester", yes(settings.pause_for_requester)],
        ["Pause while waiting for approval", yes(settings.pause_for_approval)],
        ["Agent starts on new tickets", yes(settings.auto_start)],
      ])),
      card("Available actions", settings.simulated_actions_enabled ? "Simulated: no real system is changed." : "Actions are switched off.", table("Actions", [
        ["Action", (a) => a.label], ["What it does", (a) => el("span", "wrap-cell", a.description)], ["Base risk", (a) => badge(a.risk)],
      ], settings.actions)),
      card("Ticket categories", "Set with TICKET_CATEGORIES.", el("p", "", settings.categories.join(" · "))),
    );
    return nodes;
  }

  // ------------------------------------------------------------ requester: My tickets

  const STORE = "loriva.tickets";
  const myDialog = $("my-tickets-dialog");

  // Each ticket's private access code stays in this browser, so its owner can come back.
  function savedTickets() {
    try {
      const saved = JSON.parse(window.localStorage.getItem(STORE) || "[]");
      return Array.isArray(saved) ? saved.filter((t) => t && t.id && t.token && t.number) : [];
    } catch (_) {
      return [];
    }
  }

  function updateMyNav() { $("nav-my-tickets").hidden = !savedTickets().length; }

  function myHeader(title, text) {
    const header = el("header", "dialog-header");
    const heading = el("h2", "dialog-title", title);
    heading.id = "my-tickets-title";
    const close = el("button", "icon-button");
    close.type = "button";
    close.setAttribute("aria-label", "Close");
    close.append(icon("x"));
    close.addEventListener("click", () => myDialog.close());
    header.append(chip("ticket", "chip-lg"), add(el("div"), heading, el("p", "dialog-text", text)), close);
    return header;
  }

  function newTicketButton() {
    return button("New ticket", "button-primary", () => { myDialog.close(); openTicketForm(); }, "plus");
  }

  let myRows = new Map(); // ticket id -> where its title and status go in the open list

  async function updateMyList() {
    const rows = myRows;
    const tickets = savedTickets().map(({ id, token }) => ({ id, token }));
    if (!tickets.length) return;
    let found;
    try {
      found = await api("POST", "/api/tickets/mine", { tickets }, {});
    } catch (_) {
      for (const row of rows.values()) if (!row.status.childElementCount) row.status.textContent = "Status unavailable";
      return; // a status already shown stays
    }
    const byId = new Map(found.map((ticket) => [ticket.id, ticket]));
    for (const [id, row] of rows) {
      const ticket = byId.get(id);
      row.title.textContent = ticket ? ticket.title : "";
      row.status.replaceChildren(ticket ? badge(ticket.status) : "Not found");
      if (ticket && ticket.status === "resolved") row.date.textContent = "Completed " + date(ticket.closed_at);
    }
  }

  function showMyList() {
    const body = el("div", "dialog-body");
    const list = el("ul", "my-list");
    myRows = new Map();
    for (const ticket of savedTickets()) {
      const item = el("li");
      const open = el("button", "my-ticket");
      open.type = "button";
      const row = { title: el("span", "clip"), status: el("span", "ops-muted", "Checking…"), date: el("span", "ops-muted", date(ticket.created)) };
      open.append(add(el("span", "my-ticket-text"), el("strong", "", ticket.number), row.title), add(el("span", "my-ticket-state"), row.status, row.date));
      myRows.set(ticket.id, row);
      open.addEventListener("click", () => showMyTicket(ticket));
      item.append(open);
      list.append(item);
    }
    body.append(myHeader("My tickets", "Tickets raised from this browser."), list, add(el("div", "dialog-actions"), newTicketButton()));
    myDialog.replaceChildren(body);
    updateMyList();
  }

  async function showMyTicket(ticket) {
    const path = "/api/tickets/" + encodeURIComponent(ticket.id);
    const headers = { "X-Ticket-Token": ticket.token };
    const body = el("div", "dialog-body");
    try {
      const data = await api("GET", path + "/messages", undefined, headers);
      const send = async (work) => {
        try { await work(); toast("Message sent", ticket.number, "success"); await showMyTicket(ticket); return true; }
        catch (error) { toast("Not sent", error.message, "error"); return false; }
      };
      const question = data.pending_question_id;
      add(body, myHeader(ticket.number, data.title), add(el("div", "badge-row"), badge(data.status), badge("priority", PRIORITY[data.priority])),
        data.status === "resolved" && add(el("div", "alert alert-success"),
          el("strong", "", "Completed " + date(data.closed_at)), el("p", "message-text", data.resolution)),
        conversation(data.messages, "You"),
        ["resolved", "cancelled"].includes(data.status) && el("p", "ops-muted", "This ticket is closed. If you still need help, raise a new ticket."));
      if (question) {
        body.append(messageForm("my-answer", "Your answer", "Send answer", (answer) =>
          send(() => api("POST", path + "/operations/respond", { question_id: question, answer }, headers))));
      } else if (!["resolved", "cancelled"].includes(data.status)) {
        body.append(messageForm("my-reply", "Add a message", "Send", (message) =>
          send(() => api("POST", path + "/messages", { message }, headers))));
      }
    } catch (error) {
      body.append(myHeader(ticket.number, ""), el("p", "alert alert-error", error.message));
    }
    const actions = el("div", "dialog-actions");
    actions.append(button("All my tickets", "button-ghost", showMyList), button("Refresh", "button-ghost", () => showMyTicket(ticket)), newTicketButton());
    body.append(actions);
    myDialog.replaceChildren(body);
  }

  document.addEventListener("ticket-created", (event) => {
    const { ticket_id: id, ticket_number: number, access_token: token } = event.detail || {};
    if (!token) return;
    const tickets = [{ id, number, token, created: new Date().toISOString() }, ...savedTickets()].slice(0, 50);
    try {
      window.localStorage.setItem(STORE, JSON.stringify(tickets));
      toast("Follow your ticket", "Open “My tickets” to see replies and answer questions.", "success");
    } catch (_) {
      toast("Ticket can't be followed here", "This browser blocks storage. IT will contact you directly.", "error");
    }
    updateMyNav();
  });

  for (const opener of document.querySelectorAll(".js-open-my-tickets")) {
    opener.addEventListener("click", () => { showMyList(); myDialog.showModal(); });
  }

  // ------------------------------------------------------------ start

  window.addEventListener("hashchange", show);
  window.setInterval(() => {
    if (route() && session && !document.hidden && !isBusy()) show(true);
  }, REFRESH_MS);
  window.setInterval(() => {
    if (myDialog.open && myDialog.querySelector(".my-list") && !document.hidden) updateMyList();
  }, MY_REFRESH_MS);
  updateMyNav();
  if (route()) show();
  welcome();
})();
