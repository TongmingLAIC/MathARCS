"use strict";
/* Labels for values the server reports. Sentences live next to the code that shows them.
   Tones follow one rule: accent (teal) is action and progress; model (purple) a model's opinion;
   ok (green) a machine fact; warn and bad (amber, red) gaps; no tone (grey) a bare claim; on
   (blue-grey) a state that is no evidence: available, connected, signed in. */

(() => {
  const { L } = MathARCS;

  const WORKFLOWS = {
    solve: () => ({ name: L("求解", "Solve"), tag: L("推理 · 协作求解", "Reasoning · Collaborative Solving"), letter: "S", icon: "sigma",
      desc: L("主管 + 多名研究智能体，通过共享证明板协作求解。", "A supervisor and research agents work on a shared proof board.") }),
    formalize: () => ({ name: L("形式化", "Formalize"), tag: L("自动形式化", "Autoformalization"), letter: "F", icon: "code",
      desc: L("把结果写成 Lean 4，由控制器独立做内核检验。", "Write the result in Lean 4; the controller kernel-checks it.") }),
    find: () => ({ name: L("找题", "Find"), tag: L("助手", "Assistant"), letter: "?", icon: "compass",
      desc: L("检索公开数学问题并核对出处。", "Search public problems and check sources.") }),
    organize: () => ({ name: L("成文", "Organize"), tag: L("助手", "Assistant"), letter: "¶", icon: "pen",
      desc: L("把已保存的研究整理成论文稿。", "Write saved research up as a paper draft.") }),
  };

  // The most evidence a stage can establish (docs/workflows.md): [kind of evidence, sentence].
  // The kind is shown as its own tag beside the sentence, so the sentence does not repeat it.
  const CEILINGS = {
    solve: () => ["model", L("最多确立“主管采纳”：另一个模型会话审查了提交的那一版证明；这不是形式化验证。",
      "At most supervisor-accepted: another model session reviewed the exact proof submitted; not a formal verification.")],
    formalize: () => ["machine", L("最多确立“Lean 内核已检验”：Lean 内核检验了提交的源码；陈述是否忠实于原题，由你确认。",
      "At most kernel-checked: the Lean kernel checked the submitted sources; whether the statement says what the problem says is yours to confirm.")],
    find: () => ["", L("不确立证据等级：给出带出处核对的候选清单及其证据缺口。", "Establishes no evidence level: a shortlist with checked sources and their evidence gaps.")],
    organize: () => ["", L("不确立新的证据等级：论文稿如实报告已记录的等级。", "Establishes no new evidence level: the manuscript reports the levels on record.")],
  };

  // A run's state: its words and a tone; "live" ones pulse only while the run is busy.
  const STATES = {
    CREATED: () => [L("已创建", "Created"), "live"], DISCOVERING: () => [L("找题中", "Finding"), "live"],
    SOLVING: () => [L("求解中", "Solving"), "live"], FORMALIZING: () => [L("形式化中", "Formalizing"), "live"],
    ORGANIZING: () => [L("撰写中", "Writing"), "live"], REPORTING: () => [L("整理记录", "Recording"), "live"],
    COMPLETED: () => [L("已结束", "Finished"), ""], PAUSED: () => [L("已暂停", "Paused"), "warn"],
    RATE_LIMITED: () => [L("额度受限", "Rate limited"), "warn"], FAILED: () => [L("出错", "Failed"), "bad"],
    CANCELLED: () => [L("已停止", "Stopped"), "warn"],
  };

  // Evidence levels: [words, tone, icon]. A model's opinion is never shown in the colour of a machine fact.
  const LEVELS = {
    CLAIMED: () => [L("智能体自述", "Agent's claim"), "", "message"],
    TEAM_ACCEPTED: () => [L("主管采纳", "Supervisor-accepted"), "model", "bot"],
    KERNEL_CHECKED: () => [L("Lean 内核已检验", "Kernel-checked"), "ok", "shield"],
    REJECTED: () => [L("主管否定", "Rejected"), "bad", "close"],
  };

  // Ladder rungs: title, what happened, and what kind of evidence it is.
  const RUNGS = {
    claimed: () => [L("智能体提交", "Claimed"), L("研究者给出证明", "A researcher submitted a proof"), "claim"],
    team_accepted: () => [L("主管采纳", "Supervisor-accepted"), L("另一会话逐步审查", "Reviewed by another session"), "model"],
    submitted: () => [L("提交 Lean 源码", "Lean submitted"), L("源码已冻结", "Sources frozen"), "claim"],
    kernel_checked: () => [L("内核检验", "Kernel-checked"), L("控制器独立编译与重放", "Recompiled and replayed by the controller"), "machine"],
    statement_reviewed: () => [L("陈述已审", "Statement reviewed"), L("主管核对形式陈述与原题", "Supervisor compared it with the problem"), "model"],
    human_confirmed: () => [L("人工确认", "Human-confirmed"), L("请你对照 Lean 陈述确认", "For you: read the Lean statement"), "human"],
  };
  const EVIDENCE = {
    claim: () => L("自述", "A claim"), model: () => L("模型意见", "A model's opinion"),
    machine: () => L("机器事实", "A machine fact"), human: () => L("人工判断", "A person's judgment"),
  };
  // The tone of each kind of evidence, and its icon.
  const EVIDENCE_TONES = { claim: "", model: "model", machine: "ok", human: "warn" };
  const EVIDENCE_ICONS = { claim: "message", model: "bot", machine: "shield", human: "user" };

  const KINDS = {
    codex: () => L("Codex · ChatGPT 登录", "Codex · ChatGPT login"),
    "codex-api": () => L("Codex · API 密钥", "Codex · API key"),
    responses: () => L("Responses API", "Responses API"),
  };
  const KIND_ICONS = { codex: "terminal", "codex-api": "key", responses: "cloud" };

  const SOURCES = {
    config: () => "config.yaml", workspace: () => L("本工作区", "workspace"),
  };

  // A researcher's return. "Claims complete" is the agent's own word: a bare claim.
  const SIGNALS = {
    claimed_complete: () => [L("声称完成", "claims complete"), ""], partial: () => [L("部分结果", "partial"), ""],
    check_failed: () => [L("机检未通过", "check failed"), "bad"], unsolved: () => [L("未得结果", "no result"), "warn"],
  };

  const STANDING = {
    supervisor_accepted: () => [L("主管采纳", "accepted"), "model"], supervisor_rejected: () => [L("主管否定", "rejected"), "bad"],
    needs_recheck: () => [L("需复查", "needs recheck"), "warn"], retracted: () => [L("已撤回", "retracted"), "warn"],
    unverified: () => [L("未审", "unreviewed"), ""], supervisor_needs_work: () => [L("待完善", "needs work"), "warn"],
  };

  // A problem's status in the literature, as Find reported it and the controller kept it: a
  // claim with its evidence, so no status wears the colour of a fact.
  const STATUSES = {
    OPEN: () => [L("公开未解", "Open"), ""], SOLVED: () => [L("已有解答", "Solved"), ""],
    PARTIALLY_SOLVED: () => [L("部分解决", "Partially solved"), ""], DISPUTED: () => [L("存在争议", "Disputed"), "warn"],
    UNKNOWN: () => [L("状态未知", "Status unknown"), ""],
  };
  // The scope a submission claims for itself.
  const SCOPES = {
    COMPLETE: () => L("声称完整", "Claims complete"), PARTIAL: () => L("部分结果", "Partial"),
    COUNTEREXAMPLE: () => L("反例", "Counterexample"), UNKNOWN: () => L("范围未注明", "Scope not stated"),
  };
  // Where a team campaign is.
  const PHASES = {
    planning: () => L("规划", "Planning"), researching: () => L("研究中", "Researching"), draining: () => L("收尾中", "Finishing attempts"),
    closing: () => L("主管总结", "Closing summary"), completed: () => L("已完成", "Completed"),
  };
  // Proof-board message kinds.
  const ENTRIES = {
    result: () => L("结果", "Result"), question: () => L("问题", "Question"), objection: () => L("异议", "Objection"),
    failed_route: () => L("失败路线", "Failed route"), retraction: () => L("撤回", "Retraction"), intent: () => L("意向", "Intent"),
  };
  // A supervisor's verdict on one exact version, and how much of the original problem it covers.
  const VERDICTS = {
    accepted: () => [L("采纳", "accepted"), "model"], rejected: () => [L("否定", "rejected"), "bad"], needs_work: () => [L("待完善", "needs work"), "warn"],
  };
  const COVERAGE = {
    full: () => L("完整", "full"), partial: () => L("部分", "partial"), different: () => L("不同的问题", "a different problem"), uncertain: () => L("不确定", "uncertain"),
  };
  // The controller's Lean check (its receipt status). The receipt's own reason, shown after it,
  // says why a check did not pass or could not start.
  const CHECKS = {
    KERNEL_REPLAYED: () => L("已通过（编译、内核重放、公理检查）", "passed (compiled, replayed by the kernel, axioms checked)"),
    REJECTED: () => L("未通过（依赖未许可的公理或占位符）", "not passed (unapproved axioms or placeholders)"),
    ERROR: () => L("未通过（编译、内核重放或检视未成功）", "not passed (compiling, kernel replay or inspection did not succeed)"),
    TIMEOUT: () => L("未通过（超出检验时限）", "not passed (the check's time limit was reached)"),
    MEMORY_LIMIT: () => L("未通过（超出检验的内存上限）", "not passed (the check's memory limit was reached)"),
    OUTPUT_LIMIT: () => L("未通过（编译输出超出上限）", "not passed (compiler output over its limit)"),
    UNAVAILABLE: () => L("未运行（检验未能开始）", "not run (the check could not start)"),
    CANCELLED: () => L("未完成（检验被取消）", "not completed (the check was cancelled)"),
    NOT_RUN: () => L("尚未检验", "not checked yet"),
  };
  // The same check in one word, and its tone: only a pass is a machine fact (green); a check that
  // ran and did not pass is a failure (red); one that could not start or was stopped is a gap
  // (amber); any other status is not checked yet (grey outline).
  const failed = () => [L("未通过", "not passed"), "bad"];
  const CHECK_VERDICTS = {
    KERNEL_REPLAYED: () => [L("已通过", "passed"), "ok"],
    REJECTED: failed, ERROR: failed, TIMEOUT: failed, MEMORY_LIMIT: failed, OUTPUT_LIMIT: failed,
    UNAVAILABLE: () => [L("未运行", "not run"), "warn"], CANCELLED: () => [L("未完成", "not completed"), "warn"],
  };

  // Outcome sentences are written once by the controller in English; show them in the UI language.
  const OUTCOMES = {
    "Solve concluded: the supervisor accepted a complete proof (a team review, not a formal verification)": "求解结束：主管采纳了一份完整证明（这是团队审查意见，不是形式化验证）",
    "Solve concluded with partial results; the problem is not accepted as solved": "求解结束：只有部分结果，原问题未被认定为已解决",
    "Solve concluded without a candidate proof": "求解结束：没有提交候选证明",
    "Formalization kernel-checked and its statement accepted by the supervisor; a human should confirm the Lean statement matches the problem": "形式化已通过 Lean 内核检验，其陈述经主管核对采纳；仍需人工确认 Lean 陈述与原问题一致",
    "Formalization draft accepted WITHOUT a kernel check; treat it as unverified": "形式化草稿被采纳，但没有经过内核检验；请视为未验证",
    "Partial formalization: some declarations are kernel-checked; the target is not": "部分形式化：若干定理已通过内核检验，但目标命题尚未完成",
    "No kernel-checked formalization was produced in this run": "本次运行没有产生通过内核检验的形式化",
    "Discovery complete; choose a problem from the shortlist to solve": "找题完成：请从候选清单中选择要求解的问题",
    "Manuscript organized; the evidence level of each result is unchanged": "论文稿已生成；各结果的证据等级保持不变",
    "Stopped by user": "已由用户停止",
    "Active wall-time budget reached": "已达到时间预算",
    "Iteration budget reached": "已达到模型调用上限",
    "Interrupted; resume to continue": "执行被中断；可继续任务",
    "Execution error; state preserved": "执行出错；状态已保留",
  };

  const lookup = (table, key, fallback) => (table[key] ? table[key]() : fallback ?? [key, ""]);

  MathARCS.labels = {
    workflow: (key) => lookup(WORKFLOWS, key, { name: key, tag: "", letter: "·", icon: "layers", desc: "" }),
    ceiling: (key) => lookup(CEILINGS, key, ["", ""]),
    state: (key) => lookup(STATES, key),
    level: (key) => lookup(LEVELS, key, [key, "", "info"]),
    rung: (key) => lookup(RUNGS, key, [key, "", "claim"]),
    evidence: (kind) => lookup(EVIDENCE, kind, kind),
    evidenceTone: (kind) => EVIDENCE_TONES[kind] || "",
    evidenceIcon: (kind) => EVIDENCE_ICONS[kind] || "message",
    kind: (key) => lookup(KINDS, key, key),
    kindIcon: (key) => KIND_ICONS[key] || "terminal",
    source: (key) => lookup(SOURCES, key, key),
    signal: (key) => lookup(SIGNALS, key),
    standing: (key) => lookup(STANDING, key),
    status: (key) => lookup(STATUSES, key, [key, ""]),
    scope: (key) => lookup(SCOPES, key, key),
    phase: (key) => lookup(PHASES, key, key),
    entry: (key) => lookup(ENTRIES, key, key),
    verdict: (key) => lookup(VERDICTS, key, [key, ""]),
    coverage: (key) => lookup(COVERAGE, key, key),
    check: (key) => lookup(CHECKS, key, key),
    checkVerdict: (key) => lookup(CHECK_VERDICTS, key, [L("尚未检验", "not checked yet"), "outline"]),
    outcome: (text) => (MathARCS.state.lang === "zh" && OUTCOMES[text]) || text,
    order: ["find", "solve", "formalize", "organize"],
  };
})();
