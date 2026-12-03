import path from "node:path";
import { test as base, expect } from "@playwright/test";
import { E2E_ROOT } from "../lib/env.mjs";

// The whole flow shares one browser context (cookies/session) and one page, so the
// spec is strictly serial and each scenario builds on the previous one.
const test = base.extend({
  appPage: [
    async ({ browser }, use, testInfo) => {
      const context = await browser.newContext({
        baseURL: testInfo.project.use.baseURL,
        locale: "zh-CN",
      });
      const page = await context.newPage();
      await use(page);
      if (testInfo.status !== testInfo.expectedStatus) {
        const name = testInfo.title.replace(/[^\w\u4e00-\u9fa5]+/g, "_");
        await page
          .screenshot({
            path: path.join(E2E_ROOT, "test-results", `failure-${name}.png`),
            fullPage: true,
          })
          .catch(() => {});
      }
      await context.close();
    },
    { scope: "worker" },
  ],
});

test.describe.configure({ mode: "serial" });

const PASSWORD = "E2ePassw0rd!2026";
const RUN_ID = `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
const USERNAME = `e2e_${RUN_ID}`.slice(0, 32);

const FILLER =
  "这是一段用于测试上下文自动压缩的长文素材，包含背景、约束条件、执行步骤与风险说明。";

function longContent(tag) {
  return `长文${tag}：` + FILLER.repeat(15);
}

const LONG_1 = longContent("甲");
const LONG_2 = longContent("乙");
const SHORT = "短消息：请用一句话确认当前状态。";
const LONG_MARKER = /【长文回复结束标记】/;
const SHORT_MARKER = /【短回复结束标记】/;
const AUTO_BOUNDARY = /已压缩为摘要/;
const AUTO_KIND = "（自动）";
const COMPRESS_STATUS = /正在自动压缩|自动压缩 · 第|自动压缩完成/;

function titleOf(content) {
  const collapsed = content.trim().split(/\s+/).join(" ");
  return collapsed.slice(0, 20) + (collapsed.length > 20 ? "…" : "");
}

const TITLE = titleOf(LONG_1);

async function fillAndSend(page, text) {
  await page.getByPlaceholder("写下第一句…").fill(text);
  await page.getByTitle("发送（Enter）").click();
}

/**
 * Send one message and wait until the request cycle settles (busy -> idle).
 * Returns true when the app surfaced a request error.
 */
async function sendAndSettle(page, text) {
  await fillAndSend(page, text);
  await expect(page.getByTitle("停止生成")).toBeVisible({ timeout: 20_000 });
  await expect(page.getByTitle("停止生成")).toBeHidden({ timeout: 90_000 });
  return page.locator(".composer-error").isVisible().catch(() => false);
}

test("1) 注册唯一用户后进入空状态", async ({ appPage: page }) => {
  await page.goto("/");
  await expect(page.getByRole("tab", { name: "登录" })).toBeVisible();
  await page.getByRole("tab", { name: "注册" }).click();

  await page.getByLabel("用户名").fill(USERNAME);
  await page.getByLabel("密码").fill(PASSWORD);
  await page.getByRole("button", { name: "注册并登录" }).click();

  await expect(page.getByRole("button", { name: "退出" })).toBeVisible();
  await expect(
    page.getByRole("navigation", { name: "会话列表" })
  ).toBeVisible();
  await expect(page.getByText("还没有会话")).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "从一个句子开始。" })
  ).toBeVisible();
  await expect(page.getByPlaceholder("写下第一句…")).toBeVisible();
});

test("2) 长文消息流式完成，思考块折叠并出现 token 统计", async ({
  appPage: page,
}) => {
  await fillAndSend(page, LONG_1);

  // stub 回复末尾的固定标记代表流式输出完成
  await expect(page.getByText(LONG_MARKER).first()).toBeVisible({
    timeout: 60_000,
  });

  const collapsedHead = page.locator('button.think-head[aria-expanded="false"]');
  await expect(collapsedHead).toHaveCount(1);
  await expect(collapsedHead).toContainText(/已思考 \d+ (秒|分钟)/);

  await expect(page.getByText(/↑ 1,500 · ↓ 500 tokens/)).toBeVisible();
  await expect(page.getByText(/↑ 1,500 上下文 · ↓ 500 输出/)).toBeVisible();
  await expect(page.getByTitle(TITLE).first()).toBeVisible();
});

test("3) 第二条长文触发自动压缩，边界与摘要弹窗可用", async ({
  appPage: page,
}) => {
  // 第二次发送会先触发自动压缩（stub 摘要延迟 1.5s，状态可观测）
  await fillAndSend(page, LONG_2);
  await expect(page.getByText(COMPRESS_STATUS).first()).toBeVisible({
    timeout: 30_000,
  });
  await expect(page.getByTitle("停止生成")).toBeHidden({ timeout: 90_000 });
  await expect(page.locator(".composer-error")).toHaveCount(0);

  const boundary = page.getByRole("button", { name: AUTO_BOUNDARY });
  await expect(boundary).toBeVisible({ timeout: 60_000 });
  await expect(boundary).toContainText(/以上 \d+ 条已压缩为摘要/);

  // 打开摘要弹窗，内容来自 stub 的结构化 Markdown 摘要
  await boundary.click();
  await expect(page.getByText("压缩摘要", { exact: true })).toBeVisible();
  await expect(page.getByText(/对话摘要/)).toBeVisible();
  await expect(page.getByText(/测试摘要要点/)).toBeVisible();
  await page.getByRole("button", { name: "关闭" }).click();
  await expect(page.getByText("压缩摘要", { exact: true })).toBeHidden();

  // 短消息：自动压缩后继续对话不应报错
  const shortFailed = await sendAndSettle(page, SHORT);
  expect(shortFailed, "自动压缩后发送不应报错").toBe(false);
  await expect(page.getByText(SHORT_MARKER).first()).toBeVisible({
    timeout: 60_000,
  });
  await expect(page.getByText(SHORT, { exact: true }).first()).toBeVisible();
  await expect(page.getByRole("button", { name: AUTO_BOUNDARY })).toBeVisible();
});

test("4) 刷新后历史消息与压缩边界持久", async ({ appPage: page }) => {
  await page.reload();
  await expect(
    page.getByRole("navigation", { name: "会话列表" })
  ).toBeVisible();

  await page.getByTitle(TITLE).first().click();

  await expect(page.getByText(LONG_MARKER).first()).toBeVisible();
  await expect(page.getByText(SHORT, { exact: true })).toBeVisible();
  await expect(
    page.getByRole("button", { name: AUTO_BOUNDARY })
  ).toBeVisible();
  await expect(page.getByText(/↑ [\d,]+ · ↓ [\d,]+ tokens/)).toBeVisible();
});

test("5) 会话打开时被外部删除，UI 无需刷新即移除并提示", async ({
  appPage: page,
}) => {
  const conversations = await page.evaluate(async () => {
    const res = await fetch("/api/conversations");
    return (await res.json()).conversations;
  });
  expect(conversations.length).toBeGreaterThan(0);
  const target =
    conversations.find((c) => c.title === TITLE) || conversations[0];

  const resp = await page.request.delete(`/api/conversations/${target.id}`);
  expect(resp.ok()).toBeTruthy();

  await expect(
    page.getByText("该会话已不存在，可能已在别处删除")
  ).toBeVisible({ timeout: 30_000 });
  await expect(page.getByText("还没有会话")).toBeVisible();
  await expect(page.getByTitle(TITLE)).toHaveCount(0);
});

test("6) 退出登录后重新登录成功", async ({ appPage: page }) => {
  await page.getByRole("button", { name: "退出" }).click();
  await expect(page.getByRole("tab", { name: "登录" })).toBeVisible();

  await page.getByLabel("用户名").fill(USERNAME);
  await page.getByLabel("密码").fill(PASSWORD);
  await page.getByRole("button", { name: "登录" }).click();

  await expect(page.getByRole("button", { name: "退出" })).toBeVisible();
  await expect(page.getByText("还没有会话")).toBeVisible();
});

test("7) 自动压缩请求成功、无重复消息、边界标注（自动）", async ({
  appPage: page,
}) => {
  await sendAndSettle(page, LONG_1);
  await expect(page.getByText(/已思考 \d+ 秒/).first()).toBeVisible();

  const duplicateBubbles = await page
    .locator(".user-bubble", { hasText: LONG_1 })
    .count();
  expect(duplicateBubbles, "用户消息不应重复渲染").toBe(1);

  const failed = await sendAndSettle(page, LONG_2);
  expect(failed, "自动压缩时 POST /api/chat 不应报错").toBe(false);

  const boundary = page.getByRole("button", { name: AUTO_BOUNDARY });
  await expect(boundary).toBeVisible({ timeout: 30_000 });
  await expect(boundary).toContainText(AUTO_KIND);
});

test("8) 双标签页：生成指示、跨标签预览与完成同步", async ({
  appPage: page,
}) => {
  await page.goto("/");
  const openText = "跨标签同步开场：" + FILLER.slice(0, 12);
  await fillAndSend(page, openText);
  await expect(page.getByText(SHORT_MARKER).first()).toBeVisible({
    timeout: 60_000,
  });

  const second = await page.context().newPage();
  await second.goto("/");
  await second.locator(".conv-item").first().click();
  await expect(
    second.getByRole("heading", { name: titleOf(openText) })
  ).toBeVisible();

  const slow = "长文慢速：" + FILLER.repeat(15);
  await fillAndSend(page, slow);

  await expect(second.getByText("另一个窗口正在生成…")).toBeVisible({
    timeout: 20_000,
  });
  await expect(second.getByText(/关于你提交的长文/).first()).toBeVisible({
    timeout: 30_000,
  });

  await expect(page.getByTitle("停止生成")).toBeHidden({ timeout: 60_000 });
  await expect(second.getByText(LONG_MARKER).first()).toBeVisible({
    timeout: 30_000,
  });
  await expect(second.getByText("另一个窗口正在生成…")).toBeHidden();
  await second.close();
});
