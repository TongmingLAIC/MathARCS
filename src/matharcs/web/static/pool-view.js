"use strict";
/* The agent pool: who can be seated, how each one signs in, and adding or editing entries. */

(() => {
  const { state, L, h, icon, api, toast, copy, field, labels, badge, pageHead, stat } = MathARCS;
  const view = state.poolView = { accounts: {}, loading: {}, tests: {}, form: null, error: "", catalog: {}, open: null,
    // Set from GET/POST /api/agents (applyPool).
    providers: [], template: null, originalLogin: false, legacy: null, loaded: false,
    // True from opening the page until its logins are asked for (app.js route): read, not unread.
    entering: false };
  const usesLogin = (agent) => agent.kind === "codex";

  // The page groups agents by kind: it decides an agent's tools, the seats it can take and its billing.
  const KINDS = ["codex", "codex-api", "responses"];
  const CODEX_KINDS = ["codex", "codex-api"];
  const about = (kind) => ({
    codex: () => L("官方 Codex 智能体：本地工作区、命令行、文件、联网搜索，可担任任何席位；使用 ChatGPT 订阅的额度。", "The official Codex agent: local workspace, shell, files, web search; takes any seat. Uses your ChatGPT plan."),
    "codex-api": () => L("同样的 Codex 智能体，按 API 密钥计费。", "The same Codex agent, billed to an API key."),
    responses: () => L("使用托管工具，没有本地工作区：可担任求解席位、主管和助手，不能担任形式化席位。", "Hosted tools and no local workspace: a Solve seat, supervisor or assistant, but not a Formalize seat."),
  })[kind]?.() || "";
  // Offered even when the live model catalog cannot be read; any other value can still be typed.
  const COMMON_MODELS = ["gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-6-astra", "gpt-6-sol",
    "gpt-6-luna", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.5"];
  const COMMON_EFFORTS = ["low", "medium", "high", "xhigh", "max", "ultra"];
  const PLAIN = /^[a-z][a-z0-9_-]{0,63}$/;
  // The login namespace earlier versions gave their built-in agent (.matharcs/codex-home). It is
  // never an agent's ID: an agent uses that login by choosing it as its Sign-in.
  const ORIGINAL = "default";
  const originalLogin = () => L("工作区原有的登录", "The workspace's original login");
  /** The other Codex agents signed in through this agent's login: one sign-in, sign-out or
   * account switch changes it for all of them. Where a login lives is the form's detail. */
  const sharers = (agent) => (usesLogin(agent) && agent.account ? state.pool.filter((other) =>
    other.id !== agent.id && usesLogin(other) && other.account === agent.account).map((other) => other.id) : []);
  /** The Sign-in choices include the original login when it exists or an agent already uses it. */
  const offersOriginal = (form) => view.originalLogin || form?.share === ORIGINAL
    || state.pool.some((agent) => usesLogin(agent) && agent.account === ORIGINAL);
  const reserved = () => L("“default” 是工作区原有登录的名称，不能用作智能体 ID，请换一个。", "“default” names the workspace's original login and cannot be an agent's ID; choose another.")
    + (offersOriginal(view.form) ? L("要使用那个登录，在“登录”中选择“工作区原有的登录”。", " To use that login, choose “The workspace's original login” under Sign-in.") : "");

  /** Any name is accepted. One that is not a plain ID keeps its text as the display name and
   * gets a derived ID, which commands, configuration and folder names use. */
  function resolveId(name, original) {
    if (PLAIN.test(name)) return name;
    const taken = new Set([ORIGINAL, ...state.pool.map((agent) => agent.id).filter((id) => id !== original)]);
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

  /** GET and POST /api/agents both answer with the whole pool and what the form starts from.
   * Each one counts, so a poll asked before it is not shown over it (app.js). */
  MathARCS.applyPool = function applyPool(data) {
    state.pool = data.agents;
    state.poolVersion += 1;
    state.poolRead = true;
    Object.assign(view, { providers: data.providers || [], template: data.template || null,
      originalLogin: Boolean(data.original_login), legacy: data.legacy_default || null, loaded: true });
    if (view.form) seed(view.form);
  };

  /** One minimal real request: the only way to learn what the provider will actually accept. */
  async function test(agent) {
    view.tests[agent.id] = { loading: true }; MathARCS.render();
    try { view.tests[agent.id] = { result: await api(`/api/agents/${agent.id}/test`, {}) }; }
    catch (error) { view.tests[agent.id] = { result: { ok: false, error: error.message } }; }
    MathARCS.render();
  }
  function testParts(agent) {
    const tested = view.tests[agent.id] || {}, result = tested.result;
    const button = h("button.btn.sm.ghost", { type: "button", title: TEST_NOTE(), disabled: Boolean(tested.loading), onclick: () => test(agent) }, icon("activity"), tested.loading ? L("正在测试…", "Testing…") : L("测试连接", "Test connection"));
    button.dataset.action = "test";
    // The provider's answer to one request, not evidence about any result: the neutral tone.
    const answer = result ? badge(result.ok ? L(`可用 · ${result.seconds} 秒`, `Working · ${result.seconds}s`) : L("服务商未接受", "Not accepted by the provider"), result.ok ? "on" : "bad") : null;
    if (answer) answer.dataset.result = result.ok ? "ok" : "refused";
    return { button, answer, refusal: result && !result.ok ? h("div.notice.bad", result.error) : null };
  }

  /** A login as its card shows it: who is signed in, or which code is pending. */
  const loginState = (status) => JSON.stringify([status?.authenticated ?? null, status?.account?.email || null, status?.login?.user_code || null]);
  async function account(agent, action, body, { cascade = true } = {}) {
    const known = view.accounts[agent.id], before = loginState(known);
    view.loading[agent.id] = true; MathARCS.render();
    try {
      view.accounts[agent.id] = await api(`/api/agents/${agent.id}/account${action ? "/" + action : ""}`, action ? body || {} : undefined);
      // The account behind this login changed: a usage reading was the one before.
      if (action && action !== "cancel") forgetUsage(agent);
    } catch (error) {
      // A refused action (a login a running task uses) changes nothing: keep what is known. A
      // refused status request (an agent the pool cannot resolve yet) says why on the card.
      view.accounts[agent.id] = action && known && !known.failed && !known.error_code
        ? { ...known, error: error.message } : { available: false, failed: true, error: error.message };
    } finally { view.loading[agent.id] = false; MathARCS.render(); }
    // The agents that share this login show it too: once it has changed, ask for theirs again.
    // A one-time message (a sign-in that failed or expired) was spent on this answer: keep it.
    const now = view.accounts[agent.id];
    if (cascade && (action || (known && loginState(now) !== before))) {
      const shared = sharers(agent);
      state.pool.filter((other) => shared.includes(other.id) && !view.loading[other.id]).forEach(async (other) => {
        await account(other, undefined, undefined, { cascade: false });
        const theirs = view.accounts[other.id];
        if (now?.error && theirs && !theirs.error && loginState(theirs) === loginState(now)) {
          view.accounts[other.id] = { ...theirs, error: now.error }; MathARCS.render();
        }
      });
    }
  }
  /** Fetch each login once per visit, and again after an error; poll only while a device code is
   * pending, through one of the agents that share it. */
  MathARCS.poolTick = function poolTick(entering) {
    const polled = new Set();
    for (const agent of state.pool.filter(usesLogin)) {
      const known = view.accounts[agent.id];
      if (view.loading[agent.id]) continue;
      if (entering && (!known || known.error)) account(agent);
      else if (known?.login?.status === "pending" && !polled.has(agent.account)) { polled.add(agent.account); account(agent); }
    }
  };

  function loginBlock(agent) {
    const status = view.accounts[agent.id], busy = view.loading[agent.id];
    // Entering the page reads each login once. One that came to the pool after that (from another
    // tab or the command line) is read when asked, like any refresh: nothing reads it on a poll.
    if (!status) {
      return h("div.login-row", busy || view.entering ? h("span.hint", L("正在读取登录状态…", "Checking sign-in…"))
        : [h("span.hint", L("尚未读取登录状态", "Sign-in status not read yet")),
          h("div.login-actions", h("button.btn.ghost.sm", { type: "button", onclick: () => account(agent) }, L("刷新", "Refresh")))]);
    }
    const confirm = { confirm_account_change: true };
    // The check itself timed out: the login is unknown, not gone.
    const unknown = status.error_code === "ACCOUNT_TIMEOUT";
    const rows = [];
    if (status.login?.status === "pending") {
      rows.push(h("div.device-code",
        h("div", h("div.hint", L("在官方页面输入一次性验证码：", "Enter this one-time code on the official page:")), h("code", status.login.user_code)),
        // Its name says it opens a new tab (a whole label: a hidden part would add a space before "（").
        h("a.btn.soft.sm", { href: status.login.url, target: "_blank", rel: "noopener noreferrer",
          "aria-label": L("打开 OpenAI 登录页（在新标签页打开）", "Continue at OpenAI (opens in a new tab)") }, L("打开 OpenAI 登录页", "Continue at OpenAI"), icon("external")),
        h("button.btn.sm", { type: "button", onclick: () => copy(status.login.user_code) }, icon("copy"), L("复制", "Copy")),
        h("button.btn.ghost.sm", { type: "button", onclick: () => account(agent, "cancel") }, L("取消", "Cancel"))));
    } else if (status.authenticated) {
      rows.push(h("div.login-row", h("span.login-state", h("span.dot.on"), h("span", L("已登录", "Signed in"))),
        h("div.login-actions",
          h("button.btn.sm", { type: "button", disabled: busy, onclick: () => account(agent, "switch", confirm) }, L("切换账号", "Switch account")),
          h("button.btn.sm.danger", { type: "button", disabled: busy, onclick: () => account(agent, "logout", confirm) }, L("退出登录", "Sign out")),
          h("button.btn.ghost.sm", { type: "button", disabled: busy, onclick: () => account(agent) }, L("刷新", "Refresh")))));
    } else {
      rows.push(h("div.login-row", h("span.login-state", h(`span.dot.${status.available || unknown ? "warn" : "bad"}`),
        h("span", status.available ? L("尚未登录", "Not signed in") : unknown ? L("登录状态暂时无法确认", "Sign-in status not confirmed yet")
          : status.failed ? L("无法读取登录状态", "Sign-in status unavailable") : L("Codex 不可用", "Codex unavailable"))),
        h("div.login-actions",
          h("button.btn.soft.sm", { type: "button", disabled: busy || !status.available, onclick: () => account(agent, "login") }, L("用 ChatGPT 登录", "Sign in with ChatGPT")),
          h("button.btn.ghost.sm", { type: "button", disabled: busy, onclick: () => account(agent) }, L("刷新", "Refresh")))));
    }
    if (status.error) rows.push(h("div.notice.warn", unknown
      ? L("查询登录状态超时。机器繁忙（例如这个账号正在跑任务）或网络、代理较慢时会出现，并不表示已退出登录。稍后点“刷新”重试；若一直如此，请检查启动 matharcs serve 的终端里的网络/代理设置。", status.error)
      : status.error));
    return rows;
  }
  // ---------- Usage ----------
  // OpenAI's record of each ChatGPT login's Codex usage. It is a request to OpenAI (though not
  // to a model, and it spends nothing), so it is read only when a person asks; the page keeps
  // the answer until it reloads. Agents that share a login share its usage: one read each.
  state.usage = {};
  const USAGE_ERRORS = {
    USAGE_TIMEOUT: () => L("读取额度超时：网络或代理较慢，或机器繁忙。稍后再试。", "Reading usage timed out: a slow network or proxy, or a busy machine. Try again later."),
    USAGE_UNSUPPORTED: () => L("这个 Codex CLI 版本不能报告额度，请更新官方 CLI。", "This Codex CLI cannot report usage; update the official CLI."),
    USAGE_FAILED: () => L("Codex 未能读取这个账号的额度，请稍后再试。", "Codex could not read this account's usage. Try again later."),
  };
  // Kept as a code and worded when shown, so it follows the page's language.
  const usageError = (entry) => USAGE_ERRORS[entry.code]?.() || entry.error || USAGE_ERRORS.USAGE_FAILED();
  /** Read the usage of these agents' logins, at most four at a time. */
  async function readUsage(agents) {
    const logins = new Map();
    for (const agent of agents.filter(usesLogin)) logins.set(agent.account || agent.id, [...(logins.get(agent.account || agent.id) || []), agent.id]);
    const queue = [...logins.values()];
    queue.flat().forEach((id) => { state.usage[id] = { ...state.usage[id], loading: true }; });
    MathARCS.render();
    const worker = async () => {
      for (let ids = queue.shift(); ids; ids = queue.shift()) {
        let answer;
        try {
          const result = await api(`/api/agents/${ids[0]}/usage`, {});
          answer = result.usage ? { reading: result.usage, email: result.account?.email || null }
            : result.authenticated === false ? { signedOut: true } : { failed: true, code: result.error_code || null, error: result.error || null };
        } catch (error) { answer = { failed: true, error: error.message }; }
        for (const id of ids) {
          const known = state.usage[id];
          if (!known?.loading) continue;  // forgotten meanwhile: the answer is about the account before
          // A failed read keeps the last good reading, with the reason it is not newer.
          state.usage[id] = answer.failed ? { reading: known.reading, email: known.email, code: answer.code, error: answer.error } : answer;
        }
        recheck(ids[0], answer);
        MathARCS.render();
      }
    };
    await Promise.all(Array.from({ length: Math.min(4, queue.length) }, worker));
  }
  /** The card's sign-in status is older than a read that found another account, or none: ask again. */
  function recheck(id, answer) {
    const agent = state.pool.find((item) => item.id === id), status = view.accounts[id];
    if (!agent || !status || answer.failed || view.loading[id]) return;
    const signedIn = status.account?.email;
    if (answer.signedOut ? status.authenticated : answer.email && signedIn && answer.email !== signedIn) account(agent);
  }
  MathARCS.readUsage = readUsage;
  /** A changed login no longer has the usage read for the account before it. */
  const forgetUsage = (agent) => state.pool.filter((other) => usesLogin(other) && other.account === agent.account)
    .forEach((other) => { delete state.usage[other.id]; });

  function windowName(minutes) {
    const named = { 300: L("5 小时", "5-hour"), 1440: L("每天", "Daily"), 10080: L("每周", "Weekly") };
    if (!minutes) return L("额度", "Limit");
    if (named[minutes]) return named[minutes];
    if (minutes % 1440 === 0) return L(`${minutes / 1440} 天`, `${minutes / 1440}-day`);
    return minutes % 60 === 0 ? L(`${minutes / 60} 小时`, `${minutes / 60}-hour`) : L(`${minutes} 分钟`, `${minutes}-minute`);
  }
  const leftOf = (window) => Math.max(0, 100 - window.used_percent);
  const percent = (left) => (left > 0 && left < 1 ? "<1%" : `${Math.round(left)}%`);
  /** "Dec 10 14:21 (in 4 d)": the window's reset as the provider reports it, in local time. */
  function resetText(epoch) {
    const seconds = epoch - Date.now() / 1000, when = new Date(epoch * 1000), locale = state.lang === "zh" ? "zh-CN" : "en-US";
    if (seconds <= 0) return L("已到重置时间", "reset time reached");
    const day = when.toDateString() === new Date().toDateString() ? L("今天", "today") : when.toLocaleDateString(locale, { month: "short", day: "numeric" });
    const clock = when.toLocaleTimeString(locale, { hour: "2-digit", minute: "2-digit", hour12: false });
    const minutes = Math.max(1, Math.round(seconds / 60));
    const until = minutes < 60 ? L(`${minutes} 分钟后`, `in ${minutes} min`)
      : minutes < 1440 ? L(`${Math.round(minutes / 60)} 小时后`, `in ${Math.round(minutes / 60)} h`)
        : L(`${Math.round(minutes / 1440)} 天后`, `in ${Math.round(minutes / 1440)} d`);
    return L(`${day} ${clock} 重置（${until}）`, `resets ${day} ${clock} (${until})`);
  }
  /** The limit that meters this agent: its model's own, else Codex's general one, else the first. */
  const meteredBy = (agent, read) => read.limits.find((limit) => limit.model && limit.model === agent.model)
    || read.limits.find((limit) => limit.id === "codex") || read.limits[0] || null;
  /** Ordinary use is refused for this agent now: by OpenAI's word for the account, or its own limit's. */
  const blocked = (agent, read) => read.allowed === false || Boolean(meteredBy(agent, read)?.reached);
  const limitName = (limit) => limit.name || limit.model || limit.id || L("额度", "Limit");
  /** The reading for this agent's current account, or null when there is none or it is stale. */
  function reading(agent) {
    const entry = state.usage[agent.id], status = view.accounts[agent.id];
    if (!entry?.reading) return null;
    // Known to be signed out since (the check answered): the reading was another account's.
    if (status?.available && status.authenticated === false) return null;
    const signedIn = status?.account?.email;
    return entry.email && signedIn && entry.email !== signedIn ? null : entry.reading;
  }
  function usageLine(window) {
    const left = leftOf(window);
    return h("div.usage-line",
      h("span.usage-name", windowName(window.minutes)),
      h(`meter.usage-meter${left < 20 ? ".bad" : left < 50 ? ".warn" : ""}`, { min: 0, max: 100, low: 20, high: 50, optimum: 100, value: left }),
      h("strong", L(`剩 ${percent(left)}`, `${percent(left)} left`)),
      window.resets_at ? h("span.hint", resetText(window.resets_at)) : null);
  }
  function usageBlock(agent) {
    const entry = state.usage[agent.id], read = reading(agent);
    if (!entry || entry.signedOut || (!read && !entry.loading && !entry.error)) return null;
    const lines = [];
    if (read) {
      const named = read.limits.length > 1, out = blocked(agent, read);
      if (out) lines.push(h("div.usage-line", h("span.chip.bad", L("额度已用完", "Usage limit reached"))));
      for (const limit of read.limits) {
        // Several metered limits: each under its own name, marked when it was reached.
        if (named) lines.push(h("div.usage-limit", limitName(limit), limit.reached ? [" ", h("span.chip.bad", L("已用完", "reached"))] : null));
        lines.push(limit.windows.map(usageLine));
        if (limit.credits) lines.push(h("div.hint", L(`另有点数余额 ${limit.credits}`, `Credit balance ${limit.credits}`)));
      }
      if (!read.limits.some((limit) => limit.windows.length)) lines.push(h("div.hint", L("OpenAI 未报告额度窗口。", "OpenAI reported no usage window.")));
      const spare = out && read.resets_available ? L(` · 还有 ${read.resets_available} 次额度重置，可在官方 Codex 的用量菜单中使用`, ` · ${read.resets_available} usage reset(s) left, usable from the official Codex usage menu`) : "";
      lines.push(h("div.hint", L(`读取于 ${new Date(read.read_at * 1000).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false })}`,
        `Read at ${new Date(read.read_at * 1000).toLocaleTimeString("en-US", { hour: "2-digit", minute: "2-digit", hour12: false })}`) + spare));
    }
    if (entry.loading) lines.push(h("div.hint", L("正在读取额度…", "Reading usage…")));
    else if (entry.error) lines.push(h("div.usage-error", usageError(entry)));
    return [h("dt", L("额度", "Usage")), h("dd.usage", lines)];
  }
  /** One short phrase for a seat row: the tightest window of the limit that meters the agent, or
   * that it is out until the latest of its spent windows resets. */
  MathARCS.usageBrief = function usageBrief(agent) {
    const entry = usesLogin(agent) ? state.usage[agent.id] : null, read = entry ? reading(agent) : null;
    if (!read) {
      if (entry?.loading) return h("span.usage-brief", L("正在读取额度…", "reading usage…"));
      if (entry?.error) return h("span.usage-brief", { title: usageError(entry) }, L("额度读取失败", "couldn't read usage"));
      return entry?.signedOut ? h("span.usage-brief", L("未登录", "not signed in")) : null;
    }
    const windows = meteredBy(agent, read)?.windows || [];
    if (blocked(agent, read)) {
      const next = windows.filter((window) => window.resets_at && leftOf(window) < 1).map((window) => window.resets_at).sort((a, b) => b - a)[0];
      return h("span.usage-brief.bad", L("额度已用完", "usage limit reached") + (next ? ` · ${resetText(next)}` : ""));
    }
    const tightest = windows.reduce((worst, window) => (!worst || leftOf(window) < leftOf(worst) ? window : worst), null);
    return tightest ? h("span.usage-brief", L(`${windowName(tightest.minutes)}剩 ${percent(leftOf(tightest))}`, `${windowName(tightest.minutes)} ${percent(leftOf(tightest))} left`)) : null;
  };
  const USAGE_NOTE = () => L("向 OpenAI 查询每个 ChatGPT 登录的剩余额度和重置时间：不调用模型，不消耗额度；只在点击时查询。", "Asks OpenAI how much usage each ChatGPT login has left and when it resets: no model is called and nothing is spent; asked only when you click.");
  MathARCS.usageButton = function usageButton(agents) {
    const codex = agents.filter(usesLogin), loading = codex.some((agent) => state.usage[agent.id]?.loading);
    if (!codex.length) return null;
    const button = h("button.btn.sm.ghost", { type: "button", title: USAGE_NOTE(), disabled: loading, onclick: () => readUsage(codex) },
      icon("clock"), loading ? L("正在读取额度…", "Reading usage…") : L("查看额度", "Check usage"));
    button.dataset.action = "usage";
    return button;
  };

  /** The full address; a long one wraps before its "@" rather than mid-word. */
  function address(email) {
    const at = email.lastIndexOf("@");
    return h("span.email", email.slice(0, at), h("wbr"), email.slice(at));
  }
  function card(agent) {
    const env = agent.api_key_env;
    const status = usesLogin(agent) ? view.accounts[agent.id] : null;
    const signedIn = status?.authenticated ? status.account : null;
    const tested = testParts(agent), shared = sharers(agent);
    return h("div.card.agent-card", { dataset: { agent: agent.id } },
      h("div.agent-head", h(`span.avatar.k-${agent.kind}`, icon(labels.kindIcon(agent.kind))),
        h("div.who", h("span.name", agent.label || agent.id), agent.label ? h("code.hint", agent.id) : null),
        h("span.chip", { title: agent.source === "config" ? L("在 config.yaml 中定义", "Defined in config.yaml") : L("由本工作区的智能体池保存", "Saved in this workspace's pool") }, labels.source(agent.source))),
      h("dl.kv",
        h("dt", L("模型", "Model")), h("dd", agent.model || L("服务默认", "provider default")),
        h("dt", L("推理强度", "Effort")), h("dd", agent.reasoning_effort || "—"),
        agent.base_url && agent.kind === "responses" ? [h("dt", L("接口地址", "Endpoint")), h("dd", agent.base_url)] : null,
        shared.length ? [h("dt", L("登录", "Sign-in")), h("dd", L(`与 ${shared.join("、")} 共用`, `Shared with ${shared.join(", ")}`))] : null,
        signedIn?.email ? [h("dt", L("账号", "Account")), h("dd", address(signedIn.email),
          signedIn.plan_type ? [" ", h("span.chip", signedIn.plan_type)] : null)] : null,
        usesLogin(agent) ? usageBlock(agent) : null,
        env ? [h("dt", L("密钥变量", "Key variable")), h("dd", h("code", env), " ",
          h(`span.chip${agent.api_key_configured ? "" : ".warn"}`, agent.api_key_configured ? L("已设置", "set") : L("服务进程中未设置", "not set for the server")))] : null),
      usesLogin(agent) ? h("div.agent-login", loginBlock(agent)) : null,
      tested.refusal,
      agent.editable ? null : h("p.agent-note", L("在 config.yaml 中定义，此处只读。", "Defined in config.yaml; read-only here.")),
      h("div.agent-actions", tested.button, tested.answer,
        agent.editable ? h("div.row.end",
          h("button.btn.sm", { type: "button", onclick: () => openForm(agent) }, icon("edit"), L("编辑", "Edit")),
          h("button.btn.sm.danger", { type: "button", onclick: () => remove(agent) }, icon("trash"), L("移除", "Remove"))) : null));
  }

  // ---------- Add / edit ----------
  // The other agents are posted back with the display settings the page was given: no change.
  const editable = () => state.pool.filter((agent) => agent.editable).map((agent) => ({ id: agent.id, label: agent.label, backend: agent.backend }));
  const providerOf = (value) => (value && !["codex", "chat"].includes(value) ? value : "");
  /** A model belongs to its endpoint: Codex (either kind), or one Responses provider. */
  const sameEndpoint = (form, other) => (CODEX_KINDS.includes(form.kind) ? CODEX_KINDS.includes(other.kind)
    : other.kind === "responses" && providerOf(other.provider) === form.provider);
  function openForm(agent) {
    view.form = {
      original: agent?.id || null, id: agent?.id || "", label: agent?.label || "", kind: agent?.kind || "codex",
      stored: agent ? { kind: agent.kind, backend: agent.backend || {} } : null,
      model: "", effort: "", env: "", url: "", provider: "", seeded: {},
      share: agent?.backend?.codex_identity && agent.backend.codex_identity !== agent.id ? agent.backend.codex_identity : "",
    };
    seed(view.form);
    view.error = ""; view.open = null; loadCatalog(view.form); MathARCS.render();
  }
  /** Fill the fields the person has not changed with what the agent starts from, as the server
   * does: an edited agent's own settings while it keeps its kind, otherwise config.yaml's
   * backend (the template) for the template's own kind. A model and effort come from the first
   * of the two whose model belongs to the form's endpoint, else from the provider. */
  function seed(form) {
    const template = view.template || {};
    const own = form.stored && { kind: form.stored.kind, ...form.stored.backend };
    const fill = (values) => Object.entries(values).forEach(([key, value]) => {
      if (form[key] === (form.seeded[key] ?? "")) form[key] = value;
      form.seeded[key] = value;
    });
    const route = [own, template].find((source) => source?.kind === form.kind) || {}, responses = form.kind === "responses";
    fill({ provider: responses ? providerOf(route.provider) : "", url: (responses && route.chat?.base_url) || "",
      env: (responses ? route.chat?.api_key_env : form.kind === "codex-api" && route.codex_api_key_env) || "" });
    const models = [own, template].find((source) => source && sameEndpoint(form, source)) || {};
    fill({ model: models.model || "", effort: models.reasoning_effort || "" });
  }
  async function loadCatalog(form) {
    const provider = form.kind === "responses" ? form.provider || "chat" : "codex";
    if (view.catalog[provider]) return;
    try { view.catalog[provider] = (await api(`/api/models?provider=${encodeURIComponent(provider)}`)).models || []; MathARCS.render(); }
    catch { view.catalog[provider] = []; }
  }
  /** Exactly what the form shows. The server applies it to the agent's stored settings (or, for a
   * new agent, to the template), so connection details the page never sees are kept. */
  function backendOf(form) {
    const backend = { mode: form.kind === "responses" ? "chat" : "codex", model: form.model.trim() || null, reasoning_effort: form.effort.trim() || null };
    const env = form.env.trim(), url = form.url.trim();
    if (form.kind === "responses") {
      backend.provider = form.provider || null;
      if (!form.provider) backend.chat = { ...(env ? { api_key_env: env } : {}), ...(url ? { base_url: url } : {}) };
    } else {
      backend.codex_auth = form.kind === "codex-api" ? "api_key" : "chatgpt";
      if (form.kind === "codex") backend.codex_identity = form.share || null;
      else if (env) backend.codex_api_key_env = env;
    }
    return backend;
  }
  async function save() {
    const form = view.form, name = form.id.trim();
    if (!name) { view.error = L("请填写名称。", "Enter a name."); MathARCS.render(); return; }
    const id = form.original || resolveId(name, form.original);
    if (!form.original && id === ORIGINAL) { view.error = reserved(); MathARCS.render(); return; }
    if (!form.original && state.pool.some((agent) => agent.id === id)) { view.error = L("这个 ID 已存在。", "This ID already exists."); MathARCS.render(); return; }
    const entry = { id, label: form.label.trim() || (id !== name ? name : null), backend: backendOf(form) };
    // An edit keeps its place: the pool's order decides which agent a task naming none takes.
    const agents = editable(), place = agents.findIndex((agent) => agent.id === id);
    if (place < 0) agents.push(entry); else agents[place] = entry;
    try {
      const result = await api("/api/agents", { agents });
      view.form = null; view.error = "";
      MathARCS.applyPool(result);
      delete view.accounts[id];  // Its login may have changed: ask again.
      delete state.usage[id];
      toast(L("智能体池已保存。已有任务仍使用它们各自固定的智能体。", "Pool saved. Existing tasks keep the agents they were pinned to."));
      MathARCS.poolTick(true);
    } catch (error) { view.error = error.message; }
    MathARCS.render();
  }
  async function remove(agent) {
    if (!confirm(L(`从池中移除 ${agent.id}？已保存的任务不受影响，登录目录不会被删除。`, `Remove ${agent.id} from the pool? Saved tasks are unaffected and its login directory is not deleted.`))) return;
    try {
      MathARCS.applyPool(await api("/api/agents", { agents: editable().filter((item) => item.id !== agent.id) }));
      delete view.accounts[agent.id]; delete view.tests[agent.id];
      if (view.form?.original === agent.id) view.form = null;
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
        onclick: (event) => { event.preventDefault(); view.open = open ? null : key; MathARCS.render(); } }, icon("down"));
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
      idHint.textContent = id === ORIGINAL ? reserved()
        : id && id !== name ? L(`将保存为 ID “${id}”（命令行与配置用它），名字作为显示名称。`, `Saved as ID “${id}” (for commands and configuration); the name becomes the display name.`) : "";
    };
    idInput.addEventListener("input", preview);
    preview();
    // Another login is chosen by its namespace and named by the agents that use it now, as their
    // cards do; the original login is never shown as an agent.
    const others = state.pool.filter((agent) => usesLogin(agent) && agent.id !== form.original);
    const users = (name) => others.filter((agent) => agent.account === name).map((agent) => agent.id);
    const logins = [["", L("独立登录（稍后在卡片上登录）", "Its own login (sign in on its card)")],
      ...(offersOriginal(form) ? [[ORIGINAL, originalLogin()]] : []),
      ...[...new Set([...others.map((agent) => agent.account), form.share])].filter((name) => name && name !== ORIGINAL && name !== form.original)
        .map((name) => [name, users(name).length ? L(`共用 ${users(name).join("、")} 的登录`, `Share the login of ${users(name).join(", ")}`)
          : L("保持现在的登录", "Keep its current login")])];
    const reseed = () => { seed(form); loadCatalog(form); };
    return h("div.card.panel.pool-form",
      h("div.panel-head", h(`span.avatar.k-${form.kind}`, icon(labels.kindIcon(form.kind))),
        h("h2.panel-title", form.original ? L(`编辑 ${form.original}`, `Edit ${form.original}`) : L("添加智能体", "Add an agent")),
        h("div.panel-extra", h("span.chip", labels.kind(form.kind)))),
      h("div.panel-body",
        h("div.form-section",
          h("div.section-label", L("基本信息", "Basics")),
          h("div.grid-3",
            field(L("名称 / ID", "Name / ID"), [idInput, idHint]),
            field(L("显示名称", "Display name"), input("label", { maxLength: 100 }), true),
            field(L("类型", "Type"), choose("kind", [["codex", labels.kind("codex")], ["codex-api", labels.kind("codex-api")], ["responses", labels.kind("responses")]], reseed)))),
        h("div.form-section",
          h("div.section-label", form.kind === "codex" ? L("模型与登录", "Model and sign-in") : L("模型与密钥", "Model and key")),
          h("div.grid-3",
            field(L("模型", "Model"), combo("model", [byDefault(L("由服务商决定", "the provider's choice")), ...[...modelChoices].map(([value, note]) => ({ value, note }))],
              { placeholder: L("服务默认", "provider default"), maxLength: 200 }), true),
            field(L("推理强度", "Reasoning effort"), combo("effort", [byDefault(chosen?.default_reasoning_effort || L("随模型", "the model's")),
              ...efforts.map((value) => ({ value, note: value === chosen?.default_reasoning_effort ? L("模型默认", "model default") : "" }))],
            { placeholder: L("模型默认", "model default"), maxLength: 50 }), true),
            form.kind === "codex" ? field(L("登录", "Sign-in"), [choose("share", logins), form.share === ORIGINAL
              ? h("div.field-help", L("即旧版内置智能体使用的登录，仍保存在 .matharcs/codex-home。", "The login earlier versions gave their built-in agent; it stays in .matharcs/codex-home.")) : null])
              : field(L("密钥所在的环境变量名", "Environment variable holding the key"),
                input("env", { placeholder: "OPENAI_API_KEY", maxLength: 128, disabled: form.kind === "responses" && Boolean(form.provider) }), true)),
          form.kind === "responses" ? h("div.grid-2",
            field(L("接口地址", "Endpoint"), input("url", { placeholder: "https://api.openai.com/v1", disabled: Boolean(form.provider) }), true),
            view.providers.length ? field(L("config.yaml 中的服务商", "Provider from config.yaml"), choose("provider", [["", L("不使用", "none")], ...view.providers.map((item) => [item.id, item.label])], reseed), true) : null) : null),
        h("div.notice", [about(form.kind), form.kind === "codex"
          ? L("要让同一账号并行工作，在团队里把它选多次即可，无需重复添加。", "To run one account in parallel, seat it several times in a team; you do not need to add it twice.")
          : L("只填写变量名，不要填写密钥本身。", "Enter the variable NAME, never the key itself.")].join(L("", " "))),
        view.error ? h("div.notice.bad", view.error) : null),
      h("div.panel-foot", h("button.btn.primary", { type: "button", onclick: save }, icon("check"), L("保存", "Save")),
        h("button.btn", { type: "button", onclick: () => { view.form = null; MathARCS.render(); } }, L("取消", "Cancel"))));
  }

  /** One section per kind present, in a fixed order; cards keep their pool order inside it. */
  function groups() {
    return [...new Set([...KINDS, ...state.pool.map((agent) => agent.kind)])].map((kind) => {
      const agents = state.pool.filter((agent) => agent.kind === kind);
      const note = [about(kind), agents.some((agent) => agent.api_key_env) ? KEY_NOTE() : ""].filter(Boolean).join(L("", " "));
      return agents.length ? h("section.pool-group", { dataset: { kind } },
        h("div.pool-group-head", h(`span.avatar.k-${kind}`, icon(labels.kindIcon(kind))), h("h2", labels.kind(kind)), h("span.num", String(agents.length)),
          kind === "codex" ? h("div.end", MathARCS.usageButton(agents)) : null),
        note ? h("p.pool-group-note", note) : null,
        h("div.pool-grid", agents.map(card))) : null;
    });
  }
  const latestRead = (read) => Math.max(...read.flatMap((pairs) => pairs.map(([, shown]) => shown.read_at || 0)));
  MathARCS.clock = (seconds) => new Date(seconds * 1000).toLocaleTimeString(state.lang === "zh" ? "zh-CN" : "en-US", { hour: "2-digit", minute: "2-digit", hour12: false });
  const clock = MathARCS.clock;
  /** What the page already knows about the pool, from answers it has: it sends no request of its
   * own. A login counts once however many agents share it; signed in means its credentials are
   * kept in this workspace, never that the provider accepts them: Test connection checks that.
   * A login with no answer yet is being read (checking: entering the page reads each one) or, if
   * it came to the pool later, unread until its card's Refresh; signedIn counts among the
   * answered. read counts the logins whose usage someone asked for. The pool page and the
   * overview both show these. */
  MathARCS.poolFacts = function poolFacts() {
    // "3 个 Codex · ChatGPT 登录、1 个 Responses API": a kind's name has its own " · ".
    const kinds = KINDS.map((kind) => [kind, state.pool.filter((agent) => agent.kind === kind).length]).filter(([, count]) => count)
      .map(([kind, count]) => L(`${count} 个 ${labels.kind(kind)}`, `${count} ${labels.kind(kind)}`)).join(L("、", ", "));
    const logins = new Map();
    for (const agent of state.pool.filter(usesLogin)) logins.set(agent.account || agent.id, [...(logins.get(agent.account || agent.id) || []), agent]);
    const answers = [...logins.values()].map((agents) => agents.map((agent) => view.accounts[agent.id]).find(Boolean));
    const waiting = [...logins.values()].filter((agents, index) => !answers[index]);
    const checking = view.entering ? waiting.length : waiting.filter((agents) => agents.some((agent) => view.loading[agent.id])).length;
    const read = [...logins.values()].map((agents) => agents.map((agent) => [agent, reading(agent)]).filter(([, shown]) => shown)).filter((pairs) => pairs.length);
    return {
      agents: state.pool.length, kinds, logins: logins.size,
      answered: logins.size - waiting.length, checking, unread: waiting.length - checking,
      signedIn: answers.filter((status) => status?.authenticated).length,
      unsure: answers.filter((status) => status && !status.authenticated && (status.failed || status.error_code === "ACCOUNT_TIMEOUT")).length,
      read: read.length, out: read.filter((pairs) => pairs.some(([agent, shown]) => blocked(agent, shown))).length,
      readAt: read.length ? latestRead(read) : null,
      reading: state.pool.some((agent) => usesLogin(agent) && state.usage[agent.id]?.loading),
    };
  };
  function summaryStrip() {
    if (!state.pool.length) return null;
    const facts = MathARCS.poolFacts();
    const items = [stat({ label: L("池中智能体", "Agents in the pool"), value: String(facts.agents), note: facts.kinds })];
    if (facts.logins) {
      // Counted among the logins read; one that nothing has read is left out, and the note says so.
      const label = L("ChatGPT 登录", "ChatGPT logins"), unread = facts.unread ? L(`${facts.unread} 个登录尚未读取：点卡片上的“刷新”`,
        facts.unread === 1 ? "1 login not read yet: use Refresh on its card" : `${facts.unread} logins not read yet: use Refresh on their cards`) : "";
      items.push(facts.checking ? stat({ label, value: "…", note: L("正在读取登录状态…", "Reading sign-in status…") })
        : !facts.answered ? stat({ label, value: "—", note: unread })
          : stat({ label, pre: L("已登录", ""), value: `${facts.signedIn} / ${facts.answered}`, sub: L("", "signed in"), tone: facts.signedIn < facts.answered ? "warn" : "",
            note: unread || (facts.unsure ? L(`${facts.unsure} 个登录的状态未能确认`, `${facts.unsure} login(s) not confirmed`)
              : facts.signedIn < facts.answered ? L("在各自的卡片上登录", "Sign in on each card")
                : L("凭据保存在本工作区；服务商是否接受，以“测试连接”为准", "Kept in this workspace; Test connection checks whether the provider accepts it")) }));
      // Usage, once someone has asked for it: how many of the logins read are out.
      items.push(facts.read
        ? stat({ label: L("额度", "Usage"), pre: L("已用完", ""), value: `${facts.out} / ${facts.read}`, sub: L("个登录", "logins out of usage"), tone: facts.out ? "bad" : "",
          note: facts.read < facts.logins ? L(`已读取 ${facts.read} / ${facts.logins} 个登录`, `${facts.read} of ${facts.logins} logins read`)
            : L(`读取于 ${clock(facts.readAt)}`, `Read at ${clock(facts.readAt)}`) })
        : stat({ label: L("额度", "Usage"), value: "—", note: facts.reading ? L("正在读取额度…", "Reading usage…") : L("只在点击“查看额度”时读取", "Read only when you click Check usage") }));
    }
    return h("div.card.stats.pool-summary", { role: "group", "aria-label": L("智能体池概况", "Pool summary") }, items);
  }
  function emptyCard() {
    return h("div.card.empty.pool-empty",
      h("span.empty-icon", icon("pool")),
      h("strong", L("池中还没有智能体", "No agents in the pool yet")),
      L("先添加一个智能体，再在它的卡片上登录。", "Add an agent, then sign it in on its card."),
      view.originalLogin ? h("p.hint", L("要继续使用工作区原有的登录（.matharcs/codex-home），添加时在“登录”中选择它。",
        "To keep using the workspace's original login (.matharcs/codex-home), choose it under Sign-in when you add the agent.")) : null,
      h("button.btn.primary", { type: "button", onclick: () => openForm(null) }, L("＋ 添加智能体", "＋ Add an agent")));
  }
  /** An earlier version's edits to its built-in agent, which agents.json keeps unread: they define no agent. */
  function legacyNotice(legacy) {
    const details = [[L("显示名称", "label"), legacy.label], [L("模型", "model"), legacy.model], [L("推理强度", "reasoning effort"), legacy.reasoning_effort]]
      .filter(([, value]) => value).map((pair) => pair.join(" ")).concat(legacy.removed ? [L("已移出智能体池", "removed from the pool")] : []);
    const list = details.length ? L(`（${details.join("，")}）`, ` (${details.join(", ")})`) : "";
    const adopter = state.pool.find((agent) => usesLogin(agent) && agent.account === ORIGINAL);
    return h("div.notice", L(`.matharcs/agents.json 仍保存着旧版内置智能体的设置${list}，它们已不再生效。`,
      `.matharcs/agents.json still keeps settings of the former built-in agent${list}; they no longer apply.`) + (adopter
      ? L(`那个登录现在由 ${adopter.id} 使用。`, ` ${adopter.id} uses that login now.`)
      : L("要继续使用那个登录，请添加一个登录方式为“工作区原有的登录”的智能体（命令行：--account default）。",
        " To keep using that login, add an agent whose Sign-in is “The workspace's original login” (command line: --account default).")));
  }

  document.addEventListener("click", (event) => {
    if (view.open && !event.target.closest?.(".combo")) { view.open = null; MathARCS.render(); }
  });
  document.addEventListener("keydown", (event) => { if (event.key === "Escape" && view.open) { view.open = null; MathARCS.render(); } });

  MathARCS.views.pool = function pool() {
    // Only once the pool has been read does an empty one get its own card.
    const empty = !state.pool.length && !view.form && (view.loaded || Boolean(state.defaults));
    return [
      pageHead({ title: L("智能体池", "Agent pool"),
        desc: L("所有可用的智能体都在这里。求解和形式化从池中选择任意数量的席位，找题和成文各选一个。任务创建时会固定所选智能体，之后修改池不会影响已有任务。",
          "Every available agent lives here. Solve and Formalize seat any number of them; Find and Organize use one. A task pins its agents when it is created, so later pool edits never affect it."),
        actions: view.form || empty ? null : h("button.btn.primary", { type: "button", onclick: () => openForm(null) }, L("＋ 添加智能体", "＋ Add an agent")) }),
      summaryStrip(),
      view.legacy ? legacyNotice(view.legacy) : null,
      view.form ? formCard() : null,
      empty ? emptyCard() : null,
      ...groups(),
      h("div.footnote", icon("info"), h("div", h("div", TEST_NOTE()),
        h("div", L("每个工作区的登录都与本机的 Codex CLI / IDE 登录相互独立，凭据保存在 .matharcs/ 下的私有目录。", "Each workspace login is separate from your normal Codex CLI / IDE login; credentials stay in private directories under .matharcs/.")))),
    ];
  };
})();
