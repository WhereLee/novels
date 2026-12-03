// Shared helpers for the E2E harness: paths, .env parsing and connection URLs.
// The password is read from the repository .env and must never be printed.
import fs from "node:fs";
import path from "node:path";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";

export const E2E_DIR = path.dirname(fileURLToPath(import.meta.url)); // web/e2e/lib
export const E2E_ROOT = path.resolve(E2E_DIR, ".."); // web/e2e
export const WEB_DIR = path.resolve(E2E_ROOT, ".."); // web
export const REPO_ROOT = path.resolve(WEB_DIR, ".."); // repository root

export const E2E_DB_NAME = "novels_e2e";
export const E2E_REDIS_URL =
  process.env.E2E_REDIS_URL || "redis://127.0.0.1:6379/14";
export const BACKEND_PORT = 8001;
export const STUB_PORT = 9100;

export function readDotEnv(file = path.join(REPO_ROOT, ".env")) {
  const out = {};
  if (!fs.existsSync(file)) return out;
  for (const line of fs.readFileSync(file, "utf8").split(/\r?\n/)) {
    const m = line.match(/^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$/);
    if (!m) continue;
    let value = m[2].trim();
    if (
      (value.startsWith('"') && value.endsWith('"')) ||
      (value.startsWith("'") && value.endsWith("'"))
    ) {
      value = value.slice(1, -1);
    }
    out[m[1]] = value;
  }
  return out;
}

/** Build postgresql+asyncpg://<user>:<pw>@host:port/<db> reusing credentials from .env. */
export function buildDatabaseUrl(dbName = E2E_DB_NAME) {
  const override = (process.env.E2E_DATABASE_URL || "").trim();
  if (override) return override;
  const dotenv = readDotEnv();
  const raw = (dotenv.DATABASE_URL || "").trim();
  if (!raw) {
    throw new Error("DATABASE_URL is missing in repository .env");
  }
  const normalized = raw.replace(/^postgresql\+asyncpg:/, "postgresql:");
  const url = new URL(normalized);
  const user = url.username;
  const password = url.password; // still URL-encoded
  const host = url.hostname || "127.0.0.1";
  const port = url.port || "5432";
  if (!user || !password) {
    throw new Error("DATABASE_URL in .env must contain user and password");
  }
  return `postgresql+asyncpg://${user}:${password}@${host}:${port}/${dbName}`;
}

/** Plain libpq view of the same server, used for the psql bootstrap commands. */
export function buildPgConn(dbName = E2E_DB_NAME) {
  const url = new URL(buildDatabaseUrl(dbName).replace(/^postgresql\+asyncpg:/, "postgresql:"));
  return {
    host: url.hostname,
    port: url.port || "5432",
    user: url.username,
    database: dbName,
  };
}

function binaryAvailable(candidate) {
  if (!candidate) return false;
  if (candidate.includes("/") || candidate.includes("\\")) {
    return fs.existsSync(candidate);
  }
  try {
    execFileSync(candidate, ["--version"], { stdio: "ignore" });
    return true;
  } catch {
    return false;
  }
}

export function firstExistingPath(candidates, fallback) {
  for (const candidate of candidates) {
    if (binaryAvailable(candidate)) return candidate;
  }
  return fallback;
}

export const PYTHON_EXE = firstExistingPath(
  [
    process.env.E2E_PYTHON,
    path.join(REPO_ROOT, ".venv", "Scripts", "python.exe"),
    path.join(REPO_ROOT, ".venv", "bin", "python"),
  ],
  "python"
);

export const PSQL_EXE = firstExistingPath(
  [process.env.E2E_PSQL, "D:/PostgreSQL/bin/psql.exe", "C:/Program Files/PostgreSQL/bin/psql.exe"],
  "psql"
);

export const REDIS_CLI = firstExistingPath(
  [
    process.env.E2E_REDIS_CLI,
    "F:/Redis/redis-cli.exe",
    "C:/Program Files/Redis/redis-cli.exe",
    "redis-cli",
  ],
  ""
);

/** Remove the DATABASE_URL password from any text before it reaches logs. */
export function redact(text) {
  const secret = new URL(buildDatabaseUrl().replace(/^postgresql\+asyncpg:/, "postgresql:")).password;
  if (!secret) return text;
  const decoded = decodeURIComponent(secret);
  return String(text).split(secret).join("***").split(decoded).join("***");
}
