import AxeBuilder from "@axe-core/playwright";
import { execFileSync } from "node:child_process";
import { join } from "node:path";
import { openView } from "./navigation-helper";
import { test, expect, type Page } from "./test";
import type { Locator } from "@playwright/test";

const source = join(__dirname, "../../../..");

let prepared: "default" | "rising" | "missing-settlement" | undefined;
function prepare(sample: typeof prepared = "default") {
  if (prepared === sample) return;
  prepared = sample;
  execFileSync(join(source, "build/electron-resources/python/bin/python3"), [
    "-I",
    "-B",
    join(source, "tests/lab/warehouse_fixture.py"),
    join(source, "apps/services/lab"),
    join(process.env.ASTERION_TEST_WAREHOUSE_TLS!, "../../data"),
    ...(sample === "default" ? [] : [`--${sample}`]),
  ]);
}

async function selectScope(scope: Locator, symbol: string) {
  await scope.getByRole("combobox", { name: "品种" }).fill(symbol);
  await scope.getByRole("combobox", { name: "品种" }).press("Escape");
  await scope.getByLabel("开始日").fill("2026-01-05");
  await scope.getByLabel("结束日").fill("2026-02-13");
  await scope.getByLabel("单笔手数").fill("10");
  await scope.getByLabel("单合约持仓手数").fill("10");
  await scope.getByLabel("账户总持仓手数").fill("10");
  await scope.getByRole("button", { name: "完成", exact: true }).click();
}

async function backtest(page: Page, fast: string, slow: string) {
  const form = page.locator(".lab-research:visible");
  await form.getByLabel("fast").fill(fast);
  await form.getByLabel("slow").fill(slow);
  await form.getByRole("button", { name: "运行", exact: true }).click();
  await expect(page.getByRole("heading", { name: "月度收益" })).toBeVisible({ timeout: 30000 });
}

test(
  "a strategy from the repository is configured, run, read and compared",
  { tag: "@journey" },
  async ({ page }) => {
    test.setTimeout(90000); // Includes the service's 60 s report budget.
    prepare();
    await page.goto("/");
    await openView(page, "research");
    await expect(
      page.getByRole("button", { name: "RandomFeatureForecast", exact: true }),
    ).toBeVisible({ timeout: 15000 });
    await page.getByRole("button", { name: "设置回测条件", exact: true }).click();
    const scope = page.getByRole("dialog", { name: "回测条件" });
    await selectScope(scope, "SHFE/rb");
    await page.getByRole("button", { name: "MaCross", exact: true }).click();

    await backtest(page, "2", "4");
    // Leaving full screen keeps the whole equity curve in view.
    const equity = page.getByRole("img", { name: "权益（逐日结算）", exact: true });
    const windowed = page.viewportSize()!;
    for (const size of [{ width: 3008, height: 1692 }, windowed]) {
      await page.setViewportSize(size);
      await page.evaluate(
        () => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))),
      );
      await expect(equity).toHaveAttribute("data-visible-count", "29");
    }
    await expect(page.getByText(/^成交（[1-9]\d* 笔）$/)).toBeVisible();
    await expect(page.getByText("K 线与买卖点")).toBeVisible();
    await page.getByText("归因与诊断").click();
    await expect(page.getByText(/^QuantStats \d/)).toBeVisible({ timeout: 65000 });
    await page.screenshot({ path: join(__dirname, "../test-results/research-lab-result.png") });

    // The configuration stays live alongside the report on the strategy view.
    await backtest(page, "3", "6");
    await page.getByRole("button", { name: "在回测中打开", exact: true }).click();
    await page.getByRole("button", { name: "← 回测记录", exact: true }).click();
    const runs = page.getByRole("table", { name: "回测记录" }).locator("tbody tr");
    await expect(runs).toHaveCount(2);
    await expect(runs.locator(".status-badge")).toHaveText(["已完成", "已完成"]);
    for (const box of await page.getByRole("checkbox", { name: /^比较 / }).all()) await box.check();
    await page.getByRole("button", { name: "比较所选（2）" }).click();
    const comparison = page.locator(".lab-runs-view table.lab-compare");
    await expect(
      comparison.getByRole("columnheader", { name: /^MaCross \d\d-\d\d \d\d:\d\d:\d\d$/ }),
    ).toHaveCount(2);
    await expect(comparison.getByRole("row", { name: /^总收益 / })).toBeVisible();
    await page.screenshot({ path: join(__dirname, "../test-results/research-lab-comparison.png") });
  },
);

test(
  "a failed run follows its missing settlement into Warehouse and replays the published repair",
  { tag: "@journey" },
  async ({ page }) => {
    prepare("missing-settlement");
    try {
      await page.goto("/");
      await openView(page, "research");
      await page.getByRole("button", { name: "设置回测条件", exact: true }).click();
      const scope = page.getByRole("dialog", { name: "回测条件" });
      await selectScope(scope, "SHFE/rb/2026-05");
      await page.getByRole("button", { name: "MaCross", exact: true }).click();
      await page
        .locator(".lab-research:visible")
        .getByRole("button", { name: "运行", exact: true })
        .click();
      await page.getByRole("button", { name: "去采集" }).click();
      await expect(page.getByRole("button", { name: "补采结算参数" })).toBeEnabled();
      const rerun = page.getByRole("button", { name: "用此版本复跑" });
      await expect(page.getByText("已发布版本仍缺所需参数")).toBeVisible();
      await expect(rerun).toBeDisabled();
      prepare();
      await rerun.click();
      await expect(page.getByRole("heading", { name: "月度收益" })).toBeVisible({ timeout: 30000 });
    } finally {
      prepare();
    }
  },
);

test(
  "a factor from the repository is evaluated across symbols",
  { tag: "@journey" },
  async ({ page }) => {
    test.setTimeout(60000);
    prepare();
    await page.goto("/");
    await openView(page, "factors");
    const library = page.getByRole("table", { name: "因子库" });
    await expect(
      library.getByRole("button", { name: "expected_shortfall", exact: true }),
    ).toBeVisible({ timeout: 15000 });
    await page.getByRole("button", { name: "设置评价条件", exact: true }).click();
    const scope = page.getByRole("dialog", { name: "评价条件" });
    await scope
      .getByRole("combobox", { name: "品种" })
      .fill("SHFE/rb/2026-05, SHFE/rb/2026-10, SHFE/rb");
    await scope.getByRole("combobox", { name: "品种" }).press("Escape");
    await scope.getByLabel("开始日").fill("2026-01-05");
    await scope.getByLabel("结束日").fill("2026-02-13");
    await scope.getByLabel("分组数").fill("3");
    await scope.getByRole("button", { name: "完成", exact: true }).click();
    await library
      .locator("tr", { has: page.getByLabel("选择 price.momentum", { exact: true }) })
      .getByRole("button", { name: "momentum", exact: true })
      .click();
    const form = page.locator(".lab-config");
    await form.getByLabel("lookback").fill("2");
    await form.getByRole("button", { name: "评价", exact: true }).click();
    const decay = page.getByRole("table", { name: "IC 与衰减" });
    await expect(decay.locator("tbody tr")).toHaveCount(6, { timeout: 30000 });
    await expect(decay.locator("tbody tr").first()).toContainText("1 根");
    await expect(page.getByRole("table", { name: "分组" }).locator("tbody tr")).toHaveCount(3);
    await expect(page.locator(".lab-result").getByText(/3 个品种/)).toBeVisible();
    await page.screenshot({ path: join(__dirname, "../test-results/research-lab-factor.png") });
    // The evaluation is kept under the factor's settings and reopens from there.
    await page.locator(".lab-page-head").getByRole("button", { name: "代码", exact: true }).click();
    const records = page.getByRole("list", { name: "评价记录" }).getByRole("button");
    await expect(records).toHaveCount(1);
    await records.click();
    await expect(decay).toBeVisible();
    await page.screenshot({
      path: join(__dirname, "../test-results/research-lab-factor-record.png"),
    });
  },
);

test(
  "external AI MCP session streams live seats, red-team audit, and graveyard into Auto Research",
  { tag: "@journey" },
  async ({ page }) => {
    test.setTimeout(90000);
    prepare("rising");
    await page.goto("/");
    await openView(page, "autoResearch");
    await expect(page.getByText("尚无 AI 研究课题")).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole("button", { name: "新建课题" })).toBeVisible();
    await expect(page.getByRole("button", { name: "MCP 接入设置" })).toBeVisible();

    // Drive the real MCP stdio server against Terminal's live Lab Unix socket (endpoint.json).
    const mcpDriver = `
import json, subprocess, sys, os
env = dict(os.environ)
env["PYTHONPATH"] = os.pathsep.join([
    ${JSON.stringify(join(source, "apps/services/lab"))},
    ${JSON.stringify(join(source, "apps/services/common/python"))},
    ${JSON.stringify(join(source, "build/Debug/generated-python"))},
    ${JSON.stringify(join(source, "build/Debug/engine-python"))},
])
proc = subprocess.Popen(
    [sys.executable, "-B", "-m", "asterion_lab.mcp", "--root", env["ASTERION_ROOT"]],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env
)
seq = 0
def call(name, arguments=None):
    global seq
    seq += 1
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": seq, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}) + "\\n")
    proc.stdin.flush()
    reply = json.loads(proc.stdout.readline())
    res = reply["result"]
    assert not res["isError"], res
    return json.loads(res["content"][0]["text"])

info = call("lab_dataset_info")
call("ledger_create_session", {
    "session_id": "rs-e2e-1",
    "title": "螺纹趋势自动研究",
    "goal": "Screen trend hypotheses on SHFE/rb",
    "dataset_version": info["dataset_version"],
    "holdout_begin": "2026-02-05",
    "trial_budget": 10,
})
call("ledger_update_seat", {
    "session_id": "rs-e2e-1", "seat": "builder-1", "role": "builder",
    "state": "working", "hypothesis_id": "H-e2e-1", "task": "Evaluating MaCross(2,4)"
})
call("ledger_update_seat", {
    "session_id": "rs-e2e-1", "seat": "redteam-1", "role": "red_team",
    "state": "working", "hypothesis_id": "H-e2e-1", "task": "Auditing DSR & slippage"
})
call("ledger_upsert_hypothesis", {
    "session_id": "rs-e2e-1", "hypothesis_id": "H-e2e-1",
    "title": "双均线短周期趋势", "family": "trend",
    "thesis": "Fast/slow MA cross captures rb directional momentum.",
    "module_ref": "strategies/ma_cross.py",
    "plan": {"first_day": "2026-01-05", "development_end": "2026-02-04",
             "final_day": "2026-02-13", "period": "day", "primary_horizon": 1},
})
call("ledger_upsert_hypothesis", {
    "session_id": "rs-e2e-1", "hypothesis_id": "H-e2e-2", "parent_id": "H-e2e-1",
    "title": "超高频反转试探", "family": "reversion",
    "thesis": "1-bar reversal after pullbacks.",
})
call("ledger_transition_hypothesis", {
    "hypothesis_id": "H-e2e-2", "stage": "rejected",
    "verdict_reason": "Wiped out by 2-tick slippage",
    "failure_tags": ["cost_killed"], "seat": "barrier-1",
})
base = {
    "strategy": "ma_cross.MaCross",
    "params": {"fast": 2, "slow": 4, "lots": 1}, "symbols": ["SHFE/rb"],
    "first_day": "2026-01-05", "last_day": "2026-02-04", "slippage_ticks": 1,
    "session_id": "rs-e2e-1", "hypothesis_id": "H-e2e-1",
    "seat": "builder-1",
}
bt = call("lab_run_backtest", base | {"id": "bt-e2e-auto-1"})
curve = call("lab_capacity_curve", {"run_id": bt["id"], "id": "cost-e2e-auto",
    "deposits": ["50000"], "competing_flow_multiples": [1], "slippage_ticks": [1, 2],
    "processes": 1, "session_id": base["session_id"], "hypothesis_id": base["hypothesis_id"]})
assert len(curve["runs"]) == 6 and all(r["net_pnl"] is not None for r in curve["runs"]), curve
assert bt["state"] == "succeeded", bt
audit = call("lab_red_team_audit", {
    "session_id": "rs-e2e-1", "hypothesis_id": "H-e2e-1", "run_id": "bt-e2e-auto-1",
    "sweep_id": "cost-e2e-auto",
})
assert audit["passed"], audit
call("ledger_transition_hypothesis", {
    "hypothesis_id": "H-e2e-1", "stage": "candidate",
    "verdict_reason": "Passed Red-Team audit", "seat": "redteam-1",
})
proc.stdin.close()
proc.wait(timeout=15)
`;
    execFileSync(join(source, "build/electron-resources/python/bin/python3"), [
      "-I",
      "-B",
      "-c",
      mcpDriver,
    ]);

    // Terminal's topic list picks up the live topic written by the external MCP process.
    const topicsTable = page.getByRole("table", { name: "研究课题" });
    await expect(topicsTable.getByText("螺纹趋势自动研究")).toBeVisible({ timeout: 15000 });
    await expect(topicsTable.getByText("2 / 10")).toBeVisible();
    await page.screenshot({
      path: join(__dirname, "../test-results/research-lab-auto-list.png"),
    });

    // Cross-topic Global Graveyard view renders structured post-mortem cards and jumps into the topic.
    await page
      .getByRole("group", { name: "视图切换" })
      .getByRole("button", { name: /墓地/ })
      .click();
    const globalGraveyard = page.getByRole("list", { name: "证伪墓地" });
    await expect(globalGraveyard.getByText("超高频反转试探")).toBeVisible({ timeout: 15000 });
    await expect(globalGraveyard.getByText("Wiped out by 2-tick slippage")).toBeVisible();
    await page.screenshot({
      path: join(__dirname, "../test-results/research-lab-auto-graveyard.png"),
    });
    await globalGraveyard.getByRole("button", { name: "螺纹趋势自动研究 →" }).click();

    // Open topic: lands on full-height Live tab (4-quadrant constellation + side-by-side feed).
    await expect(page.getByText(/Red-Team ACCEPTED H-e2e-1/)).toBeVisible({ timeout: 15000 });
    await expect(page.getByLabel("代理席位").getByText("H-e2e-1", { exact: true })).toBeVisible();
    await expect(page.getByLabel("代理席位").getByText("H-e2e-2")).toHaveCount(0);
    await expect(page.getByText("2 / 10")).toBeVisible();

    for (const width of [1440, 800]) {
      await page.setViewportSize({ width, height: 900 });
      const fits = await page
        .locator(".terminal-business")
        .evaluate(el => el.scrollWidth <= el.clientWidth + 1);
      expect(fits, `AutoResearch overflow at ${width}px`).toBe(true);
      if (width === 1440) {
        const { violations } = await new AxeBuilder({ page })
          .withTags(["wcag2a", "wcag2aa"])
          .analyze();
        expect(violations).toEqual([]);
        await page.screenshot({
          path: join(__dirname, "../test-results/research-lab-auto.png"),
        });
      }
    }

    // Per-topic Graveyard tab renders full-width post-mortem cards with cause filter pills.
    await page.setViewportSize({ width: 1440, height: 900 });
    await page
      .getByRole("group", { name: "课题视图" })
      .getByRole("button", { name: /墓地/ })
      .click();
    await expect(
      page.getByRole("list", { name: "证伪墓地" }).getByText("Wiped out by 2-tick slippage"),
    ).toBeVisible();
    await page.screenshot({
      path: join(__dirname, "../test-results/research-lab-auto-topic-graveyard.png"),
    });

    // Hypotheses tab shows full-width table and links straight into the real backtest report.
    await page
      .getByRole("group", { name: "课题视图" })
      .getByRole("button", { name: /假设/ })
      .click();
    await expect(page.getByText("双均线短周期趋势")).toBeVisible();
    await expect(page.getByText("cost_killed")).toBeVisible();
    await page.screenshot({
      path: join(__dirname, "../test-results/research-lab-auto-hypotheses.png"),
    });
    await page.getByText("双均线短周期趋势", { exact: true }).click();
    await expect(page.getByText("预登记", { exact: true })).toBeVisible();
    await page.getByRole("button", { name: "留出回测", exact: true }).click();
    await expect(page.getByRole("heading", { name: "月度收益" })).toBeVisible({ timeout: 15000 });
    await page.getByRole("button", { name: "← 回测记录" }).click();
    await page.getByRole("button", { name: /容量曲线.*cost-e2e-auto/ }).click();
    await expect(page.getByRole("region", { name: "个人资金 · 零外部委托" })).toBeVisible();
    const crowd = page.getByRole("region", { name: /同向拥挤 · 本金/ });
    await expect(crowd.getByRole("button", { name: "1×" })).toBeVisible();
    await page.getByRole("combobox", { name: "滑点（跳）" }).selectOption("2");
    await crowd.getByRole("button", { name: "1×" }).click();
    await expect(page.getByRole("heading", { name: "月度收益" })).toBeVisible();
  },
);
