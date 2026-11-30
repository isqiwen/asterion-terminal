import { useCallback, useEffect, useRef, useState } from "react";
import { subscribeLayoutReset } from "./preferences";

const clamp = (value: number, min: number, max: number) =>
  Math.max(min, Math.min(max, Math.round(value)));

function readSplitSize(storageKey: string): number | null {
  try {
    const raw = localStorage.getItem(storageKey);
    if (raw === null) return null;
    const parsed = Number(raw);
    return Number.isFinite(parsed) ? Math.round(parsed) : null;
  } catch {
    return null;
  }
}

export function useContainerWidth() {
  const [element, setElement] = useState<HTMLElement | null>(null);
  const [width, setWidth] = useState(0);
  useEffect(() => {
    if (!element || typeof ResizeObserver === "undefined") return;
    setWidth(Math.round(element.clientWidth));
    const observer = new ResizeObserver(([entry]) =>
      setWidth(Math.round(entry?.contentRect.width ?? element.clientWidth)),
    );
    observer.observe(element);
    return () => observer.disconnect();
  }, [element]);
  return [setElement, width] as const;
}

export function useSplitSize(storageKey: string, initial: number, min: number, max: number) {
  const [stored, setStored] = useState<number | null>(() => readSplitSize(storageKey));

  useEffect(() => {
    const sync = () => setStored(readSplitSize(storageKey));
    const onStorage = (event: StorageEvent) => {
      if (event.key === null || event.key === storageKey) sync();
    };
    const unsubscribe = subscribeLayoutReset(sync);
    window.addEventListener("storage", onStorage);
    return () => {
      unsubscribe();
      window.removeEventListener("storage", onStorage);
    };
  }, [storageKey]);

  const size = clamp(stored ?? initial, min, max);

  const update = useCallback(
    (next: number | ((current: number) => number)) => {
      setStored(current => {
        const base = clamp(current ?? initial, min, max);
        const resolved = clamp(typeof next === "function" ? next(base) : next, min, max);
        try {
          localStorage.setItem(storageKey, String(resolved));
        } catch {
          /* Storage may be unavailable. */
        }
        return resolved;
      });
    },
    [storageKey, initial, min, max],
  );

  const reset = useCallback(() => {
    setStored(null);
    try {
      localStorage.removeItem(storageKey);
    } catch {
      /* Storage may be unavailable. */
    }
  }, [storageKey]);

  return [size, update, reset] as const;
}

export function SplitSash({
  label,
  value,
  min,
  max,
  edge = "start",
  invert = false,
  onChange,
  onReset,
}: {
  label: string;
  value: number;
  min: number;
  max: number;
  edge?: "start" | "end";
  invert?: boolean;
  onChange: (next: number) => void;
  onReset?: () => void;
}) {
  const dragStart = useRef<{ x: number; start: number } | null>(null);
  const [dragging, setDragging] = useState(false);
  const sign = invert ? -1 : 1;

  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label={label}
      aria-valuemin={min}
      aria-valuemax={max}
      aria-valuenow={Math.round(value)}
      tabIndex={0}
      className="split-sash"
      data-edge={edge}
      data-dragging={dragging || undefined}
      onDoubleClick={onReset}
      onPointerDown={event => {
        if (event.button !== 0) return;
        event.preventDefault();
        event.currentTarget.setPointerCapture?.(event.pointerId);
        dragStart.current = { x: event.clientX, start: value };
        setDragging(true);
      }}
      onPointerMove={event => {
        if (!dragStart.current) return;
        const delta = (event.clientX - dragStart.current.x) * sign;
        onChange(clamp(dragStart.current.start + delta, min, max));
      }}
      onPointerUp={event => {
        if (!dragStart.current) return;
        event.currentTarget.releasePointerCapture?.(event.pointerId);
        dragStart.current = null;
        setDragging(false);
      }}
      onPointerCancel={() => {
        dragStart.current = null;
        setDragging(false);
      }}
      onKeyDown={event => {
        const step = event.shiftKey ? 48 : 16;
        if (event.key === "ArrowLeft") {
          event.preventDefault();
          onChange(clamp(value - step * sign, min, max));
        } else if (event.key === "ArrowRight") {
          event.preventDefault();
          onChange(clamp(value + step * sign, min, max));
        } else if (event.key === "Home") {
          event.preventDefault();
          onChange(min);
        } else if (event.key === "End") {
          event.preventDefault();
          onChange(max);
        }
      }}
    />
  );
}
