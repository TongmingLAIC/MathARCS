# 配置

[English](configuration.md) | 简体中文 · [总览](../README.cn.md)

工作区根目录下的 `config.yaml` 是可选的，每个键都有默认值。带注释的完整参考见
[`config.example.yaml`](../config.example.yaml)，`matharcs init` 会生成一份简短的入门文件。
命令行选项和浏览器表单只覆盖单次运行；每次运行都会保存自己的一份冻结副本。

## 各配置段

| 配置段 | 控制什么 |
| --- | --- |
| `backend` | 不是智能体，只是新建智能体的初始设置：`mode`（`codex` / `chat`）、`codex_auth`、`model`、`reasoning_effort`、联网搜索与网络访问 |
| `agents` | 在这里定义的池中智能体——见[智能体](agents.cn.md) |
| `solve`、`formalize` | 团队：`agents`（席位）、`supervisor`、`max_groups`、`supervisor_timeout_seconds`、`board_review_interval_seconds`、`adaptive_coordination` |
| `formalize.lean` | 控制器的 Lean 检验：`required`、`command`、`library_paths`、时间与内存上限 |
| `find`、`organize` | 助手（`agent`）；找题时的来源抓取，以及交给求解的档案大小 |
| `budget` | 时间、模型调用次数、token、`solve_until_budget_exhausted`、`allow_api_billing` |
| `resources` | 可同时进行的运行数和 Lean 检验数；内存保护 |
| `tools` | 控制器自身抓取来源时的限制 |
| `model_providers` | 具名的 OpenAI 兼容 Responses 接口 |

## 预算

- `max_wall_time_minutes` 统计的是活跃时间，排队和停止期间不计入。对团队流程而言，到点后不再派发新的尝试；
  正在进行的尝试会完成并接受审查。
- `max_iterations` 是一次运行中所有智能体的模型调用总数，包含主管的调用。系统始终为收尾审查预留一次调用。
- `max_input_tokens` / `max_output_tokens` 在两次调用之间检查。如果设置了上限而某次调用没有报告用量，
  运行会暂停，而不是靠猜测继续。
- `allow_api_billing: false` 会拒绝任何包含 API 计费智能体的任务。
- `solve.supervisor_timeout_seconds` 限制单次主管调用的时长，设为 `null` 则让长时间的审查自然结束。
  智能体自己的 `native_turn_timeout_seconds`（写在它的 `backend` 里）限制工作者的单个回合（默认不限）。

## Lean 与内存

`formalize.lean` 配置的是控制器的检验，而不是智能体在自己命令行里运行的内容。

| 键 | 含义 |
| --- | --- |
| `required` | `true`：本机无法执行检验时拒绝启动形式化任务。`false`：允许收集标为“未验证”的草稿 |
| `command` | `lean` 可执行文件；`leanchecker` 必须在同一工具链中 |
| `library_paths` | 预编译库目录（Mathlib 及其依赖）；视为可信，不会被重新构建 |
| `timeout_seconds` | 对一次提交完成编译、重放、检视的总时间上限 |
| `memory_mb` | 每个 Lean 进程自身的 `-M` 阈值 |
| `address_space_mb` | 每个进程的虚拟地址空间上限；须明显大于 `memory_mb`，因为 Lean 会预留栈空间并映射库文件 |
| `max_object_mb`、`max_total_object_mb` | 编译产物的大小限制 |

导入整个 Mathlib 时，每个 Lean 进程约占 6.5 GB 常驻内存，每次检验约两分钟（Lean 4.36 实测）——智能体自己的
命令行和控制器的检验都是如此；默认值（`memory_mb: 8192`、`address_space_mb: 32768`）已为此留出空间。
因这些上限而中止的检验会以 `MEMORY_LIMIT` 结束，并指出该调高哪一项。
请按“单进程用量 × 形式化席位数”来估算，除非机器内存很大，否则把 `resources.max_concurrent_formal` 保持为 1。
在 WSL 上请先在 `.wslconfig` 中调高虚拟机内存。`resources.memory_soft_limit_mb` 会在采样到的进程树内存超限时
让运行协作式地停下；`min_available_memory_mb` 会在机器内存紧张时推迟启动。

## 模型服务商

```yaml
model_providers:
  lab:
    label: 实验室网关
    chat: {base_url: https://llm.example.org/v1, api_key_env: LAB_API_KEY, tools: []}
    models:
      - {id: lab-large, reasoning_efforts: [low, high], default_reasoning_effort: high}
agents:
  - id: lab
    backend: {provider: lab, model: lab-large}
```

服务商必须支持 Responses API；`tools` 列出它支持的托管工具（空列表表示没有）。
使用自定义接口的智能体没有默认模型，需要明确指定。

## 从 0.1 升级

0.1 的 `config.yaml` 仍可加载：已移除的键会被丢弃，位置变动的键会自动转换。

| 0.1 | 0.2 |
| --- | --- |
| `backend` 作为每个任务的智能体 | 不再是智能体，只是新建智能体的初始设置：请向池中添加智能体（`codex_identity: default` 沿用 `.matharcs/codex-home` 中的登录） |
| `solve.parallel_agents: N` | 仍可使用：表示池中第一个智能体的 N 个席位；建议改用 `solve.agents` |
| `solve.agent_slots`、`solve.supervisor_backend` | 成为池中的智能体，并由团队选用（`solve.agents`、`solve.supervisor`）；`.matharcs/agents.json` 照常读取 |
| `verification.lean_command`、`lean_library_paths` | `formalize.lean.command`、`library_paths` |
| `verification.fetch_sources`、`max_sources` 等，以及 `discovery.*` | `find.*` |
| `budget.max_external_cost_usd: 0` | `budget.allow_api_billing: false` |
| `backend.mode: work` | `codex` |

以下功能已移除，若仍被选用会给出明确的错误提示：结构化协议（`execution: structured`）、手动转交
（`mode: manual`）、分配式调度（`coordination: allocation`）。同时移除的还有：Verify 流程、旧的
find→solve→verify `run`、`submit`、`demo`，以及 `--mode`、`--execution`、`--parallel-agents` 选项。

0.1 保存的运行记录无法在 0.2 中打开。它们不会被迁移，也不会被修改：文件仍留在 `runs/` 下，
`matharcs status` 和浏览器会提示有多少条被跳过。
