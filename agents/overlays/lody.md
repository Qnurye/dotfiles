# Lody overlay for pstack

profile-version: 2026-12-23.5

This file applies only inside a Lody session. Nothing links it into a client directory. It is the cross-harness orchestration capability that the Delegation section of poteto-mode prefers. Inside Lody it widens that section: writers, long tasks and workers you will follow up also run as Lody sessions, so their progress shows in the sidebar and survives model switches and quota limits. Only light read-only subtasks stay on the native subagent. Where this file speaks, it overrides both the native one-seat route and the `pstack-worker` fallback.

## Availability

Tool names below are base names. Each harness exposes them under its own prefix:

| Harness | Name form | Note |
| --- | --- | --- |
| Claude Code | `mcp__lody__lody_session_create` | Deferred. Load the schemas with `ToolSearch` before calling. |
| Codex | `mcp__lody__lody_session_create` | |
| Antigravity | `mcp_lody_lody_session_create` | |

Apply this overlay when the session's tool list includes `lody_session_create`, `lody_session_chat` and `lody_automation` under any prefix, loaded or deferred. When they are absent, say so in one line and follow the Delegation section of poteto-mode as written, including the `pstack-worker` fallback. Never stop a task because the overlay cannot apply.

## Routing

| Work | Route |
| --- | --- |
| Light read-only subtask | The current harness's native subagent, as poteto-mode Delegation says. |
| Isolated writer, long task, or a worker you will follow up | `lody_session_create` with `workContext: {kind: "local", projectId, worktree: true}` and `useCurrentSessionAsParent: false`. Follow up with `lody_session_chat` on the same session. |
| Panel: `arena runners`, `arena cross-judge pool`, `interrogate reviewers` | One `lody_session_create` call with `items`, one item per seat that the role lists in `~/.agents/pstack-models.md`, never more. Each item carries its seat's run settings from the table below and `worktree: true`, since arena candidates write their artifact and interrogate adversaries keep repros and the copied uncommitted changes in their own worktree. Keep each item prompt short and point it at a brief file. |
| `swarm workers` fan-out | `lody_session_create` with `items` and shared `defaults`. `defaults` carries the role's seat run settings from the table below. Workers that write get `worktree: true`; workers that only read or measure share the original directory. |
| Long command or wait that must outlive the turn | `lody_automation` `run` with a command that blocks until the event, such as `pr-wait`. It starts no shell, so write out the commit for `--head`. Its exit starts a new turn. `register` polls, so use it only when no command can block on the condition. Codex waits inside the turn while a goal is active or in persistent mode. |

While the overlay applies, never launch `claude -p`, `codex exec`, `agy -p` or `grok -p` through a shell command (`Bash` in Claude Code, `run_command` in Antigravity), never write a polling loop, and never poll `lody_operation`. Results arrive as a new turn.

Resolve `projectId` with `lody_session_create_options`. Read `lody_help` for a command before its first use in the session. Put the absolute path of poteto-mode's worker.md in every worker prompt. Worker sessions do not get a Role, so their run settings stay pinned.

## Seats

Machine `bowl-air`, `machineId` `5395849d-be6e-5e61-b61e-3109393ce50e`.

| models.md seat | Harness | `agentConfigId` | `modelId` | Budget |
| --- | --- | --- | --- | --- |
| `opus` | Claude Code | `7dada4e7-deee-4fd8-9d5c-81bfd4df3e55` | `opus` | `reasoningEffort: "xhigh"` |
| `astra` | Codex | `cd259584-1a27-4969-9275-fe07b9a07cbb` | newest `gpt-*-astra` | `reasoningEffort: "xhigh"` |
| `neon` | Antigravity | `ba4a5a4e-3152-43de-a60f-1fdf26c717fc` | newest `gemini-*neon` | `configOptionValues: {"thought_level": "xhigh"}`. If the create is rejected, retry with `reasoningEffort: "xhigh"`. |
| `grok` | Grok | `030dce32-40ae-4a5c-be05-6c50d680950d` | newest `grok-*` | `reasoningEffort: "xhigh"` and `configOptionValues: {"permission_mode": "always-approve"}`. Without it Lody makes Grok ask for every command. |

Use the newest version of every model, and never write a version into a file. The hook that loads this file replaces each "newest" cell with the id Lody offers now. If a cell still says newest, call `lody_session_create_options` with that `agentConfigId` as `agentConfigQuery` and pass the highest version that matches the pattern.

When a seat's harness reports an exhausted quota in `lody_catalog` `machines`, or a seat has no `agentConfigId` on the machine, drop that seat, proceed with N-1, and name the dropout.

## Loading

`agents/hooks/session-overlay.py` injects this file at `SessionStart` into every top-level Lody session a person opens in Claude Code, Codex or Antigravity, with no Agent Role required. A session qualifies when `LODY_SESSION_ID` is set and neither `LODY_PARENT_SESSION_ID` nor `LODY_OPENED_BY_SESSION_ID` is. Delegated workers, panel seats and child sessions never receive this file and follow poteto-mode's worker.md.
