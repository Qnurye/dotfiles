# dotfiles

My macOS dotfiles for quick machine setup.

## Quick Start

```bash
git clone git@github.com:Qnurye/dotfiles.git ~/dotfiles
cd ~/dotfiles
./install.sh
```

## What's Included

| Directory | Links to |
|-----------|----------|
| `shells/fish/` | `~/.config/fish/config.fish`, `conf.d/`, `functions/`, `fish_plugins` |
| `editors/zed/` | `~/.config/zed/settings.json` |
| `terminals/ghostty/` | `~/.config/ghostty/config` |
| `terminals/tmux/` | `~/.tmux.conf.local` (Oh My Tmux customization) |
| `vcs/git/` | `~/.gitconfig`, `~/.gitignore_global`, `~/.work.gitconfig` |
| `vcs/lazygit/` | `~/Library/Application Support/lazygit/config.yml` |
| `tools/worktrunk/` | `~/.config/worktrunk/config.toml` |
| `agents/` | `~/AGENTS.md`, `~/.claude/CLAUDE.md`, `~/.gemini/GEMINI.md`, `~/.claude/settings.json`, skills, agents |
| `homebrew/` | Brewfile (not symlinked) |
| `system/` | `/etc/sudoers.d/` overrides (copied, not symlinked) |

## Commands

```bash
# Full installation (Homebrew, Fish, Oh My Tmux, symlinks, packages)
./install.sh

# Install specific module only
./install.sh fish
./install.sh git tmux

# Migrate agent skills, remove retired integrations, and enable the link watcher
./install.sh agents

# Repair links once, importing replacement files back into their sources
./install.sh check

# Install/update Homebrew packages only
brew bundle --file=homebrew/Brewfile

# Dump current Homebrew packages to Brewfile
brew bundle dump --file=homebrew/Brewfile --force
```

## Dependencies

The install script will automatically install:
- [Homebrew](https://brew.sh/)
- [Fish shell](https://fishshell.com/) (installed via Homebrew)
- [Fisher](https://github.com/jorgebucaron/fisher) (Fish plugin manager, installed via Homebrew)
- [Oh My Tmux](https://github.com/gpakosz/.tmux)

## Conventions

- Git configuration uses conditional includes (`includeIf`) for work-specific settings in `~/.work.gitconfig`

## Managed symlinks

`tools/symlink-guard/links.json` defines links for Nix, the installer, and the
`es.qnury.dotfiles-link-guard` LaunchAgent. The watcher sleeps until macOS
reports a change in a watched folder, and retries a failed repair every 60
seconds.
When an app replaces a link with a regular file, it waits for two seconds of
stable metadata, backs up the replacement and repository version, imports the
new content, and restores the link. Multiple instruction aliases are processed
oldest first. Directory replacements merge additions and edits without deleting
source-only files; unsafe type changes or embedded symlinks are left for review.
Writers that remain active longer than the settling window can still race a
repair; recovery copies remain available in the backup directory.

Backups and logs live in `~/.local/state/dotfiles-link-guard/`. The watcher uses
a lock to prevent concurrent repairs. For manual repair while it is running:

```bash
launchctl bootout --wait gui/$(id -u)/es.qnury.dotfiles-link-guard
./install.sh check
python3 tools/symlink-guard/guard.py install
```

Personal instructions live in `agents/AGENTS.md`. The manifest links the
Codex, Claude Code, Gemini/Antigravity, Zed and shared DeepSeek Harness
instruction files to that source. Grok Build discovers Claude's global rules.
The repository has its own `AGENTS.md` and `.agents/skills` aliases for tools
that use the shared project convention.

Custom and pstack skills are linked individually under `~/.agents/skills`,
`~/.claude/skills`, `~/.gemini/skills` and `~/.gemini/config/skills`.
Edit pstack directly in `agents/pstack/skills/<name>/` or open a skill in
`agent-config`. Existing skill edits take effect through the links. The link
guard links a new pstack skill directory and removes the link of a deleted one
within seconds, so skill changes and upstream syncs need no rebuild. Home
Manager adopts the same links at the next rebuild.

The macOS user agent runs `agents/pstack/sync-upstream.py --notify` at login
and every 24 hours. It three-way merges `backnotprop/pstack` into the localized
copy, using `agents/pstack/upstream-rev` as the base. A clean merge is committed
and fast-forwarded into `main`. A merge with conflicts, broken local
invariants, Cursor-only wording, direct worker launches, dependency changes,
missing executables or new skills stays in `.worktrees/pstack-upstream-sync`
for review, and later runs wait until that worktree is gone. Reports land in
`~/.local/state/pstack/`. Use `--check` to print the pending comparison and
`--dry-run` to preview a merge.

The last root is shared by Antigravity App and CLI. Claude keeps its synced
skills and Codex keeps its system skills in client-owned directories.

Ego Lite is the only browser for agent interaction. Its installer owns
`~/.agents/skills/ego-browser`. The other skill directories link to a short
guide in `agents/skills/ego-browser` that reads the installed release's guide.
After onboarding, agent setup registers the local MCP server for detected
clients without adding approval grants. Grok reads the Claude MCP entry.
If Ego Lite is unavailable, agents report the blocker and leave the desktop alone.

Otty uses each client's native hook schema. Antigravity reads
`~/.gemini/config/hooks.json`. Grok loads its Otty adapter through Claude
compatibility. Plugins and plugin-provided agents use the client's native
registry. Claude Markdown agent definitions live in `agents/agents`; Codex uses
TOML agent definitions.

`agents/hooks/ban-middot.py` keeps the middle dot (U+00B7) out of files, posts
and messages that agents produce. It reports new occurrences after an edit or
shell command, denies outbound calls that contain one, and holds the end of a
turn up to three times until they are gone. Text the user already had, test
files, vendored code and agent transcripts are left alone. File reading stops
after five seconds, and a message lists whatever was left unchecked.

Every client runs tools without asking. Questions to the user and plan reviews
still wait for an answer.

| Client | Setting |
|--------|---------|
| Claude Code | `bypassPermissions` in `agents/claude-settings.json`. `agents/hooks/auto-approve.py` covers sessions a host starts in another mode, except plan mode. |
| Codex | The same hook on `PermissionRequest`, plus the rules in `agents/codex-rules/dotfiles.rules`. |
| Antigravity | `toolPermission` in `agents/preferences/antigravity.json`. Its terminal interface still asks once whether to trust each new folder. |
| Grok | `ui.yolo` in `agents/preferences/grok.json`. A host that sends its own permission mode overrides it: under Lody, set Permission Mode to "Always Approve" when starting a Grok session by hand. |

`~/.codex/rules` links to the whole `agents/codex-rules` directory because Codex
ignores a `.rules` file that is itself a symlink. Codex saves its own "always
allow" answers there in `default.rules`, which Git ignores. The rules for `rm`,
`sudo`, `env`, `trap` and shell scripts lift Codex's built-in ban on `rm -f`.
Commands they match run outside the sandbox, including in read-only mode.

`agents/setup.py` merges the files in `agents/preferences` into each client's own
settings. Antigravity keeps trusted folders and saved permissions in the same
file, so that file stays local and out of this public repository.

No agent setting names a model version. Claude Code uses the `opus` alias. Codex
has no `model` preference, so it starts on the newest model it recommends, and a
rebuild clears a model picked in its interface. pstack seats name families such
as `astra`; `agents/newest_model.py` finds the highest version on offer. Zed has
no alias, so `editors/zed/settings.json` still needs a manual update.

`shells/fish/config.fish` exports `CODEX_CONFIG` and `INITIAL_AGENT_MODE` for
Codex's ACP adapter, and the `codex` function passes the matching flags to the
CLI. Both run hooks without a trust review, in any repository. The Codex desktop
app still asks once after a hook changes. Restart a host app after changing
these variables.

The same file exports `CLAUDE_CODE_DISABLE_*_RM_PROMPT`, which turns off three of
Claude Code's checks on `rm`. Claude Code offers no switch that works under Lody
for commands it cannot fully parse, mostly long scripts. Those still reach Lody
as a request, and `auto-approve.py` answers it at once, so an alert can appear
for a command that already ran.

Agents wait for events instead of polling. `agents/AGENTS.md` holds the rule for
every client. Codex cannot start a turn when a command exits, so
`developer_instructions` in `agents/preferences/codex.json` tells it how to wait
inside one blocking call. `pr-wait` blocks until the checks of a pull request
finish, a review arrives or it merges. GitHub pushes those events through
`gh event listen`, a preview that needs only read access and no webhook. It also
reads the pull request every five minutes in case an event is lost, and once a
minute without the preview.

`python3 agents/setup.py --plugins-only` applies the plugin policy to the local
clients. Claude keeps Worktrunk, Vercel, Cloudflare and Obsidian at their
configured scopes. User settings disable built-ins, subject to organization
policy. Codex disables its browser and both Computer Use plugins. Claude
and Grok disable the synced browser and desktop skills. Hooks reject native
desktop and browser tools before automatic approval. The running
DeepSeek service has its own profile.

`./install.sh agents` also cleans retired integrations, migrates old skill
directories, and installs the watcher. Migration backups are stored alongside
watcher backups.

## Agent configuration editor

Run `agent-config` to open the editor on localhost. From a new checkout, run
`./tools/agent-config/agent-config` directly. Use `--no-open` to print the local
URL, or `--port 8765` for a fixed port. Ctrl-C stops the server.

The editor indexes user-level configuration only. The dotfiles checkout’s project-scoped
agent files and plugins are excluded from the editor and its commits.
Universal shows the shared user instructions, local and Nix-provided skills,
hook adapters and agent definitions. Choose a client to edit its native
settings or create a scoped configuration. The creation dialog lists supported
destinations. Grok also reads compatible Claude files. Shared hooks target
Claude/Grok, Codex and Antigravity; Codex may require native hook approval.
Instructions, skill bodies and agent instructions use an offline WYSIWYG editor.
Hook handlers and skill metadata use forms. Plugin cards show the runtime state
and the retention and enablement controls available for each client.
Rebuild the bundled editor after dependency changes with `npm ci && npm run build`
in `tools/agent-config`. Changes to plugin policy are applied separately with **应用插件策略**.

Save with ⌘S / Ctrl-S or enable autosave. Review the complete file diffs before
committing. The editor runs `wt step commit --stage none` with a temporary
index for the selected files and retains unrelated staging in the real index.

## Post-Installation

1. Set Fish as default shell:

```bash
echo $(which fish) | sudo tee -a /etc/shells
chsh -s $(which fish)
```

2. Configure Git with your personal info:

```bash
git config --global user.name "Your Name"
git config --global user.email "your@email.com"
```

3. Set up GPG signing:

```bash
git config --global user.signingkey "YOUR_GPG_KEY"
```

## Upgrading from Older Install

If upgrading from a previous version that used zsh, remove old symlinks:

```bash
rm -f ~/.zshrc ~/.zprofile ~/.zshenv
```

## Fonts

The config uses [Maple Mono NF CN](https://github.com/subframe7536/maple-font). Install via:

```bash
brew install --cask font-maple-mono-nf-cn
```
