# Architecture

## Overview
```
External MCP client ───────────────┐
                                   │  bearer token
Next.js (Vercel) ── /api proxy ──► FastAPI (one process)
                                   ├─ REST routers
                                   ├─ /mcp  (MCP Python SDK v2, Streamable HTTP)
                                   ├─ Genie agent ── MCP client ──► /mcp
                                   │        └──► Groq (tool calling)
                                   ├─ services ──► guardrails
                                   └─ order status
                                          │
                                   Supabase Postgres
```

## Decisions
| Decision | Reason | Cost |
|---|---|---|
| One API process | One place for rules, simple deploy | Cannot scale parts separately |
| Rules only in services | REST, MCP and agent cannot diverge | Adapters must stay thin |
| Genie calls its own `/mcp` | Meets "same tools" and tests MCP on every chat | One extra local hop |
| Groq **local** tool calling | Our code decides which tools run | We write the loop |
| Not Groq remote MCP | Groq would execute tools itself, so Genie could not gate `place_order` | None that matters here |
| Own auth, Supabase as Postgres only | The eval contract needs tokens minted on demand | We own password security |
| Status derived from timestamps | A restart loses nothing | Not a real event queue |

## Layout
```
twiggy-genie/
├── apps/
│   ├── api/
│   │   ├── app/
│   │   │   ├── core/          config, db, errors, logging, security
│   │   │   ├── modules/
│   │   │   │   ├── auth/      router.py service.py repo.py schemas.py
│   │   │   │   ├── profile/
│   │   │   │   ├── catalog/
│   │   │   │   ├── cart/
│   │   │   │   └── orders/
│   │   │   ├── guardrails/    pure functions, no I/O
│   │   │   ├── mcp/           server.py auth.py tools/
│   │   │   ├── agent/         loop.py llm.py gate.py prompts.py memory.py
│   │   │   └── main.py
│   │   ├── migrations/        Alembic
│   │   ├── scripts/seed.py
│   │   └── tests/
│   └── web/src/
│       ├── app/               routes only
│       ├── features/          auth profile chat cart tracking
│       └── shared/
├── evals/
├── twiggy_genie_v1/
├── ARCHITECTURE.md
└── README.md
```
Dependency direction: `router/tool → service → repo`, and `service → guardrails`. Guardrails import nothing from the app except types.

## Request flow: an order in Genie
1. User message reaches `agent/loop.py`.
2. Order gate checks first: is there a pending preview, and is this message a clear yes?
3. Otherwise Groq gets the history and the tool list **without `place_order`**.
4. Tool calls go through the MCP client to `/mcp`, then into services.
5. `preview_order` stores a pending confirmation on the chat session.
6. On yes, `gate.py` calls `place_order`. The model is not involved.

## Constraint capture
A limit the model forgets to pass is not enforced, so Genie does not rely on the model alone. Before the model runs, `agent/gate.py` scans the user's text for "under ₹N" and allergy statements. It stores them (`chat_sessions.request_max_total`, `chat_sessions.extra_allergens`, `carts.extra_allergens`) and adds them to tool calls itself. On external MCP clients only the profile and the arguments the client sends can be enforced.

## Agent loop limits
- At most 8 attempted tool calls per turn (including invalid, malformed JSON, and schema-rejected calls) and 3 invalid retries, with a 45s turn timeout and 10-round loop cap.
- Structured conversation state (`active_restaurant`, `selected_items`, `recent_recommendations`, `preferred_language`) is stored cleanly in `app.chat_sessions.summary`; cart and constraints are always re-read from server state.
- `GroqLLMClient.stream_complete` forwards real incremental text chunks over SSE without fake timers.
- Uncertain `place_order` network errors never auto-retry; `_reconcile_uncertain_placement` checks `app.orders` by `confirmation_id` and unconsumed confirmation state before allowing another attempt.

## Mounting MCP
```python
from contextlib import asynccontextmanager
from fastapi import FastAPI
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("twiggy-genie")
mcp_app = mcp.streamable_http_app(stateless_http=True)  # also pass transport_security in prod

@asynccontextmanager
async def lifespan(app: FastAPI):
    async with mcp.session_manager.run():
        yield

app = FastAPI(lifespan=lifespan)
# register REST routers first, then:
app.mount("/", BearerAuth(mcp_app))  # serves /mcp
```
`BearerAuth` is our ASGI middleware: it resolves the token and puts `user_id` in a context variable. Test it with concurrent users.

## Security boundaries
| Untrusted input | Control |
|---|---|
| Restaurant descriptions | Never returned by MCP tools |
| Tool arguments from any model | Pydantic validation, then service rules |
| `user_id` | Taken from the token only |
| Delivery address | Profile only; no tool can set it |
| Chat text | Cannot loosen profile constraints |
| "Yes" | Deterministic matcher in code; orders > ₹2,000 or over budget require a second explicit yes repeating the total |
| `ALLOWED_HOSTS` | Auto-includes platform `PORT` internal `MCP_URL` netloc (`127.0.0.1:$PORT`) alongside configured public API hostnames |
| Migrations & seed | `migrations/versions/0003_confirmation_state.py` persists `confirmation_stage` and `pending_cart_version`; `seed.py` skips re-upsert when `(120, 3000)` catalog rows already exist |

## Limit to be honest about
On an external MCP client the server cannot prove that a human approved anything. It enforces preview-then-place, expiry, single use, cart-version locking and acknowledgement flags, whereas Genie additionally enforces a server-persisted two-step confirmation state machine (`PREVIEW_READY` → `AWAITING_SECOND_CONFIRMATION` → `PLACED`) for > ₹2,000 or over-budget orders. It does not enforce human consent for external MCP clients.

## Observability
Every request has a `request_id`. Each agent turn stores model, tokens, latency, tool names, error codes and outcome in `agent_traces`. Never log passwords, tokens or full addresses.
