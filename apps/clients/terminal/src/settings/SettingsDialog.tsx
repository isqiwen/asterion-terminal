import { useId, useRef, type ReactNode } from "react";
import { backdropDismiss, useModalDialog } from "../ui/dialog";
// A settings form opens over the list: adding or editing never moves the
// items being looked at, and Escape or Cancel leaves them untouched.
export function SettingsDialog({
  title,
  busy,
  onCancel,
  onSubmit,
  children,
}: {
  title: string;
  busy: boolean;
  onCancel: () => void;
  onSubmit: (event: React.FormEvent<HTMLFormElement>) => void;
  children: ReactNode;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useId();
  useModalDialog(dialog);
  return (
    <dialog
      ref={dialog}
      className="service-action-dialog settings-dialog"
      aria-labelledby={heading}
      onClick={backdropDismiss(onCancel, busy)}
      onCancel={event => {
        event.preventDefault();
        if (!busy) onCancel();
      }}
      onClose={event => {
        if (!event.currentTarget.open && !busy) onCancel();
      }}
    >
      <h2 id={heading}>{title}</h2>
      <form onSubmit={onSubmit}>{children}</form>
    </dialog>
  );
}
