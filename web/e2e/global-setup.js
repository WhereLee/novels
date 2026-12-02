// Playwright global setup: idempotent database creation + schema migrations
// against the dedicated E2E database (novels_e2e), never the production one.
import { spawnSync } from "node:child_process";
import { ensureDatabase } from "./lib/db.mjs";
import {
  PYTHON_EXE,
  REPO_ROOT,
  E2E_REDIS_URL,
  buildDatabaseUrl,
  redact,
} from "./lib/env.mjs";

export default async function globalSetup() {
  ensureDatabase();

  const env = {
    ...process.env,
    DATABASE_URL: buildDatabaseUrl(),
    REDIS_URL: E2E_REDIS_URL,
    PYTHONUTF8: "1",
    PYTHONIOENCODING: "utf-8",
  };
  const result = spawnSync(PYTHON_EXE, ["-m", "alembic", "upgrade", "head"], {
    cwd: REPO_ROOT,
    env,
    encoding: "utf8",
  });
  if (result.status !== 0) {
    throw new Error(
      `alembic upgrade head failed (exit ${result.status}):\n` +
        redact(`${result.stdout || ""}${result.stderr || ""}`)
    );
  }
  console.log("[e2e] alembic upgrade head done on novels_e2e");
}
