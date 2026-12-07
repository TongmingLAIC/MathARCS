"use strict";
/* The overview, the run history and one run's record: evidence first, then team, results, activity. */

(() => {
  const { state, L, h, icon, api, toast, copy, field, fold, go, safeLink, labels, compact, number, when, minutes, badge, stat, panel, pageHead, empty } = MathARCS;
  const chip = ([label, tone]) => h(`span.chip${tone ? "." + tone : ""}`, label);
  /** An evidence level as the controller set it; a model's opinion never looks like a machine fact. */
  const levelTag = (level) => { const [label, tone, glyph] = labels.level(level); return h(`span.chip${tone ? "." + tone : ""}`, { title: level }, icon(glyph), label); };
  const scopeTag = (scope) => h("span.chip.outline", { title: scope }, labels.scope(scope));
  /** The controller's own Lean check of one submission, in one word (i18n.js): a machine fact,
   * with its shield, only when it passed. */
  const checkTag = (status) => {
    const [word, tone] = labels.checkVerdict(status);
    return h(`span.chip.${tone}`, { title: `${labels.check(status)} · ${status}` }, tone === "ok" ? icon("shield") : null, `Lean · ${word}`);
  };
  const stateBadge = (run) => {
    if (run.busy && run.worker_state === "queued") return badge(L("排队中", "Queued"), "warn");
    if (!run.busy && run.worker_state === "interrupted") return badge(L("执行中断", "Interrupted"), "warn");
    const [label, tone] = labels.state(run.state);
    return badge(label, run.busy && tone === "live" ? "accent" : tone && tone !== "live" ? tone : "", run.busy && tone === "live");
  };
  const list = (items) => (items?.length ? h("ul.prose", items.map((item) => h("li", item))) : null);
  /** A table that scrolls sideways where it is wider than its column; a key, unique on the page,
   * keeps that scroll across polls (core.js mount). */
  const table = (heads, rows, cls, key) => h("div.table-wrap", { dataset: key ? { scroll: key } : null },
    h(`table.table${cls ? "." + cls : ""}`, h("thead", h("tr", heads.map((label) => h("th", label)))), h("tbody", rows)));
  // A research seat's state; "limited" sits out after its account reached its usage limit.
  const WORKER = {
    running: () => [L("工作中", "working"), "accent", true], completed: () => [L("已返回", "returned"), ""],
    interrupted: () => [L("中断", "interrupted"), "warn"], limited: () => [L("额度已用完", "usage limit reached"), "warn"],
  };
  const workerBadge = (value) => { const [label, tone, live] = WORKER[value]?.() || [value, ""]; return badge(label, tone, live); };

  /** The ladder in miniature for the run list: one pip per rung, filled once reached. They are
   * neutral: whose word each rung is, is said in words (here and on the ladder), not by colour. */
  function pips(run) {
    const steps = run.outcome?.ladder || [];
    if (!steps.length) return null;
    const words = steps.map((step) => `${labels.rung(step.step)[0]} ${step.reached ? "✓" : "—"}`).join(" · ");
    return h("span.pips", { role: "img", "aria-label": `${L("证据阶梯：", "Evidence ladder: ")}${words}`, title: words },
      steps.map((step) => h(`span.pip.k-${labels.rung(step.step)[2]}${step.reached ? ".on" : ""}`)));
  }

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
  /** A run that stopped short and waits for a person: an error, an interrupted worker, a pause or
   * a rate limit. The list's "Attention" filter and the overview count the same runs. */
  const attention = (run) => !run.busy && Boolean(run.last_error || run.worker_state === "interrupted"
    || ["FAILED", "RATE_LIMITED", "PAUSED"].includes(run.state));
  function matches(run, title, filter = state.filter) {
    const status = filter === "all" || (filter === "running" && run.busy)
      || (filter === "finished" && run.state === "COMPLETED" && !run.busy)
      || (filter === "attention" && attention(run));
    const query = state.search.trim().toLocaleLowerCase();
    return status && (!query || [title, run.title, run.id, run.workflow].join(" ").toLocaleLowerCase().includes(query));
  }
  /** Each run's group title, which the search reads too. */
  const titles = () => new Map(groups().flatMap((group) => group.runs.map((run) => [run.id, group.title])));
  /** The most recently updated run the list shows (app.js opens it); none when nothing matches. */
  MathARCS.firstListed = function firstListed() {
    const named = titles();
    return state.runs.find((run) => matches(run, named.get(run.id))) || null;
  };
  /** Whether the list shows this run under its filter and search (app.js clears them when not). */
  MathARCS.listed = function listed(id) {
    const run = state.runs.find((item) => item.id === id);
    return Boolean(run) && matches(run, titles().get(id));
  };
  function history() {
    const sections = [], all = groups();
    for (const group of all) {
      const visible = group.runs.filter((run) => matches(run, group.title));
      if (!visible.length) continue;
      const order = (run) => labels.order.indexOf(run.workflow);
      sections.push(h("div.run-group", h("div.run-group-head", h("h3", { title: group.title }, group.title), h("span.num", String(visible.length))),
        [...visible].sort((a, b) => order(a) - order(b) || (a.created_at < b.created_at ? -1 : 1)).map((run) => {
          const info = labels.workflow(run.workflow);
          return h(`button.run-item${run.id === state.route.id ? ".active" : ""}`, { type: "button", dataset: { run: run.id }, onclick: () => go("runs", run.id), title: run.id },
            h(`span.wf.${run.workflow}`, icon(info.icon)), h("span.run-item-name", info.name), stateBadge(run), pips(run), h("span.when", when(run.updated_at)));
        })));
    }
    // Each filter says how many runs it holds (with the search applied), so what needs a look is seen first.
    const counted = (key) => all.reduce((sum, group) => sum + group.runs.filter((run) => matches(run, group.title, key)).length, 0);
    const filters = [["all", L("全部", "All")], ["running", L("运行中", "Running")], ["attention", L("待处理", "Attention")], ["finished", L("已结束", "Finished")]];
    // Rebuilding during IME composition would break Chinese input; wait for it to end.
    const search = h("input", { type: "search", placeholder: L("搜索标题或编号", "Search title or ID"), value: state.search,
      oninput: (event) => { state.search = search.value; if (!event.isComposing) MathARCS.render(); },
      oncompositionend: () => { state.search = search.value; MathARCS.render(); } });
    search.dataset.field = "history-search";
    search.setAttribute("aria-label", L("搜索任务", "Search tasks"));
    return h("div.card.run-panel",
      h("h2.sr-only", L("任务列表", "Task list")),
      h("div.run-tools", h("div.search", icon("search"), search),
        h("div.seg.seg-block", { role: "group", "aria-label": L("按状态筛选", "Filter by state") }, filters.map(([key, label]) => {
          const count = counted(key);
          const button = h("button", { type: "button", class: `${state.filter === key ? "active" : ""}${key === "attention" && count ? " alert" : ""}`, "aria-pressed": String(state.filter === key),
            onclick: () => { state.filter = key; MathARCS.render(); } }, h("span", label), h("span.seg-count", String(count)));
          button.dataset.filter = key;
          return button;
        }))),
      // Shown only once there are runs (views.runs), so an empty list means nothing matches.
      sections.length ? h("div.run-list", { dataset: { scroll: "runs" } }, sections)
        : empty({ icon: "search", title: L("没有匹配的任务", "No matching tasks"), text: L("换个筛选条件或搜索词试试。", "Try another filter or search.") }));
  }

  // ---------- Detail pieces ----------
  /** Each rung shows its own state; a reached rung never implies the one before it. The colour,
   * the icon and the tag say whose word it is; the human rung is always shown, never filled here. */
  function ladder(run) {
    const steps = run.outcome?.ladder || [];
    if (!steps.length) return null;
    return h("div.evidence",
      h("div.evidence-head", h("span.evidence-title", L("证据阶梯", "Evidence ladder")),
        h("span.evidence-note", L("已达到的每一级都由控制器依据记录的事实判定；措辞与格式不会提升等级。", "Every reached rung is set by the controller from recorded facts; wording and formatting never raise a level."))),
      h("ol.ladder", steps.map((step, index) => {
        const [title, hint, kind] = labels.rung(step.step), next = steps[index + 1];
        const reached = step.reached ? L("已达到", "Reached") : kind === "human" ? L("由你判断", "Yours to judge") : L("未达到", "Not reached");
        return h(`li.rung.k-${kind}${step.reached ? ".reached" : ""}${step.reached && next?.reached ? ".linked" : ""}`, { title: `${title} · ${reached}` },
          h("span.rung-node", { "aria-hidden": "true" }, step.reached ? icon("check") : kind === "human" ? icon("user") : String(index + 1)),
          h("div.rung-text", h("strong", title), h("span.rung-hint", hint),
            h("span.rung-kind", icon(labels.evidenceIcon(kind)), labels.evidence(kind)),
            h("span.sr-only", reached)));
      })));
  }
  function teamTable(run) {
    const team = run.settings.team;
    if (!team.seats) return h("dl.kv", h("dt", L("助手", "Assistant")), h("dd", `${team.agent} · ${team.mode} · ${team.model || L("服务默认", "provider default")}`));
    return table([L("席位", "Seat"), L("池中智能体", "Pool agent"), L("通道", "Transport"), L("模型", "Model"), L("推理强度", "Effort")],
      team.seats.map((seat) => h("tr", h("td", h("code", seat.id)), h("td", seat.agent || "—"), h("td", seat.mode),
        h("td", seat.model || L("服务默认", "provider default")), h("td", seat.reasoning_effort || "—"))), null, "seats");
  }
  function supervisorNote(run) {
    const team = run.settings.team;
    if (!team.seats) return null;
    return [icon("review"), team.supervisor_route
      ? L(`主管：独立智能体 ${team.supervisor || ""}（${team.supervisor_route.model || team.supervisor_route.mode}）`, `Supervisor: dedicated agent ${team.supervisor || ""} (${team.supervisor_route.model || team.supervisor_route.mode})`)
      : L("主管：1 号席位的智能体，在独立会话中、于其研究间隙进行。", "Supervisor: seat 1's agent, in a separate conversation between its own turns.")];
  }
  /** The controller's Lean check of one version, as its receipt records it, in the tone of its
   * verdict (i18n.js). It is green, opening with the machine-fact tag and shield, only when the
   * check passed on these exact bytes and the receipt it shows says so too; a check not run yet
   * is a plain note. */
  function checkBlock(check, id) {
    if (!check) return null;
    const [, verdict] = labels.checkVerdict(check.status), fact = check.passed && verdict === "ok";
    const tone = fact ? "ok" : verdict === "ok" ? "bad" : verdict === "outline" ? "" : verdict;
    return h("div.check-block",
      h(`div.notice${tone ? "." + tone : ""}`, fact ? [h("span.chip.ok", icon("shield"), labels.evidence("machine")), " "] : null,
        h("strong", L("控制器 Lean 检验", "Controller Lean check")), `${L("：", ": ")}${labels.check(check.status)} `, h("code", check.status),
        (check.reason ? ` — ${check.reason}` : "") + (check.lean_version ? `\n${check.lean_version}` : "")
        + (check.placeholders ? `\n${L("源码中发现占位符：", "Placeholders found in sources: ")}${check.placeholders}` : "")),
      check.declarations.length ? table([L("定理", "Theorem"), L("内核所见的类型", "Type as the kernel saw it"), L("依赖公理", "Axioms")],
        check.declarations.map((item) => h("tr", h("td", h("code", item.name)), h("td", h("code", item.type)), h("td", item.axioms.join(", ") || L("无", "none")))),
        null, `check-${id}`) : null);
  }
  function reviewBlock(review) {
    const [verdict, tone] = labels.verdict(review.verdict);
    return h("div.review",
      h("div.review-head", h("strong", L("主管审查", "Supervisor review")), h("span.chip.model", icon("bot"), labels.evidence("model")),
        h(`span.chip.outline${tone === "bad" ? ".bad" : tone === "warn" ? ".warn" : ""}`, { title: review.verdict }, verdict),
        h("span.hint", { title: review.original_problem_coverage }, `${L("对原题的覆盖：", "coverage of the original problem: ")}${labels.coverage(review.original_problem_coverage)}`)),
      review.rationale ? h("div.prose", review.rationale) : null);
  }
  function candidateCard(run, candidate, accepted, review) {
    const formal = candidate.formal;
    const receipt = formal?.receipt || {};
    // Passed as the controller set it: its level says the check passed on these exact bytes.
    const check = formal ? {
      status: receipt.status || "NOT_RUN", reason: receipt.reason, passed: candidate.level === "KERNEL_CHECKED", lean_version: receipt.lean_version,
      declarations: (receipt.declarations || []).map((item) => ({ name: item.name, type: item.type || "", axioms: item.axioms || [] })),
      placeholders: receipt.source_scan?.placeholders?.length || 0,
    } : null;
    return h(`div.item.candidate${accepted ? ".accepted" : ""}`,
      h("div.item-head", levelTag(candidate.level), scopeTag(candidate.scope),
        accepted ? h("span.chip.model", icon("check"), L("本任务采纳的版本", "Accepted version")) : null,
        candidate.author ? h("span.hint", L(`席位 ${candidate.author.seat} · 组 ${candidate.author.group}`, `seat ${candidate.author.seat} · group ${candidate.author.group}`)) : null,
        h("code.item-id", candidate.id)),
      h("div.item-body",
        formal ? [h("div.label", L("Lean 陈述", "Lean statement")), h("div.code", formal.statement)] : h("div.prose", candidate.claim),
        candidate.remaining_obligations.length ? [h("div.label", L("尚未完成的义务", "Remaining obligations")), list(candidate.remaining_obligations)] : null,
        checkBlock(check, candidate.id),
        formal?.alignment.length ? fold(`${candidate.id}-alignment`, L("形式化者声称的对应关系（待核对）", "Correspondence claimed by the formalizer (to be verified)"),
          table([L("方面", "Facet"), L("原题", "Original"), "Lean", L("自评", "Self-assessment")],
            formal.alignment.map((item) => h("tr", h("td", item.facet), h("td", item.original), h("td", h("code", item.formal)), h("td", item.assessment))),
            null, `alignment-${candidate.id}`)) : null,
        formal ? h("div.row", formal.files.map((file) => h("a.btn.sm", {
          href: `/api/runs/${run.id}/formal-source?candidate=${encodeURIComponent(candidate.id)}&path=${encodeURIComponent(file.path)}`, download: file.path.split("/").pop(),
        }, icon("download"), file.path))) : fold(`${candidate.id}-proof`, L("提交的证明全文", "Proof as submitted"),
          candidate.assumptions.length ? [h("div.label", L("假设", "Assumptions")), list(candidate.assumptions)] : null, h("div.code", candidate.proof)),
        review ? reviewBlock(review) : h("div.hint", L("主管尚未审查这一版本。", "The supervisor has not reviewed this version."))));
  }
  function overview(run) {
    const usage = run.usage, team = run.settings.team, outcome = run.outcome || {};
    const candidate = outcome.candidate, budget = run.settings.budget_minutes;
    return [
      // What the run used of its limits, then its tokens (the agents are named below). Each pair
      // stays together: one row where there is room, two by two where not, never one figure alone.
      h("div.card.stats.run-stats",
        h("div.stat-pair",
          stat({ label: L("已用时间", "Active time"), value: minutes(run.elapsed_seconds), sub: L(`/ ${budget} 分钟`, `/ ${budget} min`), progress: [run.elapsed_seconds, budget * 60] }),
          stat({ label: L("模型调用", "Model calls"), value: String(run.iteration), sub: `/ ${run.settings.max_iterations}`, progress: [run.iteration, run.settings.max_iterations] })),
        h("div.stat-pair",
          stat({ label: L("输入 token", "Tokens in"), value: compact(usage.input_tokens) }), stat({ label: L("输出 token", "Tokens out"), value: compact(usage.output_tokens) }))),
      candidate ? panel({ title: outcome.accepted ? L("采纳的结果", "Accepted result") : L("最新提交（未采纳）", "Latest submission (not accepted)"), tag: "h3",
        extra: [levelTag(candidate.level), scopeTag(candidate.scope)],
        actions: h("button.btn.ghost.sm", { type: "button", onclick: () => { state.tab = "results"; MathARCS.render(); } }, L("查看全部提交", "All submissions"), icon("arrow")) },
      candidate.kind === "formal" ? h("div.code", candidate.claim) : h("div.prose", candidate.claim + (candidate.claim_truncated ? " …" : "")),
      candidate.remaining_obligations_count ? [h("div.label", L("尚未完成的义务", "Remaining obligations")), list(candidate.remaining_obligations)] : null,
      checkBlock(candidate.check, candidate.id)) : null,
      panel({ title: L("参与的智能体", "Agents"), tag: "h3", flush: Boolean(team.seats), foot: supervisorNote(run) }, teamTable(run)),
      run.problem ? panel({ title: L("问题", "Problem"), tag: "h3" }, h("div.code", run.problem.statement),
        run.problem.source_url ? h("p.hint", safeLink(run.problem.source_url)) : null) : null,
    ];
  }
  function teamTab(run) {
    const team = run.team;
    if (!team) return empty({ card: true, icon: "user", title: L("这是单智能体助手任务。", "This is a single-assistant task.") });
    const theorems = team.messages.filter((message) => message.kind !== "intent");
    // Each seat's own window: its workspace and its turns as they happen, in a new tab, as its
    // name says to assistive technology too (one whole label, so no space comes before "（").
    const seatWindow = (seat, label) => h("a.btn.sm", { href: `#/runs/${run.id}/agents/${seat}`, target: "_blank", rel: "noopener",
      "aria-label": L(`${label}（在新标签页打开）`, `${label} (opens in a new tab)`) }, label, icon("external"));
    const signals = [...team.campaign.signals].reverse();
    // A seat's transport as it was pinned: Codex, or a Responses API agent ("chat").
    const kindOf = (worker) => (run.settings.team.seats?.find((seat) => seat.id === worker.slot_id)?.mode === "chat" ? "responses" : "codex");
    return [
      panel({ title: L("团队状态", "Team status"), tag: "h3",
        extra: [team.supervisor_running ? badge(L("主管审查中", "Supervisor reviewing"), "accent", true) : null,
          team.campaign.review_requested ? badge(L("等待主管审查", "Review pending"), "warn") : null],
        actions: seatWindow("supervisor", L("主管窗口", "Supervisor window")) },
      // The seat and board counts head their own panels below.
      h("div.descriptions",
        h("div.desc-item", h("span", L("阶段", "Phase")), h("span", { title: team.campaign.phase }, labels.phase(team.campaign.phase))),
        h("div.desc-item", h("span", L("调度轮次", "Rounds")), h("span", String(team.rounds))))),
      team.campaign.summary ? panel({ title: L("主管综合意见", "Supervisor synthesis"), tag: "h3", extra: h("span.chip.model", icon("bot"), labels.evidence("model")) },
        h("div.prose", team.campaign.summary)) : null,
      panel({ title: L("研究席位", "Research seats"), tag: "h3", extra: h("span.num", String(team.workers.length)) },
        h("div.worker-grid", team.workers.map((worker) => h("div.item.worker",
          h("div.worker-head", h(`span.avatar.k-${kindOf(worker)}`, icon(labels.kindIcon(kindOf(worker)))),
            h("div.worker-title", h("h4", worker.label),
              h("div.hint", [worker.model, `${L("小组", "group")} ${worker.group}`, `${worker.turns} ${L("轮", "turns")}`].filter(Boolean).join(" · "))),
            workerBadge(worker.state)),
          worker.objective ? h("div.worker-objective", worker.objective) : null,
          worker.progress?.text ? fold(`${run.id}-${worker.id}-progress`, L("最近输出", "Latest output"), h("div.code", worker.progress.text.slice(-4000))) : null,
          h("div.worker-foot", seatWindow(worker.id, L("打开窗口", "Open window"))))))),
      panel({ title: L("证明板", "Proof board"), tag: "h3", extra: h("span.num", String(theorems.length)), flush: Boolean(theorems.length) },
        theorems.length ? table([L("条目", "Entry"), L("类型", "Kind"), L("作者", "Author"), L("状态", "Standing")],
          theorems.slice(-80).reverse().map((message) => {
            const [label, tone] = labels.standing(message.standing);
            return h("tr", h("td", message.title), h("td", { title: message.kind }, labels.entry(message.kind)), h("td", message.author), h("td", badge(label, tone)));
          }), null, "board")
          : empty({ icon: "layers", title: L("还没有发布的条目。", "Nothing has been published yet.") })),
      panel({ title: L("返回信号", "Return signals"), tag: "h3", extra: h("span.num", String(signals.length)), flush: Boolean(signals.length) },
        signals.length ? h("div.timeline", signals.map((signal) => h("div.event", h("span", h("code", signal.worker_id)),
          h("span.row", chip(labels.signal(signal.status)), signal.mechanical_check ? checkTag(signal.mechanical_check) : null, h("span", signal.summary || "")))))
          : empty({ icon: "activity", title: L("研究者尚未返回。", "No worker has returned yet.") })),
    ];
  }
  function problemCard(run, problem) {
    const binding = run.shortlist_bindings?.[problem.id], [status, tone] = labels.status(problem.status);
    return h("div.item.pick",
      h("div.item-head", h("span.avatar", icon("book")), h("h4.grow", problem.title), h(`span.chip${tone ? "." + tone : ".outline"}`, { title: problem.status }, status)),
      h("div.item-body",
        h("div.hint", [`${L("难度：", "Difficulty: ")}${problem.difficulty_estimate}`, `${L("Lean 可行性：", "Lean feasibility: ")}${problem.lean_feasibility}`].join(" · ")),
        problem.selection_reason ? h("div.prose", problem.selection_reason) : null,
        fold(`${run.id}-${problem.id}`, L("陈述、出处与证据缺口", "Statement, source and evidence gaps"), h("div.code", problem.statement),
          problem.source_url ? h("p.hint", safeLink(problem.source_url)) : null,
          problem.evidence_assessment?.reasons?.length ? [h("div.label", L("状态证据缺口", "Status-evidence gaps")), list(problem.evidence_assessment.reasons)] : null,
          problem.known_obstacles?.length ? [h("div.label", L("已知障碍", "Known obstacles")), list(problem.known_obstacles)] : null),
        h("div.row", h("button.btn.sm", { type: "button", disabled: run.busy || !binding,
          onclick: () => MathARCS.chooseProblem(problem, { runId: run.id, problem, sha256: binding }) }, L("选择并求解", "Choose and solve"), icon("arrow")))));
  }
  function manuscript(run) {
    const report = run.organized;
    if (!report?.languages?.length) return empty({ card: true, icon: "doc", title: L("论文稿尚未生成", "The manuscript is not ready yet") });
    const link = (format, language, label) => h("a.btn.sm", { href: `/api/runs/${run.id}/organized?format=${format}${language ? `&language=${language}` : ""}`, download: "" }, icon("download"), label);
    return [
      panel({ title: L("论文稿", "Manuscripts"), tag: "h3", flush: true,
        actions: [link("bundle", null, L("全部材料 ZIP", "All materials ZIP")), link("public_bundle", null, L("脱敏文本包", "Redacted text bundle")),
          h("button.btn.sm", { type: "button", disabled: run.busy, onclick: async () => {
            try { await api(`/api/runs/${run.id}/organized`, {}); toast(L("已重新导出。", "Re-exported.")); MathARCS.refresh(); } catch (error) { toast(error.message); }
          } }, icon("refresh"), L("重新导出 PDF", "Re-export PDFs"))],
        foot: [icon("info"), L("每份稿件开头是控制器生成的证据声明。脱敏包用于公开分享；原始材料包保留原始字节，可能含本机路径。", "Each manuscript opens with the controller's evidence statement. Use the redacted bundle for public sharing; the original bundle preserves bytes and may contain local paths.")] },
      ["zh", "en"].map((language) => {
        const edition = report.reports[language];
        return h("div.file-row", h("span.avatar", icon("doc")),
          h("div.grow", h("h4", language === "zh" ? "中文稿" : "English manuscript"),
            edition && !edition.pdf_available ? h("div.notice.warn", edition.pdf_error || L("PDF 尚未生成。", "The PDF is not ready.")) : null),
          edition?.markdown_available ? h("div.file-links", link("markdown", language, "Markdown"), edition.pdf_available ? link("pdf", language, "PDF") : null) : h("span.hint", L("缺失", "Missing")));
      }),
      report.latex_files.length ? h("div.file-row", h("span.avatar", icon("code")), h("div.grow.hint",
        L(`LaTeX：${report.latex_files.join("、")}（包含在材料 ZIP 中）`, `LaTeX: ${report.latex_files.join(", ")} (inside the materials ZIP)`))) : null),
    ];
  }
  function results(run) {
    if (run.workflow === "organize") return manuscript(run);
    if (run.workflow === "find") {
      return run.shortlist.length ? [h("div.notice", L("排序是启发式的，不是成功概率。请自己选择要求解的问题。", "The ranking is a heuristic, not a probability of success. Choose what to solve yourself.")),
        h("div.shortlist", run.shortlist.map((problem) => problemCard(run, problem)))]
        : empty({ card: true, icon: "compass", title: L("还没有候选清单", "No shortlist yet") });
    }
    const reviews = {};
    for (const review of run.team?.campaign.candidate_reviews || []) reviews[review.candidate_id] = review;
    const accepted = run.team?.campaign.accepted_candidate_id;
    const artifacts = run.artifacts?.items || [];
    return [
      run.candidates.length ? h("div.candidates", [...run.candidates].reverse().map((candidate) => candidateCard(run, candidate, candidate.id === accepted, reviews[candidate.id])))
        : empty({ card: true, icon: "doc", title: L("还没有提交的结果", "Nothing has been submitted yet") }),
      artifacts.length ? panel({ title: L("工作区中的证明与 Lean 文件", "Proof and Lean files in the workspaces"), tag: "h3", extra: h("span.num", String(artifacts.length)), flush: true },
        fold(`${run.id}-artifacts`, L("展开文件列表", "Show the files"), artifacts.map((file) => file.downloadable
          ? h("a.file-link", { href: `/api/runs/${run.id}/artifact?path=${encodeURIComponent(file.path)}`, download: file.path.split("/").pop() }, icon("file"), h("span", file.path), h("span.hint", `${number(file.size)} B`), icon("download"))
          : h("span.file-link", icon("file"), h("span", file.path), h("span.hint", L("过大", "too large")))))) : null,
    ];
  }
  function activity(run) {
    return [
      panel({ title: L("最近可见输出", "Latest visible output"), tag: "h3",
        actions: h("a.btn.sm", { href: `/api/runs/${run.id}/activity`, download: "activity.jsonl" }, icon("download"), L("下载活动记录", "Download activity")) },
      h("div.code.output", { dataset: { scroll: "progress" } }, run.progress.text || L("暂无输出。", "No output yet."))),
      panel({ title: L("检查点事件", "Checkpoint events"), tag: "h3", extra: h("span.num", String(run.events.length)), flush: true },
        h("div.timeline", run.events.map((event) => h("div.event", h("time", when(event.time)),
          h("span", h("code", event.event), event.error ? h("span.aw-error", ` · ${event.error}`) : null))))),
    ];
  }
  function resumeForm(run) {
    // Bound to state so a background refresh never discards what was typed.
    const draft = state.resumeDraft = state.resumeDraft?.id === run.id ? state.resumeDraft : { id: run.id, message: "", budget: "", calls: "" };
    const bound = (key, node) => { node.value = draft[key]; node.dataset.field = `resume-${key}`; node.addEventListener("input", () => { draft[key] = node.value; }); return node; };
    const error = h("div.notice.bad", { hidden: true });
    return panel({ title: L("继续任务", "Continue this task"), tag: "h3", cls: "resume",
      foot: [h("button.btn.primary", { type: "button", onclick: async () => {
        const body = {};
        if (draft.message.trim()) body.message = draft.message.trim();
        if (draft.budget) body.budget_minutes = Number(draft.budget);
        if (draft.calls) body.max_iterations = Number(draft.calls);
        try { await api(`/api/runs/${run.id}/resume`, body); state.resuming = false; state.resumeDraft = null; toast(L("已继续。", "Resumed.")); await MathARCS.refresh(); MathARCS.render(); }
        catch (problem) { error.textContent = problem.message; error.hidden = false; }
      } }, icon("play"), L("继续", "Continue")), h("button.btn", { type: "button", onclick: () => { state.resuming = false; MathARCS.render(); } }, L("取消", "Cancel"))] },
    field(L("补充方向", "Additional direction"), bound("message", h("textarea", { rows: 3, maxLength: 30000,
      placeholder: L("补充方向或要求。已保存的智能体与账号不会改变。", "Add direction. The saved agents and accounts never change.") })), run.state !== "COMPLETED" || run.ended_at_limit),
    h("div.grid-2",
      field(L("新的总时间上限（分钟）", "New total time limit (minutes)"), bound("budget", h("input", { type: "number", min: 0.1, step: "any", placeholder: String(run.settings.budget_minutes) })), true),
      field(L("新的总调用上限", "New total call limit"), bound("calls", h("input", { type: "number", min: 1, placeholder: String(run.settings.max_iterations) })), true)),
    h("p.hint", L("这里填的是新的总量，不是追加量。", "These are new totals, not additions.")),
    run.state === "COMPLETED" ? h("div.notice", run.ended_at_limit
      ? L("任务在时间或调用上限处结束：把对应上限提高到已用量之上即可继续，方向可以不填。", "This task ended at its time or call limit: raise that limit above what is already used to continue it. A direction is optional.")
      : run.team?.campaign.accepted_candidate_id
        ? L("任务已结束，给出新的方向才会继续。已采纳的结果保留在记录中，主管会结合新方向重新判断。", "This task has ended and continues only with a new direction. The accepted result stays on record; the supervisor decides again with the direction in view.")
        : L("任务已结束，给出新的方向才会继续。", "This task has ended and continues only with a new direction.")) : null,
    error);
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
        `${run.human_messages} human message(s) reached the agents during this run: its results were not produced without human input.`)) : null].filter(Boolean);
    const body = { overview, team: teamTab, results, activity,
      record: (item) => panel({ title: L("实验记录", "Experiment record"), tag: "h3",
        actions: h("a.btn.sm", { href: `/api/runs/${item.id}/report`, download: `${item.id}.md` }, icon("download"), L("下载记录", "Download record")) },
      h("div.code", item.report.text || L("暂无记录。", "No record yet."))) }[state.tab](run);
    const actions = [
      run.busy ? h("button.btn.danger", { type: "button", disabled: run.stop_requested, onclick: async () => {
        try { await api(`/api/runs/${run.id}/stop`, {}); toast(L("已请求停止，检查点会保留。", "Stop requested; the checkpoint is kept.")); MathARCS.refresh(); } catch (error) { toast(error.message); }
      } }, icon("stop"), run.stop_requested ? L("正在停止…", "Stopping…") : L("停止", "Stop"))
        : h("button.btn", { type: "button", onclick: () => { state.resuming = !state.resuming; MathARCS.render(); } }, icon("play"), L("继续 / 补充方向", "Resume / add direction")),
      // Only an accepted proof is offered as the obvious next step; a partial one is a plain option.
      run.can_formalize ? h(`button.btn${run.outcome?.accepted ? ".primary" : ""}`, { type: "button", onclick: () => MathARCS.prepare("formalize", run.id) },
        run.outcome?.accepted ? L("形式化这个结果", "Formalize this") : L("形式化最新提交", "Formalize the latest submission"), icon("arrow")) : null,
      run.can_organize ? h("button.btn", { type: "button", onclick: () => MathARCS.prepare("organize", run.id) }, L("整理成文", "Write up"), icon("arrow")) : null];
    // The title takes the full width, what the run is goes under it, and its actions follow on a
    // row of their own (app.css), in the order they are read and tabbed through.
    return h("div.detail",
      h("div.card.detail-head",
        h("div.detail-top",
          h(`span.wf.lg.${run.workflow}`, icon(info.icon)),
          h("h2.detail-title", run.title),
          h("div.detail-meta",
            h("span.chip.outline", info.name),
            h("span.meta-item", h("code", run.id), h("button.icon-btn", { type: "button", title: L("复制运行编号", "Copy the run ID"), "aria-label": L("复制运行编号", "Copy the run ID"), onclick: () => copy(run.id) }, icon("copy"))),
            stateBadge(run),
            h("span.meta-item", { title: L("创建时间", "Created") }, icon("clock"), L(`创建于 ${when(run.created_at)}`, `Created ${when(run.created_at)}`)),
            h("span.meta-item", { title: L("最近更新", "Last updated") }, L(`更新于 ${when(run.updated_at)}`, `Updated ${when(run.updated_at)}`)),
            run.source_run_id ? h("span.meta-item", icon("link"), L("输入来自任务 ", "Input from task "), h("button.link-btn", { type: "button", onclick: () => go("runs", run.source_run_id) }, run.source_run_id)) : null),
          h("div.detail-actions", actions)),
        ladder(run),
        notes.length ? h("div.detail-notes", notes) : null,
        h("div.tabs", { role: "tablist" }, tabs.map(([key, label]) => h("button", { type: "button", role: "tab", class: state.tab === key ? "active" : "", "aria-selected": String(state.tab === key),
          onclick: () => { state.tab = key; MathARCS.render(); } }, label)))),
      state.resuming && !run.busy ? resumeForm(run) : null,
      h("div.tab-body", { role: "tabpanel" }, body));
  }

  /** The pane beside the list when no run is open: the list's most recently updated run, or, when
   * the list shows none, the way back to the whole list. Never a run the list leaves out. */
  function choose() {
    const shown = MathARCS.firstListed();
    if (shown) {
      const name = labels.workflow(shown.workflow).name;
      return empty({ card: true, icon: "runs", title: L("选择一条任务", "Select a task"),
        text: L(`最近更新的是“${shown.title}”（${name}，${when(shown.updated_at)}）。`, `The most recently updated is “${shown.title}” (${name}, ${when(shown.updated_at)}).`),
        action: h("button.btn", { type: "button", onclick: () => go("runs", shown.id) }, L("打开最近更新的任务", "Open the most recent task"), icon("arrow")) });
    }
    // The list already says that nothing matches; this pane says how many it leaves out.
    const count = state.runs.length;
    return empty({ card: true, icon: "runs", title: L(`${count} 条任务未列出`, `${count} ${count === 1 ? "task" : "tasks"} not listed`),
      action: h("button.btn", { type: "button", onclick: () => {
        state.filter = "all"; state.search = "";
        const first = MathARCS.firstListed();
        if (first) go("runs", first.id); else MathARCS.render();
      } }, L("显示全部任务", "Show all tasks")) });
  }
  MathARCS.views.runs = function runs() {
    const run = state.detail && state.detail.id === state.route.id ? state.detail : null;
    // Nothing is known before the first answer; with no runs yet, one card says how to begin.
    const none = Boolean(state.csrf) && !state.runs.length;
    const start = (tone) => h(`button.btn${tone}`, { type: "button", onclick: () => go("new") }, icon("plus"), L("新建任务", "New task"));
    return [
      pageHead({ title: L("运行记录", "Runs"),
        desc: L("每次运行都是一条实验记录：冻结的输入、参与的智能体、用量与结果。同一问题的各阶段归在一起。", "Every run is an experiment record: frozen inputs, the agents involved, usage and outcome. Stages of the same problem are grouped."),
        // The run's own next step is this page's primary action; starting another is a plain one.
        actions: none ? null : start("") }),
      state.legacyRuns ? h("div.notice.warn", L(`有 ${state.legacyRuns} 条由旧版本保存的任务未列出；其文件仍在 runs/ 目录中，未被迁移或修改。`, `${state.legacyRuns} task(s) saved by an earlier version are not listed; their files remain under runs/, unmigrated and unchanged.`)) : null,
      !state.csrf ? empty({ card: true, icon: "monitor", title: L("正在连接本地服务…", "Connecting to the local server…") })
        : none ? empty({ card: true, icon: "flask", title: L("还没有运行记录", "No runs yet"),
          text: L("在“新建任务”中开始第一个任务。", "Start your first task under New task."), action: start(".primary") })
          : h("div.runs-layout", history(), run ? detail(run)
            : state.route.id ? empty({ card: true, icon: "clock", title: L("正在读取…", "Loading…") }) : choose()),
    ];
  };

  // ---------- Overview: this workspace at a glance, and what waits for you ----------
  // Built only from what the page already has. It sends no request of its own: sign-in and
  // usage appear once the pool page has read them, and nothing here calls an agent ready.
  /** A stage of the pipeline on the New task page; what was typed there is kept. */
  const startStage = (flow) => { state.draft.workflow = flow; go("new"); };
  /** The runs page under one filter, its search cleared, so it lists what was counted here. */
  const listRuns = (filter) => { state.filter = filter; state.search = ""; go("runs"); };
  const openRun = (id) => { state.tab = "overview"; go("runs", id); };
  /** The pool was read and holds no agent, so no task can start yet. */
  const noAgents = () => state.poolRead && !state.pool.length;

  /** The page's head; its one primary action is the first thing to do: add an agent while the
   * pool is empty, then start a task. The name and tagline belong to the top bar. Where a narrow
   * bar has no room for the tagline, the head says it instead (app.css), so it is said once. */
  function head() {
    const [open, words] = noAgents() ? [() => go("pool"), L("添加智能体", "Add an agent")] : [() => go("new"), L("新建任务", "New task")];
    return pageHead({ title: L("概览", "Overview"), cls: "overview-head",
      desc: L("自动形式化 · 推理 · 协作求解 · 数学研究实验平台", "Autoformalization · Reasoning · Collaborative Solving · Math research experiment platform"),
      actions: h("button.btn.primary", { type: "button", onclick: open }, icon("plus"), words) });
  }

  /** One figure of the summary: a button when it opens the page listing what it counts, a plain
   * tile when there is nothing there to list. */
  function kpi({ key, label, value, unit, note, tone, open }, ...more) {
    const body = [h("span.kpi-label", label), h("span.kpi-value", value, unit ? [" ", h("small", unit)] : null), note ? h("span.kpi-note", note) : null, ...more];
    return open ? h(`button.kpi${tone ? "." + tone : ""}`, { type: "button", dataset: { kpi: key }, onclick: open }, body, icon("chevron", "kpi-go"))
      : h(`div.kpi${tone ? "." + tone : ""}`, { dataset: { kpi: key } }, body);
  }
  // Results in the ladder's order, each counted under the kind of evidence it is; a supervisor's
  // rejection is listed only when there is one.
  const RESULTS = [["CLAIMED", "claim"], ["TEAM_ACCEPTED", "model"], ["KERNEL_CHECKED", "machine"], ["REJECTED", "model"]];
  function resultsTile() {
    const counts = {};
    for (const run of state.runs) {
      const level = run.outcome?.candidate?.level;
      if (level) counts[level] = (counts[level] || 0) + 1;
    }
    const rows = RESULTS.filter(([level]) => level !== "REJECTED" || counts[level]).map(([level, kind]) => {
      const [name, tone] = labels.level(level), shade = labels.evidenceTone(kind);
      return h(`div.result-row${tone === "bad" ? ".bad" : ""}`, { dataset: { level }, title: level },
        h(`span.chip${shade ? "." + shade : ""}`, icon(labels.evidenceIcon(kind)), labels.evidence(kind)),
        h("span.result-name", name), h("span.result-num", String(counts[level] || 0)));
    });
    return h("div.kpi.results", { dataset: { kpi: "results" } },
      h("span.kpi-label", L("结果 · 证据等级", "Results by evidence level"),
        h("small", L("每次运行计一个结果：采纳的，否则最新的", "one per run: accepted, else latest"))),
      h("div.result-rows", rows));
  }
  function poolTile() {
    const label = L("智能体池", "Agent pool"), open = () => go("pool");
    // Unread is not empty: while config.yaml is invalid, no answer about the pool has come.
    if (!state.poolRead) return kpi({ key: "pool", label, value: "—", note: L("config.yaml 无效，未读取智能体池", "Not read: config.yaml is invalid"), open });
    const facts = MathARCS.poolFacts(), lines = [];
    // Only answers this page already has: no sign-in claim until each login was read on the pool page.
    if (facts.logins && facts.answered === facts.logins) {
      lines.push(h("span.kpi-note", L("ChatGPT 登录：已登录 ", "ChatGPT logins: "),
        h(`strong${facts.signedIn < facts.logins ? ".warn" : ""}`, `${facts.signedIn} / ${facts.logins}`), L("", " signed in"),
        facts.unsure ? L(`（${facts.unsure} 个未能确认）`, ` (${facts.unsure} not confirmed)`) : null));
    }
    if (facts.read) {
      lines.push(h("span.kpi-note", L("额度已用完：", "Out of usage: "), h(`strong${facts.out ? ".bad" : ""}`, `${facts.out} / ${facts.read}`),
        L(` 个登录 · 读取于 ${MathARCS.clock(facts.readAt)}`, ` logins · read at ${MathARCS.clock(facts.readAt)}`)));
    }
    // An empty pool shows only its count: Next steps says what to do about it.
    return kpi({ key: "pool", label, value: String(facts.agents), unit: L("个智能体", facts.agents === 1 ? "agent" : "agents"), note: facts.kinds || null, open }, lines);
  }
  function kpis() {
    const running = state.runs.filter((run) => run.busy).length, waiting = state.runs.filter(attention).length;
    return h("div.card.kpis", { role: "group", "aria-label": L("工作区概况", "Workspace summary") },
      kpi({ key: "running", label: L("运行中", "Running"), value: String(running), tone: running ? "live" : "",
        note: L(`共 ${state.runs.length} 次运行`, `of ${state.runs.length} ${state.runs.length === 1 ? "run" : "runs"}`), open: running ? () => listRuns("running") : null }),
      kpi({ key: "attention", label: L("待处理", "Attention"), value: String(waiting), tone: waiting ? "warn" : "",
        note: L("出错、中断、暂停或额度受限", "Failed, interrupted, paused or rate-limited"), open: waiting ? () => listRuns("attention") : null }),
      resultsTile(), poolTile());
  }

  /** The four stages with their runs, the most evidence each can establish, and a quick start.
   * A workspace with no run yet counts none of them. */
  function pipeline() {
    const stage = (key) => {
      const info = labels.workflow(key), core = key === "solve" || key === "formalize", [kind, sentence] = labels.ceiling(key);
      const runs = state.runs.filter((run) => run.workflow === key), live = runs.filter((run) => run.busy).length;
      return h(`div.card.flow-stage${core ? ".core" : ""}`, { dataset: { stage: key } },
        h("div.flow-top", h(`span.wf.${key}`, icon(info.icon)), h("strong", info.name),
          h(`span.chip.${core ? "team" : "outline"}`, core ? L("智能体团队", "Agent team") : L("单智能体", "Single agent")),
          state.runs.length ? h("span.flow-count", { title: live ? L(`其中 ${live} 次正在运行`, `${live} running`) : null }, live ? h("span.dot.live") : null,
            L(`${runs.length} 次运行`, `${runs.length} ${runs.length === 1 ? "run" : "runs"}`),
            live ? h("span.sr-only", L(`，其中 ${live} 次正在运行`, `, ${live} running`)) : null) : null),
        h("p.flow-ceiling", kind ? h(`span.chip.${labels.evidenceTone(kind)}`, icon(labels.evidenceIcon(kind)), labels.evidence(kind)) : null, sentence),
        h("button.btn.sm.flow-start", { type: "button", onclick: () => startStage(key) }, icon("plus"), L(`新建${info.name}任务`, `New ${info.name} task`)));
    };
    const arrow = () => h("div.arrow", { "aria-hidden": "true" }, icon("chevron"));
    return h("section.flow-section", { "aria-label": L("研究流程", "Research pipeline") },
      h("div.section-head", h("h2", L("研究流程", "Research pipeline")),
        h("p", L("每个阶段从上一阶段的冻结结果出发，只报告它自己确立的证据。", "Each stage starts from a frozen copy of what the one before produced and reports only what it established itself."))),
      h("div.flow", stage("find"), arrow(), stage("solve"), arrow(), stage("formalize"), arrow(), stage("organize")));
  }

  function recentRuns() {
    // Newest first: the server lists runs by their last update. The title, which tells the runs
    // apart, takes the width; the workflow and the time of the last update sit under it.
    const rows = state.runs.slice(0, 5).map((run) => {
      const info = labels.workflow(run.workflow), level = run.outcome?.candidate?.level;
      const none = run.workflow === "find" ? L("这个阶段不确立证据等级", "This stage establishes no evidence level")
        : run.workflow === "organize" ? L("这个阶段不确立新的证据等级", "This stage establishes no new evidence level") : L("还没有提交的结果", "Nothing submitted yet");
      return h("tr", { dataset: { run: run.id }, onclick: (event) => { if (!event.target.closest("a")) openRun(run.id); } },
        h("td.recent-title", h("div.recent-cell", h(`span.wf.${run.workflow}`, icon(info.icon)),
          h("div.recent-text",
            // Solve, Formalize and Organize of one problem share its title: the link names its workflow too.
            h("a", { href: `#/runs/${run.id}`, title: run.title, onclick: () => { state.tab = "overview"; } }, run.title, h("span.sr-only", ` · ${info.name}`)),
            h("span.recent-meta", `${info.name} · ${when(run.updated_at)}`)))),
        h("td.recent-state", stateBadge(run)),
        h("td.recent-level", level ? levelTag(level) : h("span.hint", { title: none }, "—")));
    });
    return panel({ title: L("最近运行", "Recent runs"), extra: h("span.num", String(state.runs.length)), cls: "recent-runs", flush: true,
      actions: h("button.btn.ghost.sm", { type: "button", onclick: () => listRuns("all") }, L("全部运行记录", "All runs"), icon("arrow")) },
    table([L("标题", "Title"), L("状态", "State"), L("证据等级", "Evidence level")], rows));
  }

  const SHOWN_STEPS = 4;
  function nextSteps() {
    const steps = [];
    // The last rung is a person's: the platform never fills it, so every kernel-checked
    // formalization that has stopped waits for someone to read its Lean statement. Only a complete
    // one can say what the whole problem says; a partial one is read for how it relates to it.
    for (const run of state.runs.filter((item) => item.workflow === "formalize" && !item.busy && item.outcome?.candidate?.level === "KERNEL_CHECKED")) {
      const complete = run.outcome.candidate.scope === "COMPLETE";
      steps.push({ run, kind: "human", glyph: "user",
        title: complete ? L("阅读 Lean 陈述并确认它忠实于原题", "Read the Lean statement and confirm it says what the problem says")
          : L("阅读已检验的 Lean 陈述，核对它与原题的关系", "Read the kernel-checked Lean statement and check how it relates to the problem"),
        tags: [levelTag("KERNEL_CHECKED"), complete ? null : scopeTag(run.outcome.candidate.scope), h("span.chip.human", icon("user"), labels.evidence("human"))],
        verb: L("阅读陈述", "Read it"), open: () => openRun(run.id) });
    }
    // An accepted proof that no Formalize task has started from, as the runs record it: each
    // Formalize run names the Solve run it froze its proof from.
    const formalized = new Set(state.runs.filter((item) => item.workflow === "formalize" && item.source_run_id).map((item) => item.source_run_id));
    for (const run of state.runs.filter((item) => item.workflow === "solve" && item.outcome?.accepted && item.can_formalize && !formalized.has(item.id))) {
      steps.push({ run, kind: "formalize", glyph: "code",
        title: L("形式化主管采纳的证明", "Formalize the supervisor-accepted proof"),
        note: L("还没有从这个求解任务开始的形式化任务", "No Formalize task has started from this Solve task"),
        tags: [levelTag(run.outcome.candidate.level)],
        verb: L("形式化", "Formalize"), open: () => MathARCS.prepare("formalize", run.id) });
    }
    steps.sort((a, b) => (a.run.updated_at < b.run.updated_at ? 1 : -1));
    // A new workspace's first step comes before any run.
    if (noAgents()) {
      steps.unshift({ kind: "setup", glyph: "pool", title: L("向智能体池添加一个智能体", "Add an agent to the pool"),
        note: L("任务从池中选择智能体：先添加一个，再在它的卡片上登录。", "Tasks seat agents from the pool: add one, then sign it in on its card."),
        verb: L("前往智能体池", "Open the pool"), open: () => go("pool") });
    }
    const all = state.allSteps, more = steps.length - SHOWN_STEPS;
    const items = (all ? steps : steps.slice(0, SHOWN_STEPS)).map((step) => h(`div.next-step.${step.kind}`, step.run ? { dataset: { run: step.run.id } } : {},
      h("span.next-icon", { "aria-hidden": "true" }, icon(step.glyph)),
      h("div.next-text",
        h("strong.next-title", step.title),
        step.run ? h("span.next-meta", { title: step.run.title }, `${step.run.title} · ${labels.workflow(step.run.workflow).name}`) : null,
        step.note ? h("span.next-note", step.note) : null,
        step.tags ? h("span.next-tags", step.tags) : null),
      // Each button names its run too, for a list of buttons read out of context; one whole label,
      // since a hidden part would add a space before the "：".
      h("div.next-action", h("button.btn.sm", { type: "button", onclick: step.open,
        "aria-label": step.run ? L(`${step.verb}：${step.run.title}`, `${step.verb}: ${step.run.title}`) : null }, step.verb, icon("arrow")))));
    // The rest open in place; the button keeps focus while its words change.
    const toggle = more > 0 ? h("div.next-more", h("button.btn.ghost.sm", { type: "button", "aria-expanded": String(all), onclick: () => {
      state.allSteps = !all; MathARCS.render(); document.querySelector(".next-more button")?.focus({ preventScroll: true });
    } }, all ? L("收起", "Show fewer") : L(`另有 ${more} 项`, `${more} more`))) : null;
    // The controller's own Lean check: whether this machine can establish a machine fact at all.
    const lean = state.lean, version = lean?.lean_version?.match(/version ([^,)\s]+)/)?.[1];
    return panel({ title: L("下一步", "Next steps"), extra: steps.length ? h("span.num", String(steps.length)) : null, cls: "next-steps", flush: Boolean(items.length),
      foot: lean ? [h(`span.dot.${lean.available ? "on" : "warn"}`), h("span.lean-status", { title: (lean.available ? lean.lean_version : lean.reason) || "" }, lean.available
        ? L(`Lean 内核检验：本机可用 · ${version ? `Lean ${version}` : lean.lean_version || "Lean"} · `, `Lean kernel check: available here · ${version ? `Lean ${version}` : lean.lean_version || "Lean"} · `)
          + (lean.libraries ? L(`预编译库 ${lean.libraries} 个`, `${lean.libraries} prebuilt library path(s)`) : L("仅核心库", "core library only"))
        : L(`Lean 内核检验：本机不可用，形式化任务默认会拒绝启动。${lean.reason || ""}`, `Lean kernel check: unavailable here, so a Formalize task refuses to start by default. ${lean.reason || ""}`))] : null },
    items.length ? [h("div.next-list", items), toggle]
      : empty({ icon: "check", title: L("没有等待你处理的事项", "Nothing is waiting for you"),
        text: L("形式化通过内核检验后，会在这里请你确认它的 Lean 陈述忠实于原题。", "When a formalization passes the kernel check, it waits here for you to confirm that its Lean statement says what the problem says.") }));
  }

  MathARCS.views.overview = function workspaceOverview() {
    // Before the first answer there is nothing to count: no figure is shown as zero.
    if (!state.csrf) return [head(), empty({ card: true, icon: "monitor", title: L("正在连接本地服务…", "Connecting to the local server…") })];
    // A new workspace is no wall of zeros: the figures and recent runs wait for a first run, and
    // while the pool is empty, adding an agent comes first.
    const runs = state.runs.length > 0, setup = noAgents();
    return [head(), setup ? nextSteps() : null, runs ? kpis() : null, pipeline(),
      runs && !setup ? h("div.overview-split", recentRuns(), nextSteps()) : runs ? recentRuns() : setup ? null : nextSteps()];
  };
})();
