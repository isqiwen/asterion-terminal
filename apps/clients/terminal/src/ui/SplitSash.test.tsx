import { fireEvent, render, screen } from "@testing-library/react";
import { expect, test } from "vitest";
import { SplitSash, useSplitSize } from "./SplitSash";

function Harness({
  initial = 360,
  min = 240,
  max = 520,
}: {
  initial?: number;
  min?: number;
  max?: number;
}) {
  const [size, setSize, reset] = useSplitSize("test.split.pane", initial, min, max);
  return (
    <div data-testid="pane" style={{ width: size }}>
      <SplitSash
        label="调整面板宽度"
        value={size}
        min={min}
        max={max}
        invert
        onChange={setSize}
        onReset={reset}
      />
    </div>
  );
}

test("SplitSash resizes by keyboard, clamps to bounds, persists, and resets on double click", () => {
  localStorage.removeItem("test.split.pane");
  const { rerender } = render(<Harness />);
  const sash = screen.getByRole("separator", { name: "调整面板宽度" });
  expect(sash.getAttribute("aria-valuenow")).toBe("360");

  // Follows responsive default until the user manually resizes.
  rerender(<Harness initial={440} max={900} />);
  expect(sash.getAttribute("aria-valuenow")).toBe("440");

  fireEvent.keyDown(sash, { key: "ArrowLeft", shiftKey: true });
  expect(sash.getAttribute("aria-valuenow")).toBe("488");
  expect(localStorage.getItem("test.split.pane")).toBe("488");

  // Clamps stored size if container shrinks, then restores on reset.
  rerender(<Harness initial={360} max={420} />);
  expect(sash.getAttribute("aria-valuenow")).toBe("420");

  fireEvent.keyDown(sash, { key: "End" });
  expect(sash.getAttribute("aria-valuenow")).toBe("420");

  fireEvent.doubleClick(sash);
  expect(sash.getAttribute("aria-valuenow")).toBe("360");
  expect(localStorage.getItem("test.split.pane")).toBeNull();
});
