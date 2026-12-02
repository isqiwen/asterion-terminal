# AI 自动化量化研究工作流

Lab 通过标准 MCP stdio 协议（`asterion_lab.mcp`）作为外部 AI 助手的一等确定性研究后端。Terminal 不内置聊天窗或大模型编排器，AI 也绝不接触 Trading 实盘下单与风控；所有因子评价、事件驱动回测、滑点压测与样本外审查均在 Lab 固定数据版本上执行，并通过本机研究账本（`research_ledger.sqlite`）在 Terminal 的「研究 → AI」中实时可视化。

## 接入方式

在 Terminal 的 **「设置 → 研究服务 → 外部 AI 接入（MCP）」** 中，可直接一键写入或移除本机 Antigravity（`~/.gemini/config/mcp_config.json`）、Claude Code（`~/.claude.json`）与 Codex（`~/.codex/config.toml`）的 MCP 配置；其他支持 MCP 的客户端可按以下格式手动配置：

```json
{
  "mcpServers": {
    "asterion-lab": {
      "command": "/home/<user>/.local/share/asterion/terminal/runtime/python/bin/python3",
      "args": ["-I", "-B", "-m", "asterion_lab.mcp"]
    }
  }
}
```

内置 Python 运行时已在 `site-packages` 中写入源码路径指针（`.pth`），无论安装版还是开发环境均无需手工配置 `PYTHONPATH`。在 Terminal 的 **「研究 → AI」** 中可直接选择本机 CLI 与具体模型，新建并一键「启动 / 停止」任意课题（暂停或已完成的课题在预算未耗尽时点「启动」会自动恢复为进行中；预算耗尽或已完成的课题可一键「重开」，沿用原课题配置以全新预算开启新一轮并保留原记录与墓地）：

- **Antigravity CLI（`agy`）**：从 `~/.gemini/bin` 与 `PATH` 发现，以 `-p --sandbox --disable-slash-commands --settings <内联权限JSON>` 后台执行，仅放行 `mcp(asterion-lab/*)` 并禁止 shell 与外网抓取；可用模型通过 `agy models` 实时读取并传 `--model`。
- **Claude Code（`claude`）**：以 `-p --restricted --strict-mcp-config --mcp-config <内联MCP JSON> --allowedTools mcp__asterion-lab__*,Agent --permission-mode dontAsk` 开放 `asterion-lab` MCP 与原生子代理委派，传 `--model`。
- **Codex（`codex`）**：以 `codex exec --skip-git-repo-check --trust -s read-only -c agents.max_threads=4` 注入必选的 `asterion-lab` MCP（`required=true`），原生启用 `collaboration.spawn_agent` 四子代理并行（含主代理共 5 并发槽位），从 `~/.codex/models_cache.json` 与 `~/.codex/config.toml` 读取可用模型与支持的思考程度（`supported_reasoning_levels`），启动时传 `-m` 与 `-c model_reasoning_effort=...`（未指定时沿用 `~/.codex/config.toml` 的 `model_reasoning_effort` 或模型默认档位）。
- **多代理对抗协作**：三个外部 CLI（Antigravity `agy`、Claude Code 与 Codex）均具备原生子代理委派与 MCP 权限继承；启动指令要求按四个不继承父历史的独立角色子代理（`thinker`、`barrier`、`builder`、`redteam`）以流水线并发推进并各自上报席位（构建或审计进行中时上游继续构思与筛查，避免单棒串行等待与确认偏误），且不在 Terminal 内自建大模型编排器。常规因子评价、回测与扫描仅记录运行摘要，只有 `lab_barrier_check`、`lab_red_team_audit` 与假设进入候选/墓地等显式门禁裁决才标记通过/驳回并计入门禁统计。
- **默认配置与日志**：可在 **「设置 → 研究服务 → 外部 AI 接入（MCP）」** 或「研究 → AI」顶栏直接切换 CLI 与按 CLI 记住的默认模型；运行日志落在 `<根>/terminal/logs/ai/`（与 `crashes/` 并列，点击状态条「日志」直接打开当前日志文件），不向磁盘写入临时配置 JSON，关闭 Terminal 时自动终止运行中的子进程。Lab 重启、本机执行器停止/异常退出时会自动将残留席位复位为 `idle`（异常退出同步写入 Hub 记录），外部 MCP 客户端失联超期（30 分钟无席位或事件更新）亦按 `idle` 展示，防止进程终止后残留虚假活跃态。删除课题仅清理账本记录，保留已生成的因子与回测报告。

当 Terminal 处于运行状态时，`asterion_lab.mcp` 会自动经 `<根>/lab/endpoint.json`（权限 `0600`）复用同一活跃 Lab 进程，所有运行记录与进度实时显示在 Terminal 中；Terminal 关闭时自动回退为无头本地实例，仍共享同一 `<根>/lab/data/` 目录。

## 四席位对抗式流程

```mermaid
flowchart LR
  T["Thinker 提案"] --> B["Barrier 预筛 (AST / 墓地 / 相关性)"]
  B -->|不通过| G["Graveyard 证伪墓地"]
  B -->|通过| D["Builder 编码与 Lab 回测"]
  D --> R["Red Team 红队审计 (DSR / PBO / 滑点 / Holdout)"]
  R -->|不通过| G
  R -->|通过| C["Candidate 候选策略"]
  C -->|人工在 Terminal 复核| P["冻结并发布策略版本"]
```

1. **Thinker（假设生成）**：先调用 `ledger_search_graveyard` 查历史证伪记录，避免重复死路；再用 `ledger_upsert_hypothesis` 登记带经济学逻辑与血缘（`parent_id`）的新假设。
2. **Barrier（前置筛查）**：用 `lab_evaluate_factor` 做单/复合因子评价，调用 `lab_barrier_check` 执行静态 AST 检查（拦截负向 `shift`/`roll` 未来函数与网络/子进程导入）、墓地重复检测、跨因子相关性冗余（默认 `|corr| > 0.75`）与换手率审查。
3. **Builder（策略实现与验证）**：在 `<根>/research/` 下写入策略源码（`lab_save_source`），通过 `lab_run_backtest` 与 `lab_run_sweep`（含滑点压测 `stress_slippage_ticks`）在固定数据版本上验证。
4. **Red Team（对抗审计）**：调用 `lab_red_team_audit` 汇总整场会话的累计试错次数与样本外表现，给出结构化 `accepted / rejected` 裁决。

## 防过拟合硬闸门

以下规则由 `ResearchLedger` 与 `red_team.py` 在代码层强制执行，而非依赖提示词自律：

| 闸门 | 约束与行为 |
| --- | --- |
| 固定数据版本 | `ledger_create_session` 强制绑定 `dataset_version`，整场研究对齐同一 Warehouse 快照 |
| 试错预算（Trial Budget） | 关联 `session_id` 的每次因子评价、回测与参数扫描都会原子扣减 `trial_budget`；预算耗尽后拒绝新探索，且累计 `trials_used` 直接计入整场 Deflated Sharpe Ratio（Bailey & López de Prado, 2014） |
| 密封 Holdout 边界 | 设置 `holdout_begin` 后，普通探索任务的 `last_day >= holdout_begin` 会被直接拦截；仅在最终 Red-Team 审查显式传 `allow_holdout=true` 时允许一次性检验样本外 |
| 证伪墓地（Graveyard） | 将假设转为 `rejected` 必须同时给出 `verdict_reason` 与至少一个 `failure_tags`（如 `lookahead`、`overfit_dsr`、`overfit_pbo`、`cost_killed`、`redundant_factor`、`single_year_conc`、`single_symbol_conc`、`capacity_hit`、`holdout_decay`）；Terminal 将墓地与实时星图分离，在顶层「课题 / 墓地」与课题内「墓地」页签均以按死因标签筛选的尸检卡片独立归档，便于人工与 AI 复盘死路 |
| 候选准入与人工闸门 | 未记录通过的 `lab_red_team_audit` 裁决前，禁止将假设标记为 `candidate`；即便成为 `candidate`，冻结策略版本、部署与实盘授权仍必须由人工在 Terminal 中完成 |
