# Agent Control Plane: Next Architecture

This note records the next step after the Emacs cockpit hardening PR.

## Keep the current contract

TempleDB remains the semantic center:

- sessions, messages, findings, todos, questions and work logs live in TempleDB;
- Emacs is a native client and cockpit;
- provider-specific protocols stay below the TempleDB event model;
- agents do not become the source of truth.

## 1. Long-lived local broker

Today each agent buffer owns a `templedb ai agent serve --stdio` child.
That was the right bootstrap, but the system now also has scheduled tasks,
filesystem alerts, a fleet roster, pending asks and multiple control surfaces.

Target:

```
                       Emacs
                         |
CLI / systemd ---- Temple Agent broker ---- provider processes
                         |
                      TempleDB
```

The broker should initially expose a Unix socket and own provider process
lifetime. Clients subscribe to session events instead of owning the run.

This should make these cases ordinary rather than special:

- restart Emacs while an agent continues;
- inspect one run from multiple frames or clients;
- scheduled runs appear in the same live roster;
- answer asks from any client;
- one process owns active-run leases and event fan-out.

Do not rewrite the domain model to do this. Reuse the current normalized
events and session tables.

## 2. ACP as a provider boundary

Add a generic `ACPProvider` after the broker exists.

Keep:

- `ClaudeCodeProvider` as the hardened direct Claude path;
- `OpenRouterProvider` for tool-less model conversation;
- TempleDB's own normalized events above both.

ACP should be an adapter, not TempleDB's internal schema. TempleDB concepts
such as findings, VCS sessions, intents, deployments and evidence remain
TempleDB concepts.

Goal:

```
TempleDB AgentService
      |
      +-- ClaudeCodeProvider
      +-- OpenRouterProvider
      +-- ACPProvider
             +-- Claude adapter
             +-- Codex
             +-- Gemini
             +-- other ACP agents
```

## 3. Ambient AI vs durable work

Do not make Temple Agent replace every lightweight LLM interaction in Emacs.

Use the distinction:

```
ambient AI / gptel-style work
    quick, disposable, buffer-local

Temple Agent
    durable, inspectable, long-running work
```

The bridge should be promotion, not duplication:

- select text in any Emacs buffer;
- run `templedb-agent-promote-region`;
- choose project and task;
- the selection becomes explicit handoff context;
- a fresh durable Temple Agent session starts.

This works with source buffers, Org, compilation output and gptel without
taking a dependency on any one package.

## 4. Authority belongs below the model

The current provider permission modes are useful UX but are not the final
security boundary.

Long term, TempleDB commands that can publish, deploy, reveal secrets, mutate
tracked source or rebuild machines should understand a run capability or
authority token issued by TempleDB.

Provider permission prompts then become an additional user interface layer,
not the thing that ultimately grants power.

## 5. Typed working memory

Findings / Todo / Open Questions are already more valuable than a plain chat
log. Continue moving toward typed work objects only when queries need them.

Likely next types:

- Decision
- Hypothesis
- Evidence
- Blocker
- Validation
- Dependency

Keep Org as the readable projection. Do not normalize prose just because it
can be normalized.

## Order

1. Harden current cockpit and dispatch semantics.
2. Make Emacs tests real CI gates.
3. Introduce a broker without changing the semantic model.
4. Add ACPProvider behind the existing provider interface.
5. Add explicit TempleDB capabilities for consequential actions.
6. Expand typed work objects from real usage data.
