import { useLayoutEffect, type MouseEvent, type RefObject } from "react";

// Opens a modal <dialog> and restores focus to the trigger before React unmounts it.
export function useModalDialog(
  ref: RefObject<HTMLDialogElement | null>,
  open = true,
  afterShow?: () => void,
) {
  useLayoutEffect(() => {
    if (!open) return;
    const element = ref.current;
    if (!element) return;
    const previous = document.activeElement;
    if (!element.open) element.showModal();
    afterShow?.();
    return () => {
      if (element.open) element.close();
      if (previous instanceof HTMLElement && previous.isConnected) previous.focus();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ref, open]);
}

// Dismisses non-destructive utility dialogs when clicking outside their box on ::backdrop.
export function backdropDismiss(close: () => void, disabled = false) {
  return (event: MouseEvent<HTMLDialogElement>) => {
    if (disabled || event.target !== event.currentTarget) return;
    if (
      "closedBy" in HTMLDialogElement.prototype &&
      event.currentTarget.getAttribute("closedby") === "any"
    )
      return;
    const rect = event.currentTarget.getBoundingClientRect();
    if (rect.width === 0 && rect.height === 0) {
      close();
      return;
    }
    if (
      event.clientX < rect.left ||
      event.clientX > rect.right ||
      event.clientY < rect.top ||
      event.clientY > rect.bottom
    ) {
      close();
    }
  };
}
