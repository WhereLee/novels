// Database bootstrap helpers for the E2E suite.
// Uses psql as the postgres superuser (credentials are the local development ones
// stated in the task); the application credentials come from the repository .env.
import { execFileSync, spawnSync } from "node:child_process";
import { PSQL_EXE, REDIS_CLI, buildPgConn, E2E_DB_NAME, redact } from "./env.mjs";

const SUPERUSER = process.env.E2E_PG_SUPERUSER || "postgres";
const SUPERPASS = process.env.E2E_PG_SUPERPASS || "root";

function psql(args) {
  const { host, port } = buildPgConn();
  try {
    return execFileSync(
      PSQL_EXE,
      ["-h", host, "-p", port, "-U", SUPERUSER, "-v", "ON_ERROR_STOP=1", ...args],
      {
        env: { ...process.env, PGPASSWORD: SUPERPASS, PGCLIENTENCODING: "UTF8" },
        encoding: "utf8",
        stdio: ["ignore", "pipe", "pipe"],
      }
    );
  } catch (error) {
    const detail = redact(
      `${error.stdout || ""}${error.stderr || ""}${error.message || ""}`
    );
    throw new Error(
      `psql ${args.join(" ")} failed (exit ${error.status ?? "?"}):\n${detail}`
    );
  }
}

/** Idempotently create novels_e2e owned by novels_app and enable the vector extension. */
export function ensureDatabase() {
  const { user } = buildPgConn();
  const exists = psql([
    "-d",
    "postgres",
    "-tAc",
    `SELECT 1 FROM pg_database WHERE datname='${E2E_DB_NAME}'`,
  ]).trim();
  if (exists !== "1") {
    const owner = user.replace(/"/g, '""');
    psql(["-d", "postgres", "-c", `CREATE DATABASE "${E2E_DB_NAME}" OWNER "${owner}"`]);
    console.log(`[e2e] created database ${E2E_DB_NAME} owned by ${owner}`);
  }
  psql(["-d", E2E_DB_NAME, "-c", "CREATE EXTENSION IF NOT EXISTS vector"]);
}

/** Flush Redis db14. MUST run before the backend starts (it owns a consumer group there). */
export function flushE2eRedis() {
  if (!REDIS_CLI) {
    console.warn("[e2e] redis-cli not found, skipping Redis db14 flush");
    return;
  }
  const res = spawnSync(REDIS_CLI, ["-n", "14", "FLUSHDB"], { encoding: "utf8" });
  if (res.status !== 0) {
    console.warn(
      `[e2e] redis flush failed: ${(res.stderr || res.stdout || "").trim()}`
    );
  }
}
