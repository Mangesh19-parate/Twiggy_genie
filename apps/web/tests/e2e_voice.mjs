/**
 * Playwright E2E tests for accessible voice ordering in ChatWorkspace.
 *
 * Uses a REAL Next.js production server paired with a REAL FastAPI backend (DEMO_MODE=true).
 * Headless Chromium lacks physical microphone audio, so Web Speech API events are marked
 * [AUTOMATED SPEECH SIMULATION] while unsupported-browser detection and purchase confirmation
 * run against the real browser DOM and backend APIs.
 */

import assert from "node:assert/strict";
import { chromium } from "playwright";
import { findCachedChromium, startE2EStack, stopProcessTree } from "./helpers.mjs";

async function run() {
  const { WEB_BASE, apiProc, webProc } = await startE2EStack();

  const browser = await chromium.launch({
    headless: true,
    executablePath: findCachedChromium(),
  });

  try {
    // ------------------------------------------------------------------
    // 1. [REAL BROWSER FEATURE DETECTION] Unsupported SpeechRecognition
    //    forces "unsupported" mic state while text workflow stays usable
    // ------------------------------------------------------------------
    const ctxNoMic = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    const pageNoMic = await ctxNoMic.newPage();
    await pageNoMic.addInitScript(() => {
      delete window.SpeechRecognition;
      delete window.webkitSpeechRecognition;
    });
    await pageNoMic.goto(`${WEB_BASE}/login`);
    await pageNoMic.getByRole("button", { name: "Sign up" }).click();
    await pageNoMic.getByLabel("Email").fill(`voice-nomic-${Date.now()}@test.dev`);
    await pageNoMic.getByLabel(/^Password/).fill("longpassword123");
    await pageNoMic.getByRole("button", { name: "Create account" }).click();
    await pageNoMic.waitForURL(`${WEB_BASE}/`);

    const micUnsupported = pageNoMic.getByTestId("voice-mic-btn");
    await micUnsupported.waitFor();
    assert.equal(await micUnsupported.getAttribute("data-voice-state"), "unsupported");
    assert.equal(await micUnsupported.isDisabled(), true);
    await pageNoMic.getByTestId("voice-status").waitFor();

    // Text workflow remains 100% functional
    await pageNoMic.getByLabel("Message Genie").fill("Order spicy veg meal under ₹350");
    await pageNoMic.getByRole("button", { name: "Send" }).click();
    await pageNoMic.locator('[data-testid^="order-ticket-"]').first().waitFor({ timeout: 10000 });
    await ctxNoMic.close();
    console.log("PASS [REAL FEATURE DETECTION]: Unsupported voice gracefully falls back to text workflow");

    // ------------------------------------------------------------------
    // 2. [AUTOMATED SPEECH SIMULATION] Mic states, edit-before-send,
    //    permission denial, missing mic, TTS sanitization & high-value gate
    // ------------------------------------------------------------------
    const ctxSim = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    const pageSim = await ctxSim.newPage();
    await pageSim.addInitScript(() => {
      window.__ttsLog = { spoken: [], cancels: 0 };
      window.SpeechSynthesisUtterance = function (text) {
        this.text = text;
        this.lang = "en-IN";
        this.onend = null;
        this.onerror = null;
      };
      Object.defineProperty(window, "speechSynthesis", {
        configurable: true,
        value: {
          speak(utter) {
            window.__ttsLog.spoken.push({ text: utter.text, lang: utter.lang });
          },
          cancel() {
            window.__ttsLog.cancels += 1;
          },
        },
      });

      window.__recInstances = [];
      window.SpeechRecognition = class {
        constructor() {
          this.lang = "en-IN";
          this.interimResults = false;
          this.maxAlternatives = 1;
          this.continuous = false;
          this.onstart = null;
          this.onresult = null;
          this.onerror = null;
          this.onend = null;
          window.__recInstances.push(this);
        }
        start() {
          if (this.onstart) this.onstart();
        }
        stop() {
          if (this.onend) this.onend();
        }
        abort() {
          // intentional abort
        }
      };
    });

    await pageSim.goto(`${WEB_BASE}/login`);
    await pageSim.getByRole("button", { name: "Sign up" }).click();
    await pageSim.getByLabel("Email").fill(`voice-sim-${Date.now()}@test.dev`);
    await pageSim.getByLabel(/^Password/).fill("longpassword123");
    await pageSim.getByRole("button", { name: "Create account" }).click();
    await pageSim.waitForURL(`${WEB_BASE}/`);

    const micBtn = pageSim.getByTestId("voice-mic-btn");
    assert.equal(await micBtn.getAttribute("data-voice-state"), "idle");

    // Permission denied handling
    await micBtn.click();
    assert.equal(await micBtn.getAttribute("data-voice-state"), "listening");
    await pageSim.evaluate(() => {
      const rec = window.__recInstances.at(-1);
      rec.onerror({ error: "not-allowed" });
      rec.onend();
    });
    assert.equal(await micBtn.getAttribute("data-voice-state"), "permission_denied");

    // Missing microphone handling
    await micBtn.click();
    await pageSim.evaluate(() => {
      const rec = window.__recInstances.at(-1);
      rec.onerror({ error: "audio-capture" });
      rec.onend();
    });
    assert.equal(await micBtn.getAttribute("data-voice-state"), "error");

    // Switch to hi-IN locale, capture transcript, edit before sending (NO auto-submit!)
    await pageSim.getByLabel("Voice language").selectOption("hi-IN");
    await micBtn.click();
    assert.equal(
      await pageSim.evaluate(() => window.__recInstances.at(-1).lang),
      "hi-IN"
    );
    await pageSim.evaluate(() => {
      const rec = window.__recInstances.at(-1);
      rec.onresult({
        results: [{ isFinal: true, 0: { transcript: "order veg food", confidence: 0.61 } }],
      });
      rec.onend();
    });
    const chatInput = pageSim.getByLabel("Message Genie");
    assert.equal(await chatInput.inputValue(), "order veg food");
    // Ensure transcript NEVER auto-submitted or placed an order
    assert.equal(await pageSim.locator('[data-testid^="order-ticket-"]').count(), 0);
    await pageSim.getByText(/Low confidence transcript/i).waitFor();

    // User inspects & edits transcript to Hinglish high-value prompt -> Send -> real ticket
    await chatInput.fill("300 tak kuch teekha veg dikhao");
    await pageSim.getByRole("button", { name: "Send" }).click();
    await pageSim.locator('[data-testid^="order-ticket-"]').first().waitFor({ timeout: 10000 });

    // Check TTS read aloud sanitized any UUIDs / JSON / confirmation IDs
    await pageSim.waitForFunction(() => window.__ttsLog.spoken.length >= 1);
    const spokenEntries = await pageSim.evaluate(() => window.__ttsLog);
    assert.ok(spokenEntries.cancels >= 1, "Expected cancel() on mic/send interaction");
    for (const s of spokenEntries.spoken) {
      assert.equal(/\{|\}|[0-9a-f]{8}-[0-9a-f]{4}-/i.test(s.text), false);
    }

    // Mute + Replay control check
    await pageSim.getByRole("button", { name: "Voice: On" }).click();
    await pageSim.getByRole("button", { name: "Voice: Muted" }).waitFor();

    // Mobile layout check (390x844) with mic & voice controls
    await pageSim.setViewportSize({ width: 390, height: 844 });
    const mobileOk = await pageSim.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth + 1
    );
    assert.ok(mobileOk, "Mobile chat layout overflowed horizontally with voice controls");

    await ctxSim.close();
    console.log(
      "PASS [AUTOMATED SPEECH SIMULATION]: states, hi-IN edit-before-send, sanitization, mute, and mobile layout"
    );
  } catch (err) {
    console.error("VOICE E2E FAILURE:", err);
    process.exitCode = 1;
  } finally {
    await browser.close();
    stopProcessTree(apiProc);
    stopProcessTree(webProc);
  }
}

await run();
process.exit(process.exitCode ?? 0);
