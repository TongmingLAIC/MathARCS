"use strict";
/* Shared state, a tiny DOM builder and the API client. Text is always set as text, never as HTML. */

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
    csrf: "", version: "", connected: false, configError: "", legacyRuns: 0,
    defaults: null, pool: [], lean: null, runs: [], problems: [],
    route: { name: "new", id: null },
    // A draft survives polling and navigation; only the user changes it.
    draft: { workflow: "solve", solve: {}, formalize: {}, find: {}, organize: {} },
    detail: null, tab: "overview", filter: "all", search: "",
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

  async function api(path, body) {
    let response;
    try {
      response = await fetch(path, body === undefined ? { cache: "no-store" } : {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-MathARCS-Token": state.csrf },
        body: JSON.stringify(body),
      });
    } catch {
      throw new Error(L("无法连接本地服务，请确认 matharcs serve 仍在运行。", "Cannot reach the local server. Check that matharcs serve is still running."));
    }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
    return data;
  }

  let toastTimer;
  function toast(message) {
    const node = document.getElementById("toast");
    node.textContent = message;
    node.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { node.hidden = true; }, 5000);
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
    return seconds < 90 ? `${Math.round(seconds)} s` : `${(seconds / 60).toFixed(1)} min`;
  }
  function safeLink(url, label) {
    try {
      const parsed = new URL(url);
      if (["http:", "https:"].includes(parsed.protocol)) return h("a", { href: parsed.href, target: "_blank", rel: "noopener noreferrer" }, label || url);
    } catch { /* Not a URL: show as text. */ }
    return h("span", label || url || "");
  }
  /** Replace a container's children while keeping scroll position and open <details>. */
  function mount(container, ...children) {
    const open = new Set([...container.querySelectorAll("details[data-key][open]")].map((d) => d.dataset.key));
    const scroll = [...container.querySelectorAll("[data-scroll]")].map((n) => [n.dataset.scroll, n.scrollTop]);
    container.replaceChildren(...children.flat().filter(Boolean));
    container.querySelectorAll("details[data-key]").forEach((d) => { if (open.has(d.dataset.key)) d.open = true; });
    for (const [key, top] of scroll) {
      const target = container.querySelector(`[data-scroll="${key}"]`);
      if (target) target.scrollTop = top;
    }
  }
  function fold(key, summary, ...body) {
    return h("details.fold", { dataset: { key } }, h("summary", summary), ...body);
  }
  function field(label, control, optional) {
    return h("label.field", h("span", label, optional ? h("span.opt", ` · ${L("可选", "optional")}`) : null), control);
  }
  function go(name, id) {
    location.hash = id ? `#/${name}/${id}` : `#/${name}`;
  }

  return { state, L, h, api, toast, preference, number, compact, when, minutes, safeLink, mount, fold, field, go, views: {} };
})();
