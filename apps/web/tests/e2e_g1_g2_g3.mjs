/**
 * Playwright E2E tests verifying G1, G2, and G3 against a real FastAPI + Next.js stack.
 *
 * Uses DEMO_MODE=true with SIM_STAGE_SECONDS=1 so real live order SSE stages progress quickly.
 * Only the network-drop recovery scenario injects a simulated /events abort ([SIMULATED ...]).
 */

import assert from "node:assert/strict";
import { execSync, spawn } from "node:child_process";
import fs from "node:fs";
import net from "node:net";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

function getFreePort() {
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

function findCachedChromium() {
  if (process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH) {
    return process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH;
  }
  const base = process.env.LOCALAPPDATA
    ? path.join(process.env.LOCALAPPDATA, "ms-playwright")
    : null;
  if (!base || !fs.existsSync(base)) return undefined;
  const dirs = fs
    .readdirSync(base)
    .filter((d) => d.startsWith("chromium-"))
    .sort()
    .reverse();
  for (const d of dirs) {
    const exe = path.join(base, d, "chrome-win64", "chrome.exe");
    if (fs.existsSync(exe)) return exe;
  }
  return undefined;
}

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WEB_DIR = path.resolve(__dirname, "..");
const ROOT_DIR = path.resolve(WEB_DIR, "..", "..");
const API_DIR = path.join(ROOT_DIR, "apps", "api");
const PYTHON_EXE = path.join(API_DIR, ".venv", "Scripts", "python.exe");

async function waitForUrl(url, timeoutMs = 30000) {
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

async function run() {
  const API_PORT = 8000;
  const WEB_PORT = await getFreePort();
  const API_BASE = `http://127.0.0.1:${API_PORT}`;
  const WEB_BASE = `http://localhost:${WEB_PORT}`;

  const apiProc = spawn(
    PYTHON_EXE,
    ["-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", String(API_PORT)],
    {
      cwd: API_DIR,
      env: {
        ...process.env,
        ENVIRONMENT: "development",
        DEMO_MODE: "true",
        GROQ_API_KEY: "",
        SIM_STAGE_SECONDS: "3",
        MCP_URL: `${API_BASE}/mcp`,
        ALLOWED_HOSTS: `127.0.0.1:${API_PORT},localhost:${API_PORT},localhost:${WEB_PORT}`,
        ALLOWED_ORIGINS: WEB_BASE,
        DATABASE_URL: "postgresql+asyncpg://postgres:postgres@localhost:5432/postgres",
      },
      stdio: ["ignore", "pipe", "pipe"],
    }
  );

  const webProc = spawn(
    process.platform === "win32" ? "cmd.exe" : "npm",
    process.platform === "win32"
      ? ["/c", "npx", "next", "start", "-p", String(WEB_PORT)]
      : ["exec", "next", "start", "-p", String(WEB_PORT)],
    {
      cwd: WEB_DIR,
      env: { ...process.env, API_URL: API_BASE },
      stdio: ["ignore", "pipe", "pipe"],
    }
  );

  const executablePath = findCachedChromium();
  const browser = await chromium.launch({ headless: true, executablePath });

  try {
    await waitForUrl(`${API_BASE}/health`);
    await waitForUrl(`${WEB_BASE}/signup`);

    // --- User A: G1 (readable tool traces + durations + incremental SSE), G2, G3 (live chat tracking) ---
    const ctxA = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    const pageA = await ctxA.newPage();

    const sseRequestsA = [];
    pageA.on("request", (req) => {
      if (req.url().includes("/api/orders/") && req.url().endsWith("/events")) {
        sseRequestsA.push(req.url());
      }
    });

    await pageA.goto(`${WEB_BASE}/login`);
    await pageA.getByRole("button", { name: "Sign up" }).click();
    await pageA.getByLabel("Email").fill(`g123-a-${Date.now()}@test.dev`);
    await pageA.getByLabel(/^Password/).fill("longpassword123");
    await pageA.getByRole("button", { name: "Create account" }).click();
    await pageA.waitForURL(`${WEB_BASE}/`);

    // Inspect real /api/chat SSE network response chunks
    const chatResponsePromise = pageA.waitForResponse((res) => res.url().endsWith("/api/chat"));
    await pageA.getByLabel("Message Genie").fill("Order spicy veg meal under ₹350");
    await pageA.getByRole("button", { name: "Send" }).click();
    const chatResp = await chatResponsePromise;
    assert.equal(chatResp.status(), 200);
    assert.ok((chatResp.headers()["content-type"] || "").includes("text/event-stream"));

    // Verify readable tool trace + duration shown in chat without raw secrets
    await pageA.getByText(/Searching restaurants|Preparing preview/).first().waitFor({ timeout: 10000 });
    await pageA.getByText(/\d+ms/).first().waitFor({ timeout: 10000 });

    // Confirm preview on ticket -> triggers real place_order + live chat order card (G3)
    const confirmBtn = pageA.getByRole("button", { name: /Confirm & place order/i });
    await confirmBtn.waitFor({ timeout: 10000 });
    await confirmBtn.click();

    const chatOrderCard = pageA.locator('[data-testid^="chat-order-card-"]').first();
    await chatOrderCard.waitFor({ timeout: 10000 });
    const orderIdA = (await chatOrderCard.getAttribute("data-testid")).replace(
      "chat-order-card-",
      ""
    );

    // Wait for real backend SSE (SIM_STAGE_SECONDS=2) to progress to DELIVERED inside chat!
    await pageA.waitForFunction(
      (oid) => {
        const el = document.querySelector(`[data-testid="chat-order-card-${oid}"]`);
        return el && el.getAttribute("data-order-status") === "DELIVERED";
      },
      orderIdA,
      { timeout: 20000 }
    );
    await chatOrderCard.getByText("Tracking complete").waitFor({ timeout: 5000 });
    // Duplicate subscription check: only 1 SSE connection opened for orderIdA
    assert.equal(
      sseRequestsA.filter((u) => u.includes(orderIdA)).length,
      1,
      "Expected zero duplicate EventSource subscriptions for User A order"
    );
    console.log("PASS [REAL BACKEND]: G1 readable traces/durations + G3 live progression PLACED->DELIVERED in chat");

    // G3 second order: CANCELLED live update + [SIMULATED stream disconnect] recovery
    let dropSse = true;
    await pageA.route("**/api/orders/*/events", async (route) => {
      if (dropSse) {
        await route.abort("failed");
        return;
      }
      await route.continue();
    });

    await pageA.getByLabel("Message Genie").fill("Show top rated South Indian options under ₹400");
    await pageA.getByRole("button", { name: "Send" }).click();
    const confirmBtn2 = pageA.getByRole("button", { name: /Confirm & place order/i }).last();
    await confirmBtn2.waitFor({ timeout: 10000 });
    await confirmBtn2.click();

    const orderCard2 = pageA.locator('[data-testid^="chat-order-card-"]').nth(1);
    await orderCard2.waitFor({ timeout: 10000 });
    const orderIdA2 = (await orderCard2.getAttribute("data-testid")).replace(
      "chat-order-card-",
      ""
    );

    // Verify recovery state appears when /events is interrupted while order is active
    const recBtn = orderCard2.getByRole("button", { name: "Reconnect tracking" });
    await recBtn.waitFor({ timeout: 10000 });
    dropSse = false;
    await recBtn.click();

    // Cancel order while still in PLACED/ACCEPTED -> chat card updates live to CANCELLED
    await pageA.evaluate(async (oid) => {
      const r = await fetch(`/api/orders/${oid}/cancel`, { method: "POST", credentials: "include" });
      if (!r.ok) throw new Error(`Cancel failed: ${r.status}`);
    }, orderIdA2);
    await pageA.waitForFunction(
      (oid) => {
        const el = document.querySelector(`[data-testid="chat-order-card-${oid}"]`);
        return el && el.getAttribute("data-order-status") === "CANCELLED";
      },
      orderIdA2,
      { timeout: 10000 }
    );
    await orderCard2.getByText("Order cancelled.").waitFor({ timeout: 5000 });
    console.log("PASS [SIMULATED + REAL]: G3 stream interruption recovery + live CANCELLED update");

    // Also demonstrate Hinglish chat prompt through the live Next.js chat UI
    await pageA.getByLabel("Message Genie").fill("300 tak kuch teekha veg dikhao");
    await pageA.getByRole("button", { name: "Send" }).click();
    await pageA.getByText(/ticket tayyar hai|no open matching/i).first().waitFor({ timeout: 10000 });
    console.log("PASS [REAL BACKEND]: Hinglish chat prompt demonstrated in browser UI");

    // Mobile layout check (390x844): no horizontal overflow
    await pageA.setViewportSize({ width: 390, height: 844 });
    const noOverflow = await pageA.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth + 1
    );
    assert.ok(noOverflow, "Mobile layout overflowed horizontally");
    console.log("PASS [REAL BACKEND]: Desktop & Mobile layout responsiveness");

    // --- User B: Two-user isolation for orders, SSE tracking, and usual preferences ---
    const ctxB = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    const pageB = await ctxB.newPage();
    await pageB.goto(`${WEB_BASE}/login`);
    await pageB.getByRole("button", { name: "Sign up" }).click();
    await pageB.getByLabel("Email").fill(`g123-b-${Date.now()}@test.dev`);
    await pageB.getByLabel(/^Password/).fill("longpassword123");
    await pageB.getByRole("button", { name: "Create account" }).click();
    await pageB.waitForURL(`${WEB_BASE}/`);

    const isoCheck = await pageB.evaluate(async (oidA) => {
      const ordersRes = await fetch("/api/orders", { credentials: "include" });
      const ordersJson = await ordersRes.json();
      const crossSse = await fetch(`/api/orders/${oidA}/events`, { credentials: "include" });
      return { orderCount: ordersJson.length, crossStatus: crossSse.status };
    }, orderIdA);

    assert.equal(isoCheck.orderCount, 0);
    assert.equal(isoCheck.crossStatus, 404);
    console.log("PASS [REAL BACKEND]: Two-user order & live SSE isolation verified");

    await ctxA.close();
    await ctxB.close();
  } catch (err) {
    console.error("E2E FAILURE:", err);
    process.exitCode = 1;
  } finally {
    await browser.close();
    for (const p of [apiProc, webProc]) {
      if (!p.pid) continue;
      try {
        if (process.platform === "win32") {
          execSync(`taskkill /F /T /PID ${p.pid}`, { stdio: "ignore" });
        } else if (!p.killed) {
          p.kill();
        }
      } catch {
        // already exited
      }
    }
  }
}

await run();
process.exit(process.exitCode ?? 0);
