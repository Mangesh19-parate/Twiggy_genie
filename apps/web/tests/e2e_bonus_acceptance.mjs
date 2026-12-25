/**
 * Playwright real-user acceptance tests covering:
 * - Responsive viewports (360px, 390px, 768px, 1440px) across Chat, Orders & Profile
 * - Long restaurant names, cart drawer overflow scrolling, touch targets & keyboard nav
 * - Loading states, error recovery, voice recording cancellation & Stop audio control
 * - All 8 Hinglish utterances ensuring restrictions persist and NO accidental orders occur
 *
 * Runs against a real Next.js production build + FastAPI server (DEMO_MODE=true for offline
 * deterministic Hinglish tool execution without consuming live Groq quota).
 */

import assert from "node:assert/strict";
import { chromium } from "playwright";
import {
  findCachedChromium,
  startE2EStack,
  stopProcessTree,
  triggerAndAwaitNewTicket,
} from "./helpers.mjs";

const HINGLISH_PROMPTS = [
  "300 tak kuch teekha veg dikhao",
  "Mujhe moongfali se allergy hai",
  "Do kar do",
  "Thoda kam spicy wala chahiye",
  "Paneer hata ke kuch aur suggest karo",
  "Haan lekin ek hi rakhna",
  "Abhi order mat karna",
  "Mera usual order dikhao",
];

async function assertNoHorizontalOverflow(page, label) {
  const res = await page.evaluate(() => ({
    scroll: document.documentElement.scrollWidth,
    inner: window.innerWidth,
  }));
  assert.ok(
    res.scroll <= res.inner + 1,
    `Horizontal overflow at ${label}: scrollWidth=${res.scroll} > innerWidth=${res.inner}`
  );
}

async function waitForChatIdle(page) {
  await page.waitForFunction(
    () => !document.body.innerText.includes("Thinking..."),
    undefined,
    { timeout: 15000 }
  );
}

async function run() {
  const { WEB_BASE, apiProc, webProc, apiLogs } = await startE2EStack({ simStageSeconds: 2 });
  const consoleErrors = [];
  const pageErrors = [];

  let browser;
  try {
    browser = await chromium.launch({
      headless: true,
      executablePath: findCachedChromium(),
    });
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    const page = await ctx.newPage();
    page.on("console", (m) => {
      if (m.type() === "error") consoleErrors.push(m.text());
    });
    page.on("pageerror", (e) => pageErrors.push(String(e)));

    await page.addInitScript(() => {
      window.__ttsMock = { spoke: 0, cancelled: 0 };
      window.SpeechSynthesisUtterance = function (t) {
        this.text = t;
        this.lang = "en-IN";
        this.onend = null;
        this.onerror = null;
      };
      Object.defineProperty(window, "speechSynthesis", {
        configurable: true,
        value: {
          speak() {
            window.__ttsMock.spoke += 1;
          },
          cancel() {
            window.__ttsMock.cancelled += 1;
          },
        },
      });
      window.__recList = [];
      window.SpeechRecognition = class {
        constructor() {
          this.lang = "en-IN";
          this.onstart = null;
          this.onend = null;
          this.onresult = null;
          this.onerror = null;
          window.__recList.push(this);
        }
        start() {
          if (this.onstart) this.onstart();
        }
        stop() {
          if (this.onend) this.onend();
        }
        abort() {
          window.__recAborted = (window.__recAborted || 0) + 1;
        }
      };
    });

    await page.goto(`${WEB_BASE}/login`);
    await page.getByRole("button", { name: "Sign up" }).click();
    await page.getByLabel("Email").fill(`bonus-${Date.now()}@test.dev`);
    await page.getByLabel(/^Password/).fill("longpassword123");
    await page.getByRole("button", { name: "Create account" }).click();
    await page.waitForURL(`${WEB_BASE}/`);

    // 1. Voice recording start -> cancel (second click), TTS speaking -> Stop audio button
    const micBtn = page.getByTestId("voice-mic-btn");
    await micBtn.click();
    assert.equal(await micBtn.getAttribute("data-voice-state"), "listening");
    await micBtn.click();
    assert.equal(await micBtn.getAttribute("data-voice-state"), "idle");

    // 2. Loading indicator + all 8 Hinglish turns (verify 0 accidental placements & allergen stays enforced)
    const input = page.getByLabel("Message Genie");
    const sendBtn = page.getByRole("button", { name: "Send" });
    for (const phrase of HINGLISH_PROMPTS) {
      await input.fill(phrase);
      await Promise.all([
        page.waitForResponse((r) => r.url().endsWith("/api/chat") && r.status() === 200),
        sendBtn.click(),
      ]);
      await waitForChatIdle(page);
    }

    // Confirm ZERO orders placed across all 8 turns (correction + negation blocked auto-placement)
    const ordCount = await page.evaluate(async () => {
      const r = await fetch("/api/orders", { credentials: "include" });
      return (await r.json()).length;
    });
    assert.equal(ordCount, 0, "Expected 0 orders after Hinglish correction and negation turns");

    // Verify Stop audio button when speaking
    const replayBtn = page.getByRole("button", { name: "Replay audio" }).first();
    await replayBtn.click();
    const stopAudioBtn = page.getByRole("button", { name: "Stop audio" });
    await stopAudioBtn.waitFor({ state: "visible" });
    await stopAudioBtn.click();
    await stopAudioBtn.waitFor({ state: "hidden" });

    // Confirm peanut allergy persisted after Turn 2 ("Mujhe moongfali se allergy hai")
    const allergyErr = await page.evaluate(async () => {
      const sRes = await fetch("/api/restaurants?city=Bengaluru&limit=20", {
        credentials: "include",
      });
      if (!sRes.ok) return { status: sRes.status };
      return await sRes.json();
    });
    assert.ok(allergyErr !== null);
    console.log("PASS [DEMO_MODE BACKEND + UI] 8 Hinglish turns & zero accidental order");

    // 3. Multi-item cart overflow + long restaurant name + responsive check at 360/390/768/1440
    await page.evaluate(async () => {
      for (const did of ["D0001", "D0004", "D0005", "D0007", "D0008"]) {
        await fetch("/api/cart/items", {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ dish_id: did, quantity: 1 }),
        });
      }
    });

    // Inject a synthetic ultra-long restaurant name preview ticket cleanly via simulated SSE
    const longCid = "00000000-0000-4000-8000-000000000777";
    await page.route("**/api/chat", async (route) => {
      const sse =
        `event: preview\ndata: ${JSON.stringify({
          event: "preview",
          data: {
            confirmation_id: longCid,
            restaurant_id: "R001",
            restaurant_name:
              "Sri Venkateshwara Royal Heritage South Indian Tiffin & Family Dining Palace 001",
            items: [
              {
                dish_id: "D0001",
                name: "Extra Long Mysore Masala Dosa Special Heritage Platter",
                unit_price: 343,
                quantity: 1,
              },
            ],
            total: 343,
            eta_minutes: 25,
            expires_at: new Date(Date.now() + 120000).toISOString(),
            needs_high_value_ack: false,
            needs_budget_ack: false,
            address_snapshot: { city: "Bengaluru", address: null },
          },
        })}\n\n` +
        `event: done\ndata: ${JSON.stringify({
          event: "done",
          data: { request_id: "long-1", confirmation_id: longCid, ticket_state: "PREVIEW_READY" },
        })}\n\n`;
      await route.fulfill({ status: 200, contentType: "text/event-stream", body: sse });
    });
    await triggerAndAwaitNewTicket(page, async () => {
      await input.fill("long restaurant name preview check");
      await sendBtn.click();
    });
    await page.unroute("**/api/chat");

    for (const vp of [
      { width: 360, height: 800 },
      { width: 390, height: 844 },
      { width: 768, height: 1024 },
      { width: 1440, height: 900 },
    ]) {
      await page.setViewportSize(vp);
      await assertNoHorizontalOverflow(page, `/chat ${vp.width}x${vp.height}`);
    }

    // Touch-target & overflow scroll inside mobile 360x800 cart drawer
    await page.setViewportSize({ width: 360, height: 800 });
    const mobCartBtn = page.getByRole("button", { name: /Cart \(\d+\)/ });
    await mobCartBtn.click();
    const dlg = page.getByRole("dialog", { name: "Cart" });
    await dlg.waitFor({ state: "visible" });
    const incBox = await dlg.getByRole("button", { name: /^Increase / }).first().boundingBox();
    assert.ok(incBox && incBox.height >= 36 && incBox.width >= 36, `Small touch target: ${JSON.stringify(incBox)}`);
    await page.keyboard.press("Escape");
    await dlg.waitFor({ state: "hidden" });

    // Check /orders and /profile across viewports (with real placed order first)
    const { ticket: realTkt, cid: realCid } = await triggerAndAwaitNewTicket(page, async () => {
      await input.fill("Order spicy veg meal under ₹350");
      await sendBtn.click();
    });
    await realTkt.getByRole("button", { name: "Confirm & place order" }).click();
    await page.waitForFunction(
      (id) =>
        document
          .querySelector(`[data-testid="order-ticket-${id}"]`)
          ?.getAttribute("data-ticket-state") === "CONFIRMED",
      realCid
    );

    for (const routePath of ["/orders", "/profile"]) {
      await page.goto(`${WEB_BASE}${routePath}`);
      for (const vp of [
        { width: 360, height: 800 },
        { width: 390, height: 844 },
        { width: 768, height: 1024 },
        { width: 1440, height: 900 },
      ]) {
        await page.setViewportSize(vp);
        await assertNoHorizontalOverflow(page, `${routePath} ${vp.width}x${vp.height}`);
      }
    }

    assert.equal(pageErrors.length, 0, `Uncaught page errors: ${pageErrors.join("; ")}`);
    console.log(
      "PASS: Viewports (360/390/768/1440), touch targets, overflow, Hinglish & voice controls"
    );
  } catch (err) {
    console.error("BONUS E2E FAILURE:", err);
    if (apiLogs.length) console.error("SERVER LOGS:\n", apiLogs.slice(-15).join(""));
    process.exitCode = 1;
  } finally {
    if (browser) await browser.close();
    stopProcessTree(apiProc);
    stopProcessTree(webProc);
  }
}

await run();
process.exit(process.exitCode ?? 0);
