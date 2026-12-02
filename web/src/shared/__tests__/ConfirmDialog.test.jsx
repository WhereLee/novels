import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import ConfirmDialog from "../ConfirmDialog.jsx";

function setup(overrides = {}) {
  const onConfirm = vi.fn();
  const onCancel = vi.fn();
  const props = {
    open: true,
    title: "删除这个会话？",
    description: "删除后该会话与消息将不可恢复。",
    confirmLabel: "删除",
    danger: true,
    onConfirm,
    onCancel,
    ...overrides,
  };
  const utils = render(<ConfirmDialog {...props} />);
  return { ...utils, onConfirm, onCancel, props };
}

describe("ConfirmDialog", () => {
  it("渲染标题、描述与按钮文案", () => {
    setup();
    const dialog = screen.getByRole("dialog", { name: "删除这个会话？" });
    expect(dialog).toBeInTheDocument();
    expect(dialog).toHaveAttribute("aria-modal", "true");
    expect(
      screen.getByText("删除后该会话与消息将不可恢复。")
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "取消" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "删除" })).toBeInTheDocument();
  });

  it("open=false 时不渲染对话框", () => {
    setup({ open: false });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("点击确认按钮触发 onConfirm", async () => {
    const user = userEvent.setup();
    const { onConfirm, onCancel } = setup();
    await user.click(screen.getByRole("button", { name: "删除" }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(onCancel).not.toHaveBeenCalled();
  });

  it("点击取消按钮触发 onCancel", async () => {
    const user = userEvent.setup();
    const { onConfirm, onCancel } = setup();
    await user.click(screen.getByRole("button", { name: "取消" }));
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("按 Esc 触发 onCancel", async () => {
    const user = userEvent.setup();
    const { onCancel } = setup();
    await user.keyboard("{Escape}");
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("点击遮罩触发 onCancel", async () => {
    const user = userEvent.setup();
    const { container, onCancel } = setup();
    const overlay = container.querySelector(".confirm-overlay");
    expect(overlay).not.toBeNull();
    await user.click(overlay);
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("点击面板内部不会关闭对话框", async () => {
    const user = userEvent.setup();
    const { onCancel } = setup();
    await user.click(screen.getByRole("dialog", { name: "删除这个会话？" }));
    await user.click(screen.getByText("删除后该会话与消息将不可恢复。"));
    expect(onCancel).not.toHaveBeenCalled();
  });
});
