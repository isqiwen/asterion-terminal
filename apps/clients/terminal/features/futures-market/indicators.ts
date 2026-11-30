import type { Candle } from "@asterion/terminal/charts/PriceChart";

// Presentation indicators only. Task and execution do not consume these values.
export const averagePeriods = [5, 10, 20, 30, 60] as const;
export const historyLookback = Math.max(...averagePeriods) - 1;
export function movingAverage(
  bars: readonly Pick<Candle, "close">[],
  period: number,
): (number | null)[] {
  if (!Number.isInteger(period) || period <= 0) throw new Error("Invalid moving-average period");
  const closes = bars.map(bar => Number(bar.close));
  const result = new Array<number | null>(closes.length);
  for (let index = 0; index < closes.length; index++) {
    if (index + 1 < period) {
      result[index] = null;
      continue;
    }
    // Direct bounded windows avoid cumulative drift across shifted windows.
    let sum = 0;
    let valid = true;
    for (let j = index + 1 - period; j <= index; j++) {
      const value = closes[j]!;
      if (!Number.isFinite(value)) {
        valid = false;
        break;
      }
      sum += value;
    }
    result[index] = valid ? sum / period : null;
  }
  return result;
}
