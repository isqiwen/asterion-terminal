import { useCallback, useRef, useState } from "react";

const clamp = (value: number, min: number, max: number) =>
  Math.max(min, Math.min(max, Math.round(value)));

export function useSplitSize(storageKey: string, initial: number, min: number, max: number) {
  const [size, setSize] = useState(() => {
    try {
      const raw = Number(localStorage.getItem(storageKey));
      return Number.isFinite(raw) && raw >= min && raw <= max ? Math.round(raw) : initial;
    } catch {
      return initial;
    }
  });

  const update = useCallback(
    (next: number | ((current: number) => number)) => {
      setSize(current => {
        const resolved = clamp(typeof next === "function" ? next(current) : next, min, max);
        try {
          localStorage.setItem(storageKey, String(resolved));
        } catch {
          /* Storage may be unavailable. */
        }
        return resolved;
      });
    },
    [storageKey, min, max],
  );

  const reset = useCallback(() => update(initial), [update, initial]);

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
