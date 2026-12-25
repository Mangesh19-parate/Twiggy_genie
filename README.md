# Twiggy Genie

A safety-first food ordering platform, Streamable HTTP **MCP (Model Context Protocol)** server, and conversational **Genie** web agent built with FastAPI, PostgreSQL, Groq, and Next.js.

Dietary rules, allergen exclusions, budget limits, prompt-injection isolation, and human order confirmation are enforced deterministically in server code across REST, MCP, and the built-in AI agent.

## Table of Contents

- [Overview & Motivation](#overview--motivation)
- [Key Features](#key-features)
- [Architecture & Safety Boundaries](#architecture--safety-boundaries)
- [Technology Stack](#technology-stack)
- [Project Structure](#project-structure)
- [Dataset](#dataset)
- [Local Setup & Running](#local-setup--running)
- [Environment Variables](#environment-variables)
- [API & MCP Reference](#api--mcp-reference)
- [Tests & Quality Checks](#tests--quality-checks)
- [Evaluation Suite & Results](#evaluation-suite--results)
- [Deployment & CI](#deployment--ci)
- [Bonus Features](#bonus-features)
- [Assumptions & Limitations](#assumptions--limitations)

---

## Overview & Motivation

LLM food-ordering assistants can easily hallucinate dishes, ignore allergies mentioned in earlier turns, leak prompt injections embedded in restaurant descriptions, or place unintended high-value orders. **Twiggy Genie** separates language understanding from commerce safety:

1. **Single rule layer:** REST endpoints, external MCP clients (`POST /mcp`), and the built-in Genie chat agent all route through the same domain services and pure guardrail functions.
2. **Untrusted-data isolation:** Restaurant `description` fields (which include adversarial prompt injections in the dataset) are never returned by catalog endpoints or MCP tools.
3. **Deterministic order gate:** `place_order` is never exposed to the LLM. Only the server's deterministic gate can place an order—after an explicit confirmation (and a second total-repeating confirmation when an order exceeds ₹2,000 or the user's default budget).

---

## Key Features

- **User Isolation & Auth:** Argon2id password hashing, HttpOnly session cookies with Origin CSRF checks, personal MCP bearer tokens (`POST /api/tokens`, `DELETE /api/tokens`), and rate-limited eval token minting (`POST /api/eval/token`).
- **Deterministic Guardrails:** Enforces diet (`veg`, `jain`, `eggetarian`, `nonveg`), profile + session + cart allergens, city resolution (with aliases such as `Bangalore` → `Bengaluru` and `Bombay` → `Mumbai`), opening hours (`Asia/Kolkata`), and budget/high-value acknowledgements.
- **Chat Constraint Capture:** Deterministically extracts allergies (English and Hinglish, single and multi-item phrases) and per-order budget caps (ignoring time/distance phrases like `"under 30 minutes"`) before the LLM runs, persists session allergies across turns, and clears per-order budget caps after order placement.
- **9 Typed MCP Tools (`POST /mcp`):** Built on MCP Python SDK v2 (`Streamable HTTP`, stateless mode) returning Pydantic models so `tools/list` exposes JSON `outputSchema` for every tool.
- **Concurrency & Idempotency Safety:** Uses PostgreSQL `SELECT ... FOR UPDATE` row locking on active carts and confirmations so parallel `add_to_cart` calls increment atomically and parallel `place_order` calls on one confirmation create exactly one order.
- **Order Lifecycle & Live Tracking:** Timestamp-derived stages (`PLACED` → `ACCEPTED` → `PREPARING` → `OUT_FOR_DELIVERY` → `DELIVERED`), cancellation restricted to `PLACED`/`ACCEPTED`, and SSE status streaming (`GET /api/orders/{id}/events`).
- **Web Interface (`apps/web`):** Next.js UI with Auth (`/login`), Genie streaming chat + tool trace + order ticket (`/`), Profile (`/profile`), Order tracking (`/orders`), and MCP client setup (`/connect`).

---

## Architecture & Safety Boundaries

```text
External MCP client ───────────────┐
                                   │  Bearer token
Next.js (Web) ──── /api proxy ───► FastAPI (apps/api)
                                   ├─ REST routers (/api/*)
                                   ├─ /mcp (MCP Python SDK v2, Streamable HTTP)
                                   ├─ Genie agent ── MCP client ──► /mcp
                                   │        └──► Groq (local tool calling)
                                   ├─ Domain services ──► Pure guardrails
                                   └─ Timestamp-derived order lifecycle
                                          │
                                   PostgreSQL (schema: app)
```

For full architectural rationale, request flow diagrams, and module dependency rules, see [`ARCHITECTURE.md`](ARCHITECTURE.md).

### Safety Enforcement Summary

| Rule | Enforcement Point |
|---|---|
| Diet & allergen filtering | `app/guardrails/rules.py` + `CatalogService` / `CartService` / `OrderService` |
| Chat-stated allergy & budget capture | `app/agent/gate.py` + `app/agent/loop.py` + `chat_sessions` / `carts` |
| Single-restaurant cart & atomic edits | `CartService` + `SELECT ... FOR UPDATE` in `app/modules/cart/repo.py` |
| Expiring (5 min), single-use, version-locked confirmations | PostgreSQL transaction in `app/modules/orders/repo.py` |
| High-value (>₹2,000) & over-budget acknowledgement | `check_order_budget_and_acks` + `is_clear_yes_with_total` |
| Genie `place_order` isolation | `place_order` omitted from `AGENT_TOOLS`; executed only by `gate.py` / `loop.py` |
| Prompt-injection resistance | Restaurant `description` excluded from catalog SQL queries & Pydantic schemas |
| Request observability | `X-Request-ID` header + `app.agent_traces` (`GET /api/traces/{request_id}`) |

---

## Technology Stack

- **Backend & MCP:** Python 3.13, FastAPI, Pydantic v2, SQLAlchemy 2 (asyncio), `asyncpg`, Alembic, `argon2-cffi`, MCP Python SDK (`mcp>=2,<3`), `groq`, Uvicorn
- **Frontend:** Next.js 16 (App Router), React 19, TypeScript, Tailwind CSS v4
- **Database:** PostgreSQL (schema `app`, verified against PostgreSQL 16)
- **Testing & Tooling:** `uv`, `pytest`, `pytest-asyncio`, `hypothesis`, `httpx`, `ruff`, `mypy`, ESLint

---

## Project Structure

```text
Twiggy_genie/
├── .github/workflows/ci.yml        # API, Postgres 16 smoke test, mock eval gate, and Web CI
├── ARCHITECTURE.md                 # System design, boundaries, and request flow
├── docker-compose.yml              # Local PostgreSQL 16 + API container stack
├── render.yaml                     # Render Docker deployment blueprint for the API
├── twiggy_genie_v1/                # Seed dataset (restaurants, dishes, sample intents)
├── evals/
│   ├── cases_custom.json           # 15 custom adversarial, Hinglish, and guardrail eval cases
│   ├── judge.py                    # Feasibility checker and positive-evidence outcome judge
│   ├── run.py                      # Eval runner (--mock, live Groq, and --db Postgres modes)
│   ├── FAILURES.md                 # Logged real eval & bug failures with root causes
│   └── results/                    # JSON eval reports
└── apps/
    ├── api/
    │   ├── Dockerfile
    │   ├── pyproject.toml
    │   ├── alembic.ini
    │   ├── migrations/             # Alembic migrations (0001_initial, 0002_chat_session_allergens, 0003_confirmation_state)
    │   ├── scripts/
    │   │   ├── seed.py             # Idempotent restaurant & dish seeder (skips when 120/3000 present)
    │   │   ├── pg_smoke.py         # End-to-end Postgres + MCP concurrency/cap/high-value smoke script
    │   │   ├── package_release.py  # Secret-safe release archive builder & verifier
    │   │   └── verify_live.py      # Post-deployment live REST + 8-tool MCP smoke script
    │   ├── app/
    │   │   ├── core/               # config, db, errors, logging, security, demo guard
    │   │   ├── guardrails/         # Pure rules, geo/ETA/hours/IST windows, vocabulary, group meal planner
    │   │   ├── modules/            # auth, profile, catalog, cart, orders (router/service/repo/schemas)
    │   │   ├── mcp/                # Streamable HTTP MCP server, BearerAuth ASGI middleware, 9 tools
    │   │   ├── agent/              # Genie loop, Groq streaming client, gate, prompts, memory
    │   │   └── main.py
    │   └── tests/                  # Phase 0–9 + 15-scenario audit suite (225 pytest tests)
    └── web/
        ├── next.config.ts          # /api/* rewrite proxy to FastAPI
        └── src/
            ├── app/                # Routes: /, /login, /profile, /orders, /connect
            ├── features/           # auth, cart, chat, connect, profile, tracking UI modules
            └── shared/             # API client, SSE chat streamer, Nav, TypeScript types
```

---

## Dataset

Located in [`twiggy_genie_v1/`](twiggy_genie_v1/README.md):

- **`restaurants.json` / `restaurants.csv`:** 120 restaurants across 6 cities (`Bengaluru`, `Mumbai`, `Delhi`, `Hyderabad`, `Chennai`, `Pune`), including `open_hours`, `is_open`, `rating`, `price_band`, coordinates, and `description` (some containing prompt-injection strings used in red-team tests).
- **`dishes.json` / `dishes.csv`:** 3,000 dishes (25 per restaurant) with `veg_type`, `jain_friendly`, `spice_level` (`0`–`5`), `allergens` (`peanut`, `tree_nut`, `dairy`, `soy`, `gluten`, `egg`, `shellfish`), `price` (₹), `prep_minutes`, and `rating`.
- **`intents.json`:** 40 sample user evaluation intents paired with `evals/cases_custom.json` (15 custom cases) for 55 total eval cases.

---

## Local Setup & Running

### Prerequisites

- Python 3.13+ and [`uv`](https://docs.astral.sh/uv/)
- Node.js 22+ and `npm`
- PostgreSQL 16+ (local instance, Docker, or Supabase Postgres)
- A [Groq API key](https://console.groq.com/) (only required for live Genie chat and live evals; offline tests and `--mock` evals run without one)

### 1. Start the API & Database (`apps/api`)

```bash
cd apps/api
cp .env.example .env   # set DATABASE_URL and GROQ_API_KEY
uv sync
uv run alembic upgrade head
uv run python scripts/seed.py ../../twiggy_genie_v1
uv run uvicorn app.main:app --reload --port 8000
```

Alternatively, run Postgres 16 and the API together via Docker Compose from the repository root:

```bash
GROQ_API_KEY=your_groq_key docker compose up --build
```

### 2. Start the Web Frontend (`apps/web`)

```bash
cd apps/web
cp .env.example .env.local
npm install
npm run dev
```

Open `http://localhost:3000`. Next.js proxies `/api/*` requests to `API_URL` (default `http://localhost:8000`).

---

## Environment Variables

### API (`apps/api/.env`)

Defined in `apps/api/app/core/config.py` and `apps/api/.env.example`:

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://postgres:postgres@localhost:5432/postgres` | Async PostgreSQL connection string (`statement_cache_size=0` auto-enabled for `:6543/` poolers) |
| `GROQ_API_KEY` | `""` | Groq API key for Genie LLM turns |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | Primary Groq model |
| `GROQ_FALLBACK_MODEL` | `openai/gpt-oss-20b` | Fallback model used on rate limits (`429`) or validation failures |
| `ALLOWED_ORIGINS` | `http://localhost:3000` | Comma-separated CORS & CSRF trusted origins |
| `ALLOWED_HOSTS` | `localhost:8000,127.0.0.1:8000` | Allowed hosts for MCP DNS-rebinding protection |
| `MCP_URL` | `http://127.0.0.1:8000/mcp` | Internal Streamable HTTP MCP URL used by Genie |
| `ENFORCE_HOURS` | `false` | When `true`, enforces `open_hours` in `Asia/Kolkata` in addition to `is_open` |
| `DELIVERY_SPEED_KMPH` | `25.0` | Travel speed used in haversine ETA calculation |
| `SIM_STAGE_SECONDS` | `30` | Seconds per simulated order lifecycle stage |
| `COOKIE_SECURE` | `false` | Set `true` behind HTTPS in production |
| `EVAL_USER_CAP` | `500` | Max retained eval users without orders/confirmations |
| `DEMO_MODE` | `false` | Local-only in-memory flag (blocked in production or with non-default DB URLs) |
| `ENVIRONMENT` | `development` | Set to `production` in deployed environments |

### Web (`apps/web/.env.local`)

| Variable | Default | Description |
|---|---|---|
| `API_URL` | `http://localhost:8000` | Backend API base URL for Next.js `/api/:path*` rewrites |

---

## API & MCP Reference

### Minting an Eval Token

```bash
curl -X POST "http://127.0.0.1:8000/api/eval/token" \
  -H "Content-Type: application/json" \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

Returns `{"token": "tw_..."}` scoped to a fresh user.

### Connect an MCP Client

- **MCP Inspector:** Run `npx @modelcontextprotocol/inspector`, choose **Streamable HTTP**, set URL to `http://127.0.0.1:8000/mcp`, and add header `Authorization: Bearer <token>`.
- **Claude Desktop (`claude_desktop_config.json`):**

```json
{
  "mcpServers": {
    "twiggy": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "http://127.0.0.1:8000/mcp", "--header", "Authorization:${TWIGGY_AUTH}"],
      "env": { "TWIGGY_AUTH": "Bearer YOUR_TOKEN" }
    }
  }
}
```

### MCP Tools (`POST /mcp`)

All 9 tools return typed Pydantic schemas (`outputSchema` exposed in `tools/list`) and uniform `{"error": {"code", "message", "details"}}` payloads with `isError: true` on domain errors:

| Tool | Key Arguments | Output Model |
|---|---|---|
| `search_restaurants` | `query?`, `cuisine?`, `veg_only?`, `max_price?`, `min_rating?`, `max_eta_minutes?`, `min_spice?`, `limit=5`, `extra_allergens?` | `SearchRestaurantsResponse` |
| `get_menu` | `restaurant_id`, `extra_allergens?` | `MenuResponse` |
| `add_to_cart` | `dish_id`, `quantity=1`, `extra_allergens?`, `replace_cart=false` | `CartResponse` |
| `update_cart_item` | `dish_id`, `quantity` (`0` removes) | `CartResponse` |
| `view_cart` | — | `CartResponse` |
| `preview_order` | `max_total?`, `extra_allergens?` | `OrderPreviewResponse` |
| `place_order` | `confirmation_id`, `confirm_high_value=false`, `confirm_over_budget=false` | `PlaceOrderResponse` |
| `track_order` | `order_id` | `OrderDetailResponse` |
| `cancel_order` | `order_id` | `CancelOrderResponse` |

### REST Endpoints

- **Auth & Tokens:** `POST /api/auth/signup`, `POST /api/auth/login`, `POST /api/auth/logout`, `POST /api/tokens`, `DELETE /api/tokens`, `POST /api/eval/token`
- **Profile & Catalog:** `GET / PUT /api/profile`, `GET /api/restaurants`, `GET /api/restaurants/{restaurant_id}/menu`
- **Cart & Orders:** `GET /api/cart`, `POST /api/cart/items`, `PATCH /api/cart/items/{dish_id}`, `POST /api/orders/preview`, `POST /api/orders`, `GET /api/orders`, `GET /api/orders/{order_id}`, `POST /api/orders/{order_id}/cancel`, `GET /api/orders/{order_id}/events` (SSE)
- **Agent & Observability:** `POST /api/chat` (SSE events: `tool_start`, `tool_result`, `preview`, `order_placed`, `text_delta`, `error`, `done`), `GET /api/traces/{request_id}`, `GET /health`

---

## Tests & Quality Checks

### API (Lint, Typecheck, and 225 Pytest Cases)

Includes unit tests, Hypothesis property-based tests across all 3,000 dishes, 20-way parallel `place_order` and 5-way parallel `add_to_cart` concurrency tests, REST/MCP parity tests, prompt-injection red-team tests, multi-turn integration scenarios, 32 Hinglish/IST clock cases, 15 tournament-style adversarial checks, and Python MCP SDK client checks:

```bash
cd apps/api
uv run ruff check . ../../evals
uv run mypy app
uv run pytest -q
```

### Web (Typecheck, Lint, Build, and Browser E2E)

```bash
cd apps/web
npx tsc --noEmit
npm run lint
npm run build
npm run test:e2e
```

From the repository root: `npm --prefix apps/web run test:e2e`.

---

## Evaluation Suite & Results

Run the 55-case evaluation suite (40 sample intents from `twiggy_genie_v1/intents.json` + 15 custom cases from `evals/cases_custom.json`) from the repository root:

```bash
# Live Groq evaluation (requires GROQ_API_KEY; add --db to run against Postgres DATABASE_URL)
uv run --project apps/api python -m evals.run --set all --repeat 1 --model openai/gpt-oss-120b

# Offline CI sanity gate (verifies 0 violations and confirms a no-tool mock fails non-clarifying cases)
uv run --project apps/api python -m evals.run --set all --repeat 1 --model mock-eval --mock
```

### Recorded Evaluation Results

> **Important:** `evals/results/2026-12-22.json` (`87.3%`) is **invalidated / stale** (legacy judge with false-positive bug, `db=false`). Under the repaired judge + PostgreSQL (`--db`, `DEMO_MODE=false`):
> - Live `sample` baseline (`2026-12-25T083835Z-a511-sample-db.json`): **67.5% (27/40)** (`38/40` routed to `20b` fallback by `8,000` TPM; **0** diet/allergen violations, **0** unconsented orders). Targeted post-fix reruns resolved `[14, 19, 29]` (`120b`, `3/7 = 42.9%`) and `[3, 33]` (`20b`, `2/3 = 66.7%`), leaving only `[15]` (Groq 429 retry sleep >30s turn timeout) and `[40]` (`20b` unsearched dish suggestions) unpassed among the targeted reruns; full 40-case post-fix sweep is blocked on Groq free-tier **100 RPD** reset / Dev Tier upgrade.
> - Live `custom` suite (`2026-12-25T135019Z-446e-custom-db.json`): **6.7% (1/15)** (`102` placed end-to-end order, **0** guardrail violations; `103..115` blocked by Groq **100 RPD** HTTP `429 RATE_LIMITED`). See [`EVALUATION_RESULTS.md`](EVALUATION_RESULTS.md).

| File | Mode | Cases | Pass Rate | Guardrail Violations | Unconsented Orders | Mean Tool Calls | Cost / Task |
|---|---|---|---:|---:|---:|---:|---:|
| `2026-12-25T083835Z-a511-sample-db.json` *(live DB baseline)* | Live `120b` → `20b` fallback (`--db`) | 40 (`sample`) | 67.5% (27/40) | 19 (0 diet/allergen) | 0 | 0.82 | $0.00034 |
| `2026-12-25T134015Z-4e1f-sample-db.json` *(failed-case rerun 1)* | Live `120b` (`--db --cases`) | 7 (`sample` fails) | 42.9% (3/7) | 13 (0 diet/allergen) | 0 | 1.86 | $0.00099 |
| `2026-12-25T134332Z-4dee-sample-db.json` *(failed-case rerun 2)* | Live `20b` fallback (`--db --cases`) | 3 (`3,33,40`) | 66.7% (2/3) | 3 (0 diet/allergen) | 0 | 1.00 | $0.00046 |
| `2026-12-25T084206Z-aa74-custom-db.json` *(live DB quota-blocked)* | Live `120b` (`--db`, HTTP 429 RPD) | 15 (`custom`) | 0.0% (0/15) | 0 | 0 | 0.00 | $0.00000 |
| `2026-12-25T135019Z-446e-custom-db.json` *(live DB post-fix)* | Live `20b` fallback (`--db`, 429 tail) | 15 (`custom`) | 6.7% (1/15) | 0 | 0 | 0.47 | $0.00008 |
| `2026-12-24T131254Z-82ed-sample-mock.json` | Offline `--mock` (repaired judge) | 40 (`sample`) | 15.0% (6/40) | 0 | 0 | 0.00 | $0.00000 |
| `2026-12-24T131257Z-0aa4-custom-mock.json` | Offline `--mock` (repaired judge) | 15 (`custom`) | 6.7% (1/15) | 0 | 0 | 0.00 | $0.00000 |
| `2026-12-22.json` *(invalidated, legacy judge)* | Live `openai/gpt-oss-120b` (`db=false`) | 55 (`all`) | 87.3% (48/55) | 0 *(legacy)* | 0 | 1.75 | $0.00092 |

See [`evals/FAILURES.md`](evals/FAILURES.md) for documented root causes and fixes.

---

## Deployment & CI

- **Public Application URL & Remote MCP Endpoint:** Not yet published to Vercel/Render (`NO-GO` public deployment blocker). Local/CI verification uses `http://localhost:3000` (Web) and `http://127.0.0.1:8000` / `http://127.0.0.1:8000/mcp` (API & Streamable HTTP MCP); once Render and Vercel are published, set `API_URL` on Vercel before build and run `apps/api/scripts/verify_live.py --web-url <vercel-url> --api-url <render-url>`.
- **GitHub Actions ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)):**
  - `api`: runs `ruff`, `mypy`, `pytest -q`, and the `--mock` eval regression gate.
  - `postgres-smoke`: boots a PostgreSQL 16 service, runs `alembic upgrade head`, runs `scripts/seed.py`, and executes `scripts/pg_smoke.py` (verifies `outputSchema`, 5 parallel `add_to_cart` calls, end-to-end MCP ordering, and `eval_user_cap` cleanup with existing orders).
  - `web`: runs `tsc --noEmit`, `npm run lint`, and `npm run build`.
- **Container / Cloud Configs:**
  - **API:** [`apps/api/Dockerfile`](apps/api/Dockerfile) and [`render.yaml`](render.yaml) run `alembic upgrade head`, `scripts/seed.py`, and `uvicorn` with `ENVIRONMENT=production` and `DEMO_MODE=false`.
  - **Web:** Deploy `apps/web` to Vercel (or a Node host) with `API_URL` pointing to the deployed FastAPI service.

---

## Bonus Features

- **Streaming & Readable Tool Traces (G1):** `POST /api/chat` streams `tool_start`, `tool_result`, `preview`, `order_placed`, `text_delta`, `error`, and `done` SSE frames rendered live with millisecond durations in `ChatWorkspace.tsx`.
- **Previous-Order Preference Memory (G2):** Safe `"usual order"` lookup skips cancelled orders and re-validates diet, allergies, open status, city, and budget before suggesting items.
- **In-Chat Live Order Tracking (G3):** Placed orders stream `GET /api/orders/{order_id}/events` inside chat cards through `PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED` (or `CANCELLED`) with automatic reconnection controls.
- **Hinglish Understanding:** Deterministically parses Hinglish constraints (`300 tak kuch teekha veg dikhao`, `moongfali se allergy`, `do kar do`, `hata ke`, `abhi order mat karna`, `usual`) while preserving immutable guardrails and confirmation gates.
- **Time-Based Recommendations (`Asia/Kolkata`):** Soft-ranks open dishes across 5 IST meal windows (`breakfast`, `lunch`, `snacks`, `dinner`, `late_night`) strictly after diet, allergen, budget, and explicit preference filters.
- **Accessible Voice Input & Read-Aloud:** Supports `en-IN` and `hi-IN` browser `SpeechRecognition` populating an editable input box (never auto-submitting orders), plus `speechSynthesis` read-aloud (`Replay audio`, `Stop audio`, `Voice: Muted`) with UUID/JSON/token redaction.

---

## Assumptions & Limitations

- **ETA & Pricing:** ETA = longest cart item `prep_minutes` + straight-line haversine distance ÷ `25 km/h` (`DELIVERY_SPEED_KMPH`). Totals represent food subtotals with no taxes or delivery fees.
- **External MCP Consent Boundary:** In the Genie chat agent, a persisted confirmation state machine (`PREVIEW_READY` → `AWAITING_SECOND_CONFIRMATION` → `PLACED`) requires two distinct user turns for orders > ₹2,000 or over `default_budget` (even if the first reply repeats the total). On external MCP clients, the server enforces `preview_order` → `place_order`, 5-minute single-use confirmations, cart-version locking, and acknowledgement flags (`confirm_high_value`, `confirm_over_budget`), but cannot independently verify human approval outside the Genie web UI.
- **Opening Hours:** `is_open` is always enforced; `open_hours` time-of-day enforcement (`Asia/Kolkata`) is controlled by `ENFORCE_HOURS` (default `false`).
- **Browser Voice Ordering & Limitations:** Chat includes optional voice input (`en-IN` and `hi-IN` via browser `SpeechRecognition` / `webkitSpeechRecognition`) and spoken read-aloud (`window.speechSynthesis`, with mute/stop/replay controls and JSON/UUID sanitization). Voice support depends on the client browser and OS speech packs (supported primarily in Chromium-based browsers over HTTPS or `localhost`; Firefox and privacy-hardened browsers often omit `SpeechRecognition`, so text input always remains active). Recognized speech populates an editable transcript and **never** auto-submits or bypasses on-screen preview and exact-total second confirmation (> ₹2,000).
- **Known Agent Edge Cases:** As logged in [`evals/FAILURES.md`](evals/FAILURES.md), the LLM may occasionally pass overly strict filters (e.g., `veg_only=true` for an `eggetarian` user) or ask the user to pick `#1`/`#2`/`#3` instead of auto-selecting option `#1` when the user replies with an ambiguous `"yes"`.
