# AI 自动化量化研究工作流

Lab 通过标准 MCP stdio 协议（`asterion_lab.mcp`）作为外部 AI 助手的一等确定性研究后端。Terminal 不内置聊天窗或大模型编排器，AI 也绝不接触 Trading 实盘下单与风控；所有因子评价、事件驱动回测、滑点压测与样本外审查均在 Lab 固定数据版本上执行，并通过本机研究账本（`research_ledger.sqlite`）在 Terminal 的「研究 → 自动研究」中实时可视化。

## 接入方式

使用随 Terminal 准备的内置 Python 运行时启动 MCP 服务（Linux 示例，macOS 根路径为 `~/Library/Application Support/Asterion`）：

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

开发环境下可直接指向仓库 `build/electron-resources/python/bin/python3`，并由 `PYTHONPATH` 注入 `apps/services/lab`、`apps/services/common/python`、`build/Debug/generated-python` 与 `build/Debug/engine-python`。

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
| 证伪墓地（Graveyard） | 将假设转为 `rejected` 必须同时给出 `verdict_reason` 与至少一个 `failure_tags`（如 `lookahead`、`overfit_dsr`、`overfit_pbo`、`cost_killed`、`redundant_factor`、`single_year_conc`、`single_symbol_conc`、`capacity_hit`、`holdout_decay`） |
| 候选准入与人工闸门 | 未记录通过的 `lab_red_team_audit` 裁决前，禁止将假设标记为 `candidate`；即便成为 `candidate`，冻结策略版本、部署与实盘授权仍必须由人工在 Terminal 中完成 |
