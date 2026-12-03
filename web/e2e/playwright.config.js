import path from "node:path";
import { defineConfig } from "@playwright/test";
import {
  E2E_ROOT,
  REPO_ROOT,
  WEB_DIR,
  PYTHON_EXE,
  BACKEND_PORT,
  STUB_PORT,
  E2E_REDIS_URL,
  buildDatabaseUrl,
} from "./lib/env.mjs";

const BACKEND_URL = `http://127.0.0.1:${BACKEND_PORT}`;
const STUB_URL = `http://127.0.0.1:${STUB_PORT}`;
const DATABASE_URL = buildDatabaseUrl(); // never log this value
const IS_CI = !!process.env.CI;

const PY_ENV = {
  PYTHONUTF8: "1",
  PYTHONIOENCODING: "utf-8",
  PYTHONUNBUFFERED: "1",
};

export default defineConfig({
  testDir: "./tests",
  outputDir: path.join(E2E_ROOT, "test-results"),
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 120_000,
  expect: { timeout: 20_000 },
  globalSetup: "./global-setup.js",
  reporter: [
    ["list"],
    ["html", { outputFolder: path.join(E2E_ROOT, "report"), open: "never" }],
  ],
  use: {
    baseURL: BACKEND_URL,
    headless: true,
    locale: "zh-CN",
    trace: "retain-on-failure",
  },
  projects: [
    {
      name: "chromium",
      testMatch: /chat-flow\.spec\.js/,
      use: { channel: IS_CI ? undefined : "msedge" },
    },
    {
      name: "firefox",
      testMatch: /chat-flow\.spec\.js/,
      use: { browserName: "firefox" },
    },
    {
      name: "webkit",
      testMatch: /chat-flow\.spec\.js/,
      use: { browserName: "webkit" },
    },
    {
      name: "mobile-chromium",
      testMatch: /mobile\.spec\.js/,
      use: {
        channel: IS_CI ? undefined : "msedge",
        viewport: { width: 390, height: 844 },
        isMobile: true,
        hasTouch: true,
      },
    },
    {
      name: "visual-chromium",
      testMatch: /visual\.spec\.js/,
      use: { channel: IS_CI ? undefined : "msedge" },
    },
  ],
  webServer: [
    {
      // Local OpenAI-compatible stub. The real MiMo upstream is never contacted.
      command: `"${PYTHON_EXE}" "${path.join(WEB_DIR, "e2e", "stub_mimo.py")}"`,
      cwd: REPO_ROOT,
      port: STUB_PORT,
      reuseExistingServer: !IS_CI,
      timeout: 120_000,
      env: { ...PY_ENV },
      stdout: "pipe",
      stderr: "pipe",
    },
    {
      // ensure-db runs before uvicorn: Playwright starts webServer plugins before
      // globalSetup, so the database must exist before the app startup probe.
      command:
        `"${process.execPath}" "${path.join(E2E_ROOT, "ensure-db.mjs")}"` +
        ` && "${PYTHON_EXE}" -m uvicorn app.main:app --host 127.0.0.1 --port ${BACKEND_PORT}`,
      cwd: REPO_ROOT,
      url: `${BACKEND_URL}/api/health`,
      reuseExistingServer: !IS_CI,
      timeout: 180_000,
      env: {
        ...PY_ENV,
        DATABASE_URL,
        REDIS_URL: E2E_REDIS_URL,
        MIMO_BASE_URL: `${STUB_URL}/v1`,
        MIMO_API_KEY: "test-key",
        MIMO_MODEL_DEFAULT: "mimo-v2.6-pro",
        MIMO_MODEL_ALT: "mimo-v2.6-flash",
        COMPRESS_MODEL: "mimo-test",
        APP_ORIGIN: BACKEND_URL,
        CONTEXT_BUDGET_TOKENS: "2000",
        KEEP_RECENT_TOKENS: "1000",
      },
      stdout: "pipe",
      stderr: "pipe",
    },
  ],
});
