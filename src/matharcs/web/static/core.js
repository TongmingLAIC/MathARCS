"use strict";
/* Shared state, a tiny DOM builder, icons, page parts and the API client. Text is always set as text, never as HTML. */

const MathARCS = (() => {
  function preference(key, value) {
    try {
      if (value === undefined) return localStorage.getItem(key);
      localStorage.setItem(key, value);
    } catch { /* Storage can be disabled. */ }
    return null;
  }

  const state = {
    lang: preference("matharcs.lang") || (navigator.language.startsWith("zh") ? "zh" : "en"),
    theme: preference("matharcs.theme") || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"),
    csrf: "", version: "", connected: false, configError: "", legacyRuns: 0, outdated: false,
    // poolVersion counts the answers of /api/agents shown (pool-view.js applyPool); poolRead says
    // whether any answer about the pool has arrived (none while config.yaml is invalid).
    defaults: null, pool: [], poolVersion: 0, poolRead: false, lean: null, runs: [], problems: [],
    route: { name: "overview", id: null },
    // A draft survives polling and navigation; only the user changes it.
    draft: { workflow: "solve", solve: {}, formalize: {}, find: {}, organize: {} },
    detail: null, tab: "overview", filter: "all", search: "", allSteps: false,
  };

  const L = (zh, en) => (state.lang === "zh" ? zh : en);

  /** h("div#id.card", {onclick}, child, ...) — children may be nodes, strings, arrays or falsy. */
  function h(spec, ...rest) {
    const parsed = /^([a-z][a-z0-9]*)?(?:#([\w-]+))?((?:\.[\w-]+)*)$/i.exec(spec);
    if (!parsed) throw new Error(`Invalid element spec: ${spec}`);
    const node = document.createElement(parsed[1] || "div");
    if (parsed[2]) node.id = parsed[2];
    if (parsed[3]) node.className = parsed[3].slice(1).split(".").join(" ");
    let children = rest;
    if (rest[0] && typeof rest[0] === "object" && !(rest[0] instanceof Node) && !Array.isArray(rest[0])) {
      for (const [key, value] of Object.entries(rest[0])) {
        if (value === undefined || value === null || value === false) continue;
        if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
        else if (key === "class") node.className += " " + value;
        else if (key === "dataset") Object.assign(node.dataset, value);
        else if (key in node && key !== "list" && key !== "form") node[key] = value;
        else node.setAttribute(key, value === true ? "" : value);
      }
      children = rest.slice(1);
    }
    const add = (child) => {
      if (child === null || child === undefined || child === false || child === "") return;
      if (Array.isArray(child)) child.forEach(add);
      else node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    };
    children.forEach(add);
    return node;
  }

  // ---------- Icons: 24-unit stroke paths drawn as SVG nodes ----------
  const ICONS = {
    overview: "M4 4.5h6.5V11H4zM13.5 4.5H20V8h-6.5zM13.5 11H20v8.5h-6.5zM4 14h6.5v5.5H4z",
    plus: "M12 5v14M5 12h14",
    runs: "M9 6h11M9 12h11M9 18h11M4.5 6h.01M4.5 12h.01M4.5 18h.01",
    pool: "M9 11a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7zM2.5 20a6.5 6.5 0 0 1 13 0M16 4.3a3.5 3.5 0 0 1 0 6.4M18 14.2a6.5 6.5 0 0 1 3.5 5.8",
    book: "M5 4.5A1.5 1.5 0 0 1 6.5 3H19v15H6.5A1.5 1.5 0 0 0 5 19.5zM5 19.5A1.5 1.5 0 0 0 6.5 21H19v-3M9 7.5h6M9 11h4",
    search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM20 20l-4-4",
    globe: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM3.5 9h17M3.5 15h17M12 3c2.3 2.5 3.5 5.5 3.5 9s-1.2 6.5-3.5 9c-2.3-2.5-3.5-5.5-3.5-9S9.7 5.5 12 3z",
    moon: "M20 14.6A8.5 8.5 0 0 1 9.4 4a8.5 8.5 0 1 0 10.6 10.6z",
    sun: "M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8zM12 2.5v2M12 19.5v2M4.6 4.6 6 6M18 18l1.4 1.4M2.5 12h2M19.5 12h2M4.6 19.4 6 18M18 6l1.4-1.4",
    chevron: "M9 5.5l6.5 6.5L9 18.5",
    down: "M6 9l6 6 6-6",
    arrow: "M5 12h14M13 6l6 6-6 6",
    back: "M19 12H5M11 6l-6 6 6 6",
    external: "M14 4h6v6M20 4l-8.5 8.5M18 13.5V19a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5.5",
    download: "M12 4v11M7 10.5l5 5 5-5M5 20h14",
    refresh: "M20 12a8 8 0 0 1-14.3 4.9M4 12a8 8 0 0 1 14.3-4.9M18.5 3v4.3h-4.3M5.5 21v-4.3h4.3",
    edit: "M4 20h4.2L19.5 8.7a2.1 2.1 0 0 0-3-3L5.2 17v3M14.8 7.4l3 3",
    trash: "M4.5 7h15M10 11v6M14 11v6M6.5 7l.8 12.2a1 1 0 0 0 1 .8h7.4a1 1 0 0 0 1-.8L17.5 7M9.5 7V4.5h5V7",
    play: "M8 5.5v13l10.5-6.5z",
    stop: "M7 7h10v10H7z",
    terminal: "M4 4.5h16a1 1 0 0 1 1 1v13a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1v-13a1 1 0 0 1 1-1zM7.5 9.5 10.5 12l-3 2.5M12.5 15h4",
    cloud: "M7 18.5a4.5 4.5 0 0 1-.4-9A6 6 0 0 1 18 8.6a5 5 0 0 1-.9 9.9z",
    key: "M14.5 3.5a6 6 0 1 1-5 9.3L3.5 18.8V21H7v-2h2v-2h2l1.2-1.2M16 7.5h.01",
    folder: "M3 7.5A2.5 2.5 0 0 1 5.5 5H9l2 2.5h7.5A2.5 2.5 0 0 1 21 10v7.5a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 17.5z",
    file: "M6.5 3H14l4.5 4.5V20a1 1 0 0 1-1 1h-11a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1zM14 3v4.5h4.5",
    doc: "M6.5 3H14l4.5 4.5V20a1 1 0 0 1-1 1h-11a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1zM14 3v4.5h4.5M9 12.5h6M9 16h6",
    copy: "M9 9h10.5v11.5H9zM15 9V4.5H4.5V15H9",
    check: "M5 12.5l4.5 4.5L19 7.5",
    close: "M6 6l12 12M18 6 6 18",
    info: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM12 11v5.5M12 7.8h.01",
    user: "M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM4.5 20.5a7.5 7.5 0 0 1 15 0",
    bot: "M12 3.5v3M7.5 6.5h9a2.5 2.5 0 0 1 2.5 2.5v7a2.5 2.5 0 0 1-2.5 2.5h-9A2.5 2.5 0 0 1 5 16V9a2.5 2.5 0 0 1 2.5-2.5zM9.5 12h.01M14.5 12h.01M9.5 15.5h5M2.5 11v3M21.5 11v3",
    review: "M9 3.5h6v3H9zM15 5h2.5a1 1 0 0 1 1 1v14a1 1 0 0 1-1 1h-11a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1H9M9 13.5l2 2 4-4.5",
    activity: "M3 12h4l3-7.5 4 15 3-7.5h4",
    sigma: "M17.5 5H6.5l6.5 7-6.5 7h11",
    code: "M8.5 7 3.5 12l5 5M15.5 7l5 5-5 5M13.5 4.5l-3 15",
    compass: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM15.5 8.5l-2 5-5 2 2-5z",
    pen: "M4 20l1.2-4.6L15.6 5a2.1 2.1 0 0 1 3 3L8.2 18.4zM13.5 7l3 3M4 20h16",
    shield: "M12 3l7.5 3v5.5c0 4.6-3.1 7.9-7.5 9.5-4.4-1.6-7.5-4.9-7.5-9.5V6zM8.8 12.2l2.2 2.2 4.4-4.6",
    send: "M4 11.5 20.5 4 13 20.5l-2.2-7.3zM10.8 13.2 20.5 4",
    clock: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM12 7.5V12l3 2",
    monitor: "M3.5 5h17v11h-17zM9 20h6M12 16v4",
    layers: "M12 3.5 21 8l-9 4.5L3 8zM3 12.5 12 17l9-4.5M3 16.5 12 21l9-4.5",
    message: "M4.5 5h15a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H10l-4.5 3.5V17h-1a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1z",
    flask: "M9.5 3.5h5M10.5 3.5v6L5 18.5A1.6 1.6 0 0 0 6.4 21h11.2a1.6 1.6 0 0 0 1.4-2.5l-5.5-9v-6M7.5 15h9",
    switch: "M16.5 3.5 20 7l-3.5 3.5M4 7h16M7.5 13.5 4 17l3.5 3.5M20 17H4",
    logout: "M14 4.5h4.5a1 1 0 0 1 1 1v13a1 1 0 0 1-1 1H14M10 8l-4 4 4 4M6 12h10",
    target: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM12 7.5a4.5 4.5 0 1 0 0 9 4.5 4.5 0 0 0 0-9zM12 11.5v1",
    hash: "M5 9h14M5 15h14M10.5 4 8.5 20M15.5 4l-2 16",
    link: "M10 14a4.5 4.5 0 0 0 6.4 0l3-3a4.5 4.5 0 0 0-6.4-6.4l-1 1M14 10a4.5 4.5 0 0 0-6.4 0l-3 3a4.5 4.5 0 0 0 6.4 6.4l1-1",
  };
  const SVG = "http://www.w3.org/2000/svg";
  /** An outline icon. Purely decorative: the words beside it carry the meaning. */
  function icon(name, extra) {
    const svg = document.createElementNS(SVG, "svg");
    for (const [key, value] of [["viewBox", "0 0 24 24"], ["fill", "none"], ["stroke", "currentColor"], ["stroke-width", "1.8"],
      ["stroke-linecap", "round"], ["stroke-linejoin", "round"], ["aria-hidden", "true"], ["focusable", "false"], ["class", extra ? `icon ${extra}` : "icon"]]) {
      svg.setAttribute(key, value);
    }
    const path = document.createElementNS(SVG, "path");
    path.setAttribute("d", ICONS[name] || ICONS.info);
    svg.append(path);
    return svg;
  }

  // The browser API this page speaks: INSTANCE_PROTOCOL in web/settings.py. A UI server that
  // another version of MathARCS started answers /api/bootstrap with another one, or none.
  const PROTOCOL = 4;
  const outdated = () => L("这个页面与应答它的界面服务来自不同版本的 MathARCS，因此页面不会提交任何修改。请关闭该服务（matharcs serve --stop，或在其终端按 Ctrl+C），重新运行 matharcs serve，再刷新本页。",
    "This page and the UI server answering it come from different versions of MathARCS, so the page sends no changes. Close that server (matharcs serve --stop, or Ctrl+C in its terminal), run matharcs serve again, then reload this page.");
  /** The request token comes with the first /api/bootstrap answer (app.js). A change asked for
   * before it arrives, say in a window opened a moment ago, waits for it instead of failing. */
  async function requestToken() {
    for (let waited = 0; !state.csrf && waited < 15000; waited += 100) await new Promise((resolve) => setTimeout(resolve, 100));
    return state.csrf;
  }

  async function api(path, body) {
    const post = body !== undefined, token = post ? await requestToken() : "";
    // Such a server would read this page's changes by its own rules: an older one replaces an
    // edited agent's settings with the few the form shows.
    if (post && state.outdated) throw new Error(outdated());
    let response;
    try {
      response = await fetch(path, post ? {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-MathARCS-Token": token },
        body: JSON.stringify(body),
      } : { cache: "no-store" });
    } catch {
      throw new Error(L("无法连接本地服务，请确认 matharcs serve 仍在运行。", "Cannot reach the local server. Check that matharcs serve is still running."));
    }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
    return data;
  }

  let toastTimer;
  const hideLater = (node) => { clearTimeout(toastTimer); toastTimer = setTimeout(() => { node.hidden = true; }, 5000); };
  function toast(message) {
    const node = document.getElementById("toast");
    node.textContent = message;
    node.hidden = false;
    hideLater(node);
  }
  /** Copy text. Without the clipboard API (the page opened by IP address, for example from the
   * Windows host of a WSL machine) or when it refuses, the toast holds the text in a read-only
   * field, focused and selected for Ctrl+C. No poll rebuilds the toast, so the selection stays;
   * the toast stays while the field has focus, and closes once the text is copied. */
  function copy(text) {
    const fallback = () => {
      // Focus goes back to the control that asked once the text is copied, or on Escape (app.js).
      const node = document.getElementById("toast"), back = MathARCS.returnFocus?.(document.activeElement);
      const field = h("input.copy-field", { type: "text", readOnly: true, value: text, size: Math.min(Math.max(text.length + 2, 16), 64),
        "aria-label": L("要复制的文本", "Text to copy") });
      field.addEventListener("focus", () => clearTimeout(toastTimer));
      field.addEventListener("blur", () => hideLater(node));
      // After the copy itself (the field must still be there for it): say so.
      field.addEventListener("copy", () => setTimeout(() => { toast(L("已复制。", "Copied.")); back?.(); }, 0));
      // Escape, or Tab on from the field, closes the toast and goes back to the control that asked:
      // Tab then moves on from there, never to the end of the page.
      field.addEventListener("keydown", (event) => {
        if (event.key === "Escape" || event.key === "Tab") { back?.(); clearTimeout(toastTimer); node.hidden = true; }
      });
      node.replaceChildren(h("span", L("按 Ctrl+C 复制", "Press Ctrl+C to copy")), field);
      node.hidden = false;
      field.focus({ preventScroll: true });
      field.select();
    };
    if (navigator.clipboard?.writeText) navigator.clipboard.writeText(text).then(() => toast(L("已复制。", "Copied.")), fallback);
    else fallback();
  }

  const number = (value) => (value === null || value === undefined ? "—" : new Intl.NumberFormat(state.lang).format(value));
  function compact(value) {
    if (value === null || value === undefined) return "—";
    return new Intl.NumberFormat(state.lang, { notation: "compact", maximumFractionDigits: 1 }).format(value);
  }
  function when(value) {
    if (!value) return "";
    const date = new Date(value), now = new Date();
    const sameDay = date.toDateString() === now.toDateString();
    return new Intl.DateTimeFormat(state.lang, sameDay ? { hour: "2-digit", minute: "2-digit" }
      : { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }).format(date);
  }
  function minutes(seconds) {
    if (seconds === null || seconds === undefined) return "—";
    if (seconds < 90) return L(`${Math.round(seconds)} 秒`, `${Math.round(seconds)} s`);
    const count = (seconds / 60).toFixed(1);
    return L(`${count} 分钟`, `${count} min`);
  }
  function safeLink(url, label) {
    try {
      const parsed = new URL(url);
      if (["http:", "https:"].includes(parsed.protocol)) return h("a", { href: parsed.href, target: "_blank", rel: "noopener noreferrer" }, label || url);
    } catch { /* Not a URL: show as text. */ }
    return h("span", label || url || "");
  }
  /** Replace a container's children while keeping open <details> and where each [data-scroll]
   * block (a list, an output, a table) was scrolled, down and across. */
  function mount(container, ...children) {
    const open = new Set([...container.querySelectorAll("details[data-key][open]")].map((d) => d.dataset.key));
    const scroll = [...container.querySelectorAll("[data-scroll]")].map((n) => [n.dataset.scroll, n.scrollTop, n.scrollLeft]);
    container.replaceChildren(...children.flat().filter(Boolean));
    container.querySelectorAll("details[data-key]").forEach((d) => { if (open.has(d.dataset.key)) d.open = true; });
    for (const [key, top, left] of scroll) {
      const target = container.querySelector(`[data-scroll="${CSS.escape(key)}"]`);
      if (target) { target.scrollTop = top; target.scrollLeft = left; }
    }
  }
  function fold(key, summary, ...body) {
    return h("details.fold", { dataset: { key } }, h("summary", icon("chevron", "fold-caret"), h("span", summary)), h("div.fold-body", ...body));
  }
  function field(label, control, optional) {
    return h("label.field", h("span.field-label", label, optional ? h("span.opt", L("可选", "optional")) : null), control);
  }
  function go(name, id) {
    location.hash = id ? `#/${name}/${id}` : `#/${name}`;
  }

  // ---------- Page parts shared by the views ----------
  /** A status: a coloured dot and its words. Tones (i18n.js): ok, model, warn, bad, accent, and
   * on for a state that is no evidence (available, connected); live pulses. */
  const badge = (label, tone, live) => h(`span.badge${tone ? "." + tone : ""}${live ? ".live" : ""}`, label);
  /** The page title block: what it is (with the page's actions on the same row) and one line on
   * what it is for. Crumbs, for a page nested in another, are plain text: no landmark. */
  function pageHead({ crumbs = [], title, desc, actions, cls }) {
    return h("div.page-head", { class: cls },
      crumbs.length ? h("div.crumbs", crumbs.map((crumb, index) => [
        index ? h("span.crumb-sep", { "aria-hidden": "true" }, "/") : null,
        h(`span${index === crumbs.length - 1 ? ".current" : ""}`, crumb)])) : null,
      h("div.page-title-row", h("h1", title), actions ? h("div.page-actions", actions) : null),
      desc ? h("p.page-desc", desc) : null);
  }
  /** One figure of a summary strip: a label, its value (with optional words before or after it),
   * a line under it, and an optional progress bar [used, limit], named by the figure's label. */
  function stat({ label, value, pre, sub, note, progress, tone, cls }) {
    return h(`div.stat${tone ? "." + tone : ""}`, { class: cls },
      h("span.stat-label", label),
      h("span.stat-value", pre ? h("small.pre", pre) : null, value, sub ? h("small", sub) : null),
      note ? h("span.stat-note", note) : null,
      progress ? h("progress.bar", { "aria-label": label, max: progress[1] || 1, value: Math.min(progress[0] || 0, progress[1] || 1) }) : null);
  }
  /** A white panel with a header bar (title, a short extra, actions on the right) and a body. */
  function panel({ title, tag = "h2", extra, actions, cls, flush, foot }, ...body) {
    return h("div.card.panel", { class: cls },
      title ? h("div.panel-head", h(`${tag}.panel-title`, title), extra ? h("div.panel-extra", extra) : null,
        actions ? h("div.panel-actions", actions) : null) : null,
      h(`div.panel-body${flush ? ".flush" : ""}`, ...body),
      foot ? h("div.panel-foot", foot) : null);
  }
  /** Nothing to show yet: an icon, one sentence, and what to do about it. */
  function empty({ card, icon: name = "layers", title, text, action, cls }) {
    return h(`div${card ? ".card" : ""}.empty`, { class: cls }, h("span.empty-icon", icon(name)), title ? h("strong", title) : null,
      text ? h("span.empty-text", text) : null, action || null);
  }

  return { state, L, h, icon, api, PROTOCOL, outdated, toast, copy, preference, number, compact, when, minutes, safeLink, mount, fold, field, go,
    badge, pageHead, stat, panel, empty, views: {} };
})();
