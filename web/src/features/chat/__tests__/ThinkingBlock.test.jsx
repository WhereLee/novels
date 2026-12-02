import { act } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import ThinkingBlock from "../ThinkingBlock.jsx";

const REASONING_TEXT = "先分析问题背景，再给出结论。";

describe("ThinkingBlock", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T00:00:00Z"));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("live=true 时显示正在思考且内容默认展开", () => {
    const liveStart = Date.now() - 2500;
    const { container } = render(
      <ThinkingBlock text={REASONING_TEXT} live liveStart={liveStart} />
    );

    const head = screen.getByRole("button", { name: /思考过程/ });
    expect(head).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText(/正在思考/)).toBeInTheDocument();
    expect(container.querySelector(".think-wrap")).toHaveClass("open");
    expect(screen.getByText(REASONING_TEXT)).toBeInTheDocument();

    act(() => {
      vi.advanceTimersByTime(500);
    });
    expect(screen.getByText("正在思考 · 3 秒")).toBeInTheDocument();
  });

  it("live 切换为 false 后自动折叠并显示已思考时长", () => {
    const liveStart = Date.now() - 2500;
    const { container, rerender } = render(
      <ThinkingBlock text={REASONING_TEXT} live liveStart={liveStart} />
    );
    expect(screen.getByRole("button", { name: /思考过程/ })).toHaveAttribute(
      "aria-expanded",
      "true"
    );

    rerender(
      <ThinkingBlock
        text={REASONING_TEXT}
        live={false}
        reasoningMs={4000}
        liveStart={liveStart}
      />
    );

    const head = screen.getByRole("button", { name: /思考过程/ });
    expect(head).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByText("已思考 4 秒")).toBeInTheDocument();
    expect(container.querySelector(".think-wrap")).not.toHaveClass("open");
    expect(screen.queryByText(/正在思考/)).not.toBeInTheDocument();
  });

  it("折叠后手动点击标题可再次展开", () => {
    const { container } = render(
      <ThinkingBlock text={REASONING_TEXT} reasoningMs={4000} />
    );
    const head = screen.getByRole("button", { name: /思考过程/ });
    expect(head).toHaveAttribute("aria-expanded", "false");
    expect(container.querySelector(".think-wrap")).not.toHaveClass("open");

    fireEvent.click(head);

    expect(head).toHaveAttribute("aria-expanded", "true");
    expect(container.querySelector(".think-wrap")).toHaveClass("open");
    expect(screen.getByText(REASONING_TEXT)).toBeInTheDocument();
  });
});
