# Agents

English | [简体中文](agents.cn.md) · [Overview](../README.md)

Every agent a workspace can use lives in one **pool**. Workflows draw from it: Solve and
Formalize seat any number of agents as a team, Find and Organize use one.

## Kinds of agent

| Kind | What it is | Signs in with | Can be |
| --- | --- | --- | --- |
| Codex · ChatGPT login | the official Codex agent: local workspace, shell, files, web search | a ChatGPT account, inside this workspace | any seat, supervisor, assistant |
| Codex · API key | the same agent, billed to an API key | an environment variable | any seat, supervisor, assistant |
| Responses API | an OpenAI-compatible Responses endpoint with hosted tools; no local workspace | an environment variable | Solve seat, supervisor, assistant — **not** a Formalize seat |

Formalize seats write and compile Lean files locally, so they must be Codex agents.

## Where the pool is defined

The pool lists, in this order:

1. **`agents:` in `config.yaml`** — declarative, good for sharing a setup; read-only in the
   browser.
2. **`.matharcs/agents.json`** — what the browser's *Agent pool* page and `matharcs agents`
   add, edit and remove. It cannot shadow an id from `config.yaml`.

Every agent is a peer; there is no built-in one. A task that names no agent (in `config.yaml`
or on the command line) takes the first agent in the pool, and Formalize the first Codex agent;
the command line prints which one it took, and the browser preselects it for Find and Organize
and leaves a team's seats to you. `matharcs agents` lists the pool in this order. A new agent
joins at the end and an edited one keeps its place; to have a task use another agent, name it.

`backend` in `config.yaml` is not an agent: it holds the settings a new agent starts from. An
agent added in the browser or with `matharcs agents add` takes them (Codex command, web search,
model, …) but never `backend`'s login, and is a Codex agent with a ChatGPT login unless you
choose another kind. Entries under `agents:` do not inherit `backend`.

```bash
matharcs agents                                   # list in pool order, with source and readiness
matharcs agents add codex-a --label "Account A"   # a Codex agent with its own ChatGPT login
matharcs agents login codex-a                     # sign it in (add --device-auth when headless)
matharcs agents add codex-b --label "Account B"   # a second account, signed in the same way
matharcs agents add api --kind responses --api-key-env OPENAI_API_KEY
matharcs agents add codex-api --kind codex-api --api-key-env OPENAI_API_KEY
matharcs agents add fast --account codex-a --model <model>   # same login, another model
matharcs agents remove api
matharcs agents test [ID ...]                     # one minimal real request per agent
matharcs agents usage [ID ...]                    # usage left on each ChatGPT login, and its resets
```

The YAML form is in [`config.example.yaml`](../config.example.yaml).

## Ready is not the same as accepted

The list and `matharcs doctor` report what can be checked on this machine: a login exists, a
key variable is set. Whether the provider will serve that account and model is known only by
asking it. `matharcs agents test`, or **Test connection** on an agent's card, sends one minimal
request through the agent's own route and shows the provider's answer; it spends a few tokens
of that agent's quota. Run it after adding an agent and before a long task.

**Check usage** on the pool page or the New task page's Team panel, or `matharcs agents usage`, asks OpenAI
how much of each Codex usage window a ChatGPT login has left and when that window resets. It
calls no model and spends nothing, but it is a request to OpenAI, so it is sent only when asked;
the page keeps the answer until it reloads. An account OpenAI reports as out of usage is marked:
seated, it would sit out the run, or pause it if it also supervises (see below). Agents billed to
an API key have no such limit.

A provider can refuse an account on one transport and accept it on another: an organization
whose API credits may not be used with Codex is refused as a *Codex · API key* agent, while the
same key works as a *Responses API* agent.

## Seating a team

```yaml
solve:
  agents: [codex-a, codex-a, codex-b]   # three seats: two sessions of codex-a, one of codex-b
  supervisor: api                       # optional dedicated supervisor
```

or per run: `--agents codex-a,codex-a,codex-b --supervisor api`, or the copy steppers in the
browser (up to 3 copies of one agent there).

- **A repeated id is several copies of one agent**: one account, a separate conversation and
  workspace per copy, numbered automatically (`codex-a`, `codex-a-2`, …). Usage grows with the
  copies. You do not need a second account to run two researchers.
- **Different ids are different accounts or providers**, useful to spread usage limits or to
  compare models.
- **Supervisor.** By default seat 1's agent supervises in a separate conversation, between
  its own research turns, so no extra call runs at the same time. A dedicated supervisor has
  its own connection and can review while every seat is busy (one more simultaneous call).
- **Responses API conversations start over.** Codex compacts a long conversation itself; a
  hosted one is reread in full by every reply. Once a reply read 500,000 input tokens, or the
  provider refuses the conversation's length, that agent's next call starts a new
  conversation: each supervision prompt is a full snapshot, and a seat's new conversation
  imports its saved answers. A refused continuation does not pause the run.
- **`--model` / `--reasoning-effort`** override every selected agent for that run only —
  convenient for changing exactly one variable between two runs.

## Pinned for the life of a run

When a run is created, its seats are resolved from the pool and written into the run's own
`config.yaml`: seat id, pool agent, transport, model, effort, login namespace. From then on:

- editing or removing a pool agent never changes a saved run;
- resuming never moves a conversation to another account or model;
- a research seat whose account reaches its usage limit sits out the rest of the run (its
  window and the team view say so, and the supervisor sees its signal) while the others go on;
  the supervisor's limit, every seat's limit or an authentication failure pauses the run.
  Resuming tries the limited seats again. Nothing rotates to another account.

## Logins and keys

- Each ChatGPT login is stored **inside the workspace**, in
  `.matharcs/codex-accounts/<namespace>`. MathARCS never reads, copies or changes your normal
  Codex CLI / IDE login; what agents' own commands can read is described under
  [Trust boundaries](architecture.md#trust-boundaries).
- A Codex agent's namespace is its id, so each agent signs in separately unless it shares a
  login: `--account <namespace>` (`codex_identity` in YAML) names another agent's. Signing a
  login in again replaces it for every agent that shares it, so `matharcs agents login` asks
  for `--replace` when one is stored, and refuses while a running task uses it.
- The namespace **`default`** is the workspace's original login, the one earlier versions gave
  their built-in agent. It stays in `.matharcs/codex-home`, and the runs that used it keep it.
  An agent uses it only when you say so: `matharcs agents add codex-main --account default`
  (`codex_identity: default` in YAML), or *Sign-in → The workspace's original login* when
  adding an agent in the browser. `default` cannot be an agent's id, and
  `backend.codex_identity` no longer selects any login. A login an earlier version kept under
  that literal name, `.matharcs/codex-accounts/default` (a 0.1 seat named `default`, or
  `backend.codex_identity: default`), also stays for the runs pinned to it, but no agent can
  adopt it: sign a new login in.
- API keys are read from the environment of the process that runs `matharcs`. Only the
  variable **name** is stored; a value is never written to a file, a log or a command line.
- Shells started by an agent have every known credential variable blanked.
- `budget.allow_api_billing: false` refuses any task with an API-billed agent, including as
  supervisor. Subscription logins are unaffected.
- Proxies for this workspace only: `.matharcs/network.json` with `HTTP_PROXY`, `HTTPS_PROXY`,
  `ALL_PROXY`, `NO_PROXY`.

Custom OpenAI-compatible providers are declared once under `model_providers` and referenced
by pool agents — see [Configuration](configuration.md#model-providers).
