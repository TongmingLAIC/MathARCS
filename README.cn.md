<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/matharcs-logo-dark.svg">
    <img src="assets/matharcs-logo.svg" width="720" alt="MathARCS">
  </picture>
</p>

<h2 align="center">自动形式化 · 推理 · 协作求解</h2>

<p align="center">
  <a href="README.md">English</a> | 简体中文
</p>

MathARCS（**A**utoformalization, **R**easoning, and **C**ollaborative **S**olving）是一个在本地运行的
数学研究实验平台。你维护一个**智能体池**（Codex 登录账号、API 密钥智能体、Responses API 端点），
并从中为两条核心流程安排任意数量的席位：

- **Solve 求解**——推理与协作求解。一名主管和若干自主研究者围绕共享证明板求解同一个问题。
- **Formalize 形式化**——自动形式化。团队把结果写成 Lean 4，由控制器自己对提交的源码重新编译并做内核检验。

两端各有一个单智能体助手：**Find 找题**检索公开的数学问题，**Organize 成文**把已保存的研究整理成论文稿。

```mermaid
flowchart LR
    P[("智能体池<br/>账号 · 模型")]
    F["找题 Find<br/><i>助手 · 1 个智能体</i>"]
    S["<b>求解 Solve</b><br/>主管 + N 名研究者<br/>共享证明板"]
    A["<b>形式化 Formalize</b><br/>M 名形式化者 → Lean 4<br/>控制器内核检验"]
    O["成文 Organize<br/><i>助手 · 1 个智能体</i>"]
    F -- "由你选题" --> S
    S -- "冻结的证明" --> A
    S -. "论文稿" .-> O
    A -- "源码 + 回执" --> O
    P -.-> F & S & A & O
    classDef core fill:#e3f4f1,stroke:#0a7f7a,color:#0b3b38;
    classDef aid fill:#f8fafb,stroke:#cfd8de,color:#3a4955,stroke-dasharray:4 3;
    class S,A core;
    class F,O aid;
```

## 一个“结果”在这里意味着什么

每次运行都会记录它实际达到了下面哪一级，并且绝不声称更高的一级。

| 证据等级 | 由谁确立 | 性质 |
| --- | --- | --- |
| `CLAIMED` | 写下它的智能体 | 自述 |
| `TEAM_ACCEPTED` | 主管对所提交的精确版本的审查 | 另一个模型会话的意见，可能出错 |
| `KERNEL_CHECKED` | 控制器：沙箱编译、内核重放、列出公理 | 关于**形式命题**的机器事实 |
| 人工确认 | 你 | Lean 陈述是否表达了原问题 |

平台没有单独的“LLM 验证”阶段。严谨性来自团队内部的审查、Lean 内核，以及把机器无法裁定的那个问题——
形式陈述是否忠实于原题——始终摆在读者面前。平台不评估新颖性。[各流程的工作方式](docs/workflows.cn.md)。

## 快速开始

```bash
conda env create -f environment.yml && conda activate matharcs   # 或：pip install -e .[dev,research]
matharcs serve --open
```

在浏览器中：**智能体池** → **添加智能体** → 在它的卡片上**用 ChatGPT 登录**（登录信息保存在本工作区，
与你平时的 Codex CLI 登录互不影响）→ **新建任务** → 输入问题 → 选择席位 → **开始求解**。任务在后台运行，
可以关闭页面稍后回来。

终端中的等价操作：

```bash
matharcs agents add codex-a                             # 一个使用自己 ChatGPT 登录的 Codex 智能体
matharcs agents login codex-a                           # 在本工作区内登录
matharcs agents test                                    # 每个智能体发一次最小请求，确认服务商接受
matharcs agents usage                                   # 每个 ChatGPT 登录的剩余额度和重置时间
matharcs solve --prompt "证明……" --agents codex-a,codex-a --budget-time 2h
matharcs formalize --from-run run-xxxxxxxxxxxx          # 需要 Lean 4 和 bubblewrap，见文档
matharcs organize --from-run run-xxxxxxxxxxxx           # 中英文论文稿，Markdown/PDF
matharcs find --query "组合数学中可形式化的公开猜想"
```

如果本机无法运行控制器的 Lean 检验，形式化任务会拒绝启动——没有经过检验的结果绝不会被标成“已检验”。
[配置 Lean](docs/workflows.cn.md#formalize-形式化)。

## 文档

| | |
| --- | --- |
| [使用](docs/usage.cn.md) | 安装、浏览器工作区、全部命令、停止与恢复、运行目录里有什么 |
| [智能体](docs/agents.cn.md) | 智能体池、席位与主管、登录与 API 密钥 |
| [流程](docs/workflows.cn.md) | 求解、形式化、找题、成文各自如何工作、各自能确立什么 |
| [配置](docs/configuration.cn.md) | `config.yaml` 的全部键、预算、Lean 与内存、从 0.1 升级 |
| [架构](docs/architecture.cn.md) | 代码包、检查点与恢复、隔离、测试 |

[成果展示](showcase/README.cn.md)：三个可供进一步撰写的候选结果，作为 0.1 版流程的历史记录保留。
