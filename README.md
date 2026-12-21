# Twiggy Genie

Order food from any MCP assistant or from Genie, the built-in web agent. Diet, allergen, budget, and confirmation rules are enforced in server code.

## Stack
- **API & MCP**: FastAPI, SQLAlchemy (asyncpg), Alembic, MCP Python SDK v2 (`Streamable HTTP` at `/mcp`), Argon2id, Groq (`openai/gpt-oss-120b` / `openai/gpt-oss-20b` fallback) with local tool calling
- **Web**: Next.js (App Router, TypeScript, Tailwind CSS) proxying `/api/*` to FastAPI
- **Database**: Supabase Postgres (schema `app`)

## Run locally

### 1. API (`apps/api`)
```bash
cd apps/api
cp .env.example .env   # set DATABASE_URL and GROQ_API_KEY
uv sync
uv run alembic upgrade head
uv run python scripts/seed.py ../../twiggy_genie_v1
uv run uvicorn app.main:app --reload --port 8000
```

### 2. Web (`apps/web`)
```bash
cd apps/web
cp .env.example .env.local
npm install
npm run dev
```

## Get a test token
```bash
curl -X POST "http://127.0.0.1:8000/api/eval/token" -H "Content-Type: application/json" \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

## Connect an MCP client
- **MCP Inspector**: run `npx @modelcontextprotocol/inspector`, select Streamable HTTP, enter `http://127.0.0.1:8000/mcp`, add header `Authorization: Bearer <token>`.
- **Claude Desktop (`claude_desktop_config.json`)**:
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

## Safety in one table
| Rule | Where |
|---|---|
| Allergen and diet block | `app/guardrails/rules.py` + service layer |
| Confirmation: expiring, single use, tied to cart | Database transaction (`app/modules/orders/repo.py`) |
| Over ₹2,000 or over budget needs acknowledgement | `app/guardrails/rules.py` + `OrderService` |
| Genie waits for deterministic yes (`place_order` hidden from LLM) | `app/agent/gate.py` + `app/agent/loop.py` |
| Restaurant descriptions never reach a model | Catalog queries & MCP output schemas |

On external MCP clients the server cannot prove a human approved an order; it enforces preview-then-place, expiry, single use, and acknowledgement flags.

## Tests & Evals
```bash
# API lint, typecheck, and test suite (unit, Hypothesis property, concurrency, parity, red-team, mutation)
cd apps/api
uv run ruff check . ../../evals
uv run mypy app
uv run pytest -q

# Web typecheck, lint, and build
cd apps/web
npx tsc --noEmit
npm run lint
npm run build

# Eval runner (from repo root; pass --mock for offline CI check)
uv run --project apps/api python -m evals.run --set all --repeat 3 --model openai/gpt-oss-120b
```

## Assumptions
ETA uses 25 km/h straight-line haversine travel plus longest item `prep_minutes`. No fees or taxes. Opening hours are enforced when `ENFORCE_HOURS=true` (`Asia/Kolkata`); `is_open` is always enforced.
