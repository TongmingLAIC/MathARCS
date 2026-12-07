"use strict";
/* Entry point: navigation, polling and rendering. Views are pure functions of MathARCS.state. */

(() => {
  const { state, L, h, icon, api, PROTOCOL, outdated, preference, mount, labels, views } = MathARCS;
  // Sections in a fixed order (index.html's #nav): the overview, where the page opens, then two
  // groups, research work and its resources.
  const NAV = [
    ["overview", () => L("概览", "Overview"), "overview", null],
    ["new", () => L("新建任务", "New task"), "plus", "research"],
    ["runs", () => L("运行记录", "Runs"), "runs", "research"],
    ["pool", () => L("智能体池", "Agent pool"), "pool", "resources"],
    ["problems", () => L("问题库", "Problems"), "book", "resources"],
  ];
  const GROUPS = { research: () => L("研究", "Research"), resources: () => L("资源", "Resources") };
  // A field being typed in holds back background re-renders. A read-only one (the copy fallback's,
  // in the toast, which no render rebuilds) does not: the view behind it goes on updating.
  const typing = (node) => node && !node.readOnly && (node.tagName === "TEXTAREA" || (node.tagName === "INPUT" && !["checkbox", "radio", "button"].includes(node.type)));
  /** Rebuild a block only when what it says has changed: a live region is then not read out again
   * on every poll, and nothing flickers. */
  function once(node, said, ...children) {
    if (node.dataset.said === said) return;
    node.dataset.said = said;
    mount(node, ...children);
  }
  /** The tab's title: the page, or the run open on it; the overview is the platform itself. The
   * seat window names its seat (agent-view.js). */
  function title() {
    const { name, id } = state.route;
    if (name === "overview") return "MathARCS";
    const run = name === "runs" && id && state.detail?.id === id ? state.detail.title : "";
    return `${run || NAV.find(([key]) => key === name)[1]()} · MathARCS`;
  }

  function chrome() {
    document.documentElement.lang = state.lang === "zh" ? "zh-CN" : "en";
    document.documentElement.dataset.theme = state.theme;
    document.body.classList.toggle("window", state.route.name === "agent");
    if (state.route.name !== "agent") document.title = title();
    // The name says what the platform is: Autoformalization, Reasoning, Collaborative Solving.
    once(document.getElementById("tagline"), state.lang,
      h("span.tagline-arcs", L("自动形式化 · 推理 · 协作求解", "Autoformalization · Reasoning · Collaborative Solving")),
      h("span.tagline-platform", L("数学研究实验平台", "Math research experiment platform")));
    const language = document.getElementById("language"), theme = document.getElementById("theme");
    once(language, state.lang, icon("globe"), state.lang === "zh" ? h("span", { lang: "en" }, "English") : h("span", { lang: "zh-CN" }, "中文"));
    language.title = L("切换界面语言", "Switch the interface language");
    const next = state.theme === "dark" ? L("切换到浅色主题", "Switch to light theme") : L("切换到深色主题", "Switch to dark theme");
    once(theme, `${state.lang} ${state.theme}`, icon(state.theme === "dark" ? "sun" : "moon"));
    theme.title = next;
    theme.setAttribute("aria-label", next);
    document.getElementById("version").textContent = state.version ? `v${state.version}` : "";
    // The connection: connecting until the first answer, then connected or not. Its words stay
    // in the status region at every width; a narrow bar shows them when it is lost.
    const link = state.connected ? "on" : state.csrf || state.configError ? "bad" : "";
    const words = { on: L("已连接本地工作区", "Connected to this workspace"), bad: L("未连接", "Disconnected"), "": L("连接中…", "Connecting…") }[link];
    const workspace = document.getElementById("workspace");
    once(workspace, `${state.lang} ${link}`, h(`span.dot${link ? "." + link : ""}`),
      h(`span.workspace-name${link === "bad" ? ".off" : ""}`, words), link === "on" ? h("span.workspace-host", location.host) : null);
    workspace.title = words;
    document.getElementById("nav").setAttribute("aria-label", L("页面", "Sections"));
    const active = state.runs.filter((run) => run.busy).length;
    const counts = { runs: active || state.runs.length, pool: state.pool.length, problems: state.problems.length };
    const current = state.route.name === "agent" ? "runs" : state.route.name;
    // Rebuilt only when it changes, so a poll never takes keyboard focus away from it. Rebuilt
    // with focus in it (a section opened from the keyboard, a count that changed), focus stays on
    // the same section.
    const nav = document.getElementById("nav"), held = nav.contains(document.activeElement) ? document.activeElement.dataset.section : null;
    once(nav, JSON.stringify([state.lang, counts, active, current]), NAV.flatMap(([name, label, glyph, group], index) => {
      // While runs are live the Runs count is theirs: its colour changes, and so do its words.
      const live = name === "runs" && active;
      return [group && (index === 0 || NAV[index - 1][3] !== group) ? h("div.nav-label", GROUPS[group]()) : null,
        h("button", { type: "button", class: current === name ? "active" : "", "aria-current": current === name ? "page" : null, dataset: { section: name },
          onclick: () => MathARCS.go(name) }, icon(glyph), h("span.nav-text", label()),
          counts[name] ? h(`span.count${live ? ".live" : ""}`, { title: live ? L("正在运行", "Running now") : null }, String(counts[name]),
            live ? h("span.sr-only", L(" 个运行中", " running")) : null) : null)];
    }));
    if (held && !nav.contains(document.activeElement)) nav.querySelector(`[data-section="${held}"]`)?.focus({ preventScroll: true });
    mount(document.getElementById("banner"), state.outdated ? h("div.notice.bad", outdated()) : null,
      state.configError ? h("div.notice.bad", state.configError) : null);
  }

  const controls = (root) => [...root.querySelectorAll("button, a[href], summary")];
  // What a control belongs to: the nearest run, agent, problem, figure, stage, filter, kind,
  // choice list or fold around it (or on it).
  const ITEMS = ["run", "agent", "problem", "kpi", "stage", "filter", "kind", "combo", "key"];
  /** A control as the person knows it: what it belongs to, its tag, its words and where a link
   * goes. Never its place on the page, which a poll can give to another item's control. */
  function identity(node, root) {
    let item = "";
    for (let at = node; at && at !== root; at = at.parentElement) {
      const name = ITEMS.find((key) => at.dataset?.[key] !== undefined);
      if (name) { item = `${name}=${at.dataset[name]}`; break; }
    }
    return JSON.stringify([item, node.tagName, node.textContent, node.getAttribute("href") || ""]);
  }
  /** A way back to a control of the view after something outside it took focus (the copy
   * fallback's field, core.js): the control itself, or the one same control a poll rebuilt it as. */
  MathARCS.returnFocus = function returnFocus(node) {
    const container = document.getElementById("view");
    if (!node || !container.contains(node) || node === container) return () => {};
    const was = identity(node, container);
    return () => {
      const same = node.isConnected ? [node] : controls(container).filter((control) => identity(control, container) === was);
      if (same.length === 1) same[0].focus({ preventScroll: true });
    };
  };
  /** The view's heading takes focus, without scrolling: where the page is, for the next Tab and a screen reader. */
  function focusHeading() {
    const head = document.querySelector("#view h1");
    if (head) { head.tabIndex = -1; head.focus({ preventScroll: true }); }
  }
  /** Re-render the current view, keeping the focused field (by data-field) and its caret, the
   * focused heading, or the focused button or link when the rebuilt view has exactly one control
   * that is the same (identity()). Otherwise focus is left where the rebuild leaves it. */
  function render() {
    const focused = document.activeElement, key = focused?.dataset?.field;
    const caret = key && typing(focused) && focused.type !== "number" && focused.type !== "url" ? [focused.selectionStart, focused.selectionEnd] : null;
    chrome();
    const container = document.getElementById("view"), node = (views[state.route.name] || views.overview)();
    const inside = container.contains(focused) && focused !== container, heading = inside && focused.tagName === "H1";
    const was = !key && inside && !heading ? identity(focused, container) : null;
    if (!(node instanceof Node && container.childNodes.length === 1 && container.firstChild === node)) mount(container, node);
    if (key) {
      const again = document.querySelector(`[data-field="${key}"]`);
      if (again) {
        again.focus({ preventScroll: true });
        if (caret) { try { again.setSelectionRange(caret[0], caret[1]); } catch { /* Not a text field. */ } }
      }
    } else if (was && !container.contains(document.activeElement)) {
      const same = controls(container).filter((control) => identity(control, container) === was);
      // A stepper button that has just disabled itself (a limit reached) hands focus to the other.
      const again = same.length !== 1 ? null : same[0].disabled ? same[0].closest(".stepper")?.querySelector("button:not(:disabled)") : same[0];
      again?.focus({ preventScroll: true });
    }
    if (heading && !container.contains(document.activeElement)) focusHeading();
  }
  MathARCS.render = render;

  let polling = false, signature = "";
  async function refresh() {
    if (polling) return;
    polling = true;
    const asked = state.poolVersion;
    try {
      const data = await api("/api/bootstrap");
      Object.assign(state, { csrf: data.csrf_token, outdated: data.protocol !== PROTOCOL, version: data.version, connected: true,
        configError: data.config_error || "", defaults: data.defaults, lean: data.lean, runs: data.runs, problems: data.problems,
        legacyRuns: data.legacy_runs });
      // An empty pool is a real answer; only a configuration error leaves the last one shown (or
      // none: the pool is then unread, not empty). An answer read before a pool change this page
      // made would bring back what it changed.
      if (!data.config_error && state.poolVersion === asked) { state.pool = data.pool; state.poolRead = true; }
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

  /** Show the page the address names. Moved there from this page (not on load), the new view's
   * heading takes focus when it would otherwise fall to the page itself. */
  function route(moved) {
    // An empty or unknown address opens the overview.
    const [, name = "overview", id = null, seat = null] = location.hash.match(/^#\/([a-z]+)(?:\/(run-[a-f0-9]{12})(?:\/agents\/([a-z0-9][a-z0-9_.-]{0,99}))?)?$/) || [];
    let known = NAV.some(([key]) => key === name) ? name : "overview";
    if (known === "runs" && id && seat) known = "agent";
    if (known !== state.route.name || id !== state.route.id) { state.resuming = false; }
    state.route = { name: known, id, seat };
    // The runs page opens the most recently updated run its list shows (filter and search
    // applied), so a filtered list never sits beside a run it leaves out. That address takes
    // the place of #/runs in the history, so Back leaves the page instead of coming back here.
    const first = known === "runs" && !id ? MathARCS.firstListed() : null;
    if (first) { location.replace(`#/runs/${first.id}`); return; }
    // A run opened by its address, from wherever, is listed beside its record: a filter or a
    // search that hides it (or a run not listed yet) gives way to the whole list.
    if (known === "runs" && id && !MathARCS.listed(id)) { state.filter = "all"; state.search = ""; }
    if (known === "runs" && id) preference("matharcs.run", id);
    if (known === "pool") {
      // Opening the page reads each login once: until it has asked, they are being read, not unread.
      const asked = state.poolVersion, pool = state.poolView;
      pool.entering = true;
      api("/api/agents").then((data) => {
        if (state.poolVersion === asked) MathARCS.applyPool(data);  // else a later change already answered
        MathARCS.poolTick(true);
      }).catch(() => {}).finally(() => { pool.entering = false; render(); });
    }
    signature = "";
    render();
    if (moved && document.activeElement === document.body) focusHeading();
    refresh();
  }

  document.getElementById("language").addEventListener("click", () => { state.lang = state.lang === "zh" ? "en" : "zh"; preference("matharcs.lang", state.lang); render(); });
  document.getElementById("theme").addEventListener("click", () => { state.theme = state.theme === "dark" ? "light" : "dark"; preference("matharcs.theme", state.theme); render(); });
  window.addEventListener("hashchange", () => route(true));
  // A section partly outside the narrow nav strip scrolls fully into it when it takes focus.
  document.getElementById("nav").addEventListener("focusin", (event) => event.target.scrollIntoView({ block: "nearest", inline: "nearest" }));
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
  // Leaving a field lets a deferred background update through. Moving between buttons (Tab) does
  // not, so keyboard focus is not lost to a rebuild.
  document.addEventListener("focusout", (event) => {
    if (typing(event.target)) setTimeout(() => { if (!typing(document.activeElement)) { signature = ""; refresh(); } }, 150);
  });
  setInterval(() => { if (!document.hidden) refresh(); }, 2500);
  void labels;
  route();
})();
