import { useRef, useState } from "react";
import { backdropDismiss, useModalDialog } from "../../src/ui/dialog";
import type { TerminalContext } from "../../src/host/feature-registry";
import { getLocale, type MessageValues, translate } from "../../src/i18n";
import { DateInput } from "../../src/ui/DateInput";
import {
  ConditionBar,
  dayRange,
  symbolNames,
  useConditions,
  type ConditionStore,
} from "./Conditions";
import {
  defaultForm,
  readConditions,
  sameScope,
  saveConditions,
  scopeOf,
  subscribeConditions,
  type CapacityAxes,
  type RunForm,
  type ScopeFields,
} from "./research-lab";
import { symbolsOf } from "./research-storage";
import {
  datePlaceholders,
  SymbolField,
  SymbolPopover,
  type StoredCatalog,
  useStoredCatalog,
} from "./SymbolPicker";

const t = (key: string, values?: MessageValues) =>
  translate("asterion.terminal.research", key, values);

export function CapacityAction({
  run,
}: {
  run: (axes: CapacityAxes) => Promise<boolean> | boolean | void;
}) {
  const [open, setOpen] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  useModalDialog(dialog, open);
  return (
    <>
      <button type="button" className="lab-link" onClick={() => setOpen(true)}>
        {t("容量曲线")}
      </button>
      {open && (
        <dialog
          ref={dialog}
          className="lab-scope-dialog"
          aria-label={t("容量曲线")}
          onClick={backdropDismiss(() => setOpen(false))}
          onCancel={() => setOpen(false)}
        >
          <form
            className="lab-scope-form"
            onSubmit={async event => {
              event.preventDefault();
              const formElement = event.currentTarget;
              const form = new FormData(formElement);
              const values = (name: string) =>
                String(form.get(name))
                  .trim()
                  .split(/[\s,，、]+/)
                  .filter(Boolean);
              const flows = values("flows").map(Number);
              const ticks = values("ticks").map(Number);
              const validUint32 = (v: number) => Number.isInteger(v) && v >= 0 && v <= 0xffffffff;
              for (const [fieldName, nums] of [
                ["flows", flows],
                ["ticks", ticks],
              ] as const) {
                const input = formElement.elements.namedItem(fieldName) as HTMLInputElement | null;
                if (!nums.every(validUint32)) {
                  input?.setCustomValidity(t("请填写 0 至 4294967295 的整数"));
                  input?.reportValidity();
                  return;
                }
                input?.setCustomValidity("");
              }
              const ok = await run({
                deposits: values("deposits"),
                flows,
                ticks,
              });
              if (ok !== false) setOpen(false);
            }}
          >
            <h3>{t("容量曲线")}</h3>
            {(
              [
                ["deposits", "个人资金档位（元）"],
                ["flows", "同向外部委托档位（倍）"],
                ["ticks", "滑点档位（跳）"],
              ] as const
            ).map(([name, label]) => {
              const n = name === "deposits" ? "[0-9]+(?:[.][0-9]{1,8})?" : "[0-9]+";
              return (
                <label key={name}>
                  {t(label)}
                  <input
                    name={name}
                    placeholder={t("默认档位")}
                    pattern={`\\s*${n}(?:[\\s,，、]+${n})*\\s*`}
                    onChange={event => event.currentTarget.setCustomValidity("")}
                  />
                </label>
              );
            })}
            <footer>
              <button type="button" onClick={() => setOpen(false)}>
                {t("取消")}
              </button>
              <button type="submit">{t("生成曲线")}</button>
            </footer>
          </form>
        </dialog>
      )}
    </>
  );
}

const costFields = [
  ["初始资金", "deposit", ""],
  ["滑点（跳）", "slippage", ""],
  ["同信号外部委托倍数", "competingFlow", "0"],
  ["佣金倍率", "feeMultiplier", "1"],
  ["保证金倍率", "marginMultiplier", "1"],
] as const;

const riskLimitFields = [
  ["单笔手数", "maxOrderLots", ""],
  ["单合约持仓手数", "maxContractLots", ""],
  ["账户总持仓手数", "maxGrossLots", ""],
  ["在途委托数", "maxWorkingOrders", ""],
] as const;

const portfolioFields = [
  ["总权重上限", "maxGrossWeight", "不限"],
  ["净权重上限", "maxNetWeight", "不限"],
  ["保证金率上限", "maxMarginRatio", "不限"],
  ["最小调仓偏离", "minRebalanceWeight", "不限"],
  ["每年期数", "annualPeriods", "252"],
] as const;

const periodName = (minutes: string) =>
  minutes === "0" ? t("日线") : t("{count} 分钟", { count: minutes });

const store: ConditionStore<ScopeFields> = {
  read: readConditions,
  write: saveConditions,
  subscribe: subscribeConditions,
  defaults: () => scopeOf(defaultForm()),
  name: fields => `${symbolNames(fields.symbols)} · ${periodName(fields.minutes)}`,
  same: sameScope,
};

function summary(form: RunForm, begin: string, end: string) {
  const deposit = Number(form.deposit);
  const feeMult = form.feeMultiplier.trim();
  const marginMult = form.marginMultiplier.trim();
  return [
    dayRange(form.begin, form.end, begin, end),
    Number.isFinite(deposit)
      ? new Intl.NumberFormat(getLocale(), { notation: "compact" }).format(deposit)
      : form.deposit,
    t("滑点 {count} 跳", { count: form.slippage }),
    ...(Number(form.competingFlow) > 0
      ? [t("同向外部委托 ×{mult}", { mult: form.competingFlow })]
      : []),
    ...(feeMult && Number(feeMult) !== 1 ? [t("佣金 ×{mult}", { mult: feeMult })] : []),
    ...(marginMult && Number(marginMult) !== 1 ? [t("保证金 ×{mult}", { mult: marginMult })] : []),
    ...(form.holdoutDay ? [t("留出 {day}", { day: form.holdoutDay })] : []),
  ].join(" · ");
}

export function useRunConditions(setForm: (update: (previous: RunForm) => RunForm) => void) {
  return useConditions(store, fields => setForm(previous => ({ ...previous, ...fields })));
}

// What every backtest on this page is measured under: a working draft, optionally backed by a saved preset.
export function RunScope({
  context,
  form,
  begin,
  end,
  conditions,
  catalog,
}: {
  context: TerminalContext;
  form: RunForm;
  // What blank days resolve to.
  begin: string;
  end: string;
  conditions: ReturnType<typeof useRunConditions>;
  catalog?: StoredCatalog;
}) {
  const current = scopeOf(form);
  const hasSymbols = symbolsOf(form.symbols).length > 0;
  return (
    <ConditionBar
      title={t("回测条件")}
      setLabel={t("设置回测条件")}
      editLabel={t("修改回测条件")}
      conditions={conditions}
      text={hasSymbols ? summary(form, begin, end) : ""}
      initial={current}
      quickControls={
        <>
          <SymbolPopover
            context={context}
            value={form.symbols}
            minutes={form.minutes !== "0"}
            catalog={catalog}
            fallbackLabel={symbolNames(form.symbols)}
            onChange={symbols => conditions.update({ ...current, symbols })}
          />
          {hasSymbols && (
            <select
              className="lab-scope-quick"
              aria-label={t("快速切换周期")}
              value={form.minutes}
              onChange={event => conditions.update({ ...current, minutes: event.target.value })}
            >
              <option value="0">{t("日线")}</option>
              {[1, 5, 10, 15, 30, 60].map(value => (
                <option key={value} value={String(value)}>
                  {t("{count} 分钟", { count: value })}
                </option>
              ))}
            </select>
          )}
        </>
      }
      fields={(draft, change) => (
        <RunFields
          context={context}
          form={draft}
          change={change}
          providedCatalog={catalog}
          providedMinutes={form.minutes !== "0"}
        />
      )}
    />
  );
}

function RunFields({
  context,
  form,
  change,
  providedCatalog,
  providedMinutes,
}: {
  context: TerminalContext;
  form: ScopeFields;
  change: (patch: Partial<ScopeFields>) => void;
  providedCatalog?: StoredCatalog;
  providedMinutes?: boolean;
}) {
  const reuseProvided = providedCatalog !== undefined && providedMinutes === (form.minutes !== "0");
  const loadedCatalog = useStoredCatalog(context, form.minutes !== "0", false, !reuseProvided);
  const catalog = reuseProvided ? providedCatalog : loadedCatalog;
  const [begin, end] = datePlaceholders(catalog, symbolsOf(form.symbols), false);
  const dateField = (label: string, key: "begin" | "end" | "holdoutDay", placeholder?: string) => (
    <label>
      <span>{t(label)}</span>
      <DateInput
        value={form[key]}
        placeholder={placeholder}
        ref={input => {
          input?.setCustomValidity(
            key === "end" && form.begin && form.end && form.begin > form.end
              ? t("结束日不能早于开始日")
              : "",
          );
          input?.removeAttribute("aria-invalid");
        }}
        onInvalid={event => event.currentTarget.setAttribute("aria-invalid", "true")}
        onChange={value => change({ [key]: value })}
      />
    </label>
  );
  const renderField = ([label, key, placeholder]: readonly [
    string,
    Exclude<keyof ScopeFields, "zeroRiskFree">,
    string,
  ]) => (
    <label key={key}>
      <span>{t(label)}</span>
      <input
        className="lab-param"
        title={
          key === "competingFlow"
            ? t("外部同向委托手数相对本账户的倍数，按比例共享同合约当根 K 线的撮合量限。")
            : undefined
        }
        type={key === "competingFlow" ? "number" : "text"}
        min={key === "competingFlow" ? 0 : undefined}
        max={key === "competingFlow" ? 4294967295 : undefined}
        placeholder={
          placeholder
            ? /^\d+(\.\d+)?$/.test(placeholder)
              ? placeholder
              : t(placeholder)
            : undefined
        }
        value={form[key]}
        onChange={event => change({ [key]: event.target.value })}
      />
    </label>
  );
  return (
    <>
      <section>
        <h3>{t("品种与区间")}</h3>
        <div className="lab-form">
          <SymbolField
            context={context}
            value={form.symbols}
            minutes={form.minutes !== "0"}
            catalog={catalog}
            onChange={symbols => change({ symbols })}
          />
          {dateField("开始日", "begin", begin)}
          {dateField("结束日", "end", end)}
          <label>
            <span>{t("周期")}</span>
            <select
              value={form.minutes}
              onChange={event => change({ minutes: event.target.value })}
            >
              <option value="0">{t("日线")}</option>
              {[1, 5, 10, 15, 30, 60].map(value => (
                <option key={value} value={String(value)}>
                  {t("{count} 分钟", { count: value })}
                </option>
              ))}
            </select>
          </label>
          {dateField("留出日", "holdoutDay")}
        </div>
      </section>
      <div className="lab-scope-groups">
        <section className="lab-scope-group">
          <h3>{t("资金与成本")}</h3>
          <div className="lab-form">{costFields.map(renderField)}</div>
        </section>
        <section className="lab-scope-group">
          <h3>{t("风控限额")}</h3>
          <div className="lab-form">{riskLimitFields.map(renderField)}</div>
        </section>
        <section className="lab-scope-group">
          <h3>{t("组合与统计")}</h3>
          <div className="lab-form">
            {portfolioFields.map(renderField)}
            <label className="lab-check wide">
              <input
                type="checkbox"
                checked={form.zeroRiskFree}
                onChange={event => change({ zeroRiskFree: event.target.checked })}
              />
              {t("无风险利率为零")}
            </label>
          </div>
        </section>
      </div>
    </>
  );
}
