import { useEffect, useId, useLayoutEffect, useRef, useState, type ComponentProps } from "react";
import { translate } from "../i18n";
import { Icon } from "./Icon";

const pad = (n: number) => String(n).padStart(2, "0");

function parseIsoDay(value: string): { year: number; month: number; day: number } | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value.trim());
  if (!m) return null;
  const year = Number(m[1]);
  const month = Number(m[2]);
  const day = Number(m[3]);
  if (month < 1 || month > 12 || day < 1 || day > 31) return null;
  const dt = new Date(Date.UTC(year, month - 1, day));
  if (dt.getUTCFullYear() !== year || dt.getUTCMonth() !== month - 1 || dt.getUTCDate() !== day)
    return null;
  return { year, month, day };
}

function todayIso(): string {
  const now = new Date();
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
}

// A date written YYYY-MM-DD in every interface language, paired with a
// dark-themed top-layer calendar popover and only a single labelable <input>.
export function DateInput({
  value,
  onChange,
  ref: externalRef,
  ...field
}: Omit<ComponentProps<"input">, "type" | "value" | "onChange"> & {
  value: string;
  onChange: (value: string) => void;
}) {
  const rootRef = useRef<HTMLSpanElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const popoverRef = useRef<HTMLDivElement>(null);
  const popoverId = useId();
  const [open, setOpen] = useState(false);
  const [coords, setCoords] = useState<{ top: number; left: number }>({ top: 0, left: 0 });
  const parsed = parseIsoDay(value);
  const initialRef = parsed ?? parseIsoDay(todayIso())!;
  const [cursor, setCursor] = useState<{ year: number; month: number }>({
    year: initialRef.year,
    month: initialRef.month,
  });

  const place = () => {
    const el = rootRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const popWidth = 236;
    const popHeight = 264;
    const left = Math.max(8, Math.min(rect.left, window.innerWidth - popWidth - 8));
    const top =
      rect.bottom + popHeight + 8 > window.innerHeight && rect.top > popHeight + 8
        ? rect.top - popHeight - 4
        : rect.bottom + 4;
    setCoords({ top, left });
  };

  const toggle = () => {
    if (field.disabled) return;
    if (open) {
      popoverRef.current?.hidePopover?.();
      setOpen(false);
    } else {
      const target = parseIsoDay(value) ?? parseIsoDay(todayIso())!;
      setCursor({ year: target.year, month: target.month });
      place();
      setOpen(true);
    }
  };

  useLayoutEffect(() => {
    if (!open) return;
    place();
    const pop = popoverRef.current;
    if (pop?.showPopover) {
      try {
        pop.showPopover();
      } catch {
        /* Already open in top layer. */
      }
    }
    const onResize = () => place();
    window.addEventListener("resize", onResize);
    window.addEventListener("scroll", onResize, true);
    return () => {
      window.removeEventListener("resize", onResize);
      window.removeEventListener("scroll", onResize, true);
    };
  }, [open]);

  useEffect(() => {
    const pop = popoverRef.current;
    if (!pop) return;
    const onToggle = (event: Event) => {
      const next = (event as ToggleEvent).newState === "open";
      setOpen(next);
    };
    pop.addEventListener("toggle", onToggle);
    return () => pop.removeEventListener("toggle", onToggle);
  }, []);

  const shiftMonth = (delta: number) => {
    setCursor(prev => {
      const d = new Date(Date.UTC(prev.year, prev.month - 1 + delta, 1));
      return { year: d.getUTCFullYear(), month: d.getUTCMonth() + 1 };
    });
  };

  const chooseDay = (iso: string) => {
    onChange(iso);
    popoverRef.current?.hidePopover?.();
    setOpen(false);
    inputRef.current?.focus();
  };

  const firstDow = (new Date(Date.UTC(cursor.year, cursor.month - 1, 1)).getUTCDay() + 6) % 7;
  const daysInMonth = new Date(Date.UTC(cursor.year, cursor.month, 0)).getUTCDate();
  const today = todayIso();
  const weekdays = [
    translate("host", "一"),
    translate("host", "二"),
    translate("host", "三"),
    translate("host", "四"),
    translate("host", "五"),
    translate("host", "六"),
    translate("host", "日"),
  ];

  return (
    <span ref={rootRef} className="date-input">
      <input
        {...field}
        ref={node => {
          inputRef.current = node;
          if (typeof externalRef === "function") externalRef(node);
          else if (externalRef) externalRef.current = node;
        }}
        value={value}
        placeholder={field.placeholder ?? "YYYY-MM-DD"}
        inputMode="numeric"
        spellCheck={false}
        autoCorrect="off"
        autoCapitalize="none"
        onChange={event => onChange(event.target.value)}
      />
      <span
        role="button"
        tabIndex={field.disabled ? undefined : 0}
        className="date-input-trigger"
        aria-label={translate("host", "选择日期")}
        aria-expanded={open}
        aria-controls={popoverId}
        aria-disabled={field.disabled || undefined}
        onClick={event => {
          event.preventDefault();
          event.stopPropagation();
          toggle();
        }}
        onKeyDown={event => {
          if (field.disabled) return;
          if (event.key === "Enter") {
            event.preventDefault();
            toggle();
          } else if (event.key === " ") {
            event.preventDefault();
          }
        }}
        onKeyUp={event => {
          if (!field.disabled && event.key === " ") {
            event.preventDefault();
            toggle();
          }
        }}
      >
        <Icon name="calendar" size={14} />
      </span>
      <div
        ref={popoverRef}
        id={popoverId}
        popover="auto"
        className={open ? "date-picker-popover date-picker-open" : "date-picker-popover"}
        style={{ top: coords.top, left: coords.left, ...(open ? { display: "block" } : undefined) }}
        onClick={event => event.stopPropagation()}
      >
        {open && (
          <>
            <div className="date-picker-head">
              <button
                type="button"
                aria-label={translate("host", "上个月")}
                onClick={() => shiftMonth(-1)}
              >
                ‹
              </button>
              <strong>{`${cursor.year}-${pad(cursor.month)}`}</strong>
              <button
                type="button"
                aria-label={translate("host", "下个月")}
                onClick={() => shiftMonth(1)}
              >
                ›
              </button>
              <button type="button" className="date-picker-today" onClick={() => chooseDay(today)}>
                {translate("host", "今天")}
              </button>
            </div>
            <div className="date-picker-weekdays" aria-hidden="true">
              {weekdays.map((w, idx) => (
                <span key={idx}>{w}</span>
              ))}
            </div>
            <div
              className="date-picker-grid"
              role="grid"
              aria-label={`${cursor.year}-${pad(cursor.month)}`}
            >
              {Array.from({ length: firstDow }, (_, idx) => (
                <span key={`pad-${idx}`} />
              ))}
              {Array.from({ length: daysInMonth }, (_, idx) => {
                const d = idx + 1;
                const iso = `${cursor.year}-${pad(cursor.month)}-${pad(d)}`;
                const isSelected = value.trim() === iso;
                const isToday = today === iso;
                return (
                  <button
                    key={iso}
                    type="button"
                    data-selected={isSelected || undefined}
                    data-today={isToday || undefined}
                    aria-pressed={isSelected}
                    onClick={() => chooseDay(iso)}
                  >
                    {d}
                  </button>
                );
              })}
            </div>
          </>
        )}
      </div>
    </span>
  );
}
