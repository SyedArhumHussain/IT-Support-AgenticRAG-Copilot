// Loriva Assist · NovaRetail IT Support Copilot UI.
// All dynamic text is inserted with textContent; innerHTML is never used.
"use strict";

(function () {
  const SOURCES = {
    private_kb: {
      label: "Company knowledge base",
      title: "Answered from company documents",
      sub: "Grounded in NovaRetail's private knowledge base.",
      icon: "database",
      chip: "",
    },
    web_search: {
      label: "External information",
      title: "Answered from external sources",
      sub: "Not NovaRetail policy. IT should validate it first.",
      icon: "globe",
      chip: "chip-amber",
    },
    direct: {
      label: "Direct reply",
      title: "Replied directly",
      sub: "Small talk, so no documents were needed.",
      icon: "chat",
      chip: "",
    },
    insufficient_evidence: {
      label: "Referred to IT",
      title: "Not enough evidence",
      sub: "Referred to the IT Service Desk instead of guessing.",
      icon: "help",
      chip: "chip-dark",
    },
  };

  const $ = (id) => document.getElementById(id);
  const ICONS_URL = document.body.dataset.icons || "/static/img/icons.svg";
  const SVG_NS = "http://www.w3.org/2000/svg";

  const messages = $("messages");
  const form = $("chat-form");
  const input = $("question");
  const sendButton = $("send");
  const chatError = $("chat-error");
  const emptyState = $("empty-state");
  const clearButton = $("clear-chat");

  // The admin key lives only in this variable for the life of the page: never in storage.
  let adminKey = "";
  let busy = false;
  const stats = { total: 0, private_kb: 0, web_search: 0, insufficient_evidence: 0 };

  // ------------------------------------------------------------ helpers

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function icon(name, className) {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", className || "icon");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    const use = document.createElementNS(SVG_NS, "use");
    use.setAttribute("href", ICONS_URL + "#i-" + name);
    svg.append(use);
    return svg;
  }

  function chip(name, variant) {
    const node = el("span", "chip" + (variant ? " " + variant : ""));
    node.append(icon(name));
    return node;
  }

  function isSafeUrl(value) {
    try {
      const url = new URL(value);
      return url.protocol === "http:" || url.protocol === "https:";
    } catch (_) {
      return false;
    }
  }

  function sourceInfo(source) {
    return Object.prototype.hasOwnProperty.call(SOURCES, source) ? SOURCES[source] : null;
  }

  function scrollToBottom() {
    messages.scrollTop = messages.scrollHeight;
  }

  // ------------------------------------------------------------ toasts

  function toast(title, text, kind) {
    const region = $("toasts");
    const item = el("div", "toast");
    const variant = kind === "error" ? "chip-red" : "";
    item.append(chip(kind === "error" ? "alert" : "check", variant));
    const body = el("div", "toast-body");
    body.append(el("p", "toast-title", title), el("p", "toast-text", text));
    const close = el("button", "icon-button");
    close.type = "button";
    close.setAttribute("aria-label", "Dismiss notification");
    close.append(icon("x"));
    close.addEventListener("click", () => item.remove());
    item.append(body, close);
    region.append(item);
    window.setTimeout(() => item.remove(), 6000);
  }

  // ------------------------------------------------------------ service status

  async function checkHealth() {
    const pill = $("status-pill");
    const text = $("status-text");
    try {
      const response = await fetch("/health", { cache: "no-store" });
      const ok = response.ok;
      pill.classList.toggle("is-online", ok);
      pill.classList.toggle("is-offline", !ok);
      text.textContent = ok ? "Online" : "Unavailable";
    } catch (_) {
      pill.classList.remove("is-online");
      pill.classList.add("is-offline");
      text.textContent = "Offline";
    }
  }

  // ------------------------------------------------------------ trace

  function describeStep(entry) {
    const sep = entry.indexOf(": ");
    const node = sep === -1 ? entry : entry.slice(0, sep);
    const outcome = sep === -1 ? "" : entry.slice(sep + 2);
    const count = parseInt(outcome, 10);
    const plural = (n, word) => n + " " + word + (n === 1 ? "" : "s");

    switch (node) {
      case "route_question":
        return outcome === "direct"
          ? { text: "Recognised as small talk", icon: "sparkle", chip: "" }
          : { text: "Sent to the company knowledge base", icon: "route", chip: "" };
      case "retrieve_kb":
        return { text: "Found " + plural(count || 0, "document passage"), icon: "search", chip: "" };
      case "grade_kb":
        return outcome === "good"
          ? { text: "Company documents answer the question", icon: "check", chip: "" }
          : { text: "Company documents don't fully answer it", icon: "alert", chip: "chip-amber" };
      case "search_web":
        return outcome === "failed"
          ? { text: "Web search failed", icon: "alert", chip: "chip-red" }
          : { text: "Web search found " + plural(count || 0, "result"), icon: "globe", chip: "" };
      case "grade_web":
        return outcome === "good"
          ? { text: "Web sources answer the question", icon: "check", chip: "" }
          : { text: "Web sources don't answer it", icon: "alert", chip: "chip-amber" };
      case "rewrite_query":
        return outcome === "rewritten"
          ? { text: "Rephrased the question and searched again", icon: "pen", chip: "" }
          : { text: "Searched again with the same question", icon: "pen", chip: "chip-neutral" };
      case "generate_from_kb":
        return { text: "Answered from company documents", icon: "file", chip: "" };
      case "generate_from_web":
        return { text: "Answered from external sources", icon: "globe", chip: "chip-amber" };
      case "direct_answer":
        return { text: "Replied directly", icon: "chat", chip: "" };
      case "insufficient":
        return { text: "Not enough evidence: referred to the Service Desk", icon: "help", chip: "chip-dark" };
      default:
        return { text: entry, icon: "info", chip: "chip-neutral" };
    }
  }

  // Generated answers without a valid citation carry a server warning.
  function warningText(data) {
    return typeof data.warning === "string" ? data.warning.trim() : "";
  }

  function setBadge(badge, source) {
    const info = sourceInfo(source);
    badge.className = "badge badge-" + (info ? source : "none");
    badge.textContent = info ? info.label : "Unknown";
  }

  function renderTrace(data, elapsedMs) {
    const info = sourceInfo(data.source_used);
    const list = $("trace-list");
    list.replaceChildren();
    (data.trace || []).forEach((entry, index) => {
      const step = describeStep(String(entry));
      const item = el("li", "trace-step");
      const body = el("div", "trace-step-body");
      body.append(el("span", "trace-step-label", step.text), el("span", "trace-raw", String(entry)));
      item.append(chip(step.icon, step.chip), body, el("span", "trace-step-num", String(index + 1)));
      list.append(item);
    });

    const unverified = Boolean(warningText(data));
    const sourceChip = $("source-chip");
    const chipClass = unverified ? "chip-amber" : info && info.chip;
    sourceChip.className = "chip chip-lg" + (chipClass ? " " + chipClass : "");
    sourceChip.replaceChildren(icon(unverified ? "alert" : info ? info.icon : "route"));
    $("source-title").textContent = unverified ? "Unverified answer" : info ? info.title : "Answer received";
    $("source-sub").textContent = unverified
      ? "The answer cites no source. Confirm it with the IT Service Desk."
      : info ? info.sub : "";

    const time = $("trace-time");
    time.textContent = elapsedMs < 1000 ? Math.round(elapsedMs) + " ms" : (elapsedMs / 1000).toFixed(1) + " s";
    time.title = "Response time";
    time.hidden = false;

    $("final-query").textContent = data.final_query || "";
    $("request-id").textContent = data.request_id || "";
    $("trace-meta").hidden = false;
    $("trace").classList.remove("is-empty");
  }

  function updateStats(source) {
    stats.total += 1;
    if (Object.prototype.hasOwnProperty.call(stats, source)) stats[source] += 1;
    $("stat-total").textContent = String(stats.total);
    $("stat-kb").textContent = String(stats.private_kb);
    $("stat-web").textContent = String(stats.web_search);
    $("stat-referred").textContent = String(stats.insufficient_evidence);
  }

  // ------------------------------------------------------------ messages

  function addUserMessage(text) {
    const bubble = el("div", "message-user");
    bubble.append(el("p", "message-text", text));
    messages.append(bubble);
    scrollToBottom();
  }

  function assistantShell() {
    const bubble = el("div", "message-assistant");
    const meta = el("div", "message-meta");
    meta.append(chip("sparkle"), el("span", "message-author", "Loriva Assist"));
    bubble.append(meta);
    return { bubble, meta };
  }

  function addLoading() {
    const { bubble } = assistantShell();
    const loading = el("div", "loading");
    loading.setAttribute("role", "status");
    const dots = el("span", "loading-dots");
    dots.setAttribute("aria-hidden", "true");
    dots.append(el("span", "loading-dot"), el("span", "loading-dot"), el("span", "loading-dot"));
    loading.append(dots, el("span", "", "Searching company documents…"));
    bubble.append(loading);
    messages.append(bubble);
    scrollToBottom();
    return bubble;
  }

  function renderCitations(citations) {
    const wrapper = el("div", "citations");
    wrapper.append(el("p", "citations-title", "Sources"));
    const list = el("ul", "citation-list");
    for (const citation of citations) {
      const item = el("li", "citation");
      item.append(el("span", "citation-id", String(citation.id)));
      if (citation.type === "web" && isSafeUrl(citation.url)) {
        const link = el("a");
        link.href = citation.url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.append(el("span", "citation-title", citation.title || citation.url), icon("external"));
        item.append(link);
      } else {
        item.append(el("span", "citation-title", citation.title));
      }
      item.append(el("span", "citation-type", citation.type === "web" ? "Web" : "Company document"));
      list.append(item);
    }
    wrapper.append(list);
    return wrapper;
  }

  // Web answers end with the server's external-information paragraph. The banner below shows
  // that same statement, so it is not repeated in the answer body.
  const WEB_NOTICE_PREFIX = "\n\nExternal information:";

  function answerBody(data) {
    const answer = String(data.answer || "");
    if (data.source_used !== "web_search") return { body: answer, notice: "" };
    const at = answer.lastIndexOf(WEB_NOTICE_PREFIX);
    if (at === -1) return { body: answer, notice: "" };
    return { body: answer.slice(0, at), notice: answer.slice(at).trim() };
  }

  function addAnswer(data) {
    const { bubble, meta } = assistantShell();
    const { body, notice: serverNotice } = answerBody(data);
    const badge = el("span");
    setBadge(badge, data.source_used);
    meta.append(badge);

    const warning = warningText(data);
    if (warning) {
      const box = el("div", "notice");
      box.setAttribute("role", "alert");
      const text = el("p");
      const detail = warning.replace(/^Unverified answer:\s*/, "");
      text.append(
        el("strong", "", "Unverified answer. "),
        document.createTextNode(detail.charAt(0).toUpperCase() + detail.slice(1)),
      );
      box.append(icon("alert"), text);
      bubble.append(box);
    }

    if (data.source_used === "web_search") {
      const notice = el("div", "notice");
      const text = el("p");
      const detail = serverNotice.replace(/^External information:\s*/, "") ||
        "Not NovaRetail policy. IT should validate it before any change to a company-managed system.";
      const sentence = detail.charAt(0).toUpperCase() + detail.slice(1);
      text.append(el("strong", "", "External information. "), document.createTextNode(sentence));
      notice.append(icon("alert"), text);
      bubble.append(notice);
    }
    bubble.append(el("p", "message-text", body));
    if (Array.isArray(data.citations) && data.citations.length) {
      bubble.append(renderCitations(data.citations));
    }
    messages.append(bubble);
    scrollToBottom();
  }

  function showError(message) {
    chatError.textContent = message;
    chatError.hidden = false;
  }

  function clearError() {
    chatError.hidden = true;
    chatError.textContent = "";
  }

  async function readError(response) {
    try {
      const body = await response.json();
      if (body && typeof body.message === "string") {
        let message = body.message;
        const retry = response.headers.get("Retry-After");
        if (response.status === 429 && retry) message += " (try again in " + retry + " s)";
        return message;
      }
    } catch (_) { /* fall through */ }
    return "Something went wrong (HTTP " + response.status + "). Please try again.";
  }

  // ------------------------------------------------------------ composer

  function autosize() {
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 180) + "px";
  }

  // ------------------------------------------------------------ chat

  async function ask(question) {
    if (busy) return;
    const text = question.trim();
    if (text.length < 2) {
      showError("Please enter a question of at least 2 characters.");
      return;
    }
    clearError();
    busy = true;
    sendButton.disabled = true;
    emptyState.hidden = true;
    clearButton.hidden = false;
    addUserMessage(text);
    input.value = "";
    autosize();
    const loading = addLoading();
    const started = performance.now();

    try {
      const response = await fetch("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: text }),
      });
      loading.remove();
      if (!response.ok) {
        if (response.status === 401) document.dispatchEvent(new CustomEvent("sign-in-required"));
        showError(await readError(response));
        return;
      }
      const data = await response.json();
      addAnswer(data);
      renderTrace(data, performance.now() - started);
      updateStats(data.source_used);
    } catch (_) {
      loading.remove();
      showError("Could not reach the server. Check your connection and try again.");
      checkHealth();
    } finally {
      busy = false;
      sendButton.disabled = false;
      input.focus();
    }
  }

  function clearConversation() {
    if (busy) return;
    for (const node of Array.from(messages.children)) {
      if (node !== emptyState) node.remove();
    }
    emptyState.hidden = false;
    clearButton.hidden = true;
    clearError();
    input.focus();
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    ask(input.value);
  });

  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      ask(input.value);
    }
  });
  input.addEventListener("input", autosize);

  for (const button of document.querySelectorAll(".example")) {
    button.addEventListener("click", () => ask(button.textContent || ""));
  }
  clearButton.addEventListener("click", clearConversation);

  // ------------------------------------------------------------ navigation

  const sidebar = document.querySelector(".sidebar");
  const navToggle = $("nav-toggle");

  function setNavOpen(open) {
    sidebar.classList.toggle("is-open", open);
    navToggle.setAttribute("aria-expanded", String(open));
  }

  navToggle.addEventListener("click", () => setNavOpen(!sidebar.classList.contains("is-open")));

  for (const link of document.querySelectorAll(".sidebar-nav a.nav-item")) {
    link.addEventListener("click", () => {
      for (const other of document.querySelectorAll(".sidebar-nav .nav-item")) {
        other.classList.remove("is-active");
        other.removeAttribute("aria-current");
      }
      link.classList.add("is-active");
      link.setAttribute("aria-current", "page");
      setNavOpen(false);
    });
  }

  // ------------------------------------------------------------ upload

  const dialog = $("upload-dialog");
  const uploadForm = $("upload-form");
  const keyInput = $("admin-key");
  const fileInput = $("upload-file");
  const fileName = $("file-name");
  const progress = $("upload-progress");
  const status = $("upload-status");
  const submit = $("upload-submit");
  const maxMb = parseInt(document.body.dataset.maxUploadMb || "10", 10);

  function setStatus(message, kind) {
    status.textContent = message;
    status.className = "alert" + (kind ? " alert-" + kind : "");
    status.hidden = false;
  }

  function resetFile() {
    fileInput.value = "";
    fileName.textContent = "Choose a file";
  }

  function openUpload() {
    setNavOpen(false);
    status.hidden = true;
    progress.hidden = true;
    keyInput.value = adminKey;
    dialog.showModal();
    (adminKey ? fileInput : keyInput).focus();
  }

  for (const button of document.querySelectorAll(".js-open-upload")) {
    button.addEventListener("click", openUpload);
  }
  for (const button of document.querySelectorAll(".js-close-upload")) {
    button.addEventListener("click", () => dialog.close());
  }

  dialog.addEventListener("close", () => {
    keyInput.value = ""; // the key stays only in the in-memory variable
  });

  fileInput.addEventListener("change", () => {
    const file = fileInput.files && fileInput.files[0];
    fileName.textContent = file ? file.name : "Choose a file";
  });

  uploadForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const key = keyInput.value.trim();
    const file = fileInput.files && fileInput.files[0];
    if (!key) { setStatus("Enter the admin key.", "error"); keyInput.focus(); return; }
    if (!file) { setStatus("Choose a file to upload.", "error"); fileInput.focus(); return; }
    if (file.size > maxMb * 1024 * 1024) {
      setStatus("The file is larger than the " + maxMb + " MB limit.", "error");
      return;
    }
    adminKey = key;

    const data = new FormData();
    data.append("file", file);
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/ingest");
    xhr.setRequestHeader("X-Admin-Key", key);
    xhr.responseType = "json";

    progress.value = 0;
    progress.hidden = false;
    submit.disabled = true;
    setStatus("Uploading…", "");

    xhr.upload.addEventListener("progress", (e) => {
      if (e.lengthComputable) {
        progress.value = Math.round((e.loaded / e.total) * 100);
        progress.textContent = progress.value + "%";
        if (progress.value === 100) setStatus("Processing and indexing…", "");
      }
    });

    xhr.addEventListener("load", () => {
      submit.disabled = false;
      const body = xhr.response || {};
      if (xhr.status === 200) {
        progress.value = 100;
        let message = "Added " + body.source + ": " + body.chunks + " passages indexed.";
        if (body.removed_stale) message += " Replaced the earlier version (" + body.removed_stale + " old passages removed).";
        setStatus(message, "success");
        toast("Document added", body.source + " · " + body.chunks + " passages indexed", "success");
        resetFile();
      } else {
        progress.hidden = true;
        if (xhr.status === 401) adminKey = "";
        setStatus(typeof body.message === "string" ? body.message : "Upload failed (HTTP " + xhr.status + ").", "error");
      }
    });

    xhr.addEventListener("error", () => {
      submit.disabled = false;
      progress.hidden = true;
      setStatus("Could not reach the server. Please try again.", "error");
    });

    xhr.send(data);
  });

  // ------------------------------------------------------------ support ticket

  const ticketDialog = $("ticket-dialog");
  const ticketForm = $("ticket-form");
  const ticketFirst = $("ticket-first");
  const ticketLast = $("ticket-last");
  const ticketIssue = $("ticket-issue");
  const ticketStatus = $("ticket-status");
  const ticketSubmit = $("ticket-submit");

  function setTicketStatus(message, kind) {
    ticketStatus.textContent = message;
    ticketStatus.className = "alert" + (kind ? " alert-" + kind : "");
    ticketStatus.hidden = false;
  }

  function openTicketForm() {
    setNavOpen(false);
    ticketStatus.hidden = true;
    ticketDialog.showModal();
    ticketFirst.focus();
  }

  for (const button of document.querySelectorAll(".js-open-ticket")) {
    button.addEventListener("click", openTicketForm);
  }
  for (const button of document.querySelectorAll(".js-close-ticket")) {
    button.addEventListener("click", () => ticketDialog.close());
  }

  ticketForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const payload = {
      first_name: ticketFirst.value.trim(),
      last_name: ticketLast.value.trim(),
      issue: ticketIssue.value.trim(),
    };
    if (!$("ticket-extra").hidden) {
      payload.title = $("ticket-summary").value.trim() || null;
      payload.email = $("ticket-email").value.trim() || null;
      payload.department = $("ticket-department").value.trim() || null;
      payload.category = $("ticket-category").value;
      payload.priority = $("ticket-priority").value;
    }
    if (!payload.first_name) { setTicketStatus("Enter your first name.", "error"); ticketFirst.focus(); return; }
    if (!payload.last_name) { setTicketStatus("Enter your last name.", "error"); ticketLast.focus(); return; }
    if (payload.issue.length < 10) {
      setTicketStatus("Describe the issue in at least 10 characters.", "error");
      ticketIssue.focus();
      return;
    }
    ticketSubmit.disabled = true;
    setTicketStatus("Submitting…", "");
    try {
      const response = await fetch("/api/tickets", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      let body = {};
      try { body = await response.json(); } catch (_) { /* non-JSON error body */ }
      if (response.ok) {
        ticketForm.reset();
        ticketDialog.close();
        toast("Ticket submitted", "Your ticket number is " + (body.ticket_number || "#" + body.ticket_id) + ".", "success");
        document.dispatchEvent(new CustomEvent("ticket-created", { detail: body }));
      } else {
        if (response.status === 401) {
          ticketDialog.close(); // what was typed stays in the form
          document.dispatchEvent(new CustomEvent("sign-in-required"));
        }
        setTicketStatus(typeof body.message === "string" ? body.message : "Could not submit the ticket (HTTP " + response.status + ").", "error");
      }
    } catch (_) {
      setTicketStatus("Could not reach the server. Please try again.", "error");
    } finally {
      ticketSubmit.disabled = false;
    }
  });

  // Extra ticket fields appear only when the server stores them.
  async function loadTicketOptions() {
    try {
      const response = await fetch("/api/ticket-options");
      const options = await response.json();
      if (!response.ok || !options.tracking) return;
      const select = $("ticket-category");
      for (const name of options.categories) {
        const option = el("option", "", name);
        option.value = name;
        option.defaultSelected = name === "Other"; // so that form.reset() returns to it
        select.append(option);
      }
      $("ticket-extra").hidden = false;
    } catch (_) { /* the basic form still works */ }
  }

  // Shared with operations.js.
  window.LorivaUI = { el, icon, chip, toast, openTicketForm };

  // ------------------------------------------------------------ start

  loadTicketOptions();
  checkHealth();
})();
