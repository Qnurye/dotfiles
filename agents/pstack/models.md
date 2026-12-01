# pstack roles and fallback commands

`roles` lists each role's seats. The Delegation section of poteto-mode routes a one-seat role to the runtime's native subagent and a role with two or more seats as a cross-model panel.

`commands` serves only the `~/.local/bin/pstack-worker ROLE BRIEF_FILE [--seat MODEL]` fallback. Each entry sets the xhigh budget and invocation permissions for one worker process. `--list ROLE` prints a role's seats.

```json
{
  "roles": {
    "feature, refactoring": [
      "claude-opus-5-5"
    ],
    "bug-fix": [
      "claude-opus-5-5"
    ],
    "perf-issue": [
      "claude-opus-5-5"
    ],
    "hillclimb": [
      "claude-opus-5-5"
    ],
    "judgment and prose": [
      "claude-opus-5-5"
    ],
    "swarm workers": [
      "claude-opus-5-5"
    ],
    "arena runners": [
      "claude-opus-5-5",
      "gpt-6.2-sol",
      "gemini-4-neon-xhigh",
      "grok-4.7"
    ],
    "arena cross-judge pool": [
      "gpt-6.2-sol",
      "gemini-4-neon-xhigh",
      "claude-opus-5-5",
      "grok-4.7"
    ],
    "interrogate reviewers": [
      "claude-opus-5-5",
      "gpt-6.2-sol",
      "gemini-4-neon-xhigh",
      "grok-4.7"
    ]
  },
  "commands": {
    "claude-opus-5-5": [
      "claude",
      "--model",
      "claude-opus-5-5",
      "--effort",
      "xhigh",
      "--dangerously-skip-permissions",
      "-p"
    ],
    "gpt-6.2-sol": [
      "codex",
      "exec",
      "--model",
      "gpt-6.2-sol",
      "-c",
      "model_reasoning_effort=\"xhigh\"",
      "--dangerously-bypass-approvals-and-sandbox",
      "--skip-git-repo-check",
      "-"
    ],
    "gemini-4-neon-xhigh": [
      "agy",
      "--model",
      "gemini-4-neon-xhigh",
      "--dangerously-skip-permissions",
      "-p",
      "{brief}"
    ],
    "grok-4.7": [
      "grok",
      "-m",
      "grok-4.7",
      "--reasoning-effort",
      "xhigh",
      "--always-approve",
      "-p",
      "{brief}"
    ]
  }
}
```
