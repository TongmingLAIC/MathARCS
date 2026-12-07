"use strict";
/* The workbench (start a task) and the problem library. */

(() => {
  const { state, L, h, icon, api, toast, field, fold, go, safeLink, labels, panel, pageHead, empty } = MathARCS;
  // Copies of one agent a new task may seat from the browser (the command line is not capped).
  const MAX_COPIES = 3;

  // ---------- Draft: what the user has typed; never overwritten by polling ----------
  function draftOf(flow) {
    const draft = state.draft[flow];
    if (!draft.ready && state.defaults) {
      const base = state.defaults[flow] || {};
      Object.assign(draft, { ready: true, budget: "", calls: "", instructions: "" });
      if (flow === "solve" || flow === "formalize") {
        draft.seats = {};
        for (const id of base.agents || []) draft.seats[id] = Math.min(MAX_COPIES, (draft.seats[id] || 0) + 1);
        Object.assign(draft, { supervisor: base.supervisor || "", groups: "", adaptive: Boolean(base.adaptive_coordination) });
      } else draft.agent = base.agent || state.pool[0]?.id || "";
      if (flow === "solve") Object.assign(draft, { mode: "type", title: "", statement: "", problem_id: "", discovery: null, full: Boolean(state.defaults.full_budget) });
      if (flow === "formalize") Object.assign(draft, { mode: "run", from_run: "", candidate_id: "", problem_id: "", title: "", statement: "", proof: "" });
      if (flow === "find") Object.assign(draft, { query: "", source: "", count: 5 });
      if (flow === "organize") Object.assign(draft, { from_run: "", language: state.lang });
    }
    if (draft.ready) {
      // Follow the pool: an agent that left it (or none, while it was empty) gives way to the
      // first one; seats that left it are not counted (selection).
      if ((flow === "find" || flow === "organize") && !poolById(draft.agent)) draft.agent = state.pool[0]?.id || "";
      if (draft.supervisor && !poolById(draft.supervisor)) draft.supervisor = "";
    }
    return draft;
  }
  const poolById = (id) => state.pool.find((agent) => agent.id === id);
  const agentName = (agent) => agent.label || agent.id;
  function agentMeta(agent) {
    return [labels.kind(agent.kind), agent.model || L("服务默认模型", "provider default"), agent.reasoning_effort].filter(Boolean).join(" · ");
  }
  /** Seat names as the server will number them: copies of one agent get #2, #3, … */
  function seatNames(seats) {
    const counts = {};
    return seats.map((id) => {
      counts[id] = (counts[id] || 0) + 1;
      const agent = poolById(id), name = agent ? agentName(agent) : id;
      return counts[id] === 1 ? name : `${name} #${counts[id]}`;
    });
  }
  function selection(draft) {
    return Object.entries(draft.seats || {}).flatMap(([id, count]) => (poolById(id) ? Array(count).fill(id) : []));
  }
  /** Agents config.yaml selects for this task that the pool does not have (such as the former
   * built-in `default`): named here, never sent. */
  function notInPool(flow) {
    const base = state.defaults?.[flow] || {};
    const missing = [...new Set([...(base.agents || []), base.supervisor, base.agent])].filter((id) => id && !poolById(id));
    if (!missing.length) return null;
    const adopter = state.pool.find((agent) => agent.kind === "codex" && agent.account === "default");
    return h("div.notice.warn", L(`config.yaml 为这项任务选择的智能体不在池中，这里不会使用：${missing.join("、")}。`,
      `config.yaml selects agents for this task that are not in the pool, so they are not used here: ${missing.join(", ")}.`)
      + (!missing.includes("default") ? "" : adopter
        ? L(`MathARCS 已不再有内置的 default 智能体；它原来的登录现在由 ${adopter.id} 使用，可以改选它。`,
          ` MathARCS no longer has a built-in default agent; ${adopter.id} uses the login it had, so choose that agent instead.`)
        : L("MathARCS 已不再有内置的 default 智能体；要继续使用它的登录，请在智能体池添加一个登录方式为“工作区原有的登录”的智能体。",
          " MathARCS no longer has a built-in default agent; to keep the login it used, add an agent whose Sign-in is “The workspace's original login” on the Agent pool page.")));
  }
  const solveRuns = () => state.runs.filter((run) => run.workflow === "solve" && run.candidate_count);
  const writable = () => state.runs.filter((run) => ["solve", "formalize"].includes(run.workflow) && run.candidate_count);
  const runLabel = (run) => `${run.title} · ${labels.workflow(run.workflow).name} · ${run.id.slice(-6)}`;
  const isTeam = (flow) => flow === "solve" || flow === "formalize";

  // ---------- Small bound controls ----------
  function bind(draft, key, node, rerender) {
    node.value = draft[key] ?? "";
    node.dataset.field = key;
    node.addEventListener(node.tagName === "SELECT" ? "change" : "input", () => {
      draft[key] = node.value;
      if (rerender) MathARCS.render();
      else updateStart();
    });
    return node;
  }
  const text = (draft, key, attrs = {}) => bind(draft, key, h("input", { type: "text", ...attrs }));
  const area = (draft, key, attrs = {}) => bind(draft, key, h("textarea", attrs));
  function select(draft, key, options, rerender) {
    const node = h("select", options.map(([value, label]) => h("option", { value }, label)));
    return bind(draft, key, node, rerender);
  }
  function check(draft, key, label, hint) {
    const box = h("input", { type: "checkbox", checked: Boolean(draft[key]), onchange: () => { draft[key] = box.checked; } });
    return h("label.check", box, h("span", label, hint ? h("div.hint", hint) : null));
  }
  function segmented(draft, key, options) {
    return h("div.seg", { role: "group" }, options.map(([value, label]) => h("button", {
      type: "button", class: draft[key] === value ? "active" : "", "aria-pressed": String(draft[key] === value),
      onclick: () => { draft[key] = value; MathARCS.render(); },
    }, label)));
  }
  /** A number field with its unit beside it. */
  const unit = (control, words) => h("div.input-group", control, h("span.addon", words));
  const manage = () => h("button.btn.ghost.sm", { type: "button", onclick: () => go("pool") }, L("管理智能体池", "Manage pool"), icon("arrow"));

  // ---------- Team and budget panels ----------
  function teamPanel(flow, draft) {
    const seats = selection(draft);
    const rows = state.pool.map((agent) => {
      const count = draft.seats[agent.id] || 0;
      const blocked = flow === "formalize" && agent.kind === "responses", usage = MathARCS.usageBrief(agent);
      const step = (delta) => () => { draft.seats[agent.id] = Math.max(0, Math.min(MAX_COPIES, count + delta)); MathARCS.render(); };
      return h(`div.seat${count ? ".on" : ""}${blocked ? ".blocked" : ""}`, { dataset: { agent: agent.id } },
        h(`span.avatar.k-${agent.kind}`, icon(labels.kindIcon(agent.kind))),
        h("div", h("div.name", agentName(agent)), h("div.meta", blocked
          ? L("无本地工作区，不能担任形式化席位（可做主管）", "No local workspace: cannot take a Formalize seat (can supervise)")
          : [agentMeta(agent), usage ? [" · ", usage] : null])),
        h("div.stepper",
          h("button", { type: "button", disabled: !count, onclick: step(-1), "aria-label": L(`减少席位：${agentName(agent)}`, `Fewer seats: ${agentName(agent)}`) }, "−"),
          h("output", String(count)),
          h("button", { type: "button", disabled: blocked || count >= MAX_COPIES || seats.length >= 32, onclick: step(1), "aria-label": L(`增加副本：${agentName(agent)}`, `One more copy: ${agentName(agent)}`) }, "+")));
    });
    const supervisors = [["", L("由 1 号席位兼任（两次研究之间）", "Seat 1, between its own turns")],
      ...state.pool.map((agent) => [agent.id, `${agentName(agent)} — ${L("独立连接", "dedicated connection")}`])];
    return panel({ title: L("团队", "Team"), extra: h("span.num", { title: L("席位总数", "Total seats") }, String(seats.length)), actions: [MathARCS.usageButton(state.pool), manage()] },
      h("p.panel-hint", (flow === "formalize" ? L("从池中选择形式化席位。", "Seat formalizers from the pool. ") : L("从池中选择研究席位。", "Seat researchers from the pool. "))
        + L(`数字是副本数（每个智能体最多 ${MAX_COPIES} 个）：副本共用它的账号，各自独立对话、并行工作，额度消耗随副本数增加；副本自动编号。`,
          `The number is copies (up to ${MAX_COPIES} per agent): they share its account, each in its own conversation, in parallel; usage grows with the copies. Copies are numbered automatically.`)),
      notInPool(flow),
      rows.length ? h("div.seat-list", rows) : empty({ icon: "pool", title: L("池中还没有智能体", "No agents in the pool yet"), text: L("先在智能体池添加一个智能体。", "Add an agent to the pool first.") }),
      field(L("主管", "Supervisor"), select(draft, "supervisor", supervisors)),
      h("p.hint", L("主管提出思路、审查每个提交的精确版本并综合结论；研究者自主选择方向。", "The supervisor offers ideas, reviews each exact submission and synthesizes; workers choose their own directions.")));
  }
  function assistantPanel(flow, draft) {
    return panel({ title: L("助手智能体", "Assistant agent"), actions: manage() },
      field(L("从池中选择一个", "Choose one from the pool"),
        select(draft, "agent", state.pool.map((agent) => [agent.id, `${agentName(agent)} — ${agentMeta(agent)}`]))),
      notInPool(flow));
  }
  function budgetPanel(flow, draft) {
    const team = isTeam(flow);
    const number = (key, placeholder, attrs = {}) => bind(draft, key, h("input", { type: "number", placeholder: String(placeholder ?? ""), min: 1, ...attrs }));
    return panel({ title: L("预算", "Budget") },
      h("div.grid-2",
        field(L("时间上限", "Time limit"), unit(number("budget", state.defaults.budget_minutes, { min: 0.1, step: "any" }), L("分钟", "minutes"))),
        field(L("模型调用上限", "Model-call limit"), unit(number("calls", state.defaults.max_iterations), L("次", "calls")))),
      team ? h("p.hint", L("到时后不再派发新的尝试；进行中的尝试会完成并交由主管收尾，总时长可能超出上限。", "At the limit no new attempt is admitted; running attempts finish and the supervisor closes, so total time can exceed it.")) : null,
      team ? fold(`advanced-${flow}`, L("高级选项", "Advanced"),
        h("div.stack",
          field(L("活跃研究小组上限", "Cap on active groups"), number("groups", L("不限", "no cap"), { max: 32 }), true),
          flow === "solve" ? check(draft, "full", L("用满时间预算", "Use the full time budget"),
            L("主管采纳完整证明后继续做独立推导与边界检查，直到时间用尽。", "After an accepted proof, keep doing independent derivations and boundary checks until time runs out.")) : null,
          check(draft, "adaptive", L("允许主管调整协作节奏", "Let the supervisor tune coordination"),
            L("根据实际进展调整审查间隔与协作建议，调整记录可查。", "Adjust review timing and collaboration advice from observed activity; every change is recorded.")))) : null);
  }

  // ---------- Stage forms ----------
  function solveForm(draft) {
    const problems = state.problems.map((problem) => [problem.id, problem.title]);
    if (draft.discovery && !problems.some(([id]) => id === draft.discovery.problem.id)) problems.push([draft.discovery.problem.id, draft.discovery.problem.title]);
    const chosen = draft.discovery?.problem.id === draft.problem_id ? draft.discovery.problem : state.problems.find((problem) => problem.id === draft.problem_id);
    return panel({ title: L("问题", "Problem"), actions: segmented(draft, "mode", [["type", L("直接输入", "Type it")], ["saved", L("已保存的问题", "Saved problem")]]) },
      draft.mode === "type" ? [
        field(L("标题", "Title"), text(draft, "title", { maxLength: 200, placeholder: L("例如：Franel 数的对数凸性", "e.g. Log-convexity of Franel numbers") }), true),
        field(L("问题陈述", "Statement"), area(draft, "statement", { class: "math", rows: 8, maxLength: 30000,
          placeholder: L("写出精确的命题：量词、定义域、假设与结论。可使用 LaTeX。", "State it precisely: quantifiers, domain, hypotheses, conclusion. LaTeX is fine.") })),
      ] : [
        field(L("选择问题", "Choose a problem"), select(draft, "problem_id", [["", L("— 请选择 —", "— choose —")], ...problems], true)),
        draft.discovery && draft.discovery.problem.id === draft.problem_id
          ? h("div.notice", L(`来自找题任务 ${draft.discovery.runId.slice(-6)}，其调研档案将一并交给求解团队。`, `From Find task ${draft.discovery.runId.slice(-6)}; its dossier goes to the Solve team.`)) : null,
        chosen ? h("div.code", chosen.statement) : null,
      ],
      field(L("研究方向或要求", "Direction or requirements"), area(draft, "instructions", { rows: 3, maxLength: 30000,
        placeholder: L("例如：优先尝试生成函数方法。原问题陈述不会被修改。", "e.g. Try generating functions first. The problem statement itself is never changed.") }), true));
  }
  function formalizeForm(draft) {
    const runs = solveRuns();
    const lean = state.lean;
    const banner = !lean ? null : lean.available
      ? h("div.notice", L(`控制器可做独立内核检验：${lean.lean_version || "Lean"}；预编译库 ${lean.libraries} 个。`, `The controller can kernel-check: ${lean.lean_version || "Lean"}; ${lean.libraries} prebuilt library path(s).`)
          + (lean.libraries ? "" : L(" 未配置 Mathlib 路径，仅 Lean 核心库可用。", " No Mathlib path is configured: only Lean's core library is available.")))
      : h("div.notice.warn", L("本机无法做独立内核检验：", "This machine cannot run the independent kernel check: ") + (lean.reason || "")
          + L("\n默认情况下形式化任务会拒绝启动；在 config.yaml 中设 formalize.lean.required: false 可只收集未检验草稿。", "\nBy default a Formalize task refuses to start. Set formalize.lean.required: false in config.yaml to collect unchecked drafts only."));
    return panel({ title: L("要形式化的结果", "Result to formalize"), actions: segmented(draft, "mode", [["run", L("来自求解任务", "From a Solve task")], ["own", L("我自己提供", "My own")]]) },
      banner,
      draft.mode === "run" ? [
        field(L("求解任务", "Solve task"), select(draft, "from_run", [["", runs.length ? L("— 请选择 —", "— choose —") : L("还没有带结果的求解任务", "No Solve task with a result yet")], ...runs.map((run) => [run.id, runLabel(run)])], true)),
        h("p.hint", L("默认使用主管采纳的版本，没有则用最新提交。所选证明会被冻结并以哈希绑定。", "The supervisor-accepted version is used, otherwise the latest. The chosen proof is frozen and bound by hash.")),
      ] : [
        field(L("已保存的问题", "Saved problem"), select(draft, "problem_id", [["", L("— 直接输入陈述 —", "— type a statement instead —")], ...state.problems.map((problem) => [problem.id, problem.title])], true), true),
        draft.problem_id ? null : field(L("命题陈述", "Statement"), area(draft, "statement", { class: "math", rows: 4, maxLength: 30000 })),
        field(L("非形式证明", "Informal proof"), area(draft, "proof", { class: "math", rows: 7, maxLength: 100000,
          placeholder: L("留空则由团队自行寻找证明。", "Leave empty to let the team find a proof itself.") }), true),
      ],
      field(L("形式化要求", "Formalization requirements"), area(draft, "instructions", { rows: 3, maxLength: 30000,
        placeholder: L("例如：优先复用 Mathlib 的组合恒等式。", "e.g. Reuse Mathlib's combinatorial identities where possible.") }), true));
  }
  function findForm(draft) {
    return panel({ title: L("想找什么样的问题？", "What kind of problem?") },
      field(L("筛选条件", "Criteria"), area(draft, "query", { rows: 5, maxLength: 30000,
        placeholder: L("例如：组合数学中陈述精确、可用 Lean 形式化的公开猜想。", "e.g. Precisely stated open conjectures in combinatorics that are plausible to formalize in Lean.") }), true),
      h("div.grid-2",
        field(L("偏好的来源网址", "Preferred source URL"), bind(draft, "source", h("input", { type: "url", placeholder: "https://…", maxLength: 2048 })), true),
        field(L("候选数量", "Shortlist size"), unit(bind(draft, "count", h("input", { type: "number", min: 1, max: 50 })), L("道题", "problems")))),
      h("p.hint", L("助手给出带出处与状态证据的候选清单；控制器会独立抓取所引来源核对摘录。找题不会自动开始求解，由你选择。", "The assistant returns a shortlist with sources and status evidence; the controller independently fetches cited sources to check the excerpts. Find never starts solving: you choose.")));
  }
  function organizeForm(draft) {
    const runs = writable();
    return panel({ title: L("要整理成文的研究", "Research to write up") },
      field(L("来源任务", "Source task"), select(draft, "from_run", [["", runs.length ? L("— 请选择 —", "— choose —") : L("还没有带结果的求解或形式化任务", "No Solve or Formalize task with a result yet")], ...runs.map((run) => [run.id, runLabel(run)])], true)),
      field(L("主语言", "Primary language"), select(draft, "language", [["zh", "中文"], ["en", "English"]])),
      field(L("撰写要求", "Editorial requirements"), area(draft, "instructions", { rows: 3, maxLength: 30000,
        placeholder: L("例如：面向组合数学读者，强调与已有结果的关系。", "e.g. For a combinatorics audience; emphasize the relation to known results.") }), true),
      h("p.hint", L("始终生成中英文两份论文稿（Markdown + PDF，可附 LaTeX）。每份开头有控制器生成的证据声明；成文不会提升任何证据等级。", "Chinese and English manuscripts are always both produced (Markdown + PDF, optionally LaTeX). Each opens with a controller-generated evidence statement; writing never raises an evidence level.")));
  }

  // ---------- Start ----------
  function blockReason(flow, draft) {
    if (!state.csrf || !state.defaults) return L("正在连接…", "Connecting…");
    if (!state.pool.length || ((flow === "find" || flow === "organize") && !poolById(draft.agent))) return L("先在智能体池添加一个智能体。", "Add an agent to the pool first.");
    if (flow === "solve") {
      if (!selection(draft).length) return L("至少选择一个研究席位。", "Seat at least one researcher.");
      if (draft.mode === "type" ? !draft.statement.trim() : !draft.problem_id) return L("请填写或选择问题。", "Enter or choose a problem.");
    } else if (flow === "formalize") {
      if (!selection(draft).length) return L("至少选择一个形式化席位。", "Seat at least one formalizer.");
      if (draft.mode === "run" ? !draft.from_run : !(draft.problem_id || draft.statement.trim())) return L("请选择求解任务，或填写命题。", "Choose a Solve task or enter a statement.");
    } else if (flow === "organize" && !draft.from_run) return L("请选择来源任务。", "Choose a source task.");
    return "";
  }
  function payload(flow, draft) {
    const body = { workflow: flow, options: {} };
    if (draft.budget) body.options.budget_minutes = Number(draft.budget);
    if (draft.calls) body.options.max_iterations = Number(draft.calls);
    if (flow === "solve" || flow === "formalize") {
      body.team = { agents: selection(draft), supervisor: draft.supervisor || null };
      if (draft.groups) body.options.max_groups = Number(draft.groups);
      body.options.adaptive_coordination = Boolean(draft.adaptive);
    } else body.agent = draft.agent;
    if (draft.instructions?.trim()) body.instructions = draft.instructions.trim();
    if (flow === "solve") {
      body.options.full_budget = Boolean(draft.full);
      if (draft.mode === "type") { body.statement = draft.statement; if (draft.title.trim()) body.title = draft.title.trim(); }
      else {
        body.problem_id = draft.problem_id;
        if (draft.discovery?.problem.id === draft.problem_id) { body.from_discovery = draft.discovery.runId; body.discovery_problem_sha256 = draft.discovery.sha256; }
      }
    } else if (flow === "formalize") {
      if (draft.mode === "run") body.from_run = draft.from_run;
      else {
        if (draft.problem_id) body.problem_id = draft.problem_id; else body.statement = draft.statement;
        if (draft.proof.trim()) body.proof = draft.proof;
      }
    } else if (flow === "find") {
      if (draft.query.trim()) body.query = draft.query.trim();
      if (draft.source.trim()) body.source = draft.source.trim();
      body.count = Number(draft.count) || 5;
    } else { body.from_run = draft.from_run; body.language = draft.language; }
    return body;
  }
  /** What will start, as the draft says now: the workflow, the seats under the names the server
   * will give them, the supervisor or assistant, the limits, and the most it can establish. */
  function summary(flow, draft) {
    const row = (key, value, extra) => h("div.sum-row", h("span.sum-key", key), h("span.sum-val", { title: value }, value), extra || null);
    const rows = [row(L("流程", "Workflow"), labels.workflow(flow).name)];
    if (isTeam(flow)) {
      const seats = selection(draft), chosen = poolById(draft.supervisor);
      rows.push(row(L("席位", "Seats"), String(seats.length),
        seats.length ? h("div.seat-names", seatNames(seats).map((name) => h("span.chip", { title: name }, name)))
          : h("span.sum-empty", L("尚未选择", "None chosen yet"))));
      rows.push(row(L("主管", "Supervisor"), chosen ? agentName(chosen) : L("1 号席位兼任", "Seat 1, between its turns")));
    } else rows.push(row(L("助手", "Assistant"), poolById(draft.agent) ? agentName(poolById(draft.agent)) : "—"));
    rows.push(row(L("时间上限", "Time limit"), `${draft.budget || state.defaults.budget_minutes} ${L("分钟", "min")}`),
      row(L("模型调用上限", "Model-call limit"), `${draft.calls || state.defaults.max_iterations} ${L("次", "calls")}`));
    // The most this stage can establish, in the colour and words of that kind of evidence.
    const [kind, sentence] = labels.ceiling(flow);
    rows.push(h("div.ceiling",
      h("span.ceiling-label", L("可确立的证据", "Evidence it can establish")),
      kind ? h(`span.chip.${labels.evidenceTone(kind)}`, icon(labels.evidenceIcon(kind)), labels.evidence(kind)) : null,
      h("p", sentence)));
    return rows;
  }
  let submitting = false;
  function updateStart() {
    const button = document.getElementById("start");
    if (!button) return;
    const flow = state.draft.workflow, draft = draftOf(flow), reason = blockReason(flow, draft);
    button.disabled = submitting || Boolean(reason);
    document.getElementById("start-reason").textContent = reason;
    document.getElementById("start-summary")?.replaceChildren(...summary(flow, draft));
  }
  async function start() {
    const flow = state.draft.workflow, draft = draftOf(flow);
    if (submitting || blockReason(flow, draft)) return;
    submitting = true; updateStart();
    const error = document.getElementById("start-error");
    error.hidden = true;
    try {
      const run = await api("/api/runs", payload(flow, draft));
      toast(L("任务已在后台启动，可以关闭页面稍后回来。", "Started in the background. You can close this page and return later."));
      if (flow === "solve") Object.assign(draft, { statement: "", title: "", discovery: null });
      await MathARCS.refresh();
      go("runs", run.id);
    } catch (problem) { error.textContent = problem.message; error.hidden = false; }
    finally { submitting = false; updateStart(); }
  }

  const head = () => pageHead({ title: L("新建任务", "New task"),
    desc: L("每个阶段都从上一阶段的冻结结果出发。", "Every stage starts from the frozen result of the one before.") });

  MathARCS.views.new = function workbench() {
    if (!state.defaults) return [head(), empty({ card: true, icon: "monitor", title: L("正在连接本地服务…", "Connecting to the local server…") })];
    const flow = state.draft.workflow, draft = draftOf(flow);
    const arrow = () => h("div.arrow", { "aria-hidden": "true" }, icon("chevron"));
    const stage = (key) => {
      const info = labels.workflow(key), core = isTeam(key), on = flow === key;
      return h(`button.stage.${core ? "core" : "assistant"}${on ? ".active" : ""}`, {
        type: "button", "aria-pressed": String(on), onclick: () => { state.draft.workflow = key; MathARCS.render(); },
      }, h("span.stage-icon", icon(info.icon)),
      h("span.stage-text",
        h("span.stage-title", h("strong", info.name), h(`span.chip.${core ? "team" : "outline"}`, core ? L("智能体团队", "Agent team") : L("单智能体", "Single agent"))),
        core ? h("span.tag", info.tag) : null,
        h("span.desc", info.desc)));
    };
    const form = { solve: solveForm, formalize: formalizeForm, find: findForm, organize: organizeForm }[flow](draft);
    const verb = { solve: L("开始求解", "Start solving"), formalize: L("开始形式化", "Start formalizing"),
      find: L("开始找题", "Start finding"), organize: L("开始撰写", "Start writing") }[flow];
    queueMicrotask(updateStart);
    return [
      head(),
      h("div.pipeline", stage("find"), arrow(), stage("solve"), arrow(), stage("formalize"), arrow(), stage("organize")),
      h("div.composer",
        h("div.stack", form, isTeam(flow) ? teamPanel(flow, draft) : assistantPanel(flow, draft), budgetPanel(flow, draft)),
        // The summary stays in view beside the form, with the start button and why it waits.
        h("aside.composer-side",
          panel({ title: L("任务概要", "Summary"), cls: "submit-card" },
            h("div#start-summary.summary-list", summary(flow, draft)),
            h("div#start-error.notice.bad", { hidden: true, role: "alert" }),
            h("button#start.btn.primary.block", { type: "button", onclick: start }, icon("play"), verb),
            h("div#start-reason.submit-reason", { role: "status" })))),
    ];
  };

  /** Called from a Find shortlist: carry the chosen problem and its dossier into Solve. */
  MathARCS.chooseProblem = function chooseProblem(problem, discovery) {
    const draft = draftOf("solve");
    Object.assign(draft, { mode: "saved", problem_id: problem.id, discovery: discovery || null });
    state.draft.workflow = "solve";
    go("new");
  };
  MathARCS.prepare = function prepare(flow, runId) {
    const draft = draftOf(flow);
    Object.assign(draft, { from_run: runId }, flow === "formalize" ? { mode: "run" } : {});
    state.draft.workflow = flow;
    go("new");
  };

  MathARCS.views.problems = function problems() {
    const rows = state.problems.map((problem) => {
      const [status, tone] = labels.status(problem.status);
      return h("div.item.problem", { dataset: { problem: problem.id } },
        h("div.problem-row",
          h("span.avatar", icon("book")),
          h("div.problem-main", h("h3", problem.title),
            h("div.hint", [problem.field !== "unknown" ? problem.field : null, problem.id].filter(Boolean).join(" · "))),
          h("div.problem-side",
            h(`span.chip${tone ? "." + tone : ""}`, { title: problem.status }, status),
            h("button.btn.sm", { type: "button", onclick: () => MathARCS.chooseProblem(problem) }, L("求解这个问题", "Solve this"), icon("arrow")))),
        fold(`problem-${problem.id}`, L("陈述与出处", "Statement and source"),
          h("div.code", problem.statement),
          problem.source_url ? h("p.hint", safeLink(problem.source_url)) : null));
    });
    return [
      pageHead({ title: L("问题库", "Problems"),
        desc: L("找题任务选出的问题、你输入过的问题和用 matharcs add 导入的问题都保存在这里。", "Problems chosen by Find, typed by you, or imported with matharcs add are kept here.") }),
      rows.length ? panel({ title: L("全部问题", "All problems"), extra: h("span.num", String(rows.length)), flush: true }, h("div.problem-list", rows))
        : empty({ card: true, icon: "book", title: L("还没有保存的问题", "No saved problems yet"), text: L("在“新建任务”中输入一个问题，或先运行找题。", "Type a problem under New task, or run Find first."),
          action: h("button.btn.primary", { type: "button", onclick: () => go("new") }, icon("plus"), L("新建任务", "New task")) }),
    ];
  };
})();
