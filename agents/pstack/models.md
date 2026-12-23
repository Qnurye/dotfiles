# pstack roles and fallback commands

`roles` lists each role's seats. The Delegation section of poteto-mode routes a one-seat role to the runtime's native subagent and a role with two or more seats as a cross-model panel.

`commands` serves only the `~/.local/bin/pstack-worker ROLE BRIEF_FILE [--seat MODEL]` fallback. Each entry sets the xhigh budget and invocation permissions for one worker process. `--list ROLE` prints a role's seats.

Seats name a model family, never a version. `opus` is Claude Code's own alias for the newest Opus. A `newest:PATTERN` argument becomes the highest version that the CLI's model list offers when the worker starts.

```json
{
  "roles": {
    "feature, refactoring": [
      "opus"
    ],
    "bug-fix": [
      "opus"
    ],
    "perf-issue": [
      "opus"
    ],
    "hillclimb": [
      "opus"
    ],
    "judgment and prose": [
      "opus"
    ],
    "swarm workers": [
      "opus"
    ],
    "arena runners": [
      "opus",
      "astra",
      "neon",
      "grok"
    ],
    "arena cross-judge pool": [
      "astra",
      "neon",
      "opus",
      "grok"
    ],
    "interrogate reviewers": [
      "opus",
      "astra",
      "neon",
      "grok"
    ]
  },
  "commands": {
    "opus": [
      "claude",
      "--model",
      "opus",
      "--effort",
      "xhigh",
      "--dangerously-skip-permissions",
      "-p"
    ],
    "astra": [
      "codex",
      "exec",
      "--model",
      "newest:gpt-*-astra",
      "-c",
      "model_reasoning_effort=\"xhigh\"",
      "--dangerously-bypass-approvals-and-sandbox",
      "--skip-git-repo-check",
      "-"
    ],
    "neon": [
      "agy",
      "--model",
      "newest:gemini-*neon-xhigh",
      "--dangerously-skip-permissions",
      "-p",
      "{brief}"
    ],
    "grok": [
      "grok",
      "-m",
      "newest:grok-*",
      "--reasoning-effort",
      "xhigh",
      "--always-approve",
      "-p",
      "{brief}"
    ]
  }
}
```
