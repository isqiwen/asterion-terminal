import { fireEvent, render, screen } from "@testing-library/react";
import { expect, test } from "vitest";
import { SplitSash, useSplitSize } from "./SplitSash";

function Harness() {
  const [size, setSize, reset] = useSplitSize("test.split.pane", 360, 240, 520);
  return (
    <div data-testid="pane" style={{ width: size }}>
      <SplitSash
        label="调整面板宽度"
        value={size}
        min={240}
        max={520}
        invert
        onChange={setSize}
        onReset={reset}
      />
    </div>
  );
}

test("SplitSash resizes by keyboard, clamps to bounds, persists, and resets on double click", () => {
  localStorage.removeItem("test.split.pane");
  render(<Harness />);
  const sash = screen.getByRole("separator", { name: "调整面板宽度" });
  expect(sash.getAttribute("aria-valuenow")).toBe("360");

  fireEvent.keyDown(sash, { key: "ArrowLeft", shiftKey: true });
  expect(sash.getAttribute("aria-valuenow")).toBe("408");
  expect(localStorage.getItem("test.split.pane")).toBe("408");

  fireEvent.keyDown(sash, { key: "End" });
  expect(sash.getAttribute("aria-valuenow")).toBe("520");

  fireEvent.doubleClick(sash);
  expect(sash.getAttribute("aria-valuenow")).toBe("360");
});
