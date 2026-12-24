/**
 * Playwright E2E test suite for OrderTicket & ChatWorkspace transactional UX.
 *
 * Uses a REAL FastAPI backend (DEMO_MODE=true with real Auth/Cart/Orders/MCP/GenieAgent)
 * paired with a REAL Next.js production server (`next start`).
 *
 * Any test case that injects a simulated network failure or simulated SSE error/expiry
 * is explicitly labeled [SIMULATED ...]. All real-backend tests verify order creation
 * directly against `GET /api/orders`.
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

async function getBackendOrderCount(page) {
  return page.evaluate(async () => {
    const res = await fetch("/api/orders", { credentials: "include" });
    if (!res.ok) throw new Error(`GET /api/orders failed: ${res.status}`);
    const data = await res.json();
    return data.length;
  });
}

async function sendChatPrompt(page, text) {
  const input = page.getByLabel("Message Genie");
  await input.fill(text);
  await page.getByRole("button", { name: "Send" }).click();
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
      env: {
        ...process.env,
        API_URL: API_BASE,
      },
      stdio: ["ignore", "pipe", "pipe"],
    }
  );

  const apiLogs = [];
  apiProc.stderr.on("data", (d) => apiLogs.push(d.toString()));
  webProc.stderr.on("data", (d) => apiLogs.push(d.toString()));

  let browser;
  try {
    await waitForUrl(`${API_BASE}/health`);
    await waitForUrl(`${WEB_BASE}/login`);

    browser = await chromium.launch({
      headless: true,
      executablePath: findCachedChromium(),
    });
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    var page = await context.newPage();

    // Sign up on real backend
    await page.goto(`${WEB_BASE}/login`);
    await page.getByRole("button", { name: "Sign up" }).click();
    await page.getByLabel("Email").fill(`pw-${Date.now()}@test.dev`);
    await page.getByLabel(/^Password/).fill("longpassword123");
    await page.getByRole("button", { name: "Create account" }).click();
    await page.waitForURL(`${WEB_BASE}/`);
    await page.getByText("What are you craving?").waitFor();

    // ------------------------------------------------------------------
    // 1. [REAL BACKEND] Normal ordering (<= ₹2,000)
    // ------------------------------------------------------------------
    await sendChatPrompt(page, "Order spicy veg meal under ₹350");
    const tickets = page.locator('[data-testid^="order-ticket-"]');
    await tickets.nth(0).waitFor();
    const ticket0 = tickets.nth(0);
    assert.equal(await ticket0.getAttribute("data-ticket-state"), "PREVIEW_READY");

    // Keyboard accessibility: focus and press Enter on Confirm & place order
    const confirmBtn0 = ticket0.getByRole("button", { name: "Confirm & place order" });
    await confirmBtn0.focus();
    await page.keyboard.press("Enter");

    await page.waitForFunction(
      () =>
        document
          .querySelectorAll('[data-testid^="order-ticket-"]')[0]
          ?.getAttribute("data-ticket-state") === "CONFIRMED"
    );
    assert.equal(await getBackendOrderCount(page), 1);
    console.log("PASS [REAL BACKEND] 1. Normal ordering (<= ₹2,000)");

    // ------------------------------------------------------------------
    // 2. [REAL BACKEND] Two consecutive orders keep independent ticket states
    // ------------------------------------------------------------------
    await sendChatPrompt(page, "Show top rated South Indian options under ₹400");
    await tickets.nth(1).waitFor();
    const ticket1 = tickets.nth(1);
    assert.equal(await ticket0.getAttribute("data-ticket-state"), "CONFIRMED");
    assert.equal(await ticket1.getAttribute("data-ticket-state"), "PREVIEW_READY");

    await ticket1.getByRole("button", { name: "Confirm & place order" }).click();
    await page.waitForFunction(
      () =>
        document
          .querySelectorAll('[data-testid^="order-ticket-"]')[1]
          ?.getAttribute("data-ticket-state") === "CONFIRMED"
    );
    assert.equal(await getBackendOrderCount(page), 2);
    console.log("PASS [REAL BACKEND] 2. Two consecutive orders");

    // ------------------------------------------------------------------
    // 3. [REAL BACKEND] High-value ordering (> ₹2,000): NO premature Confirmed
    // ------------------------------------------------------------------
    await sendChatPrompt(page, "Order 10 spicy meals for team");
    await tickets.nth(2).waitFor();
    const hvTicket = tickets.nth(2);
    assert.equal(await hvTicket.getAttribute("data-ticket-state"), "PREVIEW_READY");
    const continueBtn = hvTicket.getByRole("button", { name: /Continue to ₹\d+ approval/ });
    await continueBtn.click();

    await page.waitForFunction(
      () =>
        document
          .querySelectorAll('[data-testid^="order-ticket-"]')[2]
          ?.getAttribute("data-ticket-state") === "AWAITING_SECOND_APPROVAL"
    );
    const hvTextAfterFirst = await hvTicket.innerText();
    assert.ok(!hvTextAfterFirst.includes("Confirmed"), "Must NOT display Confirmed before 2nd approval");
    assert.equal(await getBackendOrderCount(page), 2, "Backend must still have 2 orders");

    await hvTicket.getByRole("button", { name: /Approve & place ₹\d+/ }).click();
    await page.waitForFunction(
      () =>
        document
          .querySelectorAll('[data-testid^="order-ticket-"]')[2]
          ?.getAttribute("data-ticket-state") === "CONFIRMED"
    );
    assert.equal(await getBackendOrderCount(page), 3);
    console.log("PASS [REAL BACKEND] 3. High-value ordering (> ₹2,000) two-step approval");

    // ------------------------------------------------------------------
    // 4. [REAL BACKEND] Stale previews (cart edit + newer preview invalidates old)
    // ------------------------------------------------------------------
    await sendChatPrompt(page, "Show top rated South Indian options in Bengaluru");
    await tickets.nth(3).waitFor();
    const staleTicket = tickets.nth(3);
    assert.equal(await staleTicket.getAttribute("data-ticket-state"), "PREVIEW_READY");

    // Edit cart quantity in CartPanel -> invalidates ticket 3
    await page.locator("aside").getByRole("button", { name: /^Increase / }).first().click();
    await page.waitForFunction(
      () =>
        document
          .querySelectorAll('[data-testid^="order-ticket-"]')[3]
          ?.getAttribute("data-ticket-state") === "INVALIDATED"
    );
    await staleTicket.getByRole("button", { name: "Request new preview" }).click();
    await tickets.nth(4).waitFor();
    const freshTicket = tickets.nth(4);
    assert.equal(await freshTicket.getAttribute("data-ticket-state"), "PREVIEW_READY");
    assert.equal(await staleTicket.getAttribute("data-ticket-state"), "INVALIDATED");

    await freshTicket.getByRole("button", { name: "Confirm & place order" }).click();
    await page.waitForFunction(
      () =>
        document
          .querySelectorAll('[data-testid^="order-ticket-"]')[4]
          ?.getAttribute("data-ticket-state") === "CONFIRMED"
    );
    // Old invalidated ticket MUST stay INVALIDATED
    assert.equal(await staleTicket.getAttribute("data-ticket-state"), "INVALIDATED");
    assert.equal(await getBackendOrderCount(page), 4);
    console.log("PASS [REAL BACKEND] 4. Stale previews & cart edit invalidation");

    // ------------------------------------------------------------------
    // 5. [SIMULATED NETWORK INTERRUPTION] Abort POST /api/chat on confirm + recover
    // ------------------------------------------------------------------
    await sendChatPrompt(page, "Order spicy veg meal under ₹350");
    await tickets.nth(5).waitFor();
    const netTicket = tickets.nth(5);
    assert.equal(await netTicket.getAttribute("data-ticket-state"), "PREVIEW_READY");

    let abortOnce = true;
    await page.route("**/api/chat", async (route) => {
      if (abortOnce) {
        abortOnce = false;
        await route.abort("failed");
        return;
      }
      await route.continue();
    });
    await netTicket.getByRole("button", { name: "Confirm & place order" }).click();
    await page.waitForFunction(
      () =>
        document
          .querySelectorAll('[data-testid^="order-ticket-"]')[5]
          ?.getAttribute("data-ticket-state") === "FAILED"
    );
    assert.equal(await getBackendOrderCount(page), 4);
    // Cart must remain intact (1 item) after failed confirmation
    assert.match(await page.locator("aside").innerText(), /Food subtotal\s*₹\d+/);
    await page.unroute("**/api/chat");

    // Retry against real backend succeeds
    await netTicket.getByRole("button", { name: /Retry ₹\d+/ }).click();
    await page.waitForFunction(
      () =>
        document
          .querySelectorAll('[data-testid^="order-ticket-"]')[5]
          ?.getAttribute("data-ticket-state") === "CONFIRMED"
    );
    assert.equal(await getBackendOrderCount(page), 5);
    console.log("PASS [SIMULATED NETWORK INTERRUPTION + REAL RECOVERY] 5. Network drop & retry");

    // ------------------------------------------------------------------
    // 6. [SIMULATED BACKEND SSE ERROR & EXPIRED PREVIEW]
    // ------------------------------------------------------------------
    await sendChatPrompt(page, "Order spicy veg meal under ₹350");
    await tickets.nth(6).waitFor();
    const failTicket = tickets.nth(6);
    const failCid = (await failTicket.getAttribute("data-testid")).replace("order-ticket-", "");

    await page.route("**/api/chat", async (route) => {
      const sseBody =
        `event: error\ndata: ${JSON.stringify({
          event: "error",
          data: {
            code: "ORDER_ERROR",
            message: "Simulated backend placement failure.",
            confirmation_id: failCid,
          },
        })}\n\n` +
        `event: done\ndata: ${JSON.stringify({
          event: "done",
          data: {
            request_id: "sim-req",
            confirmation_id: failCid,
            ticket_state: "FAILED",
          },
        })}\n\n`;
      await route.fulfill({
        status: 200,
        contentType: "text/event-stream",
        body: sseBody,
      });
    });
    await failTicket.getByRole("button", { name: "Confirm & place order" }).click();
    await page.waitForFunction(
      () =>
        document
          .querySelectorAll('[data-testid^="order-ticket-"]')[6]
          ?.getAttribute("data-ticket-state") === "FAILED"
    );
    assert.match(await failTicket.innerText(), /Simulated backend placement failure/);
    assert.equal(await getBackendOrderCount(page), 5);
    await page.unroute("**/api/chat");

    // Retry against real backend clears cart & request_max_total cleanly
    await failTicket.getByRole("button", { name: /Retry ₹\d+/ }).click();
    await page.waitForFunction(
      () =>
        document
          .querySelectorAll('[data-testid^="order-ticket-"]')[6]
          ?.getAttribute("data-ticket-state") === "CONFIRMED"
    );
    assert.equal(await getBackendOrderCount(page), 6);

    // Seed real cart with 1x D0001 so cart matches the simulated expired preview
    await page.evaluate(async () => {
      await fetch("/api/cart/items", {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ dish_id: "D0001", quantity: 1 }),
      });
    });

    // Simulated expired preview event
    const expiredCid = "00000000-0000-4000-8000-000000000999";
    await page.route("**/api/chat", async (route) => {
      const expiredPreview = {
        confirmation_id: expiredCid,
        restaurant_id: "R001",
        restaurant_name: "Simulated Bistro",
        items: [{ dish_id: "D0001", name: "Simulated Dosa", unit_price: 343, quantity: 1 }],
        total: 343,
        eta_minutes: 25,
        expires_at: new Date(Date.now() - 5000).toISOString(),
        needs_high_value_ack: false,
        needs_budget_ack: false,
        address_snapshot: { city: "Bengaluru", address: null },
      };
      const sseBody =
        `event: preview\ndata: ${JSON.stringify({ event: "preview", data: expiredPreview })}\n\n` +
        `event: done\ndata: ${JSON.stringify({
          event: "done",
          data: {
            request_id: "sim-req-exp",
            confirmation_id: expiredCid,
            ticket_state: "PREVIEW_READY",
          },
        })}\n\n`;
      await route.fulfill({
        status: 200,
        contentType: "text/event-stream",
        body: sseBody,
      });
    });
    await sendChatPrompt(page, "Simulated expired preview check");
    const expTicket = page.locator(`[data-testid="order-ticket-${expiredCid}"]`);
    await expTicket.waitFor();
    await page.waitForFunction(
      (cid) =>
        document
          .querySelector(`[data-testid="order-ticket-${cid}"]`)
          ?.getAttribute("data-ticket-state") === "EXPIRED",
      expiredCid
    );
    assert.ok(await expTicket.getByRole("button", { name: "Request new preview" }).isVisible());
    await page.unroute("**/api/chat");
    console.log("PASS [SIMULATED BACKEND SSE] 6. Failed placement & expired preview");

    // ------------------------------------------------------------------
    // 7. [REAL BACKEND] Mobile viewport (390x844) cart drawer & Escape close
    // ------------------------------------------------------------------
    await page.setViewportSize({ width: 390, height: 844 });
    await sendChatPrompt(page, "Show top rated South Indian options in Bengaluru");
    await tickets.nth(8).waitFor();
    const mobileCartBtn = page.getByRole("button", { name: /Cart \(\d+\)/ });
    await mobileCartBtn.waitFor({ state: "visible" });
    await mobileCartBtn.click();

    const dialog = page.getByRole("dialog", { name: "Cart" });
    await dialog.waitFor({ state: "visible" });
    await dialog.getByRole("button", { name: /^Increase / }).first().click();
    await page.waitForFunction(
      () =>
        document
          .querySelectorAll('[data-testid^="order-ticket-"]')[8]
          ?.getAttribute("data-ticket-state") === "INVALIDATED"
    );
    await page.keyboard.press("Escape");
    await dialog.waitFor({ state: "hidden" });
    console.log("PASS [REAL BACKEND] 7. Mobile cart drawer, quantity invalidation & Escape");

    console.log("ALL 7 BROWSER E2E SCENARIOS PASSED.");
  } catch (err) {
    console.error("E2E FAILURE:", err);
    try {
      const cnt = await page?.locator('[data-testid^="order-ticket-"]').count();
      const bodyTxt = await page?.locator("section").innerText();
      console.error("TICKET COUNT:", cnt, "LAST SECTION TEXT:", bodyTxt?.slice(-400));
    } catch {
      // ignore
    }
    if (apiLogs.length) {
      console.error("SERVER LOGS:\n", apiLogs.slice(-20).join(""));
    }
    process.exitCode = 1;
  } finally {
    if (browser) await browser.close();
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
