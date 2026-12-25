/**
 * Shared cross-platform Playwright helpers for Twiggy Genie E2E suites.
 */

import { execSync, spawn } from "node:child_process";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
export const WEB_DIR = path.resolve(__dirname, "..");
export const ROOT_DIR = path.resolve(WEB_DIR, "..", "..");
export const API_DIR = path.join(ROOT_DIR, "apps", "api");

export function findPythonExe() {
  if (process.env.PYTHON_EXECUTABLE && fs.existsSync(process.env.PYTHON_EXECUTABLE)) {
    return process.env.PYTHON_EXECUTABLE;
  }
  const candidates =
    process.platform === "win32"
      ? [
          path.join(API_DIR, ".venv", "Scripts", "python.exe"),
          "python.exe",
          "python",
        ]
      : [
          path.join(API_DIR, ".venv", "bin", "python"),
          "python3",
          "python",
        ];
  for (const cand of candidates) {
    if (!cand.includes(path.sep) || fs.existsSync(cand)) {
      return cand;
    }
  }
  return process.platform === "win32" ? "python" : "python3";
}

export function findCachedChromium() {
  const envPath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH;
  if (envPath && fs.existsSync(envPath)) return envPath;

  try {
    const builtin = chromium.executablePath();
    if (builtin && fs.existsSync(builtin)) return builtin;
  } catch {
    // scan user cache dirs below
  }

  const cacheRoots = [
    process.env.PLAYWRIGHT_BROWSERS_PATH,
    process.env.LOCALAPPDATA ? path.join(process.env.LOCALAPPDATA, "ms-playwright") : null,
    path.join(os.homedir(), ".cache", "ms-playwright"),
    path.join(os.homedir(), "AppData", "Local", "ms-playwright"),
  ].filter(Boolean);

  const relBins =
    process.platform === "win32"
      ? [path.join("chrome-win64", "chrome.exe"), path.join("chrome-win", "chrome.exe")]
      : process.platform === "darwin"
        ? [path.join("chrome-mac", "Chromium.app", "Contents", "MacOS", "Chromium")]
        : [path.join("chrome-linux", "chrome"), path.join("chrome-linux64", "chrome")];

  for (const root of cacheRoots) {
    if (!fs.existsSync(root)) continue;
    const dirs = fs
      .readdirSync(root)
      .filter((d) => d.startsWith("chromium-"))
      .sort()
      .reverse();
    for (const d of dirs) {
      for (const rel of relBins) {
        const full = path.join(root, d, rel);
        if (fs.existsSync(full)) return full;
      }
    }
  }
  return undefined;
}

export function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const addr = srv.address();
      const port = typeof addr === "object" && addr ? addr.port : 0;
      srv.close((err) => (err ? reject(err) : resolve(port)));
    });
  });
}

export async function waitForUrl(url, timeoutMs = 30000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    try {
      const res = await fetch(url);
      if (res.ok || res.status < 500) return;
    } catch {
      // retry
    }
    await new Promise((r) => setTimeout(r, 300));
  }
  throw new Error(`Timed out waiting for ${url}`);
}

export async function startE2EStack({ simStageSeconds = null } = {}) {
  const API_PORT = Number(process.env.E2E_API_PORT || 8000);
  const WEB_PORT = await getFreePort();
  const API_BASE = `http://127.0.0.1:${API_PORT}`;
  const WEB_BASE = `http://localhost:${WEB_PORT}`;
  const pythonExe = findPythonExe();
  const apiLogs = [];

  const apiEnv = {
    ...process.env,
    ENVIRONMENT: "development",
    DEMO_MODE: "true",
    GROQ_API_KEY: "",
    MCP_URL: `${API_BASE}/mcp`,
    ALLOWED_HOSTS: `127.0.0.1:${API_PORT},localhost:${API_PORT},localhost:${WEB_PORT}`,
    ALLOWED_ORIGINS: WEB_BASE,
    DATABASE_URL: "postgresql+asyncpg://postgres:postgres@localhost:5432/postgres",
  };
  if (simStageSeconds !== null) {
    apiEnv.SIM_STAGE_SECONDS = String(simStageSeconds);
  }

  const apiProc = spawn(
    pythonExe,
    ["-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", String(API_PORT)],
    { cwd: API_DIR, env: apiEnv, stdio: ["ignore", "pipe", "pipe"] }
  );
  apiProc.stdout.on("data", (d) => apiLogs.push(String(d)));
  apiProc.stderr.on("data", (d) => apiLogs.push(String(d)));

  const webCmd = process.platform === "win32" ? "cmd.exe" : "npx";
  const webArgs =
    process.platform === "win32"
      ? ["/c", "npx", "next", "start", "-p", String(WEB_PORT)]
      : ["next", "start", "-p", String(WEB_PORT)];
  const webProc = spawn(webCmd, webArgs, {
    cwd: WEB_DIR,
    env: { ...process.env, API_URL: API_BASE },
    stdio: ["ignore", "pipe", "pipe"],
  });

  await waitForUrl(`${API_BASE}/health`);
  await waitForUrl(`${WEB_BASE}/login`);
  return { API_PORT, WEB_PORT, API_BASE, WEB_BASE, apiProc, webProc, apiLogs };
}

export function stopProcessTree(proc) {
  if (!proc?.pid) return;
  try {
    if (process.platform === "win32") {
      execSync(`taskkill /F /T /PID ${proc.pid}`, { stdio: "ignore" });
    } else if (!proc.killed) {
      proc.kill("SIGTERM");
    }
  } catch {
    // already exited
  }
}

export async function getRenderedTicketIds(page) {
  return page.evaluate(() =>
    Array.from(document.querySelectorAll('[data-testid^="order-ticket-"]')).map((el) =>
      (el.getAttribute("data-testid") || "").replace("order-ticket-", "")
    )
  );
}

/** Run `triggerFn()` and resolve with `{ cid, ticket }` for the newly rendered confirmation ID. */
export async function triggerAndAwaitNewTicket(page, triggerFn, timeout = 15000) {
  const before = await getRenderedTicketIds(page);
  await triggerFn();
  const handle = await page.waitForFunction(
    (seen) => {
      const seenSet = new Set(seen);
      const els = document.querySelectorAll('[data-testid^="order-ticket-"]');
      for (const el of els) {
        const cid = (el.getAttribute("data-testid") || "").replace("order-ticket-", "");
        if (cid && !seenSet.has(cid)) return cid;
      }
      return null;
    },
    before,
    { timeout }
  );
  const cid = await handle.jsonValue();
  const ticket = page.locator(`[data-testid="order-ticket-${cid}"]`);
  await ticket.waitFor({ state: "visible", timeout });
  return { cid, ticket };
}

export async function waitForTicketState(page, cid, expectedState, timeout = 15000) {
  await page.waitForFunction(
    ({ id, want }) =>
      document
        .querySelector(`[data-testid="order-ticket-${id}"]`)
        ?.getAttribute("data-ticket-state") === want,
    { id: cid, want: expectedState },
    { timeout }
  );
}
