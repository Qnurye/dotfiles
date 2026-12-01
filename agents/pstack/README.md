# 本机 pstack

共享技能的可编辑源文件在 [skills](skills)。Home Manager 把同一份内容链接到各客户端的技能目录。现有技能保存后即可从链接读取。

- **委派**　[poteto-mode](skills/poteto-mode/SKILL.md) 的 Delegation 段是唯一的委派契约，其余技能和 playbook 只写角色名。单 seat 角色走当前运行时的原生 sub-agent，靠完成通知唤醒。多 seat 面板（arena、interrogate）优先用会话注入的跨 harness 编排能力，否则当前运行时能跑的 seat 原生跑，其余回退到 [pstack-worker](worker)。
- **模型与任务**　[models.md](models.md) 保存角色的 seat 列表和回退用的 CLI 命令，只链接到 `~/.agents/pstack-models.md`，按需读取，不进入任何客户端的常驻规则。
- **代码与交付**　当前仓库的 AGENTS.md 决定项目约定。写手使用运行时自带的隔离 worktree 或 Worktrunk worktree，提交一律用 `wt step commit`。请求开 GitHub PR 时走本机 pr 技能，请求 HeyDeer 评审或交付时走 heydeer-pr。每个 PR 的 owner 遵守指定的停止点。
- **记录与恢复**　长任务的 decisions.tsv 保存在本机 pstack 状态目录。恢复时用记录中的工作目录、提交和验证结果定位进度。
- **上游更新**　[sync-upstream.py](sync-upstream.py) 由 launchd 每日运行，以 [已合版本](upstream-rev) 为基线做三方合并。干净的合并自动提交并快进到 main。遇到冲突、本地不变量被破坏、Cursor 专用写法、直接启动 worker CLI、依赖变化、本机缺少的可执行文件或新增 skill 时，结果留在 `.worktrees/pstack-upstream-sync` 等人工处理，之后的运行会等这个 worktree 移除。报告和日志在 `~/.local/state/pstack/`。

## 本地偏离

合并上游时保留以下改动。

- poteto-mode 的 Delegation 段，以及各技能、playbook 中引用它的委派措辞。
- 不安装 `~/.claude/rules/pstack-models.md`。上游 Claude Code 适配说明中的这条规则不适用于本机。
- feature playbook 的委派门槛：跨文件、超过约 40 行或涉及共享原语时必须委派，其余由 lead 直接改并交只读 reviewer 审查。
- Autonomous run 的唤醒顺序：先用完成通知，再用退出即唤醒的后台 watcher，最后才用定时心跳。
- statechart 的 `scripts/package.json` 包名。

[上游文档快照](docs) 只用于版本对照，不做本地化修改。
