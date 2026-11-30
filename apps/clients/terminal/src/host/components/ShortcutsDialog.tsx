import { useRef } from "react";
import { translate, type MessageValues } from "../../i18n";
import { backdropDismiss, useModalDialog } from "../../ui/dialog";
import { Icon } from "../../ui/Icon";

const t = (key: string, values?: MessageValues) => translate("host", key, values);

function isMacPlatform(): boolean {
  const platform = window.asterionDesktop?.platform;
  if (platform) return platform === "darwin";
  return typeof navigator !== "undefined" && /mac/i.test(navigator.platform);
}

export function ShortcutsDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);

  useModalDialog(dialogRef, open, () => {
    closeRef.current?.focus();
  });

  if (!open) return null;

  const mac = isMacPlatform();
  const mod = mac ? "⌘" : "Ctrl+";
  const shortcuts: readonly [string, string][] = [
    [`${mod}1 – ${mod}4`, t("切换工作区")],
    [`${mod}K`, t("打开命令面板")],
    [`${mod},`, t("打开终端设置")],
    [`${mod}/`, t("打开快捷键速查")],
    [`${mod}B`, t("收起 / 展开导航栏")],
    ["Ctrl+Tab", t("切换子视图")],
    [`${mod}Enter`, t("保存并运行（研究）")],
    [`${mod}S`, t("保存源码（研究）")],
    ["Esc", t("关闭浮层或抽屉")],
    [mac ? "⌃⌘F" : "F11", t("切换全屏")],
    [`${mod}W`, t("关闭设置窗口")],
  ];

  return (
    <dialog
      ref={dialogRef}
      {...({ closedby: "any" } as Record<string, unknown>)}
      className="shortcuts-dialog"
      aria-label={t("快捷键")}
      onCancel={onClose}
      onClose={onClose}
      onClick={backdropDismiss(onClose)}
    >
      <header className="shortcuts-dialog-head">
        <h2>{t("快捷键")}</h2>
        <button
          ref={closeRef}
          type="button"
          className="command-palette-close"
          aria-label={t("关闭")}
          onClick={onClose}
        >
          <Icon name="close" size={14} />
        </button>
      </header>
      <ul className="shortcuts-dialog-list">
        {shortcuts.map(([keys, label]) => (
          <li key={keys}>
            <span>{label}</span>
            <kbd>{keys}</kbd>
          </li>
        ))}
      </ul>
    </dialog>
  );
}
