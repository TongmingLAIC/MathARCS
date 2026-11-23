# 智能体

[English](agents.md) | 简体中文 · [总览](../README.cn.md)

一个工作区能用的所有智能体都放在同一个**智能体池**里。各流程从池中取用：求解和形式化安排任意数量的
智能体组成团队，找题和成文各用一个。

## 智能体的类型

| 类型 | 是什么 | 如何登录 | 可以担任 |
| --- | --- | --- | --- |
| Codex · ChatGPT 登录 | 官方 Codex 智能体：本地工作区、命令行、文件、联网搜索 | 在本工作区内登录 ChatGPT 账号 | 任何席位、主管、助手 |
| Codex · API 密钥 | 同一个智能体，按 API 密钥计费 | 环境变量 | 任何席位、主管、助手 |
| Responses API | 兼容 OpenAI Responses 的接口，使用托管工具，没有本地工作区 | 环境变量 | 求解席位、主管、助手——**不能**担任形式化席位 |

形式化席位要在本地编写并编译 Lean 文件，所以必须是 Codex 智能体。

## 池在哪里定义

1. **`default`**——始终存在，即 `config.yaml` 中的 `backend` 段。
2. **`config.yaml` 的 `agents:`**——声明式，适合共享一套配置。
3. **`.matharcs/agents.json`**——由浏览器“智能体池”页面和 `matharcs agents` 命令维护，
   不能覆盖 `config.yaml` 中已有的 id。

```bash
matharcs agents                                   # 列出智能体及其来源、就绪状态
matharcs agents add codex-b --label "账号 B"       # 第二个 ChatGPT 账号
matharcs agents login codex-b                     # 登录（无图形界面时加 --device-auth）
matharcs agents add api --kind responses --api-key-env OPENAI_API_KEY
matharcs agents add codex-api --kind codex-api --api-key-env OPENAI_API_KEY
matharcs agents add fast --account codex-b --model <模型>   # 共用登录，换一个模型
matharcs agents remove api
matharcs agents test [ID ...]                     # 每个智能体发一次最小的真实请求
```

YAML 写法见 [`config.example.yaml`](../config.example.yaml)。

## “就绪”不等于“服务商接受”

列表和 `matharcs doctor` 只报告本机能确认的事：登录存在、密钥变量已设置。服务商是否愿意为这个账号和模型
提供服务，只有问它才知道。`matharcs agents test`，或智能体卡片上的**测试连接**，会按该智能体自己的线路
发一次最小请求并显示服务商的答复，消耗该智能体的少量额度。建议在添加智能体之后、启动长任务之前运行一次。

同一个账号可能在一种通道上被拒绝、在另一种通道上可用：例如某些组织的 API 额度不允许用于 Codex，
作为“Codex · API 密钥”智能体会被拒绝，而同一把密钥作为“Responses API”智能体可以正常使用。

## 安排团队

```yaml
solve:
  agents: [default, default, codex-b]   # 三个席位：default 开两个会话，codex-b 一个
  supervisor: api                       # 可选：独立的主管
```

也可以在单次运行时指定：`--agents default,default,codex-b --supervisor api`，或在浏览器里用席位加减按钮。

- **重复同一个 id，就是同一账号开多个会话**，每个会话有自己的对话和工作区。
  让两名研究者并行并不需要第二个账号。
- **不同的 id 是不同的账号或服务商**，可用来分摊用量上限，或对比不同模型。
- **主管。** 默认由 1 号席位的智能体在一个独立会话中兼任，利用它自己两次研究之间的间隙，因此不会增加并发调用。
  独立主管有自己的连接，可以在所有席位都忙碌时进行审查（多一个并发调用）。
- **`--model` / `--reasoning-effort`** 只对本次运行、对所有选中的智能体生效，便于在两次运行之间只改变一个变量。

## 一经创建，终身固定

创建运行时，席位会从池中解析出来并写进这次运行自己的 `config.yaml`：席位 id、池中智能体、通道、模型、
推理强度、登录空间。此后：

- 修改或移除池中的智能体，不会影响已保存的运行；
- 恢复运行时，绝不会把某个会话换到别的账号或模型上；
- 遇到认证或额度问题时运行会暂停，不会自动轮换到其它账号。

## 登录与密钥

- 每个 ChatGPT 登录都保存在**工作区内部**：`default` 用 `.matharcs/codex-home`，其余用
  `.matharcs/codex-accounts/<登录空间>`。你平时的 Codex CLI / IDE 登录不会被读取、复制或改动。
- 智能体默认各自登录；要共用登录，用 `--account <登录空间>`（YAML 中为 `codex_identity`）指向另一个
  智能体的登录空间，`default` 表示工作区默认登录。
- API 密钥从运行 `matharcs` 的进程环境变量中读取。系统只保存变量**名称**，
  密钥本身绝不会写入文件、日志或命令行参数。
- 智能体启动的命令行里，所有已知的凭据变量都会被清空。
- `budget.allow_api_billing: false` 会拒绝任何包含 API 计费智能体的任务（包括作为主管）；订阅登录不受影响。
- 仅对本工作区生效的代理：`.matharcs/network.json`，可设 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY`。

自定义的 OpenAI 兼容服务商在 `model_providers` 下声明一次，再由池中的智能体引用——
见[配置](configuration.cn.md#模型服务商)。
