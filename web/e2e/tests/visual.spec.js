import { test, expect } from "@playwright/test";

test.use({ viewport: { width: 1280, height: 800 } });

const RUN = Date.now().toString(36);
const USERNAME = `v_${RUN}`.slice(0, 32);
const PASSWORD = "E2ePassw0rd!2026";
const FILLER = "视觉回归素材：包含背景、约束条件与风险说明。";
const LONG_1 = "长文视觉甲：" + FILLER.repeat(15);
const LONG_2 = "长文视觉乙：" + FILLER.repeat(15);
const LONG_MARKER = "【长文回复结束标记】";
const BOUNDARY = /已压缩为摘要/;

async function registerUser(page) {
  await page.goto("/");
  await page.getByRole("tab", { name: "注册" }).click();
  await page.getByLabel("用户名").fill(USERNAME);
  await page.getByLabel("密码").fill(PASSWORD);
  await page.getByRole("button", { name: "注册并登录" }).click();
  await expect(
    page.getByRole("heading", { name: "从一个句子开始。" })
  ).toBeVisible();
}

const DYNAMIC_MASKS = (page) => [
  page.locator(".foot-user"),
  page.locator(".msg-tokens"),
  page.locator(".think-meta"),
  page.locator(".caret"),
];

test("visual: 登录页", async ({ page }) => {
  await page.goto("/");
  await expect(page.getByRole("tab", { name: "注册" })).toBeVisible();
  await expect(page).toHaveScreenshot("login.png", {
    animations: "disabled",
    maxDiffPixelRatio: 0.01,
  });
});

test("visual: 空状态、聊天、压缩边界与用量弹层", async ({ page }) => {
  await registerUser(page);
  await expect(page).toHaveScreenshot("empty-state.png", {
    animations: "disabled",
    maxDiffPixelRatio: 0.01,
    mask: [page.locator(".foot-user")],
  });

  await page.getByPlaceholder("写下第一句…").fill(LONG_1);
  await page.getByTitle("发送（Enter）").click();
  await expect(page.getByText(LONG_MARKER).first()).toBeVisible({
    timeout: 60_000,
  });
  await expect(page.getByTitle("停止生成")).toBeHidden({ timeout: 60_000 });
  await page
    .locator(".thread")
    .evaluate((el) => {
      el.scrollTop = el.scrollHeight;
    });
  await expect(page).toHaveScreenshot("chat.png", {
    animations: "disabled",
    maxDiffPixelRatio: 0.01,
    mask: DYNAMIC_MASKS(page),
  });

  await page.locator(".ctx-chip").click();
  await expect(page.locator(".ctx-pop")).toBeVisible();
  await expect(page).toHaveScreenshot("ctx-popover.png", {
    animations: "disabled",
    maxDiffPixelRatio: 0.01,
    mask: [page.locator(".foot-user")],
  });
  await page.keyboard.press("Escape");

  await page.getByPlaceholder("写下第一句…").fill(LONG_2);
  await page.getByTitle("发送（Enter）").click();
  await expect(page.getByRole("button", { name: BOUNDARY })).toBeVisible({
    timeout: 60_000,
  });
  await expect(page.getByTitle("停止生成")).toBeHidden({ timeout: 60_000 });
  await expect(page.locator(".compress-status")).toHaveCount(0, {
    timeout: 15_000,
  });
  await page
    .locator(".thread")
    .evaluate((el) => {
      el.scrollTop = el.scrollHeight;
    });
  await expect(page).toHaveScreenshot("compressed.png", {
    animations: "disabled",
    maxDiffPixelRatio: 0.01,
    mask: DYNAMIC_MASKS(page),
  });
});
