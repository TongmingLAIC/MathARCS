"use strict";
/* The agent pool: who can be seated, how each one signs in, and adding or editing entries. */

(() => {
  const { state, L, h, api, toast, field, labels } = MathARCS;
  const view = state.poolView = { accounts: {}, loading: {}, tests: {}, form: null, error: "", catalog: {}, providers: [] };
  const usesLogin = (agent) => agent.kind === "codex";

  /** One minimal real request: the only way to learn what the provider will actually accept. */
  async function test(agent) {
    view.tests[agent.id] = { loading: true }; MathARCS.render();
    try { view.tests[agent.id] = { result: await api(`/api/agents/${agent.id}/test`, {}) }; }
    catch (error) { view.tests[agent.id] = { result: { ok: false, error: error.message } }; }
    MathARCS.render();
  }
  function testBlock(agent) {
    const tested = view.tests[agent.id] || {}, result = tested.result;
    const button = h("button.btn.sm.ghost", { type: "button", disabled: Boolean(tested.loading), onclick: () => test(agent) }, tested.loading ? L("正在测试…", "Testing…") : L("测试连接", "Test connection"));
    button.dataset.action = "test";
    const answer = result ? h(`span.chip.${result.ok ? "ok" : "bad"}`, result.ok ? L(`可用 · ${result.seconds} 秒`, `Working · ${result.seconds}s`) : L("服务商未接受", "Not accepted by the provider")) : null;
    if (answer) answer.dataset.result = result.ok ? "ok" : "refused";
    return [h("div.row", button, answer || h("span.hint", L("按这个智能体的实际线路发一次最小请求，消耗少量额度。", "Sends one minimal request through this agent's own route; spends a few tokens."))),
      result && !result.ok ? h("div.notice.bad", result.error) : null];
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
    const who = status.account ? [status.account.email, status.account.plan_type].filter(Boolean).join(" · ") : "";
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
      rows.push(h("div.row", h("span.dot.ok"), h("span", L("已登录", "Signed in") + (who ? ` · ${who}` : ""))));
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
  function card(agent) {
    const env = agent.api_key_env;
    return h("div.card.agent-card",
      h("div.stack-sm", h("div.who", h("span.name", agent.label || agent.id), agent.label ? h("code.hint", agent.id) : null),
        h("div.row", h("span.chip.accent", labels.kind(agent.kind)), h("span.chip", labels.source(agent.source)))),
      h("dl.kv",
        h("dt", L("模型", "Model")), h("dd", agent.model || L("服务默认", "provider default")),
        h("dt", L("推理强度", "Effort")), h("dd", agent.reasoning_effort || "—"),
        agent.base_url && agent.kind === "responses" ? [h("dt", L("接口地址", "Endpoint")), h("dd", agent.base_url)] : null,
        usesLogin(agent) ? [h("dt", L("登录空间", "Login namespace")), h("dd", agent.account === "default" ? L("工作区默认登录", "workspace default login") : agent.account)] : null,
        env ? [h("dt", L("密钥变量", "Key variable")), h("dd", h("code", env), " ",
          h(`span.chip.${agent.api_key_configured ? "ok" : "warn"}`, agent.api_key_configured ? L("已设置", "set") : L("服务进程中未设置", "not set in the server environment")))] : null),
      usesLogin(agent) ? loginBlock(agent) : h("p.hint", L("API 密钥只从启动 matharcs serve 的环境变量读取，这里从不保存或显示密钥。", "API keys are read only from the environment that launched matharcs serve; they are never stored or shown here.")),
      testBlock(agent),
      agent.editable ? h("div.row",
        h("button.btn.sm", { type: "button", onclick: () => openForm(agent) }, L("编辑", "Edit")),
        h("button.btn.sm.danger", { type: "button", onclick: () => remove(agent) }, L("移除", "Remove")))
        : h("p.hint", agent.source === "builtin"
          ? L("默认智能体由 config.yaml 的 backend 段定义。", "The default agent is defined by the backend section of config.yaml.")
          : L("在 config.yaml 中定义，此处只读。", "Defined in config.yaml; read-only here.")));
  }

  // ---------- Add / edit ----------
  const editable = () => state.pool.filter((agent) => agent.editable).map((agent) => ({ id: agent.id, label: agent.label, backend: agent.backend }));
  function openForm(agent) {
    const backend = agent?.backend || {};
    view.form = {
      original: agent?.id || null, id: agent?.id || "", label: agent?.label || "", kind: agent?.kind || "codex",
      model: backend.model || "", effort: backend.reasoning_effort || "",
      env: agent?.kind === "responses" ? backend.chat?.api_key_env || "" : backend.codex_api_key_env || "",
      url: backend.chat?.base_url || "", provider: backend.provider && !["codex", "chat"].includes(backend.provider) ? backend.provider : "",
      share: agent && backend.codex_identity && backend.codex_identity !== agent.id ? backend.codex_identity : "",
    };
    view.error = ""; loadCatalog(view.form); MathARCS.render();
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
  async function save() {
    const form = view.form, id = form.id.trim();
    if (!/^[a-z][a-z0-9_-]{0,63}$/.test(id)) { view.error = L("ID 需以小写字母开头，只含小写字母、数字、- 和 _。", "The ID starts with a lowercase letter and uses only lowercase letters, digits, - and _."); MathARCS.render(); return; }
    const agents = editable().filter((agent) => agent.id !== form.original);
    if (agents.some((agent) => agent.id === id)) { view.error = L("这个 ID 已存在。", "This ID already exists."); MathARCS.render(); return; }
    const previous = state.pool.find((agent) => agent.id === form.original)?.backend;
    agents.push({ id, label: form.label.trim() || null, backend: backendOf(form, previous) });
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
    try { state.pool = (await api("/api/agents", { agents: editable().filter((item) => item.id !== agent.id) })).agents; }
    catch (error) { toast(error.message); }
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
    const provider = form.kind === "responses" ? form.provider || "chat" : "codex";
    const models = view.catalog[provider] || [];
    const efforts = [...new Set(models.flatMap((model) => model.reasoning_efforts || []))];
    const logins = [...new Set([...state.pool.filter((agent) => agent.kind === "codex" && agent.id !== form.original).map((agent) => agent.account), form.share].filter(Boolean))];
    const shared = (name) => (name === "default" ? L("共用工作区默认登录", "Share the workspace default login") : L(`共用 ${name} 的登录`, `Share the login of ${name}`));
    return h("div.card.card-pad.stack",
      h("h2", form.original ? L(`编辑 ${form.original}`, `Edit ${form.original}`) : L("添加智能体", "Add an agent")),
      h("div.grid-3",
        field("ID", input("id", { placeholder: "codex-b", disabled: Boolean(form.original), maxLength: 64 })),
        field(L("显示名称", "Display name"), input("label", { maxLength: 100 }), true),
        field(L("类型", "Type"), choose("kind", [["codex", labels.kind("codex")], ["codex-api", labels.kind("codex-api")], ["responses", labels.kind("responses")]], () => loadCatalog(form)))),
      h("div.grid-3",
        field(L("模型", "Model"), [input("model", { list: "pool-models", placeholder: state.defaults?.model_defaults?.model || "" }),
          h("datalist", { id: "pool-models" }, models.map((model) => h("option", { value: model.id }, model.label || model.id)))], true),
        field(L("推理强度", "Reasoning effort"), [input("effort", { list: "pool-efforts", placeholder: state.defaults?.model_defaults?.reasoning_effort || "" }),
          h("datalist", { id: "pool-efforts" }, efforts.map((effort) => h("option", { value: effort })))], true),
        form.kind === "codex" ? field(L("登录", "Sign-in"), choose("share", [["", L("独立登录（稍后在卡片上登录）", "Its own login (sign in on its card)")], ...logins.map((name) => [name, shared(name)])]))
          : field(L("密钥所在的环境变量名", "Environment variable holding the key"), input("env", { placeholder: "OPENAI_API_KEY", maxLength: 128 }), true)),
      form.kind === "responses" ? h("div.grid-2",
        field(L("接口地址", "Endpoint"), input("url", { placeholder: "https://api.openai.com/v1", disabled: Boolean(form.provider) }), true),
        view.providers.length ? field(L("config.yaml 中的服务商", "Provider from config.yaml"), choose("provider", [["", L("不使用", "none")], ...view.providers.map((item) => [item.id, item.label])], () => loadCatalog(form)), true) : null) : null,
      h("p.hint", form.kind === "codex"
        ? L("Codex 智能体拥有本地工作区和原生工具，可担任任何席位。要让同一账号并行工作，在团队里把它选多次即可，无需重复添加。", "A Codex agent has a local workspace and native tools and can take any seat. To run one account in parallel, seat it several times in a team; you do not need to add it twice.")
        : form.kind === "codex-api" ? L("同样是 Codex 智能体，但按 API 密钥计费。只填写变量名，不要填写密钥本身。", "The same Codex agent, billed to an API key. Enter the variable NAME, never the key itself.")
          : L("Responses API 智能体使用托管工具，没有本地工作区：可做求解席位、主管和助手，不能做形式化席位。", "A Responses API agent uses hosted tools and has no local workspace: it can solve, supervise and assist, but cannot take a Formalize seat.")),
      view.error ? h("div.notice.bad", view.error) : null,
      h("div.row", h("button.btn.primary", { type: "button", onclick: save }, L("保存", "Save")),
        h("button.btn", { type: "button", onclick: () => { view.form = null; MathARCS.render(); } }, L("取消", "Cancel"))));
  }

  MathARCS.views.pool = function pool() {
    return [
      h("div.page-head", h("div", h("h1", L("智能体池", "Agent pool")),
        h("p", L("所有可用的智能体都在这里。求解和形式化从池中选择任意数量的席位，找题和成文各选一个。任务创建时会固定所选智能体，之后修改池不会影响已有任务。",
          "Every available agent lives here. Solve and Formalize seat any number of them; Find and Organize use one. A task pins its agents when it is created, so later pool edits never affect it."))),
        view.form ? null : h("button.btn.primary", { type: "button", onclick: () => openForm(null) }, L("＋ 添加智能体", "＋ Add an agent"))),
      view.form ? formCard() : null,
      h("div.pool-grid", state.pool.map(card)),
      h("p.hint", L("每个工作区的登录都与本机的 Codex CLI / IDE 登录相互独立，凭据保存在 .matharcs/ 下的私有目录。", "Each workspace login is separate from your normal Codex CLI / IDE login; credentials stay in private directories under .matharcs/.")),
    ];
  };
})();
