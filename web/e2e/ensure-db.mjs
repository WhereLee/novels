// Runs as part of the backend webServer command, i.e. strictly BEFORE uvicorn.
// Playwright starts webServer plugins before globalSetup, so the database has to
// exist before the backend can pass its `SELECT 1` startup probe. Flushing Redis
// db14 also has to happen here: after startup the backend owns a consumer group
// in that database and a later FLUSHDB would destroy it.
import { ensureDatabase, flushE2eRedis } from "./lib/db.mjs";

ensureDatabase();
flushE2eRedis();
console.log("[e2e] database and redis are ready");
