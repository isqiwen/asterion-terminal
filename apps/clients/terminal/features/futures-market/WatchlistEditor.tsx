import { useMemo } from "react";
import { ActionError, useActionError } from "../../src/host/action-error";
import type { TerminalContext } from "../../src/host/feature-registry";
import { useMarket } from "../../src/host/market";
import { type MessageValues, translate } from "../../src/i18n";
import { contractName } from "../../src/ui/contract-names";
import { ContractPicker, type ContractOption } from "../../src/ui/ContractPicker";
import { Icon } from "../../src/ui/Icon";

const t = (key: string, values?: MessageValues) =>
  translate("asterion.terminal.futures-market", key, values);

const EXCHANGES = ["SHFE", "DCE", "CZCE", "CFFEX", "INE", "GFEX"];

// Adds a listed month to the watchlist by code or name search, or removes one.
export function WatchlistEditor({ context }: { context: TerminalContext }) {
  const market = useMarket();
  const { error, attempt } = useActionError();
  const saved = context.snapshot?.market_endpoint;
  const watched = useMemo(() => (saved && "host" in saved ? saved.instruments : []), [saved]);
  const watchedSet = useMemo(
    () => new Set(watched.map(item => `${item.exchange}.${item.symbol.toUpperCase()}`)),
    [watched],
  );
  const catalog = market?.board.catalog;
  const options = useMemo<ContractOption[]>(() => {
    const seen = new Set<string>();
    const list: ContractOption[] = [];
    const push = (exchange: string, symbol: string) => {
      const upper = `${exchange}.${symbol.toUpperCase()}`;
      if (seen.has(upper) || watchedSet.has(upper)) return;
      seen.add(upper);
      list.push({
        id: `${exchange}.${symbol}`,
        label: contractName({ exchange, symbol }, catalog),
      });
    };
    for (const entry of catalog?.contracts ?? []) {
      if (entry.instrument) push(entry.instrument.exchange, entry.instrument.symbol);
    }
    for (const row of market?.board.rows ?? []) {
      if (row.instrument) push(row.instrument.exchange, row.instrument.symbol);
    }
    return list;
  }, [catalog, market?.board.rows, watchedSet]);

  const parseCustom = (raw: string): string | null => {
    const full = /^([A-Za-z]+)\.([A-Za-z]{1,4}\d{3,4})$/.exec(raw);
    if (full) {
      const venue = full[1]!.toUpperCase();
      if (!EXCHANGES.includes(venue)) return null;
      const sym =
        venue === "CZCE" || venue === "CFFEX" ? full[2]!.toUpperCase() : full[2]!.toLowerCase();
      return `${venue}.${sym}`;
    }
    if (/^[A-Za-z]{1,4}\d{3,4}$/.test(raw)) {
      const match = options.find(opt => opt.id.split(".")[1]?.toUpperCase() === raw.toUpperCase());
      if (match) return match.id;
    }
    return null;
  };

  async function select(instruments: { exchange: string; symbol: string }[]) {
    if (
      instruments.length > 50 ||
      instruments.some(i => !/^[A-Za-z]{1,4}\d{3,4}$/.test(i.symbol)) ||
      new Set(instruments.map(i => `${i.exchange}.${i.symbol.toUpperCase()}`)).size !==
        instruments.length
    )
      throw Error(t("请输入不重复的实际月份合约，最多 50 个。"));
    await context.trade("market.watchlist", { instruments });
  }

  return (
    <div className="watchlist-editor">
      <ContractPicker
        ariaLabel={t("实际合约")}
        placeholder={t("搜索合约或品种，如 rb2610 / 螺纹钢")}
        emptyLabel={t("没有匹配的市场合约")}
        addLabel={t("添加自选")}
        options={options}
        disabled={context.busy}
        maxReached={watched.length >= 50}
        allowCustom={parseCustom}
        onAdd={id => {
          const [exchange = "", symbol = ""] = id.split(".");
          if (!exchange || !symbol) return;
          void attempt(() => select([...watched, { exchange, symbol }]));
        }}
      />
      {watched.map(item => (
        <span key={`${item.exchange}.${item.symbol}`}>
          {item.exchange} · {item.symbol}
          <button
            type="button"
            disabled={context.busy}
            aria-label={t("移除 {symbol}", { symbol: item.symbol })}
            onClick={() =>
              void attempt(() =>
                select(
                  watched.filter(
                    other => other.exchange !== item.exchange || other.symbol !== item.symbol,
                  ),
                ),
              )
            }
          >
            <Icon name="close" size={12} />
          </button>
        </span>
      ))}
      <ActionError error={error} namespace="asterion.terminal.futures-market" />
    </div>
  );
}
