# Twiggy Genie

Order food from any MCP assistant or from Genie, the built-in web agent. Diet, allergen, budget and confirmation rules are enforced in server code.

> **Status: planned. Not yet built or deployed.** Fill in the placeholders only with real values.

- Web: `TODO`
- MCP endpoint: `TODO/mcp`
- Demo video: `TODO`

## Stack
Next.js, FastAPI, Supabase Postgres, MCP Python SDK v2, Groq (`openai/gpt-oss-120b`) with local tool calling.

## Get a test token
```bash
curl -X POST "$API/api/eval/token" -H "Content-Type: application/json" \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

## Connect a client
**MCP Inspector:** run `npx @modelcontextprotocol/inspector`, choose Streamable HTTP, enter `$API/mcp`, add header `Authorization: Bearer <token>`.

**Claude custom connector:** add the URL, then under request headers add `Authorization` with value `Bearer <token>`.

**Claude Desktop fallback (`claude_desktop_config.json`):**
```json
{"mcpServers":{"twiggy":{"command":"npx",
  "args":["-y","mcp-remote","https://YOUR_API/mcp","--header","Authorization:${TWIGGY_AUTH}"],
  "env":{"TWIGGY_AUTH":"Bearer YOUR_TOKEN"}}}}
```
Then ask: "Something spicy under ₹300 in 30 minutes, no peanuts."

## Safety in one table
| Rule | Where |
|---|---|
| Allergen and diet block | Service layer |
| Confirmation: expiring, single use, tied to cart | Database transaction |
| Over ₹2,000 or over budget needs acknowledgement | Service layer |
| Genie waits for yes | Agent code |
| Restaurant descriptions never reach a model | MCP output schemas |

On external MCP clients the server cannot prove a human approved an order.

## Eval results
Not yet measured.

| Model | Cases | Success | Violations | Tool calls | p50 / p95 | Cost per task |
|---|---|---|---|---|---|---|
| TODO | | | | | | |

## Assumptions
ETA uses 25 km/h straight-line travel. No fees or taxes. Opening hours are enforced only when `ENFORCE_HOURS=true`; `is_open` is always enforced.

## Docs
[Architecture](ARCHITECTURE.md) · [PRD](docs/PRD.md) · [Design](docs/DESIGN.md) · [Features](docs/FEATURES.md) · [Database](docs/DATABASE.md) · [API](docs/API.md) · [Auth](docs/AUTH.md) · [Setup](docs/SETUP.md) · [Testing](docs/TESTING.md) · [Debugging](docs/DEBUGGING.md) · [Plan](docs/PLAN.md)
