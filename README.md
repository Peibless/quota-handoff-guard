# Quota Handoff Guard

> 当 Coding Agent 的 **5 小时剩余额度 `<= 10%`** 或 **每周剩余额度 `< 5%`** 时，自动暂停当前工作并生成结构化交接汇报表（`HANDOFF_QUOTA_*.md`），方便下一个 Agent 无缝接力。

零第三方依赖（纯 Python 3 标准库），支持 **Antigravity 原生插件**、**OpenAI Codex 共享 Skill / Watcher** 与 **Claude Code Hook / statusLine**。

## 核心特性

- **精确阈值保护（可配置）**：
  - `5h 剩余 <= 10.0%`（含边界 `10%`）触发暂停
  - `每周剩余 < 5.0%`（严格小于 `5%`，`5.0%` 不触发）触发暂停
  - 过期重置窗口（`now >= resets_at`）自动按 `100%` 恢复处理
- **真暂停而非仅提醒**：
  - **Antigravity**：通过官方 `hooks.json` 的 `PreInvocation` 注入暂停指令与前端横幅，并通过 `PreToolUse` 拦截代码编辑与普通命令，仅放行完善 `HANDOFF*.md` 报告和 `quota_handoff.py` 控制命令。
  - **Claude Code**：通过 `statusLine` 自动同步官方 `rate_limits`（5h / 7d），并在 `PreToolUse` 拦截越限改动。
  - **OpenAI Codex**：零侵入读取 `~/.codex/sessions/**/*.jsonl` 中的 `rate_limits`（自动跳过 `primary/secondary` 为 `null` 的占位记录），配套 CLI 与 `codex_watch.py` 后台守护进程。
- **自动生成完整交接汇报表**：
  - 输出 `HANDOFF_QUOTA_<时间戳>.md` 与固定指针 `HANDOFF_QUOTA_LATEST.md`
  - 自动采集：触发原因、多 Agent 额度对比表、**推荐接力 Agent**、Git 分支 / `git status` / `git diff --stat` / 最近提交（非 Git 工作区采集最近修改文件）、对话轨迹摘录、以及可直接复制给下一位 Agent 的接力提示词。
  - 同一触发窗口内自动去重，不刷屏、不重复生成冗余报告。
- **完全合规边界**：绝不探测未公开的本地服务端口或私密令牌，仅依赖官方 Hook 协议、本地公开会话日志与统一状态文件 `~/.quota-handoff-guard/`。

## 目录结构

```text
quota-handoff-guard/
├── plugin.json                         # Antigravity 插件清单
├── hooks.json                          # Antigravity PreInvocation + PreToolUse 钩子
├── assets/logo.svg                     # 插件图标
├── rules/AGENTS.md                     # 暂停后自动完善交接报告的常驻规则
├── skills/quota-handoff-guard/SKILL.md # Antigravity & Codex 通用 Skill
├── scripts/
│   ├── quota_core.py                   # 额度读取、阈值评估、暂停状态、交接报告引擎
│   ├── quota_handoff.py                # 统一 CLI (status / check / set / handoff / resume / config)
│   ├── agy_hook.py                     # Antigravity 生命周期 Hook 处理器
│   ├── codex_watch.py                  # Codex 实时轮询守护脚本
│   └── claude_hook.py                  # Claude Code statusLine & PreToolUse 集成
├── install/
│   ├── install.py                      # 一键本地安装器 (Antigravity + 共享 Skill)
│   └── publish_github.ps1              # GitHub 一键发布脚本
└── tests/
    └── test_quota_handoff.py           # 边界条件与 Hook 端到端自动化测试
```

## 快速安装

```bash
# 同时安装 Antigravity 插件 + 个人共享 Skill（并自动同步 Codex）
python install/install.py --all

# 如需 Claude Code 集成，打印 ~/.claude/settings.json 片段
python install/install.py --claude-snippet
```

## 使用方式

### 1. 查看多 Agent 额度总览

```bash
python scripts/quota_handoff.py status
```

### 2. 在 Antigravity 中同步 `/usage` 额度并自动护航

Antigravity 官方 Hook 输入暂不包含 5h / 每周额度百分比，可在运行 `/usage`（或 `/quota`）后写入快照（或由外部合规脚本定时写入）：

```bash
# 传入剩余百分比（例如 5h 剩余 9%，每周剩余 42%）
python scripts/quota_handoff.py set --agent antigravity --5h 9 --weekly 42

# 也支持传已用百分比
python scripts/quota_handoff.py set --agent antigravity --5h-used 91 --weekly-used 58
```

当满足 `5h <= 10%` 或 `weekly < 5%` 时，下一次模型调用会自动触发暂停、生成 `HANDOFF_QUOTA_*.md` 并阻止继续修改业务代码。

### 3. 在 OpenAI Codex 中自动监测

Codex 本地会话日志自带实时 5h / 每周 `rate_limits`，可单次检查或在侧边终端持续监听：

```bash
# 单次检查（超阈值返回退出码 2，并自动生成交接报告）
python scripts/quota_handoff.py check --agent codex --workspace . --auto-handoff

# 后台/分屏持续监听（每 15 秒轮询一次）
python scripts/codex_watch.py --workspace . --interval 15
```

### 4. 手动生成交接报告或临时放行

```bash
# 手动立即生成交接汇报表
python scripts/quota_handoff.py handoff --agent antigravity --workspace . --note "当前任务说明"

# 用户明确允许时，临时放行 30 分钟
python scripts/quota_handoff.py resume --minutes 30

# 自定义阈值或 Antigravity 监听的 Agent 列表
python scripts/quota_handoff.py config --5h-threshold 10 --weekly-threshold 5
```

## 运行测试

```bash
python -m unittest discover -s tests -v
```

## 发布到 GitHub

```powershell
gh auth login
.\install\publish_github.ps1
```

## License

MIT
