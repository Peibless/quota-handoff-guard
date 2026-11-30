# Quota Handoff Guard

> 当 Coding Agent 的 **5 小时剩余额度 `<= 10%`** 或 **每周剩余额度 `< 5%`** 时，自动暂停当前工作并生成结构化交接汇报表（`HANDOFF_QUOTA_*.md`），方便下一个 Agent 无缝接力。

零第三方依赖（纯 Python 3 标准库），支持 **Antigravity 原生插件**、**OpenAI Codex 共享 Skill / Watcher** 与 **Claude Code Hook / statusLine**。

## 核心特性

- **精确阈值保护（可配置）**：
  - `5h 剩余 <= 10.0%`（含边界 `10%`）触发暂停
  - `每周剩余 < 5.0%`（严格小于 `5%`，`5.0%` 不触发）触发暂停
  - 过期重置窗口（`now >= resets_at`）自动按 `100%` 恢复处理
- **仅触发一次，绝不持续占据窗口输出（默认 `pause_mode="once"`）**：
  - **Antigravity**：越限时在当前轮次**仅触发一次**自动暂停，生成一份 `HANDOFF_QUOTA_*.md` 并弹出一次简洁横幅，期间仅拦截本轮新增业务改动（放行完善交接报告）；交接结束后不会在对话窗口持续刷屏或反复弹窗，直至下一个重置周期再次越限才会重新触发（如需强制死锁至重置，可切换 `--pause-mode strict`）。
  - **OpenAI Codex**：零侵入读取 `~/.codex/sessions/**/*.jsonl` 中的 `rate_limits`（自动跳过 `primary/secondary` 为 `null` 的占位记录）；`codex_watch.py` 正常时**零输出静默守候**，越限时**仅打印一行提示、生成一次交接报告后立刻退出**，不持续刷屏占满终端。
  - **Claude Code**：通过 `statusLine` 自动同步官方 `rate_limits`（5h / 7d），`PreToolUse` 默认同窗口仅触发一次暂停并生成交接报告。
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

# 静默守候（正常时不打印任何刷屏日志；越限时仅触发一次报告并自动退出）
python scripts/codex_watch.py --workspace . --interval 15
```

### 4. 手动生成交接报告或切换模式

```bash
# 手动立即生成交接汇报表
python scripts/quota_handoff.py handoff --agent antigravity --workspace . --note "当前任务说明"

# 自定义阈值或触发模式（默认 once：仅触发一次；可选 strict：持续拦截直至重置或 resume）
python scripts/quota_handoff.py config --5h-threshold 10 --weekly-threshold 5 --pause-mode once

# 严格模式下如需临时放行 30 分钟
python scripts/quota_handoff.py resume --minutes 30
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
