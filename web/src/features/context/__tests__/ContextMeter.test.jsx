import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import ContextMeter from "../ContextMeter.jsx";

const baseProps = {
  used: 1234,
  budget: 6500,
  trigger: 5200,
  autoCompress: true,
  compressDisabled: false,
  onToggleAuto: vi.fn(),
  onCompress: vi.fn(),
};

function setup(overrides = {}) {
  const onToggleAuto = vi.fn();
  const onCompress = vi.fn();
  const props = { ...baseProps, onToggleAuto, onCompress, ...overrides };
  return { ...render(<ContextMeter {...props} />), onToggleAuto, onCompress };
}

describe("ContextMeter 三档渲染", () => {
  it.each([
    [10, "low"],
    [70, "mid"],
    [90, "high"],
  ])("pct=%i 时显示百分比并使用 %s 档位样式", (pct, tone) => {
    setup({ pct });
    const chip = screen.getByRole("button", { name: `${pct}%` });
    expect(chip).toBeInTheDocument();
    expect(chip).toHaveClass("ctx-chip", tone);
    expect(chip).toHaveAttribute("aria-expanded", "false");
  });

  it("点击后打开弹层并显示 tokens、阈值与操作按钮", async () => {
    const user = userEvent.setup();
    setup({ pct: 20 });
    const chip = screen.getByRole("button", { name: "20%" });
    await user.click(chip);

    expect(chip).toHaveAttribute("aria-expanded", "true");
    const pop = screen.getByRole("dialog", { name: "上下文用量" });
    expect(pop).toBeInTheDocument();
    expect(
      screen.getByText("≈ 1,234 / 6,500 tokens")
    ).toBeInTheDocument();
    expect(screen.getByText("触发阈值 5,200（80%）")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "立即压缩" })).toBeEnabled();
  });

  it("弹层内的自动压缩开关点击触发 onToggleAuto", async () => {
    const user = userEvent.setup();
    const { onToggleAuto } = setup({ pct: 20, autoCompress: true });
    await user.click(screen.getByRole("button", { name: "20%" }));
    const toggle = screen.getByTitle("已开启");
    expect(toggle).toHaveAttribute("aria-pressed", "true");
    await user.click(toggle);
    expect(onToggleAuto).toHaveBeenCalledTimes(1);
  });

  it("autoCompress=false 时开关为关闭态", async () => {
    const user = userEvent.setup();
    setup({ pct: 20, autoCompress: false });
    await user.click(screen.getByRole("button", { name: "20%" }));
    const toggle = screen.getByTitle("已关闭");
    expect(toggle).toHaveAttribute("aria-pressed", "false");
  });

  it("compressDisabled=true 时立即压缩按钮禁用", async () => {
    const user = userEvent.setup();
    setup({ pct: 20, compressDisabled: true });
    await user.click(screen.getByRole("button", { name: "20%" }));
    expect(screen.getByRole("button", { name: "立即压缩" })).toBeDisabled();
  });

  it("点击立即压缩会关闭弹层并调用 onCompress", async () => {
    const user = userEvent.setup();
    const { onCompress } = setup({ pct: 20 });
    await user.click(screen.getByRole("button", { name: "20%" }));
    await user.click(screen.getByRole("button", { name: "立即压缩" }));
    expect(onCompress).toHaveBeenCalledTimes(1);
    expect(
      screen.queryByRole("dialog", { name: "上下文用量" })
    ).not.toBeInTheDocument();
  });
});
