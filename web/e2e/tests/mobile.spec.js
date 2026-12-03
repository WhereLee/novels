import { test, expect } from "@playwright/test";

test("移动端：注册后抽屉列表与输入区可用", async ({ page }) => {
  const username = `m_${Date.now().toString(36)}`.slice(0, 32);
  await page.goto("/");
  await page.getByRole("tab", { name: "注册" }).click();
  await page.getByLabel("用户名").fill(username);
  await page.getByLabel("密码").fill("E2ePassw0rd!2026");
  await page.getByRole("button", { name: "注册并登录" }).click();

  await expect(
    page.getByRole("heading", { name: "从一个句子开始。" })
  ).toBeVisible();
  const sidebar = page.locator(".sidebar");
  await expect(sidebar).not.toHaveClass(/open/);

  await page.getByRole("button", { name: "会话列表" }).click();
  await expect(sidebar).toHaveClass(/open/);
  await expect(page.getByRole("button", { name: "新建会话" })).toBeVisible();

  await page.locator(".backdrop").click({ position: { x: 360, y: 12 } });
  await expect(sidebar).not.toHaveClass(/open/);
  await expect(page.locator(".backdrop")).toHaveCount(0);
  await expect(page.getByPlaceholder("写下第一句…")).toBeVisible();
});
