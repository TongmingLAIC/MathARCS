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

池中的智能体依次来自：

1. **`config.yaml` 的 `agents:`**——声明式，适合共享一套配置；在浏览器中只读。
2. **`.matharcs/agents.json`**——由浏览器“智能体池”页面和 `matharcs agents` 命令添加、编辑和移除，
   不能覆盖 `config.yaml` 中已有的 id。

所有智能体地位相同，没有内置的智能体。任务没有指定智能体时（`config.yaml` 和命令行都没有指定），使用池里的
第一个智能体；形式化使用第一个 Codex 智能体。命令行会打印它选用了哪一个；浏览器在找题和成文中预先选中它，
团队的席位则由你自己安排。`matharcs agents` 按这个顺序列出整个池。新添加的智能体排在最后，修改过的智能体
保持原位；想让任务用别的智能体，就明确指定它。

`config.yaml` 的 `backend` 段不是智能体，只是新建智能体的初始设置。在浏览器或用 `matharcs agents add`
新建的智能体沿用这些设置（Codex 命令、联网搜索、模型等），但从不沿用 `backend` 的登录；除非你另选类型，
新智能体是使用 ChatGPT 登录的 Codex 智能体。`agents:` 下的条目不继承 `backend`。

```bash
matharcs agents                                   # 按池中顺序列出智能体及其来源、就绪状态
matharcs agents add codex-a --label "账号 A"       # 一个使用自己 ChatGPT 登录的 Codex 智能体
matharcs agents login codex-a                     # 登录（无图形界面时加 --device-auth）
matharcs agents add codex-b --label "账号 B"       # 第二个账号，同样需要登录
matharcs agents add api --kind responses --api-key-env OPENAI_API_KEY
matharcs agents add codex-api --kind codex-api --api-key-env OPENAI_API_KEY
matharcs agents add fast --account codex-a --model <模型>   # 共用登录，换一个模型
matharcs agents remove api
matharcs agents test [ID ...]                     # 每个智能体发一次最小的真实请求
matharcs agents usage [ID ...]                    # 每个 ChatGPT 登录的剩余额度和重置时间
```

YAML 写法见 [`config.example.yaml`](../config.example.yaml)。

## “就绪”不等于“服务商接受”

列表和 `matharcs doctor` 只报告本机能确认的事：登录存在、密钥变量已设置。服务商是否愿意为这个账号和模型
提供服务，只有问它才知道。`matharcs agents test`，或智能体卡片上的**测试连接**，会按该智能体自己的线路
发一次最小请求并显示服务商的答复，消耗该智能体的少量额度。建议在添加智能体之后、启动长任务之前运行一次。

智能体池页面或新建任务“团队”面板上的**查看额度**，或 `matharcs agents usage`，会向 OpenAI 查询每个
ChatGPT 登录在各个 Codex 额度窗口里还剩多少、何时重置。它不调用模型、不消耗额度，但仍是一次发往 OpenAI
的请求，所以只在你要求时发送；页面保留结果，直到重新加载页面。OpenAI 报告已用完的账号会被标出：把它安排
进团队，它会在本次运行里停用；若由它兼任主管，运行会暂停（见下文）。按 API 密钥计费的智能体没有这种额度。

同一个账号可能在一种通道上被拒绝、在另一种通道上可用：例如某些组织的 API 额度不允许用于 Codex，
作为“Codex · API 密钥”智能体会被拒绝，而同一把密钥作为“Responses API”智能体可以正常使用。

## 安排团队

```yaml
solve:
  agents: [codex-a, codex-a, codex-b]   # 三个席位：codex-a 开两个会话，codex-b 一个
  supervisor: api                       # 可选：独立的主管
```

也可以在单次运行时指定：`--agents codex-a,codex-a,codex-b --supervisor api`，或在浏览器里用副本数的加减按钮（浏览器里每个智能体最多 3 个副本）。

- **重复同一个 id，就是同一个智能体开多个副本**：共用一个账号，每个副本有自己的对话和工作区，自动编号（`codex-a`、`codex-a-2`……），额度消耗随副本数增加。
  让两名研究者并行并不需要第二个账号。
- **不同的 id 是不同的账号或服务商**，可用来分摊用量上限，或对比不同模型。
- **主管。** 默认由 1 号席位的智能体在一个独立会话中兼任，利用它自己两次研究之间的间隙，因此不会增加并发调用。
  独立主管有自己的连接，可以在所有席位都忙碌时进行审查（多一个并发调用）。
- **Responses API 的对话会换新。** Codex 会自己压缩过长的对话；托管对话则每次回复都要重读全部内容。某次回复的输入达到 500,000 token，或服务商以长度为由拒绝这段对话时，该智能体的下一次调用改用新对话：每次主管提示本来就是完整快照，席位的新对话会导入它保存过的回答。续接被拒不会让运行暂停。
- **`--model` / `--reasoning-effort`** 只对本次运行、对所有选中的智能体生效，便于在两次运行之间只改变一个变量。

## 一经创建，终身固定

创建运行时，席位会从池中解析出来并写进这次运行自己的 `config.yaml`：席位 id、池中智能体、通道、模型、
推理强度、登录空间。此后：

- 修改或移除池中的智能体，不会影响已保存的运行；
- 恢复运行时，绝不会把某个会话换到别的账号或模型上；
- 某个研究席位的账号额度用完时，它在本次运行里不再工作（它的窗口和团队页会显示，主管也能看到它交回的信号），其余席位照常继续；主管额度用完、所有席位都用完，或遇到认证问题时，运行会暂停。继续运行时会重新尝试这些席位。不会自动轮换到其它账号。

## 登录与密钥

- 每个 ChatGPT 登录都保存在**工作区内部**：`.matharcs/codex-accounts/<登录空间>`。MathARCS 不会读取、
  复制或改动你平时的 Codex CLI / IDE 登录；智能体自己的命令能读到什么，见[信任边界](architecture.cn.md#信任边界)。
- Codex 智能体的登录空间就是它的 id，所以各智能体分别登录，除非共用登录：`--account <登录空间>`
  （YAML 中为 `codex_identity`）指向另一个智能体的登录空间。重新登录会替换所有共用者的登录，所以登录已存在时
  `matharcs agents login` 要求加 `--replace`；有正在运行的任务使用这个登录时，它会拒绝。
- 登录空间 **`default`** 是工作区原有的登录，即早先版本给内置智能体用的那个。它一直留在
  `.matharcs/codex-home`，用过它的运行照常使用它。只有你明确指定时，智能体才会使用它：
  `matharcs agents add codex-main --account default`（YAML 中为 `codex_identity: default`），
  或在浏览器中添加智能体时，在“登录”中选择“工作区原有的登录”。
  `default` 不能用作智能体的 id；`backend.codex_identity` 也不再选择任何登录。早先版本以这个名字本身保存的登录
  `.matharcs/codex-accounts/default`（0.1 中名为 `default` 的席位，或 `backend.codex_identity: default`）
  同样留给固定使用它的运行，但任何智能体都无法采用它：请登录新的账号。
- API 密钥从运行 `matharcs` 的进程环境变量中读取。系统只保存变量**名称**，
  密钥本身绝不会写入文件、日志或命令行参数。
- 智能体启动的命令行里，所有已知的凭据变量都会被清空。
- `budget.allow_api_billing: false` 会拒绝任何包含 API 计费智能体的任务（包括作为主管）；订阅登录不受影响。
- 仅对本工作区生效的代理：`.matharcs/network.json`，可设 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY`。

自定义的 OpenAI 兼容服务商在 `model_providers` 下声明一次，再由池中的智能体引用——
见[配置](configuration.cn.md#模型服务商)。
