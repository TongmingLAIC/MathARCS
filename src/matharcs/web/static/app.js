"use strict";
/* Entry point: navigation, polling and rendering. Views are pure functions of MathARCS.state. */

(() => {
  const { state, L, h, api, preference, mount, labels, views } = MathARCS;
  const icon = (path) => {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("fill", "none"); svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.7"); svg.setAttribute("stroke-linecap", "round"); svg.setAttribute("stroke-linejoin", "round");
    const node = document.createElementNS("http://www.w3.org/2000/svg", "path");
    node.setAttribute("d", path); svg.append(node);
    return svg;
  };
  const NAV = [
    ["new", () => L("新建任务", "New task"), "M12 5v14M5 12h14"],
    ["runs", () => L("运行记录", "Runs"), "M4 6h16M4 12h16M4 18h10"],
    ["pool", () => L("智能体池", "Agent pool"), "M8 11a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM16 13a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5zM2.5 19a5.5 5.5 0 0 1 11 0M14 19a4 4 0 0 1 7.5-2"],
    ["problems", () => L("问题库", "Problems"), "M6 4h9l3 3v13H6zM9 10h6M9 14h6"],
  ];
  const typing = (node) => node && (node.tagName === "TEXTAREA" || (node.tagName === "INPUT" && !["checkbox", "radio", "button"].includes(node.type)));

  function chrome() {
    document.documentElement.lang = state.lang === "zh" ? "zh-CN" : "en";
    document.documentElement.dataset.theme = state.theme;
    document.body.classList.toggle("window", state.route.name === "agent");
    if (state.route.name !== "agent") document.title = "MathARCS";
    document.getElementById("tagline").textContent = L("数学研究实验平台", "Math research platform");
    document.getElementById("language").textContent = state.lang === "zh" ? "English" : "中文";
    document.getElementById("theme").textContent = state.theme === "dark" ? L("浅色", "Light") : L("深色", "Dark");
    document.getElementById("version").textContent = state.version ? `v${state.version}` : "";
    document.getElementById("connection").textContent = state.connected ? L("已连接本地工作区", "Connected to this workspace") : L("未连接", "Disconnected");
    document.getElementById("connection-dot").className = `dot ${state.connected ? "ok" : "bad"}`;
    const active = state.runs.filter((run) => run.busy).length;
    const counts = { runs: active || state.runs.length, pool: state.pool.length, problems: state.problems.length };
    mount(document.getElementById("nav"), h("div.nav-label", L("工作区", "Workspace")), NAV.map(([name, label, path]) =>
      h("button", { type: "button", class: (state.route.name === "agent" ? "runs" : state.route.name) === name ? "active" : "", onclick: () => MathARCS.go(name) }, icon(path), label(),
        counts[name] ? h(`span.count${name === "runs" && active ? ".live" : ""}`, String(counts[name])) : null)));
    mount(document.getElementById("banner"), state.configError ? h("div.notice.bad", state.configError) : null);
  }

  /** Re-render the current view, keeping the focused field (by data-field) and its caret. */
  function render() {
    const focused = document.activeElement, key = focused?.dataset?.field;
    const caret = key && typing(focused) && focused.type !== "number" && focused.type !== "url" ? [focused.selectionStart, focused.selectionEnd] : null;
    chrome();
    const container = document.getElementById("view"), node = (views[state.route.name] || views.new)();
    if (!(node instanceof Node && container.childNodes.length === 1 && container.firstChild === node)) mount(container, node);
    if (key) {
      const again = document.querySelector(`[data-field="${key}"]`);
      if (again) {
        again.focus({ preventScroll: true });
        if (caret) { try { again.setSelectionRange(caret[0], caret[1]); } catch { /* Not a text field. */ } }
      }
    }
  }
  MathARCS.render = render;

  let polling = false, signature = "";
  async function refresh() {
    if (polling) return;
    polling = true;
    try {
      const data = await api("/api/bootstrap");
      Object.assign(state, { csrf: data.csrf_token, version: data.version, connected: true, configError: data.config_error || "",
        defaults: data.defaults, lean: data.lean, runs: data.runs, problems: data.problems, legacyRuns: data.legacy_runs });
      if (data.pool.length) state.pool = data.pool;
      const id = state.route.name === "runs" ? state.route.id : null;
      if (id && state.runs.some((run) => run.id === id)) {
        const detail = await api(`/api/runs/${id}`);
        if (state.route.id === id) state.detail = detail;
      }
      if (state.route.name === "pool") MathARCS.poolTick(false);
    } catch (error) { state.connected = false; state.configError = error.message; }
    finally { polling = false; }
    // A background refresh never rebuilds a field the user is typing in.
    const next = JSON.stringify([state.route, state.connected, state.configError, state.defaults, state.pool, state.lean, state.runs, state.problems, state.detail]);
    if (next !== signature && !typing(document.activeElement)) { signature = next; render(); }
    else chrome();
  }
  MathARCS.refresh = refresh;

  function route() {
    const [, name = "new", id = null, seat = null] = location.hash.match(/^#\/([a-z]+)(?:\/(run-[a-f0-9]{12})(?:\/agents\/([a-z0-9][a-z0-9_.-]{0,99}))?)?$/) || [];
    let known = NAV.some(([key]) => key === name) ? name : "new";
    if (known === "runs" && id && seat) known = "agent";
    if (known !== state.route.name || id !== state.route.id) { state.resuming = false; }
    state.route = { name: known, id, seat };
    if (known === "runs" && !id && state.runs.length) { MathARCS.go("runs", state.runs[0].id); return; }
    if (known === "runs" && id) preference("matharcs.run", id);
    if (known === "pool") {
      api("/api/agents").then((data) => { state.pool = data.agents; state.poolView.providers = data.providers; state.poolView.defaultRemoved = data.default_removed; MathARCS.poolTick(true); render(); }).catch(() => {});
    }
    signature = "";
    render();
    refresh();
  }

  document.getElementById("language").addEventListener("click", () => { state.lang = state.lang === "zh" ? "en" : "zh"; preference("matharcs.lang", state.lang); render(); });
  document.getElementById("theme").addEventListener("click", () => { state.theme = state.theme === "dark" ? "light" : "dark"; preference("matharcs.theme", state.theme); render(); });
  window.addEventListener("hashchange", route);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
  // Leaving a field lets a deferred background update through.
  document.addEventListener("focusout", () => setTimeout(() => { if (!typing(document.activeElement)) { signature = ""; refresh(); } }, 150));
  setInterval(() => { if (!document.hidden) refresh(); }, 2500);
  void labels;
  route();
})();
