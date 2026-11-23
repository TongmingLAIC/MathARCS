"use strict";
/* Labels for values the server reports. Sentences live next to the code that shows them. */

(() => {
  const { L } = MathARCS;

  const WORKFLOWS = {
    solve: () => ({ name: L("求解", "Solve"), tag: L("推理 · 协作求解", "Reasoning · Collaborative solving"), letter: "S",
      desc: L("主管 + 多名研究智能体，通过共享证明板协作求解。", "A supervisor and research agents work on a shared proof board.") }),
    formalize: () => ({ name: L("形式化", "Formalize"), tag: L("自动形式化", "Autoformalization"), letter: "F",
      desc: L("把结果写成 Lean 4，由控制器独立做内核检验。", "Write the result in Lean 4; the controller kernel-checks it.") }),
    find: () => ({ name: L("找题", "Find"), tag: L("助手", "Assistant"), letter: "?",
      desc: L("检索公开数学问题并核对出处。", "Search public problems and check sources.") }),
    organize: () => ({ name: L("成文", "Organize"), tag: L("助手", "Assistant"), letter: "¶",
      desc: L("把已保存的研究整理成论文稿。", "Write saved research up as a paper draft.") }),
  };

  const STATES = {
    CREATED: () => [L("已创建", "Created"), "live"], DISCOVERING: () => [L("找题中", "Finding"), "live"],
    SOLVING: () => [L("求解中", "Solving"), "live"], FORMALIZING: () => [L("形式化中", "Formalizing"), "live"],
    ORGANIZING: () => [L("撰写中", "Writing"), "live"], REPORTING: () => [L("整理记录", "Recording"), "live"],
    COMPLETED: () => [L("已结束", "Finished"), ""], PAUSED: () => [L("已暂停", "Paused"), "warn"],
    RATE_LIMITED: () => [L("额度受限", "Rate limited"), "warn"], FAILED: () => [L("出错", "Failed"), "bad"],
    CANCELLED: () => [L("已停止", "Stopped"), "warn"],
  };

  const LEVELS = {
    CLAIMED: () => [L("智能体自述", "Agent's claim"), ""],
    TEAM_ACCEPTED: () => [L("主管采纳", "Supervisor-accepted"), "accent"],
    KERNEL_CHECKED: () => [L("Lean 内核已检验", "Kernel-checked"), "ok"],
    REJECTED: () => [L("主管否定", "Rejected"), "bad"],
  };

  const RUNGS = {
    claimed: () => [L("智能体提交", "Claimed"), L("研究者给出证明", "A researcher submitted a proof")],
    team_accepted: () => [L("主管采纳", "Supervisor-accepted"), L("另一会话逐步审查（模型意见）", "Reviewed by another session (a model's opinion)")],
    submitted: () => [L("提交 Lean 源码", "Lean submitted"), L("源码已冻结", "Sources frozen")],
    kernel_checked: () => [L("内核检验", "Kernel-checked"), L("控制器独立编译与重放（机器事实）", "Recompiled and replayed by the controller (a machine fact)")],
    statement_reviewed: () => [L("陈述已审", "Statement reviewed"), L("主管核对形式陈述与原题（模型意见）", "Supervisor compared it with the problem (a model's opinion)")],
    human_confirmed: () => [L("人工确认", "Human-confirmed"), L("请你对照 Lean 陈述确认", "For you: read the Lean statement")],
  };

  const KINDS = {
    codex: () => L("Codex · ChatGPT 登录", "Codex · ChatGPT login"),
    "codex-api": () => L("Codex · API 密钥", "Codex · API key"),
    responses: () => L("Responses API", "Responses API"),
  };

  const SOURCES = {
    builtin: () => L("内置", "built-in"), config: () => "config.yaml", workspace: () => L("本工作区", "workspace"),
  };

  const SIGNALS = {
    claimed_complete: () => [L("声称完成", "claims complete"), "accent"], partial: () => [L("部分结果", "partial"), ""],
    check_failed: () => [L("机检未通过", "check failed"), "bad"], unsolved: () => [L("未得结果", "no result"), "warn"],
  };

  const STANDING = {
    supervisor_accepted: () => [L("主管采纳", "accepted"), "ok"], supervisor_rejected: () => [L("主管否定", "rejected"), "bad"],
    needs_recheck: () => [L("需复查", "needs recheck"), "warn"], retracted: () => [L("已撤回", "retracted"), "warn"],
    unverified: () => [L("未审", "unreviewed"), ""], supervisor_needs_work: () => [L("待完善", "needs work"), "warn"],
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
    workflow: (key) => lookup(WORKFLOWS, key, { name: key, tag: "", letter: "·", desc: "" }),
    state: (key) => lookup(STATES, key),
    level: (key) => lookup(LEVELS, key),
    rung: (key) => lookup(RUNGS, key, [key, ""]),
    kind: (key) => lookup(KINDS, key, key),
    source: (key) => lookup(SOURCES, key, key),
    signal: (key) => lookup(SIGNALS, key),
    standing: (key) => lookup(STANDING, key),
    outcome: (text) => (MathARCS.state.lang === "zh" && OUTCOMES[text]) || text,
    order: ["find", "solve", "formalize", "organize"],
  };
})();
