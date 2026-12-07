"use strict";
/* A team seat's window: its workspace as a read-only file tree, its turns as they happen, and a
   box to message the agent. It keeps its own DOM and appends to it, so following a live turn
   never rebuilds the page. */

(() => {
  const { state, L, h, icon, api, when, compact, labels, badge } = MathARCS;
  const LIVE = 500, IDLE = 5000, TREE = 3000, RECENT = 120, DRAFT = 200000;
  let win = null;

  const STATUS = {
    // A turn's transport state: progress is teal; finishing a turn is not evidence, so it stays grey.
    RUNNING: () => [L("进行中", "Running"), "accent", true], COMPLETED: () => [L("完成", "Completed"), ""],
    INTERRUPTED: () => [L("中断", "Interrupted"), "warn"], FAILED: () => [L("失败", "Failed"), "bad"],
    RATE_LIMITED: () => [L("额度受限", "Rate limited"), "warn"], UNSUPPORTED: () => [L("不可用", "Unavailable"), "bad"],
  };
  const chip = (status) => {
    const [label, tone, live] = STATUS[status]?.() || [status || "—", ""];
    return badge(label, tone, live);
  };
  const tokens = (usage) => (usage && (usage.input_tokens || usage.output_tokens)
    ? L(`输入 ${compact(usage.input_tokens)} · 输出 ${compact(usage.output_tokens)} token`, `${compact(usage.input_tokens)} in · ${compact(usage.output_tokens)} out tokens`) : "");
  const size = (bytes) => (bytes < 1024 ? `${bytes} B` : bytes < 1048576 ? `${(bytes / 1024).toFixed(1)} KB` : `${(bytes / 1048576).toFixed(1)} MB`);
  const seatName = (seat) => (seat.id === "supervisor" ? L("主管", "Supervisor") : seat.label);
  const alive = (current) => win === current && !current.stopped && state.route.name === "agent"
    && state.route.id === current.run && state.route.seat === current.seat;
  /** replaceChildren would insert "null" as text: drop empty children first. */
  const fill = (node, ...children) => node.replaceChildren(...children.flat().filter((child) => child !== null && child !== undefined && child !== false && child !== ""));
  const url = (current, tail = "") => `/api/runs/${current.run}/seats/${encodeURIComponent(current.seat)}${tail}`;

  // ---------- Layout ----------
  function build(run, seat) {
    const current = { run, seat, lang: state.lang, info: null, turns: new Map(), follow: true, listings: new Map(),
      expanded: new Set([""]), file: null, treeAt: 0, seatsAt: 0, stopped: false, error: "" };
    current.title = h("div.aw-title");
    current.subtitle = h("div.hint");
    current.chooser = h("select.aw-seat", { "aria-label": L("切换席位", "Switch seat"),
      onchange: () => { location.hash = `#/runs/${run}/agents/${current.chooser.value}`; } });
    const pane = (name, label) => h("button", { type: "button", onclick: () => { current.root.dataset.pane = name; paneButtons(current); } }, label);
    current.panes = h("div.seg.aw-panes", pane("files", L("文件", "Files")), pane("stream", L("过程", "Activity")));
    current.notice = h("div.aw-notice");
    current.tree = h("div.aw-scroll");
    current.treeHint = h("span.hint");
    current.viewerHead = h("div.aw-pane-head");
    current.viewer = h("div.aw-scroll.aw-viewer");
    current.list = h("div.aw-turns");
    current.followButton = h("button.btn.ghost.sm", { type: "button", onclick: () => { current.follow = true; down(current); followLabel(current); } });
    current.stream = h("div.aw-scroll.aw-stream", {
      onscroll: () => {
        const box = current.stream;
        current.follow = box.scrollHeight - box.scrollTop - box.clientHeight < 48;
        followLabel(current);
      },
    }, current.list);
    current.inbox = h("div.aw-inbox");
    current.draft = h("textarea.aw-draft", { rows: 2, maxLength: 8000, placeholder: L("给这个智能体发消息……（Ctrl/⌘ + Enter 发送）", "Message this agent… (Ctrl/⌘ + Enter to send)"),
      onkeydown: (event) => { if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) { event.preventDefault(); send(current); } } });
    current.sendButton = h("button.btn.primary", { type: "button", onclick: () => send(current) }, icon("send"), L("发送", "Send"));
    current.composeHint = h("div.hint");
    current.root = h("div.agent-window",
      h("header.aw-head",
        h("div.aw-head-main", h("img.aw-mark", { src: "/mark.svg", alt: "MathARCS" }),
          h("a.btn.ghost.sm", { href: `#/runs/${run}` }, icon("back"), L("返回运行", "Back to run")), h("span.aw-divider"), current.title),
        h("div.aw-head-side", current.subtitle, current.chooser, current.panes)),
      current.notice,
      h("div.aw-body",
        h("section.aw-pane.aw-files-pane", h("div.aw-pane-head", h("strong", icon("folder"), L("工作目录", "Workspace")), current.treeHint), current.tree),
        h("section.aw-pane.aw-viewer-pane", current.viewerHead, current.viewer),
        h("section.aw-pane.aw-stream-pane", h("div.aw-pane-head", h("strong", icon("activity"), L("过程", "Activity")), current.followButton), current.stream,
          h("div.aw-composer", current.inbox, h("div.aw-compose-row", current.draft, current.sendButton), current.composeHint))));
    current.root.dataset.pane = "stream";
    paneButtons(current);
    followLabel(current);
    viewer(current);
    return current;
  }
  function paneButtons(current) {
    [...current.panes.children].forEach((button, index) => button.classList.toggle("active", ["files", "stream"][index] === current.root.dataset.pane));
  }
  function followLabel(current) {
    current.followButton.textContent = current.follow ? L("正在跟随最新", "Following live") : L("跟随最新 ↓", "Follow live ↓");
    current.followButton.disabled = current.follow;
  }
  function down(current) { current.stream.scrollTop = current.stream.scrollHeight; }

  function head(current) {
    const info = current.info, running = info.turns.some((turn) => turn.running);
    const idle = info.busy ? L("等待调度", "Waiting") : info.run_state === "COMPLETED" ? L("已结束", "Finished") : L("已停止", "Stopped");
    const kind = info.id === "supervisor" ? "supervisor" : info.kind === "responses" ? "responses" : "codex";
    // Who answers in this seat, as one quiet line: pool agent · transport · model · effort.
    const meta = [info.agent && info.agent !== info.label ? info.agent : null, info.kind === "responses" ? "Responses API" : "Codex",
      info.model, info.reasoning_effort].filter(Boolean).join(" · ");
    fill(current.title, h(`span.avatar.k-${kind}`, icon(kind === "supervisor" ? "review" : labels.kindIcon(kind))),
      h("div.aw-name-block",
        h("div.aw-name-row", h("h1", seatName(info)), info.id !== "supervisor" && info.id !== info.label ? h("code.hint", info.id) : null,
          running ? badge(L("工作中", "Working"), "accent", true)
            : info.state === "limited" ? badge(L("额度已用完，本次运行不再派给它", "Usage limit reached: sits out this run"), "warn") : badge(idle, "")),
        h("div.aw-meta", { title: L("池中智能体 · 通道 · 模型 · 推理强度", "Pool agent · transport · model · effort") }, meta)));
    current.subtitle.textContent = `${labels.workflow(info.workflow).name} · ${info.title}`;
    current.treeHint.textContent = info.workspace;
    document.title = `${seatName(info)} · MathARCS`;
  }
  async function seats(current) {
    const data = await api(`/api/runs/${current.run}/seats`);
    if (!alive(current)) return;
    current.chooser.replaceChildren(...data.seats.map((seat) => h("option", { value: seat.id },
      `${seatName(seat)}${seat.running ? " ●" : ""} · ${seat.kind === "responses" ? "Responses" : "Codex"}`)));
    current.chooser.value = current.seat;
    current.seatsAt = Date.now();
  }

  // ---------- Messages to the agent ----------
  async function send(current) {
    const text = current.draft.value.trim();
    if (!text || current.sending) return;
    current.sending = true;
    current.sendButton.disabled = true;
    try {
      const message = await api(url(current, "/messages"), { text });
      current.draft.value = "";
      if (current.info) { current.info.messages = [...(current.info.messages || []), message]; inbox(current); }
    } catch (error) { fill(current.composeHint, h("span.aw-error", error.message)); }
    finally { current.sending = false; current.sendButton.disabled = false; }
  }
  function inbox(current) {
    const info = current.info, numbers = new Map(info.turns.map((turn, index) => [turn.id, index + 1]));
    fill(current.inbox, (info.messages || []).slice(-5).map((message) => {
      const how = message.delivered, turn = how && (numbers.get(how.turn) || "?");
      // Delivery is a record of how the message reached the agent, not evidence: no green.
      const status = !how ? h("span.chip.warn", L("等待送达", "Waiting"))
        : how.how === "steer" ? h("span.chip.outline", icon("check"), L(`已插入第 ${turn} 回合`, `Steered into turn ${turn}`))
          : h("span.chip.outline", icon("check"), L(`已放进第 ${turn} 回合的提示`, `In turn ${turn}'s prompt`));
      return h("div.aw-sent", h("div.aw-text", message.text), h("div.row", h("span.hint", when(message.at)), status));
    }));
    fill(current.composeHint, !info.busy
      ? L("运行现在没有在进行：消息会在这个席位下次工作时送达（先在运行页继续运行）。", "The run is not running: a message reaches this seat when it next works (resume the run first).")
      : info.kind === "responses"
        ? L("它在工作时，消息随它下一次工具调用的结果一起送达；空闲时放进它下一回合的提示。", "While it works, a message goes with its next tool results; when idle, into its next turn's prompt.")
        : L("它在工作时，消息在当前这一步结束后插入正在进行的回合；空闲时放进它下一回合的提示。", "While it works, a message joins the running turn after its current step; when idle, its next turn's prompt."));
  }

  // ---------- Turns ----------
  function turns(current) {
    const list = current.info.turns;
    list.forEach((turn, index) => {
      let record = current.turns.get(turn.id);
      if (!record) {
        record = { id: turn.id, cursor: 0, items: new Map(), done: false, open: false };
        record.head = h("button.aw-turn-head", { type: "button", onclick: () => { record.open = !record.open; show(record); if (record.open) poll(current, record); } });
        record.body = h("div.aw-turn-body");
        record.end = h("div.aw-turn-end");
        record.node = h("section.aw-turn", record.head, record.body, record.end);
        current.turns.set(turn.id, record);
        current.list.append(record.node);
        // A new turn opens while following; the first view opens only the latest.
        if (index === list.length - 1 && (current.follow || current.turns.size === 1)) record.open = true;
      }
      record.turn = turn;
      fill(record.head, h("span.aw-caret", icon("chevron")), h("strong", L(`第 ${index + 1} 回合`, `Turn ${index + 1}`)),
        h("span.hint", when(turn.started_at)), chip(turn.status), h("span.hint", tokens(turn.usage)));
      show(record);
    });
    if (!list.length) current.list.replaceChildren(h("div.empty", h("span.empty-icon", icon("clock")), L("这个席位还没有开始工作。", "This seat has not started yet.")));
    else if (current.list.querySelector(".empty")) current.list.querySelector(".empty").remove();
  }
  function show(record) {
    record.node.classList.toggle("open", record.open);
    record.head.setAttribute("aria-expanded", String(record.open));
  }
  async function poll(current, record) {
    if (record.busy) return;
    record.busy = true;
    try {
      for (let round = 0; round < 8 && alive(current) && !record.done; round += 1) {
        const live = record.turn?.running ? `&live=${record.live || 0}` : "";
        const data = await api(url(current, `/events?turn=${encodeURIComponent(record.id)}&after=${record.cursor}${live}`));
        if (!alive(current)) return;
        const moved = data.next !== record.cursor;
        record.cursor = data.next;
        data.entries.forEach((entry) => add(current, record, entry));
        if (data.deltas) { record.live = data.live_next; data.deltas.forEach((delta) => draft(record, delta)); }
        if (data.end) { record.done = true; fill(record.end, ending(data.end)); }
        if (!data.entries.length || !moved) break;
      }
      if (current.follow) down(current);
    } finally { record.busy = false; }
  }
  function add(current, record, entry) {
    const node = item(current, entry);
    if (!node) return;
    if (entry.phase !== "started") node.dataset.final = "1";
    const known = entry.id && record.items.get(entry.id);
    if (known) known.replaceWith(node); else record.body.append(node);
    if (entry.id) record.items.set(entry.id, node);
  }
  /** Text as it streams in: a draft under its item until the completed item replaces it. */
  function draft(record, delta) {
    const known = delta.id && record.items.get(delta.id);
    if (!delta.id || known?.dataset.final) return;
    let target;
    if (delta.kind === "output") {
      if (!known) return;  // output follows its command's start
      target = known.querySelector(".aw-output") || known.appendChild(h("pre.aw-output"));
    } else {
      const node = known || h(`div.aw-entry.${delta.kind === "message" ? "aw-message" : "aw-reasoning"}`, h("div.aw-text"));
      if (!known) { record.body.append(node); record.items.set(delta.id, node); }
      target = node.querySelector(".aw-text");
    }
    if (target.textContent.length < DRAFT) target.append(delta.text);
  }
  function ending(end) {
    return h("div.stack-sm", h("div.row", h("span.hint", L("回合结束", "Turn ended")), chip(end.status),
      end.seconds ? h("span.hint", `${Math.round(end.seconds)} s`) : null, h("span.hint", tokens(end.usage))),
    end.error ? h("div.notice.bad", end.error) : null);
  }

  // ---------- Transcript entries (all text, never markup) ----------
  function item(current, entry) {
    const cut = (truncated) => (truncated ? h("div.hint", L("内容过长，只显示开头。", "Too long; only the beginning is shown.")) : null);
    switch (entry.type) {
      case "prompt":
        return h("details.aw-entry.aw-prompt", h("summary", L(`控制器发给它的提示 · ${entry.text.length} 字`, `The controller's prompt · ${entry.text.length} chars`)),
          h("pre.aw-text", entry.text), cut(entry.truncated));
      case "message":
        return entry.text ? h("div.aw-entry.aw-message", h("div.aw-text", entry.text)) : null;
      case "reasoning":
        return entry.text ? h("div.aw-entry.aw-reasoning", h("div.aw-text", entry.text)) : null;
      case "command": {
        const running = entry.phase === "started" || entry.status === "in_progress";
        const code = entry.exit_code;
        const status = running ? badge(L("运行中", "Running"), "accent", true)
          : code === null || code === undefined ? (entry.status ? h("span.chip", entry.status) : null)
            // The agent's own command, as its transport reports it: never shown as a check that passed.
            : h(`span.chip.${code === 0 ? "outline" : "bad"}`, L(`退出码 ${code}`, `exit ${code}`));
        return h("div.aw-entry.aw-command", h("div.aw-command-line", h("code", entry.language === "python" ? entry.command : `$ ${entry.command}`), status),
          entry.output ? h("pre.aw-output", entry.output) : null, cut(entry.truncated));
      }
      case "file_change":
        return h("div.aw-entry.aw-files", entry.changes.map((change) => h("div.row",
          h("span.chip", change.kind || L("修改", "change")),
          change.path && !change.path.startsWith("/") ? h("button.aw-link", { type: "button", onclick: () => reveal(current, change.path) }, change.path) : h("code", change.path))));
      case "search":
        return h("div.aw-entry.aw-note", L("搜索：", "Search: "), h("span", entry.query || "—"));
      case "tool":
        return h("div.aw-entry.aw-tool", h("div.row", h("span.chip", L("工具", "Tool")), h("code", entry.name)),
          entry.arguments ? h("details", h("summary", L("参数", "Arguments")), h("pre.aw-output", entry.arguments)) : null,
          entry.output ? h("details", h("summary", L("结果", "Result")), h("pre.aw-output", entry.output), cut(entry.truncated)) : null);
      case "plan":
        return h("div.aw-entry.aw-note", entry.items.map((step) => h("div", `${step.done ? "☑" : "☐"} ${step.text}`)));
      case "plan_text":
        return entry.text ? h("div.aw-entry.aw-note", h("div.hint", L("计划", "Plan")), h("div.aw-text", entry.text)) : null;
      case "user":
        return h("div.aw-entry.aw-user", h("div.hint", entry.replayed
          ? L("你发送的消息（上一回合中断，续接时重新附上）", "Your message (sent again: the turn it went with was cut short)")
          : L("你发送的消息", "Your message")), h("div.aw-text", entry.text));
      case "retry":
        return h("div.aw-entry.hint", `${L("重试：", "Retrying: ")}${entry.text}`);
      case "error":
        return h("div.aw-entry.notice.bad", entry.text);
      case "other":
        return h("div.aw-entry.hint", entry.label);
      default:
        return null;
    }
  }

  // ---------- Workspace ----------
  const files = (current, path) => api(url(current, `/files?path=${encodeURIComponent(path)}`));
  async function tree(current, paths = [...current.expanded]) {
    for (const path of paths) {
      try { current.listings.set(path, await files(current, path)); }
      catch (error) { current.listings.set(path, { type: "error", error: error.message }); }
      if (!alive(current)) return;
    }
    current.treeAt = Date.now();
    drawTree(current);
    const open = current.file?.data, parent = current.file && current.listings.get(current.file.path.split("/").slice(0, -1).join("/"));
    const now = parent?.entries?.find((entry) => `${parent.path ? parent.path + "/" : ""}${entry.name}` === current.file.path);
    if (open && now && (now.modified !== open.modified || now.size !== open.size)) openFile(current, current.file.path, true);
  }
  function drawTree(current) {
    const top = current.tree.scrollTop;
    const level = (path) => {
      const listing = current.listings.get(path);
      if (!listing) return null;
      if (listing.type === "error") return h("div.notice.bad", listing.error);
      if (listing.type !== "dir") return path ? null : h("div.hint", L("工作目录还不存在。", "The workspace does not exist yet."));
      return h("div.aw-tree-level", listing.entries.map((entry) => {
        const child = path ? `${path}/${entry.name}` : entry.name;
        const recent = listing.now - entry.modified < RECENT;
        const classes = `${current.file?.path === child ? ".active" : ""}${recent ? ".recent" : ""}${entry.name.startsWith(".") || entry.name === "__pycache__" ? ".dim" : ""}`;
        if (entry.type === "dir") {
          const open = current.expanded.has(child);
          return h("div", h(`button.aw-tree-row.dir${classes}${open ? ".open" : ""}`, { type: "button", "aria-expanded": String(open), onclick: () => toggleDir(current, child) },
            h("span.aw-caret", icon("chevron")), icon("folder", "kind"), h("span.aw-name", entry.name)), open ? level(child) : null);
        }
        const label = entry.type === "link" ? `${entry.name} ↪` : entry.name;
        return h(`button.aw-tree-row${classes}`, { type: "button", onclick: () => openFile(current, child) },
          h("span.aw-caret"), icon(entry.type === "link" ? "link" : "file", "kind"), h("span.aw-name", label), entry.type === "file" ? h("span.hint", size(entry.size)) : null);
      }), listing.truncated ? h("div.hint", L("条目过多，只列出前 2000 个。", "Too many entries; the first 2000 are listed.")) : null);
    };
    current.tree.replaceChildren(level("") || h("div.hint", L("正在读取…", "Loading…")));
    current.tree.scrollTop = top;
  }
  function toggleDir(current, path) {
    if (current.expanded.has(path)) { current.expanded.delete(path); drawTree(current); }
    else { current.expanded.add(path); drawTree(current); tree(current, [path]); }
  }
  /** Open a file named in the transcript: unfold its folders first. */
  function reveal(current, path) {
    const parts = path.split("/");
    const folders = parts.slice(0, -1).map((_, index) => parts.slice(0, index + 1).join("/"));
    folders.forEach((folder) => current.expanded.add(folder));
    tree(current, folders);
    openFile(current, path);
  }
  async function openFile(current, path, quiet) {
    const top = current.viewer.scrollTop;
    if (!quiet) { current.file = { path, data: null }; viewer(current); drawTree(current); current.root.dataset.pane = "files"; paneButtons(current); }
    try {
      const data = await files(current, path);
      if (!alive(current) || current.file?.path !== path) return;
      current.file.data = data;
    } catch (error) { if (current.file?.path === path) current.file.data = { type: "error", error: error.message }; }
    viewer(current);
    if (quiet) current.viewer.scrollTop = top;
  }
  function viewer(current) {
    const file = current.file, data = file?.data;
    if (!file) {
      fill(current.viewerHead, h("strong", icon("file"), L("文件", "File")), h("span.chip", L("只读", "Read-only")));
      current.viewer.replaceChildren(h("div.empty", h("span.empty-icon", icon("doc")), L("在左侧选择一个文件查看。", "Pick a file on the left to read it.")));
      return;
    }
    fill(current.viewerHead, h("strong.aw-path", icon("file"), file.path),
      data?.type === "file" ? h("span.hint", `${size(data.size)} · ${when(new Date(data.modified * 1000).toISOString())}`) : null,
      data?.truncated ? h("span.chip.warn", L("只显示前 1 MB", "First 1 MB shown")) : null);
    let body;
    if (!data) body = h("div.hint", L("正在读取…", "Loading…"));
    else if (data.type === "error") body = h("div.notice.bad", data.error);
    else if (data.type === "missing") body = h("div.hint", L("这个文件已经不存在。", "This file no longer exists."));
    else if (data.type === "link") body = h("div.notice", L(`符号链接，指向 ${data.target}。为安全起见不跟随链接。`, `A symbolic link to ${data.target}. Links are never followed.`));
    else if (data.type !== "file") body = h("div.hint", L("不是普通文件，不显示内容。", "Not a regular file; nothing to show."));
    else if (data.binary) body = h("div.hint", L(`二进制文件（${size(data.size)}），不显示内容。`, `Binary file (${size(data.size)}); not shown.`));
    else {
      const lines = data.text.split("\n");
      if (lines.length > 1 && lines.at(-1) === "") lines.pop();
      body = h("div.aw-code", h("pre.aw-gutter", lines.map((_, index) => index + 1).join("\n")), h("pre.aw-lines", data.text));
    }
    current.viewer.replaceChildren(body);
  }

  // ---------- Polling ----------
  async function tick(current) {
    if (!alive(current)) return;
    try {
      current.info = await api(url(current));
      if (!alive(current)) return;
      head(current);
      turns(current);
      inbox(current);
      if (Date.now() - current.seatsAt > 10000) await seats(current);
      for (const record of current.turns.values()) if (record.open && !record.done) await poll(current, record);
      if (Date.now() - current.treeAt > (current.info.busy ? TREE : TREE * 5)) await tree(current);
      if (current.error) { current.error = ""; current.notice.replaceChildren(); }
    } catch (error) {
      current.error = error.message;
      current.notice.replaceChildren(h("div.notice.bad", error.message));
    }
    if (alive(current)) setTimeout(() => tick(current), current.info?.busy ? LIVE : IDLE);
  }

  MathARCS.views.agent = function agent() {
    const { id, seat } = state.route;
    if (!win || win.run !== id || win.seat !== seat || win.lang !== state.lang) {
      if (win) win.stopped = true;
      win = build(id, seat);
      tick(win);
    }
    return win.root;
  };
})();
