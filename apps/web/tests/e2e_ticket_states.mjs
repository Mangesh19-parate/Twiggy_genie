/**
 * Playwright E2E test suite for OrderTicket & ChatWorkspace transactional UX.
 *
 * Uses a REAL FastAPI backend (DEMO_MODE=true with real Auth/Cart/Orders/MCP/GenieAgent)
 * paired with a REAL Next.js production server (`next start`).
 *
 * Tickets are always tracked by their actual `confirmation_id` (`data-testid="order-ticket-<cid>"`),
 * never by fragile positional `.nth(i)` DOM offsets.
 *
 * Any test case that injects a simulated network failure or simulated SSE error/expiry
 * is explicitly labeled [SIMULATED ...]. All real-backend tests verify order creation
 * directly against `GET /api/orders`.
 */

import assert from "node:assert/strict";
import { chromium } from "playwright";
import {
  findCachedChromium,
  startE2EStack,
  stopProcessTree,
  triggerAndAwaitNewTicket,
  waitForTicketState,
} from "./helpers.mjs";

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

async function runMobileCartDrawerScenario(page) {
  await page.setViewportSize({ width: 390, height: 844 });
  const { cid: mobCid, ticket: mobTicket } = await triggerAndAwaitNewTicket(page, () =>
    sendChatPrompt(page, "Show top rated South Indian options in Bengaluru")
  );
  assert.equal(await mobTicket.getAttribute("data-ticket-state"), "PREVIEW_READY");

  const mobileCartBtn = page.getByRole("button", { name: /Cart \(\d+\)/ });
  await mobileCartBtn.waitFor({ state: "visible" });
  await mobileCartBtn.click();

  const dialog = page.getByRole("dialog", { name: "Cart" });
  await dialog.waitFor({ state: "visible" });
  const increaseBtn = dialog.getByRole("button", { name: /^Increase / }).first();
  await increaseBtn.waitFor({ state: "visible" });

  await Promise.all([
    page.waitForResponse(
      (res) =>
        res.url().includes("/api/cart/items/") &&
        res.request().method() === "PATCH" &&
        res.status() === 200
    ),
    increaseBtn.click(),
  ]);
  await waitForTicketState(page, mobCid, "INVALIDATED");

  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  console.log(
    `PASS [REAL BACKEND] 7. Mobile cart drawer (${mobCid}), quantity invalidation & Escape`
  );
}

async function run() {
  const mobileOnly = process.argv.includes("--mobile-only");
  const { WEB_BASE, apiProc, webProc, apiLogs } = await startE2EStack();

  let browser;
  let page;
  try {
    browser = await chromium.launch({
      headless: true,
      executablePath: findCachedChromium(),
    });
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    page = await context.newPage();

    await page.goto(`${WEB_BASE}/login`);
    await page.getByRole("button", { name: "Sign up" }).click();
    await page.getByLabel("Email").fill(`pw-${Date.now()}@test.dev`);
    await page.getByLabel(/^Password/).fill("longpassword123");
    await page.getByRole("button", { name: "Create account" }).click();
    await page.waitForURL(`${WEB_BASE}/`);
    await page.getByText("What are you craving?").waitFor();

    if (mobileOnly) {
      await runMobileCartDrawerScenario(page);
      return;
    }

    // ------------------------------------------------------------------
    // 1. [REAL BACKEND] Normal ordering (<= ₹2,000)
    // ------------------------------------------------------------------
    const { cid: cid0, ticket: ticket0 } = await triggerAndAwaitNewTicket(page, () =>
      sendChatPrompt(page, "Order spicy veg meal under ₹350")
    );
    assert.equal(await ticket0.getAttribute("data-ticket-state"), "PREVIEW_READY");

    const confirmBtn0 = ticket0.getByRole("button", { name: "Confirm & place order" });
    await confirmBtn0.focus();
    await page.keyboard.press("Enter");

    await waitForTicketState(page, cid0, "CONFIRMED");
    assert.equal(await getBackendOrderCount(page), 1);
    console.log(`PASS [REAL BACKEND] 1. Normal ordering (<= ₹2,000) [${cid0}]`);

    // ------------------------------------------------------------------
    // 2. [REAL BACKEND] Two consecutive orders keep independent ticket states
    // ------------------------------------------------------------------
    const { cid: cid1, ticket: ticket1 } = await triggerAndAwaitNewTicket(page, () =>
      sendChatPrompt(page, "Show top rated South Indian options under ₹400")
    );
    assert.equal(await ticket0.getAttribute("data-ticket-state"), "CONFIRMED");
    assert.equal(await ticket1.getAttribute("data-ticket-state"), "PREVIEW_READY");

    await ticket1.getByRole("button", { name: "Confirm & place order" }).click();
    await waitForTicketState(page, cid1, "CONFIRMED");
    assert.equal(await getBackendOrderCount(page), 2);
    console.log(`PASS [REAL BACKEND] 2. Two consecutive orders [${cid1}]`);

    // ------------------------------------------------------------------
    // 3. [REAL BACKEND] High-value ordering (> ₹2,000): NO premature Confirmed
    // ------------------------------------------------------------------
    const { cid: hvCid, ticket: hvTicket } = await triggerAndAwaitNewTicket(page, () =>
      sendChatPrompt(page, "Order 10 spicy meals for team")
    );
    assert.equal(await hvTicket.getAttribute("data-ticket-state"), "PREVIEW_READY");
    const continueBtn = hvTicket.getByRole("button", { name: /Continue to ₹\d+ approval/ });
    await continueBtn.click();

    await waitForTicketState(page, hvCid, "AWAITING_SECOND_APPROVAL");
    const hvTextAfterFirst = await hvTicket.innerText();
    assert.ok(
      !hvTextAfterFirst.includes("Confirmed"),
      "Must NOT display Confirmed before 2nd approval"
    );
    assert.equal(await getBackendOrderCount(page), 2, "Backend must still have 2 orders");

    await hvTicket.getByRole("button", { name: /Approve & place ₹\d+/ }).click();
    await waitForTicketState(page, hvCid, "CONFIRMED");
    assert.equal(await getBackendOrderCount(page), 3);
    console.log(`PASS [REAL BACKEND] 3. High-value ordering (> ₹2,000) [${hvCid}]`);

    // ------------------------------------------------------------------
    // 4. [REAL BACKEND] Stale previews (cart edit + newer preview invalidates old)
    // ------------------------------------------------------------------
    const { cid: staleCid, ticket: staleTicket } = await triggerAndAwaitNewTicket(page, () =>
      sendChatPrompt(page, "Show top rated South Indian options in Bengaluru")
    );
    assert.equal(await staleTicket.getAttribute("data-ticket-state"), "PREVIEW_READY");

    const desktopIncrease = page
      .locator("aside")
      .getByRole("button", { name: /^Increase / })
      .first();
    await Promise.all([
      page.waitForResponse(
        (res) =>
          res.url().includes("/api/cart/items/") &&
          res.request().method() === "PATCH" &&
          res.status() === 200
      ),
      desktopIncrease.click(),
    ]);
    await waitForTicketState(page, staleCid, "INVALIDATED");

    const { cid: freshCid, ticket: freshTicket } = await triggerAndAwaitNewTicket(page, () =>
      staleTicket.getByRole("button", { name: "Request new preview" }).click()
    );
    assert.equal(await freshTicket.getAttribute("data-ticket-state"), "PREVIEW_READY");
    assert.equal(await staleTicket.getAttribute("data-ticket-state"), "INVALIDATED");

    await freshTicket.getByRole("button", { name: "Confirm & place order" }).click();
    await waitForTicketState(page, freshCid, "CONFIRMED");
    assert.equal(await staleTicket.getAttribute("data-ticket-state"), "INVALIDATED");
    assert.equal(await getBackendOrderCount(page), 4);
    console.log(`PASS [REAL BACKEND] 4. Stale previews & cart edit [${staleCid} -> ${freshCid}]`);

    // ------------------------------------------------------------------
    // 5. [SIMULATED NETWORK INTERRUPTION] Abort POST /api/chat on confirm + recover
    // ------------------------------------------------------------------
    const { cid: netCid, ticket: netTicket } = await triggerAndAwaitNewTicket(page, () =>
      sendChatPrompt(page, "Order spicy veg meal under ₹350")
    );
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
    await waitForTicketState(page, netCid, "FAILED");
    assert.equal(await getBackendOrderCount(page), 4);
    assert.match(await page.locator("aside").innerText(), /Food subtotal\s*₹\d+/);
    await page.unroute("**/api/chat");

    await netTicket.getByRole("button", { name: /Retry ₹\d+/ }).click();
    await waitForTicketState(page, netCid, "CONFIRMED");
    assert.equal(await getBackendOrderCount(page), 5);
    console.log(
      `PASS [SIMULATED NETWORK INTERRUPTION + REAL RECOVERY] 5. Network drop & retry [${netCid}]`
    );

    // ------------------------------------------------------------------
    // 6. [SIMULATED BACKEND SSE ERROR & EXPIRED PREVIEW]
    // ------------------------------------------------------------------
    const { cid: failCid, ticket: failTicket } = await triggerAndAwaitNewTicket(page, () =>
      sendChatPrompt(page, "Order spicy veg meal under ₹350")
    );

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
    await waitForTicketState(page, failCid, "FAILED");
    assert.match(await failTicket.innerText(), /Simulated backend placement failure/);
    assert.equal(await getBackendOrderCount(page), 5);
    await page.unroute("**/api/chat");

    await failTicket.getByRole("button", { name: /Retry ₹\d+/ }).click();
    await waitForTicketState(page, failCid, "CONFIRMED");
    assert.equal(await getBackendOrderCount(page), 6);

    await page.evaluate(async () => {
      await fetch("/api/cart/items", {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ dish_id: "D0001", quantity: 1 }),
      });
    });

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
    await waitForTicketState(page, expiredCid, "EXPIRED");
    assert.ok(await expTicket.getByRole("button", { name: "Request new preview" }).isVisible());
    await page.unroute("**/api/chat");
    console.log("PASS [SIMULATED BACKEND SSE] 6. Failed placement & expired preview");

    // ------------------------------------------------------------------
    // 7. [REAL BACKEND] Mobile viewport (390x844) cart drawer & Escape close
    // ------------------------------------------------------------------
    await runMobileCartDrawerScenario(page);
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
    stopProcessTree(apiProc);
    stopProcessTree(webProc);
  }
}

await run();
process.exit(process.exitCode ?? 0);
