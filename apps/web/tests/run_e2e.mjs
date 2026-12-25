/**
 * Unified cross-platform E2E browser test runner (`npm --prefix apps/web run test:e2e`).
 */

import { spawnSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SUITES = [
  "e2e_ticket_states.mjs",
  "e2e_g1_g2_g3.mjs",
  "e2e_voice.mjs",
  "e2e_bonus_acceptance.mjs",
];

for (const suite of SUITES) {
  console.log(`\n=== Running ${suite} ===`);
  const res = spawnSync(process.execPath, [path.join(__dirname, suite)], {
    stdio: "inherit",
  });
  if (res.status !== 0) {
    process.exit(res.status ?? 1);
  }
}
console.log("\nALL E2E BROWSER SUITES PASSED.");
