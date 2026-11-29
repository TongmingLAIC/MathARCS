"use strict";
/* The agent pool: who can be seated, how each one signs in, and adding or editing entries. */

(() => {
  const { state, L, h, api, toast, field, labels } = MathARCS;
  const view = state.poolView = { accounts: {}, loading: {}, tests: {}, form: null, error: "", catalog: {}, providers: [], open: null };
  const usesLogin = (agent) => agent.kind === "codex";

  // The page groups agents by kind: it decides an agent's tools, the seats it can take and its billing.
  const KINDS = ["codex", "codex-api", "responses"];
  const about = (kind) => ({
    codex: () => L("官方 Codex 智能体：本地工作区、命令行、文件、联网搜索，可担任任何席位；使用 ChatGPT 订阅的额度。", "The official Codex agent: local workspace, shell, files, web search; takes any seat. Uses your ChatGPT plan."),
    "codex-api": () => L("同样的 Codex 智能体，按 API 密钥计费。", "The same Codex agent, billed to an API key."),
    responses: () => L("使用托管工具，没有本地工作区：可担任求解席位、主管和助手，不能担任形式化席位。", "Hosted tools and no local workspace: a Solve seat, supervisor or assistant, but not a Formalize seat."),
  })[kind]?.() || "";
  // Offered even when the live model catalog cannot be read; any other value can still be typed.
  const COMMON_MODELS = ["gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-6-astra", "gpt-6-sol",
    "gpt-6-luna", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.5"];
  // The settings of the default agent that this page may change (providers/pool.py).
  const DEFAULT_FIELDS = ["mode", "provider", "model", "reasoning_effort", "codex_auth", "codex_api_key_env"];
  const COMMON_EFFORTS = ["low", "medium", "high", "xhigh", "max", "ultra"];
  const PLAIN = /^[a-z][a-z0-9_-]{0,63}$/;

  /** Any name is accepted. One that is not a plain ID keeps its text as the display name and
   * gets a derived ID, which commands, configuration and folder names use. */
  function resolveId(name, original) {
    if (PLAIN.test(name)) return name;
    const taken = new Set(state.pool.map((agent) => agent.id).filter((id) => id !== original));
    let base = name.normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase()
      .replace(/[^a-z0-9_-]+/g, "-").replace(/-{2,}/g, "-").replace(/^[-_]+|[-_]+$/g, "");
    if (!/^[a-z]/.test(base)) base = base ? `agent-${base}` : "agent";
    base = base.slice(0, 56).replace(/[-_]+$/, "");
    let id = base;
    for (let number = 2; taken.has(id); number += 1) id = `${base}-${number}`;
    return id;
  }
  const KEY_NOTE = () => L("密钥只从启动 matharcs serve 的环境变量读取，页面从不保存或显示密钥。", "Keys are read only from the environment that launched matharcs serve; this page never stores or shows them.");
  const TEST_NOTE = () => L("测试连接会按该智能体自己的线路发一次最小请求，消耗少量额度。", "Test connection sends one minimal request through that agent's own route and spends a few tokens.");

  /** One minimal real request: the only way to learn what the provider will actually accept. */
  async function test(agent) {
    view.tests[agent.id] = { loading: true }; MathARCS.render();
    try { view.tests[agent.id] = { result: await api(`/api/agents/${agent.id}/test`, {}) }; }
    catch (error) { view.tests[agent.id] = { result: { ok: false, error: error.message } }; }
    MathARCS.render();
  }
  function testParts(agent) {
    const tested = view.tests[agent.id] || {}, result = tested.result;
    const button = h("button.btn.sm.ghost", { type: "button", title: TEST_NOTE(), disabled: Boolean(tested.loading), onclick: () => test(agent) }, tested.loading ? L("正在测试…", "Testing…") : L("测试连接", "Test connection"));
    button.dataset.action = "test";
    const answer = result ? h(`span.chip.${result.ok ? "ok" : "bad"}`, result.ok ? L(`可用 · ${result.seconds} 秒`, `Working · ${result.seconds}s`) : L("服务商未接受", "Not accepted by the provider")) : null;
    if (answer) answer.dataset.result = result.ok ? "ok" : "refused";
    return { button, answer, refusal: result && !result.ok ? h("div.notice.bad", result.error) : null };
  }

  async function account(agent, action, body) {
    view.loading[agent.id] = true; MathARCS.render();
    try {
      view.accounts[agent.id] = await api(`/api/agents/${agent.id}/account${action ? "/" + action : ""}`, action ? body || {} : undefined);
    } catch (error) { view.accounts[agent.id] = { available: false, error: error.message }; }
    finally { view.loading[agent.id] = false; MathARCS.render(); }
  }
  /** Fetch each login once per visit; keep polling only while a device code is pending. */
  MathARCS.poolTick = function poolTick(entering) {
    for (const agent of state.pool.filter(usesLogin)) {
      const known = view.accounts[agent.id];
      if (view.loading[agent.id]) continue;
      if ((entering && (!known || known.error_code === "ACCOUNT_TIMEOUT")) || known?.login?.status === "pending") account(agent);
    }
  };

  function loginBlock(agent) {
    const status = view.accounts[agent.id], busy = view.loading[agent.id];
    if (!status) return h("div.hint", busy ? L("正在读取登录状态…", "Checking sign-in…") : "");
    const confirm = { confirm_account_change: true };
    // The check itself timed out: the login is unknown, not gone.
    const unknown = status.error_code === "ACCOUNT_TIMEOUT";
    const rows = [];
    if (status.login?.status === "pending") {
      rows.push(h("div.device-code",
        h("div", h("div.hint", L("在官方页面输入一次性验证码：", "Enter this one-time code on the official page:")), h("code", status.login.user_code)),
        h("a.btn.primary.sm", { href: status.login.url, target: "_blank", rel: "noopener noreferrer" }, L("打开 OpenAI 登录页 ↗", "Continue at OpenAI ↗")),
        h("button.btn.sm", { type: "button", onclick: () => navigator.clipboard?.writeText(status.login.user_code).then(() => toast(L("已复制。", "Copied."))) }, L("复制", "Copy")),
        h("button.btn.ghost.sm", { type: "button", onclick: () => account(agent, "cancel") }, L("取消", "Cancel"))));
    } else if (status.authenticated) {
      rows.push(h("div.row", h("span.dot.ok"), h("span", L("已登录", "Signed in"))));
      rows.push(h("div.row",
        h("button.btn.sm", { type: "button", disabled: busy, onclick: () => account(agent, "switch", confirm) }, L("切换账号", "Switch account")),
        h("button.btn.sm.danger", { type: "button", disabled: busy, onclick: () => account(agent, "logout", confirm) }, L("退出登录", "Sign out")),
        h("button.btn.ghost.sm", { type: "button", disabled: busy, onclick: () => account(agent) }, L("刷新", "Refresh"))));
    } else {
      rows.push(h("div.row", h(`span.dot.${status.available || unknown ? "warn" : "bad"}`),
        h("span", status.available ? L("尚未登录", "Not signed in") : unknown ? L("登录状态暂时无法确认", "Sign-in status not confirmed yet") : L("Codex 不可用", "Codex unavailable"))));
      rows.push(h("div.row",
        h("button.btn.primary.sm", { type: "button", disabled: busy || !status.available, onclick: () => account(agent, "login") }, L("用 ChatGPT 登录", "Sign in with ChatGPT")),
        h("button.btn.ghost.sm", { type: "button", disabled: busy, onclick: () => account(agent) }, L("刷新", "Refresh"))));
    }
    if (status.error) rows.push(h("div.notice.warn", unknown
      ? L("查询登录状态超时。机器繁忙（例如这个账号正在跑任务）或网络、代理较慢时会出现，并不表示已退出登录。稍后点“刷新”重试；若一直如此，请检查启动 matharcs serve 的终端里的网络/代理设置。", status.error)
      : status.error));
    return rows;
  }
  /** The full address; a long one wraps before its "@" rather than mid-word. */
  function address(email) {
    const at = email.lastIndexOf("@");
    return h("span.email", email.slice(0, at), h("wbr"), email.slice(at));
  }
  function card(agent) {
    const env = agent.api_key_env;
    const status = usesLogin(agent) ? view.accounts[agent.id] : null;
    const signedIn = status?.authenticated ? status.account : null;
    const tested = testParts(agent);
    return h("div.card.agent-card",
      h("div.agent-head", h("div.who", h("span.name", agent.label || agent.id), agent.label ? h("code.hint", agent.id) : null),
        h("span.chip", labels.source(agent.source === "builtin" ? "workspace" : agent.source))),
      h("dl.kv",
        h("dt", L("模型", "Model")), h("dd", agent.model || L("服务默认", "provider default")),
        h("dt", L("推理强度", "Effort")), h("dd", agent.reasoning_effort || "—"),
        agent.base_url && agent.kind === "responses" ? [h("dt", L("接口地址", "Endpoint")), h("dd", agent.base_url)] : null,
        usesLogin(agent) ? [h("dt", L("登录空间", "Login namespace")), h("dd", agent.account)] : null,
        signedIn?.email ? [h("dt", L("账号", "Account")), h("dd", address(signedIn.email),
          signedIn.plan_type ? [" ", h("span.chip", signedIn.plan_type)] : null)] : null,
        env ? [h("dt", L("密钥变量", "Key variable")), h("dd", h("code", env), " ",
          h(`span.chip.${agent.api_key_configured ? "ok" : "warn"}`, agent.api_key_configured ? L("已设置", "set") : L("服务进程中未设置", "not set for the server")))] : null),
      usesLogin(agent) ? loginBlock(agent) : null,
      h("div.agent-actions", tested.button, tested.answer,
        agent.editable || agent.source === "builtin" ? h("div.row.end",
          h("button.btn.sm", { type: "button", onclick: () => openForm(agent) }, L("编辑", "Edit")),
          h("button.btn.sm.danger", { type: "button", onclick: () => remove(agent) }, L("移除", "Remove"))) : null),
      tested.refusal,
      agent.editable || agent.source === "builtin" ? null : h("p.hint", L("在 config.yaml 中定义，此处只读。", "Defined in config.yaml; read-only here.")));
  }

  // ---------- Add / edit ----------
  const editable = () => state.pool.filter((agent) => agent.editable).map((agent) => ({ id: agent.id, label: agent.label, backend: agent.backend }));
  function openForm(agent) {
    const backend = agent?.backend || agent?.settings || {};
    view.form = {
      original: agent?.id || null, id: agent?.id || "", label: agent?.label || "", kind: agent?.kind || "codex",
      builtin: agent?.source === "builtin",
      model: backend.model || "", effort: backend.reasoning_effort || "",
      env: agent?.kind === "responses" ? backend.chat?.api_key_env || "" : backend.codex_api_key_env || "",
      url: backend.chat?.base_url || "", provider: backend.provider && !["codex", "chat"].includes(backend.provider) ? backend.provider : "",
      share: agent && backend.codex_identity && backend.codex_identity !== agent.id ? backend.codex_identity : "",
    };
    view.error = ""; view.open = null; loadCatalog(view.form); MathARCS.render();
  }
  async function loadCatalog(form) {
    const provider = form.kind === "responses" ? form.provider || "chat" : "codex";
    if (view.catalog[provider]) return;
    try { view.catalog[provider] = (await api(`/api/models?provider=${encodeURIComponent(provider)}`)).models || []; MathARCS.render(); }
    catch { view.catalog[provider] = []; }
  }
  function backendOf(form, previous) {
    const sameKind = previous && (previous.mode === "chat") === (form.kind === "responses");
    const backend = sameKind ? structuredClone(previous) : {};
    delete backend.provider;
    backend.mode = form.kind === "responses" ? "chat" : "codex";
    backend.model = form.model.trim() || null;
    backend.reasoning_effort = form.effort.trim() || null;
    if (form.kind === "responses") {
      delete backend.codex_identity;
      if (form.provider) { delete backend.mode; delete backend.chat; backend.provider = form.provider; }
      else backend.chat = { ...(backend.chat || {}), ...(form.env.trim() ? { api_key_env: form.env.trim() } : {}), ...(form.url.trim() ? { base_url: form.url.trim() } : {}) };
    } else {
      backend.codex_auth = form.kind === "codex-api" ? "api_key" : "chatgpt";
      if (form.kind === "codex-api" && form.env.trim()) backend.codex_api_key_env = form.env.trim();
      backend.codex_identity = form.share || null;
    }
    return backend;
  }
  /** The default agent's edits: only the settings the page may change, over config.yaml. */
  async function saveDefault(form) {
    const routed = backendOf(form, state.pool.find((agent) => agent.id === form.original)?.settings);
    const backend = Object.fromEntries(DEFAULT_FIELDS.map((key) => [key, routed[key] ?? null]).filter(([key, value]) => value !== null || key !== "mode"));
    if (routed.chat) backend.chat = { api_key_env: routed.chat.api_key_env, base_url: routed.chat.base_url };
    const result = await api("/api/agents/default", { edits: { label: form.label.trim() || null, backend } });
    state.pool = result.agents;
  }
  /** config.yaml's agent: back to config.yaml's settings, and into the pool if it was removed. */
  async function restore() {
    try {
      const result = await api("/api/agents/default", { edits: null });
      state.pool = result.agents; view.defaultRemoved = result.default_removed; view.form = null;
      toast(L("已恢复为 config.yaml 的设置。", "Back to config.yaml's settings."));
    } catch (error) { toast(error.message); }
    MathARCS.render();
  }
  async function save() {
    const form = view.form, name = form.id.trim();
    if (form.builtin) {
      try {
        await saveDefault(form);
        view.form = null; view.error = "";
        toast(L("默认智能体已保存。已有任务仍使用它们各自固定的设置。", "Default agent saved. Existing tasks keep their own pinned settings."));
        MathARCS.poolTick(true);
      } catch (error) { view.error = error.message; }
      MathARCS.render();
      return;
    }
    if (!name) { view.error = L("请填写名称。", "Enter a name."); MathARCS.render(); return; }
    const id = form.original || resolveId(name, form.original);
    if (!form.original && state.pool.some((agent) => agent.id === id)) { view.error = L("这个 ID 已存在。", "This ID already exists."); MathARCS.render(); return; }
    const agents = editable().filter((agent) => agent.id !== form.original);
    const previous = state.pool.find((agent) => agent.id === form.original)?.backend;
    agents.push({ id, label: form.label.trim() || (id !== name ? name : null), backend: backendOf(form, previous) });
    try {
      const result = await api("/api/agents", { agents });
      state.pool = result.agents; view.form = null; view.error = "";
      toast(L("智能体池已保存。已有任务仍使用它们各自固定的智能体。", "Pool saved. Existing tasks keep the agents they were pinned to."));
      MathARCS.poolTick(true);
    } catch (error) { view.error = error.message; }
    MathARCS.render();
  }
  async function remove(agent) {
    if (!confirm(L(`从池中移除 ${agent.id}？已保存的任务不受影响，登录目录不会被删除。`, `Remove ${agent.id} from the pool? Saved tasks are unaffected and its login directory is not deleted.`))) return;
    try {
      // config.yaml's agent is only taken out of the pool; config.yaml itself is not rewritten.
      const result = agent.source === "builtin" ? await api("/api/agents/default", { edits: { removed: true } })
        : await api("/api/agents", { agents: editable().filter((item) => item.id !== agent.id) });
      state.pool = result.agents; view.defaultRemoved = result.default_removed;
    } catch (error) { toast(error.message); }
    MathARCS.render();
  }
  function formCard() {
    const form = view.form;
    const input = (key, attrs = {}) => {
      const node = h("input", { type: "text", value: form[key], ...attrs, oninput: () => { form[key] = node.value; } });
      node.dataset.field = `pool-${key}`;
      return node;
    };
    const choose = (key, options, after) => {
      const node = h("select", { onchange: () => { form[key] = node.value; after?.(); MathARCS.render(); } }, options.map(([value, label]) => h("option", { value }, label)));
      node.value = form[key];
      return node;
    };
    /** A text field with a ▾ list of choices: pick one, or type any value. */
    const combo = (key, choices, attrs) => {
      const open = view.open === key;
      const toggle = h("button.combo-toggle", { type: "button", "aria-haspopup": "listbox", "aria-expanded": String(open), "aria-label": L("展开候选", "Show choices"),
        onclick: (event) => { event.preventDefault(); view.open = open ? null : key; MathARCS.render(); } }, "▾");
      toggle.dataset.combo = key;
      return h("div.combo", h("div.combo-field", input(key, attrs), toggle),
        open ? h("div.combo-list", { role: "listbox" }, choices.map((choice) => h(`button.combo-option${(form[key] || "") === choice.value ? ".active" : ""}`, {
          type: "button", role: "option", onclick: (event) => { event.preventDefault(); form[key] = choice.value; view.open = null; MathARCS.render(); },
        }, h("span", choice.label || choice.value), choice.note ? h("span.hint", choice.note) : null))) : null);
    };
    const provider = form.kind === "responses" ? form.provider || "chat" : "codex";
    const models = view.catalog[provider] || [];
    const modelChoices = new Map();
    const offered = new Set(models.map((model) => model.id));
    const unlisted = form.kind === "codex" && models.length ? L("ChatGPT 登录的 Codex 不提供", "not offered to Codex with ChatGPT sign-in") : "";
    const mark = (value, note) => [note, unlisted && !offered.has(value) ? unlisted : ""].filter(Boolean).join(" · ");
    models.forEach((model) => modelChoices.set(model.id, model.label && model.label !== model.id ? model.label : ""));
    state.pool.forEach((agent) => { if (agent.model && !modelChoices.has(agent.model)) modelChoices.set(agent.model, mark(agent.model, L("池中在用", "used in this pool"))); });
    COMMON_MODELS.forEach((model) => { if (!modelChoices.has(model)) modelChoices.set(model, mark(model, "")); });
    // Left empty, the provider picks the model and the model its own effort.
    const chosen = models.find((model) => model.id === form.model.trim());
    const efforts = chosen?.reasoning_efforts?.length ? chosen.reasoning_efforts : COMMON_EFFORTS;
    const byDefault = (value) => ({ value: "", label: L("使用默认", "Use the default"), note: value || "" });
    const idInput = input("id", { placeholder: L("例如 codex-b，或任意名字", "e.g. codex-b, or any name"), disabled: Boolean(form.original), maxLength: 100 });
    const idHint = h("div.hint");
    const preview = () => {
      const name = form.id.trim(), id = name && !form.original ? resolveId(name, form.original) : "";
      idHint.textContent = id && id !== name ? L(`将保存为 ID “${id}”（命令行与配置用它），名字作为显示名称。`, `Saved as ID “${id}” (for commands and configuration); the name becomes the display name.`) : "";
    };
    idInput.addEventListener("input", preview);
    preview();
    const logins = [...new Set([...state.pool.filter((agent) => agent.kind === "codex" && agent.id !== form.original).map((agent) => agent.account), form.share].filter(Boolean))];
    const shared = (name) => L(`共用 ${name} 的登录`, `Share the login of ${name}`);
    return h("div.card.card-pad.stack",
      h("h2", form.original ? L(`编辑 ${form.original}`, `Edit ${form.original}`) : L("添加智能体", "Add an agent")),
      h("div.grid-3",
        field(L("名称 / ID", "Name / ID"), [idInput, idHint]),
        field(L("显示名称", "Display name"), input("label", { maxLength: 100 }), true),
        field(L("类型", "Type"), choose("kind", [["codex", labels.kind("codex")], ["codex-api", labels.kind("codex-api")], ["responses", labels.kind("responses")]], () => loadCatalog(form)))),
      h("div.grid-3",
        field(L("模型", "Model"), combo("model", [byDefault(L("由服务商决定", "the provider's choice")), ...[...modelChoices].map(([value, note]) => ({ value, note }))],
          { placeholder: L("服务默认", "provider default"), maxLength: 200 }), true),
        field(L("推理强度", "Reasoning effort"), combo("effort", [byDefault(chosen?.default_reasoning_effort || L("随模型", "the model's")),
          ...efforts.map((value) => ({ value, note: value === chosen?.default_reasoning_effort ? L("模型默认", "model default") : "" }))],
        { placeholder: L("模型默认", "model default"), maxLength: 50 }), true),
        form.kind === "codex" && form.builtin ? field(L("登录", "Sign-in"), h("div.hint", L("它自己的登录（登录空间 default）", "Its own login (namespace default)")))
          : form.kind === "codex" ? field(L("登录", "Sign-in"), choose("share", [["", L("独立登录（稍后在卡片上登录）", "Its own login (sign in on its card)")], ...logins.map((name) => [name, shared(name)])]))
          : field(L("密钥所在的环境变量名", "Environment variable holding the key"), input("env", { placeholder: "OPENAI_API_KEY", maxLength: 128 }), true)),
      form.kind === "responses" ? h("div.grid-2",
        field(L("接口地址", "Endpoint"), input("url", { placeholder: "https://api.openai.com/v1", disabled: Boolean(form.provider) }), true),
        view.providers.length ? field(L("config.yaml 中的服务商", "Provider from config.yaml"), choose("provider", [["", L("不使用", "none")], ...view.providers.map((item) => [item.id, item.label])], () => loadCatalog(form)), true) : null) : null,
      h("p.hint", [about(form.kind), form.kind === "codex"
        ? L("要让同一账号并行工作，在团队里把它选多次即可，无需重复添加。", "To run one account in parallel, seat it several times in a team; you do not need to add it twice.")
        : L("只填写变量名，不要填写密钥本身。", "Enter the variable NAME, never the key itself.")].join(L("", " "))),
      view.error ? h("div.notice.bad", view.error) : null,
      h("div.row", h("button.btn.primary", { type: "button", onclick: save }, L("保存", "Save")),
        h("button.btn", { type: "button", onclick: () => { view.form = null; MathARCS.render(); } }, L("取消", "Cancel")),
        form.builtin && state.pool.find((agent) => agent.id === form.original)?.customized
          ? h("button.btn.ghost.end-button", { type: "button", onclick: restore }, L("恢复为 config.yaml 的设置", "Back to config.yaml's settings")) : null));
  }

  /** One section per kind present, in a fixed order; cards keep their pool order inside it. */
  function groups() {
    return [...new Set([...KINDS, ...state.pool.map((agent) => agent.kind)])].map((kind) => {
      const agents = state.pool.filter((agent) => agent.kind === kind);
      const note = [about(kind), agents.some((agent) => agent.api_key_env) ? KEY_NOTE() : ""].filter(Boolean).join(L("", " "));
      return agents.length ? h("section.pool-group", { dataset: { kind } },
        h("div.pool-group-head", h("h2", labels.kind(kind)), h("span.chip", String(agents.length))),
        note ? h("p.hint", note) : null,
        h("div.pool-grid", agents.map(card))) : null;
    });
  }

  document.addEventListener("click", (event) => {
    if (view.open && !event.target.closest?.(".combo")) { view.open = null; MathARCS.render(); }
  });
  document.addEventListener("keydown", (event) => { if (event.key === "Escape" && view.open) { view.open = null; MathARCS.render(); } });

  MathARCS.views.pool = function pool() {
    return [
      h("div.page-head", h("div", h("h1", L("智能体池", "Agent pool")),
        h("p", L("所有可用的智能体都在这里。求解和形式化从池中选择任意数量的席位，找题和成文各选一个。任务创建时会固定所选智能体，之后修改池不会影响已有任务。",
          "Every available agent lives here. Solve and Formalize seat any number of them; Find and Organize use one. A task pins its agents when it is created, so later pool edits never affect it."))),
        view.form ? null : h("button.btn.primary", { type: "button", onclick: () => openForm(null) }, L("＋ 添加智能体", "＋ Add an agent"))),
      view.form ? formCard() : null,
      ...groups(),
      view.defaultRemoved ? h("div.row", h("span.hint", L("config.yaml 的 backend 段定义的智能体 default 已从池中移除。", "The agent defined by config.yaml's backend section, default, was removed from the pool.")),
        h("button.btn.ghost.sm", { type: "button", onclick: restore }, L("放回池中", "Put it back"))) : null,
      h("div.stack-sm", h("p.hint", TEST_NOTE()),
        h("p.hint", L("每个工作区的登录都与本机的 Codex CLI / IDE 登录相互独立，凭据保存在 .matharcs/ 下的私有目录。", "Each workspace login is separate from your normal Codex CLI / IDE login; credentials stay in private directories under .matharcs/."))),
    ];
  };
})();
