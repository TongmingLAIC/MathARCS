"use strict";
/* Run history and one run's record: evidence first, then team, results, activity. */

(() => {
  const { state, L, h, api, toast, field, fold, go, safeLink, labels, compact, number, when, minutes } = MathARCS;
  const chip = ([label, tone]) => h(`span.chip${tone ? "." + tone : ""}`, label);
  const stateChip = (run) => {
    if (run.busy && run.worker_state === "queued") return h("span.chip.warn", L("排队中", "Queued"));
    if (!run.busy && run.worker_state === "interrupted") return h("span.chip.warn", L("执行中断", "Interrupted"));
    const [label, tone] = labels.state(run.state);
    return h(`span.chip${run.busy && tone === "live" ? ".accent.live" : tone && tone !== "live" ? "." + tone : ""}`, label);
  };
  const list = (items) => (items?.length ? h("ul.prose", items.map((item) => h("li", item))) : null);
  // A research seat's state; "limited" sits out after its account reached its usage limit.
  const WORKER = {
    running: () => [L("工作中", "working"), "accent.live"], completed: () => [L("已返回", "returned"), ""],
    interrupted: () => [L("中断", "interrupted"), "warn"], limited: () => [L("额度已用完", "usage limit reached"), "warn"],
  };
  const workerChip = (value) => { const [label, tone] = WORKER[value]?.() || [value, ""]; return h(`span.chip${tone ? "." + tone : ""}`, label); };

  // ---------- History ----------
  function groups() {
    const map = new Map();
    for (const run of [...state.runs].reverse()) {
      const key = run.problem_key || run.id;
      if (!map.has(key)) map.set(key, { key, title: run.title, runs: [], latest: run.updated_at });
      const group = map.get(key);
      group.runs.push(run);
      if (run.updated_at > group.latest) group.latest = run.updated_at;
    }
    return [...map.values()].sort((a, b) => (a.latest < b.latest ? 1 : -1));
  }
  function matches(run, title) {
    const filter = state.filter;
    const status = filter === "all" || (filter === "running" && run.busy)
      || (filter === "finished" && run.state === "COMPLETED" && !run.busy)
      || (filter === "attention" && !run.busy && (run.last_error || ["FAILED", "RATE_LIMITED", "PAUSED"].includes(run.state)));
    const query = state.search.trim().toLocaleLowerCase();
    return status && (!query || [title, run.title, run.id, run.workflow].join(" ").toLocaleLowerCase().includes(query));
  }
  function history() {
    const sections = [];
    for (const group of groups()) {
      const visible = group.runs.filter((run) => matches(run, group.title));
      if (!visible.length) continue;
      const order = (run) => labels.order.indexOf(run.workflow);
      sections.push(h("div.run-group", h("h4", { title: group.title }, group.title),
        [...visible].sort((a, b) => order(a) - order(b) || (a.created_at < b.created_at ? -1 : 1)).map((run) => {
          const info = labels.workflow(run.workflow);
          return h(`button.run-item${run.id === state.route.id ? ".active" : ""}`, { type: "button", onclick: () => go("runs", run.id) },
            h(`span.wf.${run.workflow}`, info.letter), h("span", info.name), stateChip(run), h("span.when", when(run.updated_at)));
        })));
    }
    const filters = [["all", L("全部", "All")], ["running", L("运行中", "Running")], ["attention", L("需处理", "Attention")], ["finished", L("已结束", "Finished")]];
    // Rebuilding during IME composition would break Chinese input; wait for it to end.
    const search = h("input", { type: "search", placeholder: L("搜索标题或编号", "Search title or ID"), value: state.search,
      oninput: (event) => { state.search = search.value; if (!event.isComposing) MathARCS.render(); },
      oncompositionend: () => { state.search = search.value; MathARCS.render(); } });
    search.dataset.field = "history-search";
    return h("div.card",
      h("div.card-pad.stack-sm", search,
        h("div.seg", filters.map(([key, label]) => h("button", { type: "button", class: state.filter === key ? "active" : "", onclick: () => { state.filter = key; MathARCS.render(); } }, label)))),
      sections.length ? h("div.run-list", { dataset: { scroll: "runs" } }, sections)
        : h("div.empty", h("strong", state.runs.length ? L("没有匹配的任务", "No matching tasks") : L("还没有任务", "No tasks yet")),
          state.runs.length ? L("换个筛选条件试试。", "Try another filter.") : L("到工作台启动第一个任务。", "Start your first task on the workbench.")));
  }

  // ---------- Detail pieces ----------
  function ladder(run) {
    const steps = run.outcome?.ladder || [];
    if (!steps.length) return null;
    return h("div.ladder", steps.map((step) => {
      const [title, hint] = labels.rung(step.step);
      return h(`div.rung${step.reached ? ".reached" : ""}`, h("strong", title), hint);
    }));
  }
  function teamTable(run) {
    const team = run.settings.team;
    if (!team.seats) return h("dl.kv", h("dt", L("助手", "Assistant")), h("dd", `${team.agent} · ${team.mode} · ${team.model || L("服务默认", "provider default")}`));
    return h("div.stack-sm",
      h("table.table", h("thead", h("tr", [L("席位", "Seat"), L("池中智能体", "Pool agent"), L("通道", "Transport"), L("模型", "Model"), L("推理强度", "Effort")].map((label) => h("th", label)))),
        h("tbody", team.seats.map((seat) => h("tr", h("td", h("code", seat.id)), h("td", seat.agent || "—"), h("td", seat.mode),
          h("td", seat.model || L("服务默认", "provider default")), h("td", seat.reasoning_effort || "—"))))),
      h("p.hint", team.supervisor_route
        ? L(`主管：独立智能体 ${team.supervisor || ""}（${team.supervisor_route.model || team.supervisor_route.mode}）`, `Supervisor: dedicated agent ${team.supervisor || ""} (${team.supervisor_route.model || team.supervisor_route.mode})`)
        : L("主管：1 号席位的智能体，在独立会话中、于其研究间隙进行。", "Supervisor: seat 1's agent, in a separate conversation between its own turns.")));
  }
  function checkBlock(check) {
    if (!check) return null;
    const tone = check.passed ? "ok" : check.status === "UNAVAILABLE" || check.status === "NOT_RUN" ? "warn" : "bad";
    return h("div.stack-sm",
      h(`div.notice.${tone}`, `${L("控制器 Lean 检验", "Controller Lean check")}: ${check.status}`
        + (check.reason ? ` — ${check.reason}` : "") + (check.lean_version ? `\n${check.lean_version}` : "")
        + (check.placeholders ? `\n${L("源码中发现占位符", "Placeholders found in sources")}: ${check.placeholders}` : "")),
      check.declarations.length ? h("table.table", h("thead", h("tr", h("th", L("定理", "Theorem")), h("th", L("内核所见的类型", "Type as the kernel saw it")), h("th", L("依赖公理", "Axioms")))),
        h("tbody", check.declarations.map((item) => h("tr", h("td", h("code", item.name)), h("td", h("code", item.type)), h("td", item.axioms.join(", ") || L("无", "none")))))) : null);
  }
  function candidateCard(run, candidate, accepted, review) {
    const formal = candidate.formal;
    const receipt = formal?.receipt || {};
    const check = formal ? {
      status: receipt.status || "NOT_RUN", reason: receipt.reason, passed: receipt.status === "KERNEL_REPLAYED", lean_version: receipt.lean_version,
      declarations: (receipt.declarations || []).map((item) => ({ name: item.name, type: item.type || "", axioms: item.axioms || [] })),
      placeholders: receipt.source_scan?.placeholders?.length || 0,
    } : null;
    return h(`div.item${accepted ? ".accepted" : ""}`, h("div.stack-sm",
      h("div.spread", h("div.row", chip(labels.level(candidate.level)), h("span.chip", candidate.scope),
        accepted ? h("span.chip.ok", L("本任务采纳的版本", "Accepted version")) : null,
        candidate.author ? h("span.hint", L(`席位 ${candidate.author.seat} · 组 ${candidate.author.group}`, `seat ${candidate.author.seat} · group ${candidate.author.group}`)) : null), h("code.hint", candidate.id)),
      formal ? [h("div.hint", L("Lean 陈述", "Lean statement")), h("div.code", formal.statement)] : h("div.prose", candidate.claim),
      candidate.remaining_obligations.length ? [h("div.hint", L("尚未完成的义务", "Remaining obligations")), list(candidate.remaining_obligations)] : null,
      checkBlock(check),
      formal?.alignment.length ? fold(`${candidate.id}-alignment`, L("形式化者声称的对应关系（待核对）", "Correspondence claimed by the formalizer (to be verified)"),
        h("table.table", h("thead", h("tr", [L("方面", "Facet"), L("原题", "Original"), "Lean", L("自评", "Self-assessment")].map((label) => h("th", label)))),
          h("tbody", formal.alignment.map((item) => h("tr", h("td", item.facet), h("td", item.original), h("td", h("code", item.formal)), h("td", item.assessment)))))) : null,
      formal ? h("div.row", formal.files.map((file) => h("a.btn.sm", {
        href: `/api/runs/${run.id}/formal-source?candidate=${encodeURIComponent(candidate.id)}&path=${encodeURIComponent(file.path)}`, download: file.path.split("/").pop(),
      }, `${file.path} ↓`))) : fold(`${candidate.id}-proof`, L("提交的证明全文", "Proof as submitted"),
        candidate.assumptions.length ? [h("div.hint", L("假设", "Assumptions")), list(candidate.assumptions)] : null, h("div.code", candidate.proof)),
      review ? h("div.notice", `${L("主管审查", "Supervisor review")}: ${review.verdict} · ${L("对原题的覆盖", "coverage of the original problem")}: ${review.original_problem_coverage}\n${review.rationale}`) : h("div.hint", L("主管尚未审查这一版本。", "The supervisor has not reviewed this version."))));
  }
  function overview(run) {
    const usage = run.usage, team = run.settings.team, outcome = run.outcome || {};
    const facts = [
      [team.seats ? L("席位", "Seats") : L("助手", "Assistant"), team.seats ? team.seats.length : team.agent],
      [L("已用时间", "Active time"), `${minutes(run.elapsed_seconds)} / ${run.settings.budget_minutes} min`],
      [L("模型调用", "Model calls"), `${run.iteration} / ${run.settings.max_iterations}`],
      [L("输入 token", "Tokens in"), compact(usage.input_tokens)], [L("输出 token", "Tokens out"), compact(usage.output_tokens)],
    ];
    const candidate = outcome.candidate;
    return h("div.stack",
      h("div.facts", facts.map(([label, value]) => h("div.fact", h("span", label), h("strong", String(value))))),
      candidate ? h("div.card.card-pad.stack-sm", h("div.spread", h("h3", outcome.accepted ? L("采纳的结果", "Accepted result") : L("最新提交（未采纳）", "Latest submission (not accepted)")),
        h("div.row", chip(labels.level(candidate.level)), h("span.chip", candidate.scope))),
        candidate.kind === "formal" ? h("div.code", candidate.claim) : h("div.prose", candidate.claim + (candidate.claim_truncated ? " …" : "")),
        candidate.remaining_obligations_count ? [h("div.hint", L("尚未完成的义务", "Remaining obligations")), list(candidate.remaining_obligations)] : null,
        checkBlock(candidate.check),
        h("button.btn.ghost.sm", { type: "button", onclick: () => { state.tab = "results"; MathARCS.render(); } }, L("查看全部提交 →", "All submissions →"))) : null,
      h("div.card.card-pad.stack-sm", h("h3", L("参与的智能体", "Agents")), teamTable(run)),
      run.problem ? h("div.card.card-pad.stack-sm", h("h3", L("问题", "Problem")), h("div.code", run.problem.statement),
        run.problem.source_url ? h("p.hint", safeLink(run.problem.source_url)) : null) : null,
      run.source_run_id ? h("p.hint", L("输入来自任务 ", "Input from task "), h("button.btn.ghost.sm", { type: "button", onclick: () => go("runs", run.source_run_id) }, run.source_run_id)) : null);
  }
  function teamTab(run) {
    const team = run.team;
    if (!team) return h("div.empty", L("这是单智能体助手任务。", "This is a single-assistant task."));
    const theorems = team.messages.filter((message) => message.kind !== "intent");
    // Each seat's own window: its workspace and its turns as they happen, in a new tab.
    const seatWindow = (seat, label) => h("a.btn.sm", { href: `#/runs/${run.id}/agents/${seat}`, target: "_blank", rel: "noopener" }, label);
    return h("div.stack",
      h("div.row", h("span.chip", `${L("阶段", "Phase")}: ${team.campaign.phase}`), h("span.chip", `${L("调度轮次", "Rounds")}: ${team.rounds}`),
        team.supervisor_running ? h("span.chip.accent.live", L("主管审查中", "Supervisor reviewing")) : null,
        team.campaign.review_requested ? h("span.chip.warn", L("等待主管审查", "Review pending")) : null,
        seatWindow("supervisor", L("主管窗口 ↗", "Supervisor window ↗"))),
      team.campaign.summary ? h("div.card.card-pad.stack-sm", h("h3", L("主管综合意见", "Supervisor synthesis")), h("div.prose", team.campaign.summary)) : null,
      h("div.worker-grid", team.workers.map((worker) => h("div.item", h("div.stack-sm",
        h("div.spread", h("h4", worker.label), workerChip(worker.state)),
        h("div.hint", [worker.model, `${L("小组", "group")} ${worker.group}`, `${worker.turns} ${L("轮", "turns")}`].filter(Boolean).join(" · ")),
        h("div.hint", worker.objective),
        worker.progress?.text ? fold(`${run.id}-${worker.id}-progress`, L("最近输出", "Latest output"), h("div.code", worker.progress.text.slice(-4000))) : null,
        h("div.row", seatWindow(worker.id, L("打开窗口 ↗", "Open window ↗"))))))),
      h("div.card.card-pad.stack-sm", h("h3", `${L("证明板", "Proof board")} · ${theorems.length}`),
        theorems.length ? h("table.table", h("thead", h("tr", [L("条目", "Entry"), L("类型", "Kind"), L("作者", "Author"), L("状态", "Standing")].map((label) => h("th", label)))),
          h("tbody", theorems.slice(-80).reverse().map((message) => h("tr", h("td", message.title), h("td", message.kind), h("td", message.author), h("td", chip(labels.standing(message.standing)))))))
          : h("div.hint", L("还没有发布的条目。", "Nothing has been published yet."))),
      h("div.card.card-pad.stack-sm", h("h3", L("返回信号", "Return signals")),
        team.campaign.signals.length ? h("div.timeline", [...team.campaign.signals].reverse().map((signal) => h("div.event", h("span", h("code", signal.worker_id)),
          h("span", chip(labels.signal(signal.status)), signal.mechanical_check ? h("span.chip", `Lean: ${signal.mechanical_check}`) : null, ` ${signal.summary || ""}`))))
          : h("div.hint", L("研究者尚未返回。", "No worker has returned yet."))));
  }
  function problemCard(run, problem) {
    const binding = run.shortlist_bindings?.[problem.id];
    return h("div.item", h("div.stack-sm",
      h("div.spread", h("h4", problem.title), h("span.chip", problem.status)),
      h("div.hint", [`${L("难度", "Difficulty")}: ${problem.difficulty_estimate}`, `${L("Lean 可行性", "Lean feasibility")}: ${problem.lean_feasibility}`].join(" · ")),
      problem.selection_reason ? h("div.prose", problem.selection_reason) : null,
      fold(`${run.id}-${problem.id}`, L("陈述、出处与证据缺口", "Statement, source and evidence gaps"), h("div.code", problem.statement),
        problem.source_url ? h("p.hint", safeLink(problem.source_url)) : null,
        problem.evidence_assessment?.reasons?.length ? [h("div.hint", L("状态证据缺口", "Status-evidence gaps")), list(problem.evidence_assessment.reasons)] : null,
        problem.known_obstacles?.length ? [h("div.hint", L("已知障碍", "Known obstacles")), list(problem.known_obstacles)] : null),
      h("div.row", h("button.btn.sm", { type: "button", disabled: run.busy || !binding,
        onclick: () => MathARCS.chooseProblem(problem, { runId: run.id, problem, sha256: binding }) }, L("选择并求解 →", "Choose and solve →")))));
  }
  function manuscript(run) {
    const report = run.organized;
    if (!report?.languages?.length) return h("div.empty", h("strong", L("论文稿尚未生成", "The manuscript is not ready yet")));
    const link = (format, language, label) => h("a.btn.sm", { href: `/api/runs/${run.id}/organized?format=${format}${language ? `&language=${language}` : ""}`, download: "" }, label);
    return h("div.stack",
      h("div.grid-2", ["zh", "en"].map((language) => {
        const edition = report.reports[language];
        return h("div.item", h("div.stack-sm", h("h4", language === "zh" ? "中文稿" : "English manuscript"),
          edition?.markdown_available ? h("div.row", link("markdown", language, "Markdown ↓"), edition.pdf_available ? link("pdf", language, "PDF ↓") : null) : h("div.hint", L("缺失", "Missing")),
          edition && !edition.pdf_available ? h("div.notice.warn", edition.pdf_error || L("PDF 尚未生成。", "The PDF is not ready.")) : null));
      })),
      h("div.row", link("bundle", null, L("全部材料 ZIP ↓", "All materials ZIP ↓")), link("public_bundle", null, L("脱敏文本包 ↓", "Redacted text bundle ↓")),
        h("button.btn.sm", { type: "button", disabled: run.busy, onclick: async () => {
          try { await api(`/api/runs/${run.id}/organized`, {}); toast(L("已重新导出。", "Re-exported.")); MathARCS.refresh(); } catch (error) { toast(error.message); }
        } }, L("重新导出 PDF", "Re-export PDFs"))),
      report.latex_files.length ? h("p.hint", `LaTeX: ${report.latex_files.join(", ")} ${L("（包含在材料 ZIP 中）", "(inside the materials ZIP)")}`) : null,
      h("p.hint", L("每份稿件开头是控制器生成的证据声明。脱敏包用于公开分享；原始材料包保留原始字节，可能含本机路径。", "Each manuscript opens with the controller's evidence statement. Use the redacted bundle for public sharing; the original bundle preserves bytes and may contain local paths.")));
  }
  function results(run) {
    if (run.workflow === "organize") return manuscript(run);
    if (run.workflow === "find") {
      return run.shortlist.length ? h("div.stack", h("p.hint", L("排序是启发式的，不是成功概率。请自己选择要求解的问题。", "The ranking is a heuristic, not a probability of success. Choose what to solve yourself.")),
        h("div", run.shortlist.map((problem) => problemCard(run, problem))))
        : h("div.empty", h("strong", L("还没有候选清单", "No shortlist yet")));
    }
    const reviews = {};
    for (const review of run.team?.campaign.candidate_reviews || []) reviews[review.candidate_id] = review;
    const accepted = run.team?.campaign.accepted_candidate_id;
    const artifacts = run.artifacts?.items || [];
    return h("div.stack",
      run.candidates.length ? h("div", [...run.candidates].reverse().map((candidate) => candidateCard(run, candidate, candidate.id === accepted, reviews[candidate.id])))
        : h("div.empty", h("strong", L("还没有提交的结果", "Nothing has been submitted yet"))),
      artifacts.length ? fold(`${run.id}-artifacts`, `${L("工作区中的证明与 Lean 文件", "Proof and Lean files in the workspaces")} · ${artifacts.length}`,
        h("div.stack-sm", artifacts.map((file) => file.downloadable
          ? h("a", { href: `/api/runs/${run.id}/artifact?path=${encodeURIComponent(file.path)}`, download: file.path.split("/").pop() }, `${file.path} · ${number(file.size)} B`)
          : h("span.hint", `${file.path} · ${L("过大", "too large")}`)))) : null);
  }
  function activity(run) {
    return h("div.stack",
      h("div.card.card-pad.stack-sm", h("div.spread", h("h3", L("最近可见输出", "Latest visible output")),
        h("a.btn.sm", { href: `/api/runs/${run.id}/activity`, download: "activity.jsonl" }, L("下载活动记录 ↓", "Download activity ↓"))),
        h("div.code", { dataset: { scroll: "progress" } }, run.progress.text || L("暂无输出。", "No output yet."))),
      h("div.card.card-pad.stack-sm", h("h3", L("检查点事件", "Checkpoint events")),
        h("div.timeline", run.events.map((event) => h("div.event", h("time", when(event.time)), h("span", `${event.event}${event.error ? ` · ${event.error}` : ""}`))))));
  }
  function resumeForm(run) {
    // Bound to state so a background refresh never discards what was typed.
    const draft = state.resumeDraft = state.resumeDraft?.id === run.id ? state.resumeDraft : { id: run.id, message: "", budget: "", calls: "" };
    const bound = (key, node) => { node.value = draft[key]; node.dataset.field = `resume-${key}`; node.addEventListener("input", () => { draft[key] = node.value; }); return node; };
    const error = h("div.notice.bad", { hidden: true });
    return h("div.card.card-pad.stack", h("h3", L("继续任务", "Continue this task")),
      field(L("补充方向", "Additional direction"), bound("message", h("textarea", { rows: 3, maxLength: 30000,
        placeholder: L("补充方向或要求。已保存的智能体与账号不会改变。", "Add direction. The saved agents and accounts never change.") })), run.state !== "COMPLETED" || run.ended_at_limit),
      h("div.grid-2",
        field(L("新的总时间上限（分钟）", "New total time limit (minutes)"), bound("budget", h("input", { type: "number", min: 0.1, step: "any", placeholder: String(run.settings.budget_minutes) })), true),
        field(L("新的总调用上限", "New total call limit"), bound("calls", h("input", { type: "number", min: 1, placeholder: String(run.settings.max_iterations) })), true)),
      h("p.hint", L("这里填的是新的总量，不是追加量。", "These are new totals, not additions.")),
      run.state === "COMPLETED" ? h("p.hint", run.ended_at_limit
        ? L("任务在时间或调用上限处结束：把对应上限提高到已用量之上即可继续，方向可以不填。", "This task ended at its time or call limit: raise that limit above what is already used to continue it. A direction is optional.")
        : run.team?.campaign.accepted_candidate_id
        ? L("任务已结束，给出新的方向才会继续。已采纳的结果保留在记录中，主管会结合新方向重新判断。", "This task has ended and continues only with a new direction. The accepted result stays on record; the supervisor decides again with the direction in view.")
        : L("任务已结束，给出新的方向才会继续。", "This task has ended and continues only with a new direction.")) : null,
      error,
      h("div.row", h("button.btn.primary", { type: "button", onclick: async () => {
        const body = {};
        if (draft.message.trim()) body.message = draft.message.trim();
        if (draft.budget) body.budget_minutes = Number(draft.budget);
        if (draft.calls) body.max_iterations = Number(draft.calls);
        try { await api(`/api/runs/${run.id}/resume`, body); state.resuming = false; state.resumeDraft = null; toast(L("已继续。", "Resumed.")); await MathARCS.refresh(); MathARCS.render(); }
        catch (problem) { error.textContent = problem.message; error.hidden = false; }
      } }, L("继续", "Continue")), h("button.btn", { type: "button", onclick: () => { state.resuming = false; MathARCS.render(); } }, L("取消", "Cancel"))));
  }
  function detail(run) {
    const info = labels.workflow(run.workflow);
    const tabs = [["overview", L("概览", "Overview")], ...(run.team ? [["team", L("团队与证明板", "Team & board")]] : []),
      ["results", L("结果", "Results")], ["activity", L("活动", "Activity")], ["record", L("实验记录", "Record")]];
    if (!tabs.some(([key]) => key === state.tab)) state.tab = "overview";
    const notes = [run.last_error ? h("div.notice.bad", run.last_error) : null,
      !run.busy && run.worker?.error ? h("div.notice.warn", run.worker.error) : null,
      run.stop_reason && run.stop_reason !== run.last_error ? h(`div.notice${run.state === "COMPLETED" ? "" : ".warn"}`, labels.outcome(run.stop_reason)) : null,
      run.human_messages ? h("div.notice.warn", L(`本次运行中有 ${run.human_messages} 条人工消息送达智能体：结果不是在没有人工参与的情况下产生的。`,
        `${run.human_messages} human message(s) reached the agents during this run: its results were not produced without human input.`)) : null];
    const body = { overview, team: teamTab, results, activity,
      record: (item) => h("div.stack-sm", h("div.row", h("a.btn.sm", { href: `/api/runs/${item.id}/report`, download: `${item.id}.md` }, L("下载记录 ↓", "Download record ↓"))), h("div.code", item.report.text || L("暂无记录。", "No record yet."))) }[state.tab](run);
    return h("div.card.card-pad",
      h("div.detail-head", h("div.stack-sm", h("div.row", h(`span.wf.${run.workflow}`, info.letter), h("span.hint", `${info.name} · ${run.id}`), stateChip(run)), h("h2", run.title)),
        h("div.row",
          run.busy ? h("button.btn.danger", { type: "button", disabled: run.stop_requested, onclick: async () => {
            try { await api(`/api/runs/${run.id}/stop`, {}); toast(L("已请求停止，检查点会保留。", "Stop requested; the checkpoint is kept.")); MathARCS.refresh(); } catch (error) { toast(error.message); }
          } }, run.stop_requested ? L("正在停止…", "Stopping…") : L("停止", "Stop")) : h("button.btn", { type: "button", onclick: () => { state.resuming = !state.resuming; MathARCS.render(); } }, L("继续 / 补充方向", "Resume / add direction")),
          // Only an accepted proof is offered as the obvious next step; a partial one is a plain option.
          run.can_formalize ? h(`button.btn${run.outcome?.accepted ? ".primary" : ""}`, { type: "button", onclick: () => MathARCS.prepare("formalize", run.id) },
            run.outcome?.accepted ? L("形式化这个结果 →", "Formalize this →") : L("形式化最新提交 →", "Formalize the latest submission →")) : null,
          run.can_organize ? h("button.btn", { type: "button", onclick: () => MathARCS.prepare("organize", run.id) }, L("整理成文 →", "Write up →")) : null)),
      ladder(run), notes, state.resuming && !run.busy ? resumeForm(run) : null,
      h("div.tabs", { role: "tablist" }, tabs.map(([key, label]) => h("button", { type: "button", role: "tab", class: state.tab === key ? "active" : "", "aria-selected": String(state.tab === key),
        onclick: () => { state.tab = key; MathARCS.render(); } }, label))),
      body);
  }

  MathARCS.views.runs = function runs() {
    const run = state.detail && state.detail.id === state.route.id ? state.detail : null;
    return [
      h("div.page-head", h("div", h("h1", L("运行记录", "Runs")),
        h("p", L("每次运行都是一条实验记录：冻结的输入、参与的智能体、用量与结果。同一问题的各阶段归在一起。", "Every run is an experiment record: frozen inputs, the agents involved, usage and outcome. Stages of the same problem are grouped.")))),
      state.legacyRuns ? h("div.notice.warn", L(`有 ${state.legacyRuns} 条由旧版本保存的任务未列出；其文件仍在 runs/ 目录中，未被迁移或修改。`, `${state.legacyRuns} task(s) saved by an earlier version are not listed; their files remain under runs/, unmigrated and unchanged.`)) : null,
      h("div.runs-layout", history(), run ? detail(run)
        : h("div.card.empty", h("strong", state.route.id ? L("正在读取…", "Loading…") : L("选择左侧的一条任务", "Select a task on the left")))),
    ];
  };
})();
