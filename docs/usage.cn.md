# 使用

[English](usage.md) | 简体中文 · [总览](../README.cn.md)

## 安装

```bash
conda env create -f environment.yml && conda activate matharcs
# 或在自己的虚拟环境中（Python 3.11+）：
pip install -e ".[dev,research]"
```

| 想使用 | 还需要 |
| --- | --- |
| Codex 智能体 | `PATH` 中有官方 `codex` 命令行 |
| Responses API 智能体 | 环境变量中的 API 密钥 |
| 形式化 | Lean 4（`lean`、`leanchecker`）、`bwrap`（bubblewrap）和 `prlimit`；多数数学内容还需要预编译的 Mathlib——[详见](workflows.cn.md#formalize-形式化) |
| PDF 论文稿 | `pip install -e ".[reports]"` 并执行 `playwright install chromium` |

新工作区里还没有智能体：先添加一个并登录，可以在**智能体池**页面操作，也可以用 `matharcs agents add <id>`
和 `matharcs agents login <id>`（见[智能体](agents.cn.md)）。
`matharcs doctor` 会报告本机的就绪情况：池中每个智能体，以及 Lean 检验环境。
`matharcs agents test` 再向每个智能体的服务商发一次最小请求，确认它确实可用。

## 浏览器工作区

```bash
matharcs serve            # 打印访问地址；--open 自动打开，--port 指定端口
```

工作区就是运行命令时所在的目录（或用 `--root DIR` 指定，写在 `serve` 之前）。页面打开时是**概览**，
另外四部分分在“研究”与“资源”两组：

- **概览**——页首提供“新建任务”（池中还没有智能体时为“添加智能体”）。
  几项统计：“运行中”与“待处理”（出错、中断、暂停或额度受限）的运行，点击即在运行记录中按同一条件筛选；
  按证据等级统计的结果；智能体池。下面是研究流程（各阶段的运行数与最多能确立的证据）、最近运行和下一步：
  主管已采纳、但还没有据以开始形式化任务的证明，以及每个已通过内核检验、等你阅读 Lean 陈述的形式化。
  概览自己不读取登录状态或额度，只显示智能体池页面已读到的。
- **新建任务**——选择流程中的一个阶段，填写输入，安排智能体，启动。
  表单旁的任务概要列出席位（按启动后的编号）和这个阶段最多能确立的证据。
- **运行记录**——每次运行都是一条实验记录：证据阶梯、团队与证明板、结果、实时活动、完整记录。
  列表可按状态筛选（全部、运行中、待处理、已结束），也可按标题或编号搜索。
  在已结束的运行上点击“形式化这个结果”或“整理成文”即可启动下一阶段。
- **智能体池**——添加智能体并登录；页首的概况按类型统计智能体、已登录的 ChatGPT 登录数，
  以及点击“查看额度”后额度已用完的登录数。已登录只说明凭据保存在本工作区，服务商是否接受，以“测试连接”为准。
  见[智能体](agents.cn.md)。
- **问题库**——你输入的、导入的或从找题结果中选出的问题。

任务在独立的后台进程中运行，关闭页面或关闭服务都不会中止它们。

| 命令 | 作用 |
| --- | --- |
| `matharcs serve --status` | 列出本工作区正在运行的界面服务及其地址；不做任何修改 |
| `matharcs serve --stop` | 关闭界面服务（全部端口，或用 `--port` 指定一个）；研究进程继续运行 |
| `matharcs serve --wsl-direct` | 允许 WSL 的 Windows 宿主直接访问；默认只接受本机回环地址 |

`--status` 和 `--stop` 要使用与启动时相同的 `--root` / `--config`。更新 MathARCS 后请先运行一次
`matharcs serve --stop`：旧版本启动的服务仍会提供更新后的页面，页面会提示这一点，且不向它提交任何修改。
`--status` 会列出这样的服务，`--stop` 也会关闭它。

## 命令

全局选项写在最前面：`matharcs --root DIR --config FILE <命令>`。

### solve——团队求解一个问题

```bash
matharcs solve --prompt "证明对任意 n ≥ 1 ……"
matharcs solve --problem odd-sum --agents codex-a,codex-a,codex-b --supervisor api --budget-time 3h
matharcs solve --from-find run-xxxxxxxxxxxx --problem <候选清单中的 id>
```

`--agents` 用池中的 id 列出各个席位；重复同一个 id 表示同一智能体开多个会话。
不写则使用 `config.yaml` 中的 `solve.agents`（未配置时为池中第一个智能体的一个席位）。
`--message` 给团队一个方向（优先尝试的方法、需要强调的方面），不会改动问题陈述本身。
其它选项：`--max-calls`、`--max-groups`、`--full-budget`，以及 `--model`、`--reasoning-effort`
（仅对本次运行、对所有选中的智能体生效）。

### formalize——写成 Lean 4，由控制器检验

```bash
matharcs formalize --from-run run-xxxxxxxxxxxx             # 取被采纳的证明，没有则取最新一份
matharcs formalize --from-run run-xxxxxxxxxxxx --candidate candidate-xxxxxxxxxxxx
matharcs formalize --problem odd-sum --proof examples/odd_sum.proof.md
matharcs formalize --problem add-zero                      # 只有命题：证明也由团队寻找
```

团队选项与 solve 相同；不写 `--agents` 时使用 `formalize.agents`（未配置时为池中第一个 Codex 智能体的
一个席位）。席位必须是 Codex 智能体；主管可以是任意智能体。

### 先求解再形式化

```bash
matharcs run --prompt "……" --agents codex-a,codex-a --budget-time 2h
```

先运行求解；只有主管采纳了完整证明时才继续形式化。时间预算对两个阶段分别生效。求解开始前，会先确认
形式化能够启动：它的席位（`--formalize-agents`，不写则与 formalize 相同）和 Lean 检验。

### find 与 organize——各用一个助手

```bash
matharcs find --query "组合数学中可形式化的公开猜想" --count 5
matharcs organize --from-run run-xxxxxxxxxxxx --language zh --instructions "面向组合数学读者"
```

`--agent ID` 从池中指定助手（不写时用 `find.agent` / `organize.agent`，未配置时用池中第一个智能体）。
找题以候选清单结束，不会自动开始求解。成文接受求解或形式化任务，并且始终同时生成中文和英文两份稿件。

### 其它命令

| 命令 | 用途 |
| --- | --- |
| `matharcs agents [list\|add\|remove\|login\|test\|usage]` | 管理智能体池；`test` 向每个服务商发一次最小请求；`usage` 查询每个 ChatGPT 登录的剩余额度和重置时间——见[智能体](agents.cn.md) |
| `matharcs add --statement/--file/--url` | 保存一个问题；`--formal-target` 指定必须证明的 Lean 命题 |
| `matharcs problems` | 列出已保存的问题 |
| `matharcs status [RUN] [--json]` | 列出全部运行，或查看其中一个 |
| `matharcs resume RUN [--message ...] [--budget-time ...] [--max-calls ...]` | 从检查点继续 |
| `matharcs stop RUN` | 平稳停止 |
| `matharcs report RUN [--show]` | 重新生成实验记录 |
| `matharcs export RUN --format markdown\|json\|pdf\|bundle\|public_bundle [--output FILE] [--language zh\|en]` | 导出记录，或导出成文任务的稿件与材料 |
| `matharcs init` / `matharcs doctor` | 生成入门版 `config.yaml` / 检查本机就绪情况 |

## 停止与恢复

- **停止**会让正在运行的智能体结束当前回合并保存检查点，已保存的内容不会丢失。
- **恢复**会接续原来的会话。`--budget-time` 和 `--max-calls` 填的是新的**总量**，不是追加量。
  `--message` 用来给出方向；团队会一直遵循它，直到你用新的方向替换。
- **因时间或调用上限而结束**的团队运行，提高对应上限后即可继续。**已采纳结果后结束**的运行（以及已完成的
  助手任务）需要新的 `--message` 才会继续：原结果保留在记录中，主管会结合新方向重新判断。
- 运行因错误而停下时（智能体失败或被限流、检查点被拒绝），命令以非零状态退出；
  正常结束、手动停止和达到预算上限都以 0 退出。
- 一次运行**自始至终使用同一批智能体**。想换智能体或模型，请新建运行。
- 在团队流程中，时间预算到点后只是**不再派发新的尝试**；已经在跑的尝试会完成并接受审查，
  所以实际结束时间可能略晚于上限。
- 进程意外退出后，恢复时会读取已保存的回执或接续原会话；没有任何进程在运行的那段时间不计入预算。

## 运行目录里有什么

```
runs/run-xxxxxxxxxxxx/
  report.md                 实验记录：输入、智能体、用量、结果
  config.yaml               冻结的配置，包含已固定的席位
  metadata.json  checkpoints/  events.jsonl  metrics.json  usage.json
  candidates/               每一个提交的版本，不可变
  tasks/<task>/<attempt>/   提示词、回答、可见进展、原始事件、逐字输出、回执
  operator-messages.jsonl   从席位窗口发出的消息；送达情况记在检查点里
  workspace/                第一位工作者的工作区（其中 bulletin/ 是证明板视图）
  solve-workspaces/<id>/    其它工作者及主管的工作区
  solve-board/materials/    发布到证明板时被冻结的文件
  solve/summary.md          团队的收尾总结
  formal/checks/<key>/      控制器 Lean 检验：日志与 receipt.json
  discovery-context/        所选问题的找题档案（已冻结）
  organized/                report.zh.md  report.en.md  *.pdf  paper/  materials/  handoff/
```

权威检查点保存在 SQLite（`.matharcs/state.sqlite3`）中；上面这些文件是它的可重建投影，加上智能体写下的内容。
