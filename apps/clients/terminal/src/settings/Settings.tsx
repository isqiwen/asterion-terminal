import type { CommandHandler } from "../bridge/commands";
import { BrandMark } from "../ui/BrandMark";
import { Icon, type IconName } from "../ui/Icon";
import { SettingsSection } from "./Section";
import { categoryKey, selectedPageKey, settingsPage, type SettingsPage } from "./window";
import { translate, useLocale, type MessageValues } from "../i18n";
const t = (key: string, values?: MessageValues) => translate("host", key, values);
import { useState, useEffect, useRef } from "react";
import { playAlertSound } from "../host/alerts";
import { resetLayoutPreferences, savePreferences, usePreferences } from "../ui/preferences";
import { AboutPage } from "./AboutPage";
import { LabService } from "./LabService";
import { TradingConnections } from "./TradingConnections";
import { ServiceConnection } from "./ServiceConnection";
import type { Snapshot } from "@asterion/desktop-bridge/client";
// The pages in sidebar order, grouped into preferences, services, and about.
const pages: [SettingsPage, string, IconName, boolean?][] = [
  ["preferences", "偏好设置", "sliders"],
  ["market", "行情服务", "market", true],
  ["warehouse", "数据服务", "data"],
  ["trading", "交易服务", "trading"],
  ["lab", "研究服务", "backtest"],
  ["about", "关于", "info", true],
];
export function Settings({
  snapshot,
  busy,
  trade,
  initialPage = "preferences",
}: {
  initialPage?: SettingsPage;
  snapshot: Snapshot | null;
  busy: boolean;
  trade: CommandHandler;
}) {
  const [page, setPage] = useState<SettingsPage>(initialPage);
  const [unsaved, setUnsaved] = useState(false);
  const [layoutReset, setLayoutReset] = useState(false);
  const seenNonce = useRef<number | null>(null);
  useEffect(() => {
    const applyCategory = (raw: string | null) => {
      if (!raw) return;
      try {
        const parsed = JSON.parse(raw) as { page?: string; nonce?: number };
        if (typeof parsed.nonce === "number") {
          if (seenNonce.current === parsed.nonce) return;
          seenNonce.current = parsed.nonce;
        }
        setPage(settingsPage(parsed.page ?? null));
      } catch {
        /* Invalid UI selection does not change the current page. */
      }
    };
    try {
      const current = localStorage.getItem(categoryKey);
      if (current) seenNonce.current = (JSON.parse(current) as { nonce?: number }).nonce ?? null;
    } catch {
      /* Storage may be unavailable. */
    }
    const select = (event: StorageEvent) => {
      if (event.key === categoryKey) applyCategory(event.newValue);
    };
    const syncOnFocus = () => {
      try {
        applyCategory(localStorage.getItem(categoryKey));
      } catch {
        /* Storage may be unavailable. */
      }
    };
    window.addEventListener("storage", select);
    window.addEventListener("focus", syncOnFocus);
    return () => {
      window.removeEventListener("storage", select);
      window.removeEventListener("focus", syncOnFocus);
    };
  }, []);
  useEffect(() => {
    localStorage.setItem(selectedPageKey, page);
  }, [page]);
  const preferences = usePreferences();
  const { locale, setLocale } = useLocale();
  return (
    <div className="settings-window">
      <aside className="settings-sidebar">
        <div className="settings-brand">
          <BrandMark size={24} />
          <span>ASTERION</span>
        </div>
        <nav aria-label={t("设置")}>
          {pages.map(([item, label, icon, separated]) => (
            <button
              key={item}
              type="button"
              className={`${page === item ? "active" : ""}${separated ? " settings-nav-separated" : ""}`.trim()}
              aria-current={page === item ? "page" : undefined}
              onClick={() => setPage(item)}
            >
              <Icon name={icon} size={16} />
              <span>{t(label)}</span>
            </button>
          ))}
        </nav>
      </aside>
      <main className="settings-content" aria-busy={busy || undefined}>
        <div className="settings-page-head">
          <h1>{t(pages.find(([item]) => item === page)?.[1] ?? "偏好设置")}</h1>
          {busy && snapshot && <span role="status">{t("正在处理…")}</span>}
        </div>
        {page === "preferences" && (
          <>
            <SettingsSection title={t("显示")}>
              <div className="settings-fields">
                <label className="settings-field">
                  {t("语言")}
                  <select
                    aria-label={t("语言")}
                    value={locale}
                    onChange={e => {
                      try {
                        setLocale(e.target.value as "zh-CN" | "en-US");
                        setUnsaved(false);
                      } catch {
                        setUnsaved(true);
                      }
                    }}
                  >
                    <option value="zh-CN">简体中文</option>
                    <option value="en-US">English</option>
                  </select>
                  {unsaved && (
                    <span className="action-error" role="alert">
                      {t("保存失败，请检查本机存储权限。")}
                    </span>
                  )}
                </label>
                <label className="settings-field">
                  {t("显示密度")}
                  <select
                    aria-label={t("显示密度")}
                    value={preferences.density}
                    onChange={e =>
                      savePreferences({
                        ...preferences,
                        density: e.target.value as "compact" | "comfortable",
                      })
                    }
                  >
                    <option value="compact">{t("紧凑")}</option>
                    <option value="comfortable">{t("舒适")}</option>
                  </select>
                </label>
                <label className="settings-field">
                  {t("涨跌配色")}
                  <select
                    aria-label={t("涨跌配色")}
                    value={preferences.colors}
                    onChange={e =>
                      savePreferences({
                        ...preferences,
                        colors: e.target.value as "china" | "international",
                      })
                    }
                  >
                    <option value="china">{t("红涨绿跌")}</option>
                    <option value="international">{t("绿涨红跌")}</option>
                  </select>
                </label>
              </div>
            </SettingsSection>
            <SettingsSection title={t("提醒")}>
              <div className="settings-toggles">
                <label className="settings-toggle">
                  <input
                    type="checkbox"
                    checked={preferences.desktopNotifications}
                    onChange={e =>
                      savePreferences({
                        ...preferences,
                        desktopNotifications: e.target.checked,
                      })
                    }
                  />
                  <span>
                    <strong>{t("桌面通知")}</strong>
                    <small>{t("成交回报、策略异常、风控告警、采集及研究任务完成")}</small>
                  </span>
                </label>
                <label className="settings-toggle">
                  <input
                    type="checkbox"
                    checked={preferences.alertSound}
                    onChange={e => {
                      const enabled = e.target.checked;
                      savePreferences({ ...preferences, alertSound: enabled });
                      if (enabled) playAlertSound("info", true);
                    }}
                  />
                  <span>
                    <strong>{t("提示音")}</strong>
                    <small>{t("上述事件发生时播放短促提示音")}</small>
                  </span>
                </label>
              </div>
            </SettingsSection>
            <SettingsSection
              title={t("界面布局")}
              actions={
                <button
                  type="button"
                  onClick={() => {
                    resetLayoutPreferences();
                    setLayoutReset(true);
                    window.setTimeout(() => setLayoutReset(false), 2000);
                  }}
                >
                  {t("恢复默认布局")}
                </button>
              }
            >
              <p className="settings-summary">
                {layoutReset
                  ? t("已恢复默认布局")
                  : t("重置各工作区分栏宽度、导航栏折叠状态与行情表头列")}
              </p>
            </SettingsSection>
          </>
        )}
        {page === "trading" && <TradingConnections snapshot={snapshot} busy={busy} trade={trade} />}
        {page === "market" && (
          <ServiceConnection service="market" snapshot={snapshot} busy={busy} trade={trade} />
        )}
        {page === "warehouse" && (
          <ServiceConnection service="warehouse" snapshot={snapshot} busy={busy} trade={trade} />
        )}
        {page === "lab" && <LabService snapshot={snapshot} busy={busy} trade={trade} />}
        {page === "about" && <AboutPage snapshot={snapshot} />}
      </main>
    </div>
  );
}
