import type { Snapshot } from "@asterion/desktop-bridge/client";
import { useContext, useEffect, useId, useMemo, useRef, useState } from "react";
import { lab } from "../../bridge/lab";
import type { RunSummary, Strategies } from "../../generated/asterion/lab_pb";
import { translate, type MessageValues } from "../../i18n";
import type { SettingsPage } from "../../settings/window";
import { contractName, productLabel } from "../../ui/contract-names";
import { backdropDismiss, useModalDialog } from "../../ui/dialog";
import { Icon } from "../../ui/Icon";
import type { TerminalContext } from "../feature-registry";
import { MarketStoreContext } from "../market";

const t = (key: string, values?: MessageValues) => translate("host", key, values);

type SecondaryAction = {
  label: string;
  run: () => void;
};

type PaletteItem = {
  id: string;
  category: string;
  title: string;
  subtitle?: string;
  shortcut?: string;
  searchText: string;
  defaultRank: number;
  run: () => void;
  secondary?: SecondaryAction[];
};

function scoreMatch(item: PaletteItem, query: string): number {
  const q = query.toLowerCase();
  const title = item.title.toLowerCase();
  const sub = (item.subtitle ?? "").toLowerCase();
  const hay = item.searchText;
  if (title === q || sub === q) return 1000;
  if (title.startsWith(q) || sub.startsWith(q)) return 800;
  if (sub.includes(`.${q}`) || sub.includes(`/${q}`)) return 720;
  if (title.includes(q) || sub.includes(q)) return 550;
  const tokens = q.split(/\s+/).filter(Boolean);
  if (tokens.length > 0 && tokens.every(tok => hay.includes(tok))) return 320;
  return 0;
}

export function CommandPalette({
  open,
  onClose,
  snapshot,
  navigate,
  openSettings,
  openShortcuts,
}: {
  open: boolean;
  onClose: () => void;
  snapshot: Snapshot | null;
  navigate: TerminalContext["navigate"];
  openSettings: (page?: SettingsPage) => void;
  openShortcuts?: () => void;
}) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLUListElement>(null);
  const listId = useId();
  const marketStore = useContext(MarketStoreContext);
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const [labModules, setLabModules] = useState<Strategies | null>(null);
  const [recentRuns, setRecentRuns] = useState<RunSummary[]>([]);

  useModalDialog(dialogRef, open, () => {
    inputRef.current?.focus();
    inputRef.current?.select();
  });

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setActiveIndex(0);
    const repository = snapshot?.research_directory ?? "";
    let active = true;
    if (repository) {
      void lab({ case: "listStrategies", value: { path: repository } })
        .then(reply => active && setLabModules(reply))
        .catch(() => {});
    }
    void lab({ case: "listRecentRuns", value: {} })
      .then(reply => active && setRecentRuns(reply.runs))
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [open, snapshot?.research_directory]);

  const execute = (action: () => void) => {
    onClose();
    action();
  };

  const items = useMemo<PaletteItem[]>(() => {
    if (!open) return [];
    const list: PaletteItem[] = [];
    const addView = (id: string, title: string, viewId: string, shortcut?: string, rank = 90) => {
      list.push({
        id: `view:${id}`,
        category: t("工作区"),
        title,
        shortcut,
        searchText: `${title} ${id}`.toLowerCase(),
        defaultRank: rank,
        run: () => navigate(viewId),
      });
    };
    addView("market", t("行情"), "workspace.market", "⌘1", 98);
    addView("trading", `${t("交易")} · ${t("工作台")}`, "workspace.trading", "⌘2", 97);
    addView(
      "trading-strategies",
      `${t("交易")} · ${t("策略")}`,
      "workspace.trading-strategies",
      undefined,
      94,
    );
    addView("lab-factors", `${t("研究")} · ${t("因子")}`, "workspace.lab-factors", "⌘3", 96);
    addView(
      "lab-strategies",
      `${t("研究")} · ${t("策略")}`,
      "workspace.lab-strategies",
      undefined,
      95,
    );
    addView("lab-runs", `${t("研究")} · ${t("回测")}`, "workspace.lab-runs", undefined, 93);
    addView("lab-auto", `${t("研究")} · ${t("自动研究")}`, "workspace.lab-auto", undefined, 92);
    addView("data-dataset", `${t("数据")} · ${t("采集")}`, "workspace.data-dataset", "⌘4", 92);
    addView("data-browse", `${t("数据")} · ${t("浏览")}`, "workspace.data-browse", undefined, 91);
    list.push({
      id: "action:settings",
      category: t("设置"),
      title: t("终端设置"),
      shortcut: "⌘,",
      searchText: `${t("终端设置")} ${t("偏好设置")} settings`.toLowerCase(),
      defaultRank: 90,
      run: () => openSettings(),
    });
    if (openShortcuts) {
      list.push({
        id: "action:shortcuts",
        category: t("设置"),
        title: t("快捷键速查"),
        shortcut: "⌘/",
        searchText: `${t("快捷键速查")} ${t("快捷键")} shortcuts keyboard hotkeys`.toLowerCase(),
        defaultRank: 89,
        run: openShortcuts,
      });
    }

    for (const conn of snapshot?.trading_connections ?? []) {
      if ("error" in conn) continue;
      const title = conn.instance || conn.id;
      list.push({
        id: `account:${conn.id}`,
        category: t("账户"),
        title,
        subtitle: `${conn.host}:${conn.port}`,
        searchText: `${title} ${conn.id} ${conn.host} account`.toLowerCase(),
        defaultRank: 85,
        run: () => navigate("workspace.trading", { params: { account: conn.id } }),
        secondary: [
          {
            label: t("对账"),
            run: () => navigate("workspace.lab-runs", { params: { reconcileAccount: conn.id } }),
          },
        ],
      });
    }

    const board = marketStore?.get()?.board;
    const catalog = board?.catalog;
    const seenContracts = new Set<string>();
    const addContract = (exchange: string, symbol: string, quoted: boolean) => {
      const key = `${exchange}.${symbol}`;
      const upperKey = key.toUpperCase();
      if (seenContracts.has(upperKey)) return;
      seenContracts.add(upperKey);
      const inst = { exchange, symbol };
      const name = contractName(inst, catalog);
      const prodLabel = productLabel(inst, catalog);
      const productCode = /^([A-Za-z]{1,4})\d/.exec(symbol)?.[1]?.toLowerCase();
      const secondary: SecondaryAction[] = [
        {
          label: t("下单"),
          run: () => navigate("workspace.trading", { params: { contract: key } }),
        },
      ];
      if (productCode) {
        secondary.push({
          label: t("研究"),
          run: () =>
            navigate("workspace.lab-strategies", {
              params: { symbols: `${exchange}/${productCode}` },
            }),
        });
      }
      secondary.push({
        label: t("采集"),
        run: () => navigate("workspace.data-dataset", { params: { exchange, search: symbol } }),
      });
      list.push({
        id: `contract:${key}`,
        category: t("合约"),
        title: name ?? symbol,
        subtitle: key,
        searchText: `${key} ${symbol} ${name ?? ""} ${prodLabel ?? ""}`.toLowerCase(),
        defaultRank: quoted ? 70 : 0,
        run: () => navigate("workspace.market", { params: { contract: key } }),
        secondary,
      });
    };

    let quotedCount = 0;
    for (const row of board?.rows ?? []) {
      if (!row.instrument) continue;
      addContract(row.instrument.exchange, row.instrument.symbol, quotedCount < 6);
      quotedCount += 1;
    }
    for (const entry of catalog?.contracts ?? []) {
      if (!entry.instrument) continue;
      addContract(entry.instrument.exchange, entry.instrument.symbol, false);
    }

    for (const strat of labModules?.strategies ?? []) {
      list.push({
        id: `strategy:${strat.id}`,
        category: t("策略"),
        title: strat.id.split(".")[1] ?? strat.id,
        subtitle: strat.id,
        searchText: `${strat.id} ${strat.description}`.toLowerCase(),
        defaultRank: 55,
        run: () => navigate("workspace.lab-strategies", { params: { openStrategy: strat.id } }),
      });
    }
    for (const factor of labModules?.factors ?? []) {
      list.push({
        id: `factor:${factor.id}`,
        category: t("因子"),
        title: factor.id.split(".")[1] ?? factor.id,
        subtitle: factor.id,
        searchText: `${factor.id} ${factor.description}`.toLowerCase(),
        defaultRank: 50,
        run: () => navigate("workspace.lab-factors", { params: { openFactor: factor.id } }),
      });
    }
    for (const run of recentRuns.slice(0, 20)) {
      const title = run.label || run.id;
      const sub = [run.strategy, run.symbols.slice(0, 3).join(", ")].filter(Boolean).join(" · ");
      list.push({
        id: `run:${run.id}`,
        category: t("回测"),
        title,
        subtitle: sub,
        searchText: `${title} ${run.id} ${sub}`.toLowerCase(),
        defaultRank: 0,
        run: () => navigate("workspace.lab-runs", { params: { run: run.id } }),
      });
    }
    return list;
  }, [open, snapshot, marketStore, labModules, recentRuns, navigate, openSettings, openShortcuts]);

  const filtered = useMemo(() => {
    const trimmed = query.trim();
    if (!trimmed) {
      return items
        .filter(item => item.defaultRank > 0)
        .sort((a, b) => b.defaultRank - a.defaultRank)
        .slice(0, 18);
    }
    return items
      .map(item => ({ item, score: scoreMatch(item, trimmed) }))
      .filter(entry => entry.score > 0)
      .sort((a, b) => b.score - a.score || b.item.defaultRank - a.item.defaultRank)
      .slice(0, 24)
      .map(entry => entry.item);
  }, [items, query]);

  const safeIndex = filtered.length ? Math.min(activeIndex, filtered.length - 1) : 0;

  useEffect(() => {
    if (!open || !filtered.length) return;
    const el = listRef.current?.querySelector<HTMLElement>(`[data-palette-index="${safeIndex}"]`);
    el?.scrollIntoView?.({ block: "nearest" });
  }, [open, safeIndex, filtered.length]);

  if (!open) return null;

  const activeItem = filtered[safeIndex];

  return (
    <dialog
      ref={dialogRef}
      {...({ closedby: "any" } as Record<string, unknown>)}
      className="command-palette"
      aria-label={t("命令面板")}
      onCancel={onClose}
      onClose={onClose}
      onClick={backdropDismiss(onClose)}
    >
      <div className="command-palette-head">
        <Icon name="search" size={16} />
        <input
          ref={inputRef}
          type="search"
          role="combobox"
          aria-label={t("搜索合约、策略、因子或工作区")}
          aria-expanded={filtered.length > 0}
          aria-controls={listId}
          aria-autocomplete="list"
          aria-activedescendant={activeItem ? `${listId}-${safeIndex}` : undefined}
          placeholder={t("搜索合约、策略、因子、账户或工作区…")}
          spellCheck={false}
          autoCorrect="off"
          autoCapitalize="none"
          value={query}
          onChange={event => {
            setQuery(event.target.value);
            setActiveIndex(0);
          }}
          onKeyDown={event => {
            if (event.nativeEvent.isComposing) return;
            if (event.key === "Escape") {
              event.preventDefault();
              onClose();
            } else if (event.key === "ArrowDown") {
              event.preventDefault();
              if (filtered.length) setActiveIndex((safeIndex + 1) % filtered.length);
            } else if (event.key === "ArrowUp") {
              event.preventDefault();
              if (filtered.length)
                setActiveIndex((safeIndex - 1 + filtered.length) % filtered.length);
            } else if (event.key === "Enter" && activeItem) {
              event.preventDefault();
              if (event.shiftKey && activeItem.secondary?.[0]) {
                execute(activeItem.secondary[0].run);
              } else {
                execute(activeItem.run);
              }
            }
          }}
        />
        <button
          type="button"
          className="command-palette-close"
          aria-label={t("关闭")}
          onClick={onClose}
        >
          <Icon name="close" size={14} />
        </button>
      </div>
      <ul id={listId} ref={listRef} role="listbox" className="command-palette-list">
        {filtered.length > 0 ? (
          filtered.map((item, index) => (
            <li
              key={item.id}
              id={`${listId}-${index}`}
              data-palette-index={index}
              role="option"
              aria-selected={index === safeIndex}
              className="command-palette-item"
              onMouseEnter={() => setActiveIndex(index)}
              onClick={() => execute(item.run)}
            >
              <span className="command-palette-category">{item.category}</span>
              <span className="command-palette-main">
                <strong>{item.title}</strong>
                {item.subtitle && <small>{item.subtitle}</small>}
              </span>
              {item.shortcut && <kbd className="command-palette-kbd">{item.shortcut}</kbd>}
            </li>
          ))
        ) : (
          <li className="command-palette-empty">{t("没有匹配的命令或对象")}</li>
        )}
      </ul>
      {activeItem && (
        <footer className="command-palette-footer">
          <button type="button" onClick={() => execute(activeItem.run)}>
            {t("打开")} <kbd aria-hidden="true">↵</kbd>
          </button>
          {activeItem.secondary?.map((act, idx) => (
            <button key={act.label} type="button" onClick={() => execute(act.run)}>
              {act.label}
              {idx === 0 && <kbd aria-hidden="true">⇧↵</kbd>}
            </button>
          ))}
        </footer>
      )}
    </dialog>
  );
}
