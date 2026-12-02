import { openView } from "./navigation-helper";
import { brokerReady, livePolicy, liveAccount, liveOrders, trading } from "./rpc-fixture";
import { test, expect } from "./trading-fixture";

test(
  "a lost split-close reply is checked by its original IDs after desktop and Trading restart",
  { tag: ["@journey", "@trading"] },
  async ({ page, tradingHost }) => {
    test.setTimeout(90000);
    const account = tradingHost.connection;
    const policy = await livePolicy(page.request);
    policy.openAccount.limits.maxOrderLots.text = "1";
    await trading(page.request, account, policy);
    await brokerReady(page.request, account);
    const opened = await liveAccount(page.request, account);
    const reviewed = { accountId: opened.id, policyRevision: opened.session.policyRevision };
    await trading(page.request, account, {
      sendCommand: { ...reviewed, requestId: "allow", authorize: { userId: "000001" } },
    });
    for (let i = 1; i <= 3; i++) {
      await trading(page.request, account, {
        sendCommand: {
          ...reviewed,
          requestId: `open.${i}`,
          submitOrder: {
            orderId: `lot.${i}`,
            instrument: { exchange: "SHFE", symbol: "rb2610" },
            side: "SIDE_BUY",
            offset: "OFFSET_OPEN",
            lots: { text: "1" },
            price: { text: "3500" },
          },
        },
      });
      await expect
        .poll(async () => {
          const state = (await liveAccount(page.request, account)).session;
          return state.positionsReconciled && state.positions?.[0]?.todayLots?.text;
        })
        .toBe(String(i));
    }
    await page.goto("/");
    await openView(page, "trading");
    const panel = page.getByRole("region", { name: "CTP 交易账户", exact: true });
    await panel
      .getByRole("table", { name: "CTP 持仓" })
      .getByRole("button", { name: "平仓", exact: true })
      .click();
    const ticket = panel.getByRole("form", { name: "CTP 委托" });
    await expect(ticket.getByRole("textbox", { name: "委托手数" })).toHaveValue("3");
    await ticket.getByRole("textbox", { name: "限价" }).fill("3500");
    const submitted: { orderId: string; requestId: string }[] = [];
    let disconnected = false;
    await page.route("**/__asterion/api", async route => {
      if (disconnected && route.request().postDataJSON()?.params?.request?.getOrderReceipts) {
        await route.abort("failed");
        return;
      }
      const command = route.request().postDataJSON()?.params?.request?.sendCommand;
      if (command?.submitOrder) {
        submitted.push({ orderId: command.submitOrder.orderId, requestId: command.requestId });
        if (submitted.length === 2) {
          const reply = await route.fetch();
          expect((await reply.json()).error).toBeUndefined();
          disconnected = true;
          await route.abort("failed");
          return;
        }
      }
      await route.continue();
    });
    await ticket.getByRole("button", { name: /^卖出/ }).click();
    const receipts = panel.getByRole("region", { name: "手工委托回执" });
    await expect(receipts).toContainText("已回执 1 手 · 待核对 1 手 · 未发送 1 手");
    await expect.poll(() => submitted.length).toBe(2);
    await expect
      .poll(
        async () =>
          (await liveOrders(page.request, account)).find(
            (row: { id: string }) => row.id === submitted[1].orderId,
          )?.state,
      )
      .toBe("ORDER_STATE_FILLED");
    await tradingHost.restart();
    disconnected = false;
    await page.reload();
    await expect(panel.getByRole("button", { name: "允许下单", exact: true })).toBeVisible();
    await expect(receipts).toContainText(submitted[1].requestId);
    await receipts.getByRole("button", { name: "核对回执" }).click();
    await expect(receipts).toContainText("成交 1/1 手");
    await expect(receipts).toContainText(submitted[1].orderId);
    expect(submitted).toHaveLength(2);
  },
);
