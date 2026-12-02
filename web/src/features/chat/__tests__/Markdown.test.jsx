import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import Markdown from "../Markdown.jsx";

const TABLE_MD = `| 名称 | 数量 |
| --- | --- |
| 苹果 | 3 |
| 香蕉 | 5 |`;

const CODE_MD = "```js\nconst answer = 42;\nconsole.log(answer);\n```";

describe("Markdown", () => {
  let writeText;

  beforeEach(() => {
    writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
      writable: true,
    });
  });

  it("渲染 GFM 表格", () => {
    render(<Markdown>{TABLE_MD}</Markdown>);
    const table = screen.getByRole("table");
    expect(table).toBeInTheDocument();
    expect(
      screen.getByRole("columnheader", { name: "名称" })
    ).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "数量" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "苹果" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "3" })).toBeInTheDocument();
  });

  it("渲染代码块（含高亮）并提供复制按钮", () => {
    const { container } = render(<Markdown>{CODE_MD}</Markdown>);
    const pre = container.querySelector("pre");
    expect(pre).not.toBeNull();
    expect(pre.textContent).toContain("const answer = 42;");
    expect(pre.textContent).toContain("console.log(answer);");
    expect(container.querySelector("code.hljs")).not.toBeNull();
    expect(screen.getByRole("button", { name: /复制/ })).toBeInTheDocument();
  });

  it("点击复制调用剪贴板并出现已复制", async () => {
    // userEvent.setup() 会安装它自己的 clipboard stub，因此 mock 必须在其之后覆盖。
    const user = userEvent.setup();
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
      writable: true,
    });
    render(<Markdown>{CODE_MD}</Markdown>);

    await user.click(screen.getByRole("button", { name: /复制/ }));

    expect(writeText).toHaveBeenCalledTimes(1);
    expect(writeText.mock.calls[0][0]).toContain("const answer = 42;");
    expect(writeText.mock.calls[0][0]).toContain("console.log(answer);");
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /已复制/ })).toBeInTheDocument()
    );
  });
});
