import { translate, type MessageValues } from "../../i18n";
const t = (key: string, values?: MessageValues) => translate("host", key, values);
import { useState, useEffect, type ReactNode } from "react";
import { Icon } from "../../ui/Icon";
import { subscribeLayoutReset } from "../../ui/preferences";
type Navigation = {
  id: string;
  title: string;
  icon?: ReactNode;
  active: boolean;
  disabled?: boolean;
  shortcut?: string;
  select: () => void;
};
const railCollapsedKey = "asterion.rail.collapsed";

function readCollapsed(): boolean {
  try {
    return localStorage.getItem(railCollapsedKey) === "1";
  } catch {
    return false;
  }
}

/** Product-independent chrome. Features supply content through named slots. */
export function Workbench({
  navigation,
  rail,
  notices,
  body,
  status,
}: {
  navigation: readonly Navigation[];
  rail: ReactNode;
  notices: ReactNode;
  body: ReactNode;
  status: ReactNode;
}) {
  const [collapsed, setCollapsed] = useState(readCollapsed);
  const toggleRail = () =>
    setCollapsed(value => {
      const next = !value;
      try {
        if (next) localStorage.setItem(railCollapsedKey, "1");
        else localStorage.removeItem(railCollapsedKey);
      } catch {
        // Storage may be unavailable in restricted contexts.
      }
      return next;
    });
  useEffect(() => {
    const toggleNavigation = (event: KeyboardEvent) => {
      if (
        event.defaultPrevented ||
        event.isComposing ||
        event.repeat ||
        event.altKey ||
        event.shiftKey ||
        !(event.metaKey || event.ctrlKey) ||
        event.key.toLowerCase() !== "b"
      )
        return;
      // Rich-text editors own their formatting shortcuts.
      if (event.target instanceof HTMLElement && event.target.isContentEditable) return;
      event.preventDefault();
      toggleRail();
    };
    window.addEventListener("keydown", toggleNavigation);
    return () => window.removeEventListener("keydown", toggleNavigation);
  }, []);
  useEffect(() => {
    const sync = () => setCollapsed(readCollapsed());
    const onStorage = (event: StorageEvent) => {
      if (event.key === null || event.key === railCollapsedKey) sync();
    };
    const unsubscribe = subscribeLayoutReset(sync);
    window.addEventListener("storage", onStorage);
    return () => {
      unsubscribe();
      window.removeEventListener("storage", onStorage);
    };
  }, []);
  return (
    <div className="terminal">
      <div className="terminal-main">
        <aside
          className={`activity-rail ${collapsed ? "collapsed" : "expanded"}`}
          aria-keyshortcuts="Meta+B Control+B"
        >
          <nav aria-label={t("业务工作区")} className="workspace-tabs">
            {navigation.map(item => (
              <button
                key={item.id}
                type="button"
                disabled={item.disabled}
                aria-current={item.active ? "page" : undefined}
                className={item.active ? "active" : ""}
                onClick={item.select}
                title={`${item.title}${item.shortcut ? ` · ${item.shortcut}` : ""}`}
                aria-label={item.title}
              >
                <span aria-hidden="true">{item.icon}</span>
                <span className="nav-label">{item.title}</span>
              </button>
            ))}
          </nav>
          <div className="rail-actions">
            <button
              type="button"
              aria-expanded={!collapsed}
              aria-label={t(collapsed ? "展开导航栏" : "收起导航栏")}
              title={`${t(collapsed ? "展开导航栏" : "收起导航栏")} · ⌘B / Ctrl+B`}
              onClick={toggleRail}
            >
              <Icon name={collapsed ? "chevronRight" : "chevronLeft"} size={16} />
            </button>
            {rail}
          </div>
        </aside>
        <div className="terminal-content">
          {notices}
          {body}
        </div>
      </div>
      <footer className="status-bar">{status}</footer>
    </div>
  );
}
