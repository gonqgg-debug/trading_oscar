/**
 * PM2 process file for Oscar (bare metal).
 * Usage: pm2 start ecosystem.config.js
 *
 * Loads repo `.env` into each app (same effective env as run_scanner.sh’s `source .env`).
 *
 * oscar-scanner: market_scanner.py runs an internal while-loop (SCAN_INTERVAL_SEC, default 300s).
 * Do NOT use cron_restart here — it would fight the long-running process design.
 */
const fs = require("fs");
const path = require("path");

const REPO = "/root/polymarket_bot";

function loadDotEnv(absPath) {
  const out = {};
  try {
    const raw = fs.readFileSync(absPath, "utf8");
    for (const line of raw.split(/\r?\n/)) {
      const t = line.trim();
      if (!t || t.startsWith("#")) continue;
      const eq = t.indexOf("=");
      if (eq < 1) continue;
      const key = t.slice(0, eq).trim();
      let val = t.slice(eq + 1).trim();
      if (
        (val.startsWith('"') && val.endsWith('"')) ||
        (val.startsWith("'") && val.endsWith("'"))
      ) {
        val = val.slice(1, -1);
      }
      out[key] = val;
    }
  } catch (_) {
    /* missing .env — PM2 still starts with explicit fallbacks below */
  }
  return out;
}

const dot = loadDotEnv(path.join(REPO, ".env"));
const baseEnv = {
  ...dot,
  MEMORY_DB_PATH: dot.MEMORY_DB_PATH || `${REPO}/data/openclaw_memory.db`,
};

module.exports = {
  apps: [
    {
      name: "oscar-api",
      script: "api.py",
      cwd: REPO,
      interpreter: `${REPO}/venv/bin/python`,
      env: { ...baseEnv },
    },
    {
      name: "oscar-scanner",
      cwd: REPO,
      script: "skills/market_scanner/market_scanner.py",
      interpreter: `${REPO}/venv/bin/python`,
      autorestart: true,
      env: { ...baseEnv },
    },
    {
      name: "oscar-optimizer",
      script: "autoresearch/optimizer.py",
      cwd: REPO,
      interpreter: `${REPO}/venv/bin/python`,
      args: "5",
      cron_restart: "0 2 * * *",
      autorestart: false,
      env: { ...baseEnv },
    },
  ],
};
