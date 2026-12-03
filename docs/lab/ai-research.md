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

内置 Python 运行时已在 `site-packages` 中写入源码路径指针（`.pth`），无论安装版还是开发环境均无需手工配置 `PYTHONPATH`。在 Terminal 的 **「研究 → AI」** 选择本机 CLI 与模型，启动或停止课题。预算用尽后仍可启动原课题，审计已经取得的证据。已完成课题的「重开」保留旧账本，已开封的课题重开时带入标题、目标与预算，重新选择留出日期。

- **Antigravity CLI（`agy`）**：从 `~/.gemini/bin` 与 `PATH` 发现，以 `-p --sandbox --disable-slash-commands --settings <内联权限JSON>` 后台执行，仅放行 `mcp(asterion-lab/*)` 并禁止 shell 与外网抓取；可用模型通过 `agy models` 实时读取并传 `--model`。
- **Claude Code（`claude`）**：以 `-p --restricted --strict-mcp-config --mcp-config <内联MCP JSON> --allowedTools mcp__asterion-lab__*,Agent --permission-mode dontAsk` 开放 `asterion-lab` MCP 与原生子代理委派，传 `--model`。
- **Codex（`codex`）**：以 `codex exec --skip-git-repo-check --trust -s read-only -c agents.max_threads=4` 注入必选的 `asterion-lab` MCP（`required=true`），原生启用 `collaboration.spawn_agent` 四子代理并行（含主代理共 5 并发槽位），从 `~/.codex/models_cache.json` 与 `~/.codex/config.toml` 读取可用模型与支持的思考程度（`supported_reasoning_levels`），启动时传 `-m` 与 `-c model_reasoning_effort=...`（未指定时沿用 `~/.codex/config.toml` 的 `model_reasoning_effort` 或模型默认档位）。
- **多代理对抗协作**。启动指令要求 Thinker、Barrier、Builder 和 Red Team 各用独立上下文。开发期间可并行提出和筛查假设，结束开发后选定一个候选交红队审计。桌面席位显示执行器上报的活动，Checker 计数来自 Lab 的因子筛查与红队裁决。
- **默认配置与日志**：可在 **「设置 → 研究服务 → 外部 AI 接入（MCP）」** 或「研究 → AI」顶栏直接切换 CLI 与按 CLI 记住的默认模型；运行日志落在 `<根>/terminal/logs/ai/`（与 `crashes/` 并列，点击状态条「日志」直接打开当前日志文件），不向磁盘写入临时配置 JSON。停止托管任务或确认退出桌面时，执行器结束该 CLI 与同组的 MCP 子进程。Lab 中断该课题仍在运行的试验，保留已用预算和已有报告，将席位归为空闲，并把执行器终态写入课题动态。手工停止一个课题时，其他课题继续运行。桌面进程异常退出时，Lab 在退出前把仍在运行的回测记为中断。Lab 重启会复位遗留席位。外部 MCP 客户端失联超过 30 分钟后，席位按空闲展示。删除课题仅清理账本记录，保留已生成的因子与回测报告。

Terminal 托管的执行器通过 `<根>/lab/endpoint.json` 连接已启动的 Lab，运行与进度可在桌面查看。独立启动的 MCP 客户端在没有在线 Lab 时可使用本地研究服务。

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
3. **Builder（策略实现与验证）**：在 `<根>/research/` 下写入策略源码（`lab_save_source`），通过 `lab_run_backtest`、`lab_run_sweep` 在固定数据版本上探索开发，并对选定的冻结开发候选运行 `lab_capacity_curve`（容量与拥挤曲线）。
4. **Red Team（对抗审计）** 调用 `lab_red_team_audit`，提交开发回测及对应的冻结容量曲线扫描。通过开发检查后，Lab 开封并写入该候选的最终裁决。

## 防过拟合硬闸门

Terminal 托管的 MCP 绑定当前课题，只从该课题读取试验结果。研究者可以跨课题查询墓地的假设、死因与理由。在假设详情中可以查看预登记条件，并打开开发与留出回测。封存记录按固定版本核对，独立手工研究与本机 Python 源码沿用单人信任边界。

| 环节 | 准入条件 |
| --- | --- |
| 预登记 | 课题固定 Warehouse 版本、试错预算与留出首日。Thinker 在假设的 `plan` 登记开发起止日、K 线周期、主评价持有期、同向外部委托倍数 `competing_flow_multiple`（默认 1），以及有留出时的最后结算日。更换假设或评价条件须另立假设。Lab 按登记版本取数 |
| 开发 | 因子评价、单次回测、冻结候选的容量曲线（`lab_capacity_curve`）各占一次预算。参数、分品种、多策略及非冻结滑点扫描按实际计划的组合数计费并计入 DSR/PBO。开发数据严格早于留出首日。Barrier 读取预登记的主持有期，要求有可计算的 ICIR 和 HAC t 值 |
| 开发审计 | 以课题中实际尝试的策略回测计算 DSR。相同日期和收益的曲线合并，其余按共同结算日的平均相关系数估计独立试验数，向上取整。开发区间或 K 线周期不一致、记录缺失的试验按独立尝试计数，证据不足以比较时暂停晋级。因子评价、压力验证和最终复验单独记账。门槛为 DSR ≥ 0.95。有可区分的策略选择时，还要求开发样本能够计算 CSCV PBO 且 PBO ≤ 0.50。同分训练赢家均分权重，样本外中位秩计半次。统计口径见 [DSR 原文附录 3](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf) 与 [CSCV 原文](https://escholarship.org/uc/item/4w1110bb) |
| 成本与拥挤 | 提案写明别人复制后收益为何可能持续。候选基线使用零或登记倍数，按结算净利与月份合约开盘毛利核对成本占比，须低于 70%；仅有估算滑点的旧报告标出估算口径。调用 `lab_capacity_curve` 复跑本假设已登记的开发候选，整组使用一次验证预算。红队取原本金下的零倍与登记倍数对照，其余本金和倍数只用于解释。达到原滑点且至少两跳的所有档位，两组均须净收益、夏普为正；拥挤情景的量限触顶率上限为 25%，同时列出未完整平仓委托数。任一条件失败都保留封存。[同信号交易拥挤](README.md#同信号交易拥挤) |
| 最终开封 | 通过开发审计后，Lab 从相同初始资金和开发起点，用原回测的源码快照、参数和固定数据延长回放，核对开发段，再以留出段结算权益评分。至少四个收益观测、方差为正、覆盖登记的最后结算日且累计净收益为正才可通过。开封后结束该课题的探索。相同候选重试读取同一次复验，同版本上相交的已开封区间不能再用于另一个候选，即使原课题已删除 |
| 候选与墓地 | 只有绑定该假设、开发运行及滑点证据的最终裁决能晋级。进墓地须记录理由和失败标签，重访时登记新的衍生假设。部署策略包和实盘授权仍由使用者在 Terminal 操作 |
