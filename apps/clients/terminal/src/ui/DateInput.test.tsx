import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { expect, test } from "vitest";
import { DateInput } from "./DateInput";

function Harness({ initial = "2026-03-15" }: { initial?: string }) {
  const [value, setValue] = useState(initial);
  return (
    <label>
      起始日期
      <DateInput value={value} onChange={setValue} />
    </label>
  );
}

test("DateInput keeps a single labelable input and selects dates from its calendar popover", () => {
  render(<Harness />);
  const input = screen.getByLabelText("起始日期") as HTMLInputElement;
  expect(input.value).toBe("2026-03-15");

  fireEvent.click(screen.getByRole("button", { name: "选择日期" }));
  expect(screen.getByRole("grid", { name: "2026-03" })).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "下个月" }));
  expect(screen.getByRole("grid", { name: "2026-04" })).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "20" }));
  expect(input.value).toBe("2026-04-20");
  expect(screen.queryByRole("grid")).toBeNull();
});
