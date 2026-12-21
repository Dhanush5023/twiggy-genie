# Twiggy Genie

Food ordering commerce API, remote Streamable HTTP MCP server (`/mcp`), deterministic safety guardrails, and multi-turn web chat agent — built for **India AI Open Round 2 (AI Engineer — Build)**.

- **Live Deployment**: [https://twiggy-genie-uw9h.onrender.com](https://twiggy-genie-uw9h.onrender.com)
- **Live MCP Endpoint**: `https://twiggy-genie-uw9h.onrender.com/mcp` (`Authorization: Bearer <token>`)
- **Eval Token Endpoint**: `POST https://twiggy-genie-uw9h.onrender.com/api/eval/token`
- **API Docs**: [https://twiggy-genie-uw9h.onrender.com/docs](https://twiggy-genie-uw9h.onrender.com/docs)
- **Health / Readiness**: [https://twiggy-genie-uw9h.onrender.com/health](https://twiggy-genie-uw9h.onrender.com/health)

## Key Features

- **Exact Evaluation Contract**: `POST /api/eval/token` creates a fresh user with the supplied dietary profile and returns `{"token": "..."}`. Tokens are opaque (`twg_...`), stored **only as SHA-256 hashes**, expire cleanly, and support revocation.
- **Commerce API (`/api/*`)**: auth (`register`, `login`, `logout`), profiles, delivery addresses, restaurant/menu filtering with Haversine distance + prep-time ETA, user-scoped carts (exact `Decimal` INR totals), order preview/placement, deterministic lifecycle simulator (`PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`), and safe cancellation.
- **Real Remote MCP Server (`/mcp`)**: built with the official Python MCP SDK (`mcp 2.4.0`, `MCPServer`) using **Streamable HTTP** (`stateless_http=True`, `json_response=True`) and Bearer auth. Exposes **exactly** the 8 required business tools with typed input & output schemas:
  `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`.
- **Code-Enforced Guardrails**: `veg`, `jain`, `eggetarian`, and `nonveg` diet enforcement, alias-normalized allergen blocking (`peanuts` → `peanut`, `tree nuts` → `tree_nut`, etc.), closed-restaurant blocking (`add_to_cart`, `preview_order`, `place_order`), `> ₹2,000` secondary confirmation gate, atomic single-use `confirmation_id` consumption preventing concurrent double placement, profile-change invalidation, and structural immunity to prompt injections (`R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`, and unseen text).
- **Deterministic Genie Agent & Responsive Web Chat (`/`)**: executes **solely through the real `/mcp` endpoint** using the user's Bearer token (zero DB shortcuts), supports multi-turn edits (`"make it two"`, `"swap it for something less spicy"`), clarifying questions on ambiguous requests, two-step confirmation for orders above `₹2,000`, honest unavailable-in-city explanations, live cart panel, active order simulator button, and visible MCP tool-call trace. Runs without an API key; includes a pluggable `LLMAdapter` interface (`app/agent/llm_adapter.py`).

---

## Quick Start

### 1. Environment Setup

**Windows PowerShell**
```powershell
cd C:\Users\Hp\.gemini\antigravity\scratch\twiggy-genie
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

**macOS / Linux (bash/zsh)**
```bash
cd twiggy-genie
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

### 2. Environment Variables (`.env.example`)

| Variable | Default / Example | Required in Prod? | Purpose |
|---|---|---|---|
| `APP_ENV` | `development` / `production` | Yes | Enables fail-closed production checks when `production` |
| `SECRET_KEY` | placeholder (`>= 32` chars in prod) | **Yes** | Server refuses startup if missing/placeholder/short in prod |
| `DATABASE_URL` | `sqlite:///./twiggy_genie.db` | **Yes** (PostgreSQL) | `postgres://` and `postgresql://` auto-normalize to `postgresql+psycopg://` |
| `ALLOW_SQLITE_IN_PROD` | unset | No | Explicitly overrides SQLite refusal in production (not recommended) |
| `TOKEN_TTL_HOURS` | `24` | No | Standard auth token lifetime |
| `EVAL_TOKEN_TTL_HOURS` | `24` | No | `/api/eval/token` lifetime |
| `CONFIRMATION_TTL_SECONDS` | `300` | No | `preview_order` confirmation ID TTL (5 min) |
| `HIGH_VALUE_THRESHOLD_INR` | `2000.00` | No | Secondary confirmation threshold |
| `DELIVERY_FEE_INR` | `29.00` | No | Flat delivery fee (`Decimal`) |
| `ORDER_STEP_SECONDS` | `15` | No | Simulated lifecycle auto-advance interval (`0` disables auto-advance) |
| `DATASET_PATH` | `./dataset/twiggy_genie_v1` | No | Default source for dataset CLI scripts |
| `LLM_PROVIDER` | `none` | No | Optional (`openai`, `groq`, `openrouter`, `gemini`); unused in deterministic mode |
| `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` | blank | No | Optional external LLM credentials |
| `TEST_POSTGRES_URL` | blank | No | Enables `tests/test_postgres_optional.py` |

### 3. Database Migrations (Alembic)

**Windows PowerShell**
```powershell
.\.venv\Scripts\alembic.exe upgrade head
```

**macOS / Linux**
```bash
alembic upgrade head
```

Reversibility (`upgrade head` → `downgrade base` → `upgrade head`) is verified automatically in `tests/test_security_and_readiness.py`.

### 4. Inspect and Import the Official Dataset

Place `twiggy_genie_v1/` (or `twiggy_genie_v1.zip`) in `./dataset/` (git-ignored).

**Windows PowerShell**
```powershell
.\.venv\Scripts\python.exe scripts\inspect_dataset.py --path .\dataset\twiggy_genie_v1 --strict-official
.\.venv\Scripts\python.exe scripts\import_dataset.py --path .\dataset\twiggy_genie_v1 --strict-official
```

**macOS / Linux**
```bash
python scripts/inspect_dataset.py --path ./dataset/twiggy_genie_v1 --strict-official
python scripts/import_dataset.py --path ./dataset/twiggy_genie_v1 --strict-official
```

Both scripts also accept `--path ./dataset/twiggy_genie_v1.zip` (with zip-slip path traversal rejection) and `--csv`. Re-running `import_dataset.py` is transactional and idempotent (`0` inserted, `120` restaurants updated, `3,000` dishes updated on re-import, preserving users, carts, and orders).

### 5. Start the Server

**Windows PowerShell**
```powershell
.\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000 --reload
```

**macOS / Linux**
```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

- **Genie Web Chat**: `http://127.0.0.1:8000/`
- **Swagger API Docs**: `http://127.0.0.1:8000/docs`
- **Health / Readiness**: `http://127.0.0.1:8000/health` (`ok` when DB + catalog ready, `degraded` if catalog empty, `503` if DB unreachable)
- **MCP Endpoint (Streamable HTTP)**: `http://127.0.0.1:8000/mcp`

---

## Eval Token & MCP Client Usage

### Get a Bearer Token (`POST /api/eval/token`)

**Windows PowerShell**
```powershell
$resp = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/eval/token" `
  -ContentType "application/json" `
  -Body '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
$token = $resp.token
```

**curl**
```bash
curl -s -X POST http://127.0.0.1:8000/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
# -> {"token":"twg_..."}
```

### MCP Client (`mcp 2.x` Python SDK)

> **Note:** `httpx2` is **not** a typo — `mcp >= 2.0` (`mcp 2.4.0`) installs and requires `httpx2.AsyncClient` for `streamable_http_client()`.

```python
import asyncio, httpx2  # required HTTP client dependency of mcp>=2.0
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

async def main(token: str):
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as hc:
        async with streamable_http_client("http://127.0.0.1:8000/mcp", http_client=hc) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                tools = await session.list_tools()
                print([t.name for t in tools.tools])
                res = await session.call_tool("get_menu", {"restaurant_id": "R001"})
                print(res.structured_content)

asyncio.run(main("twg_..."))
```

For Claude Desktop, Cursor, or MCP Inspector: configure Streamable HTTP URL `<BASE_URL>/mcp` with header `Authorization: Bearer <token>`.

### Exact 8 MCP Tools

1. `search_restaurants` — city/cuisine/diet/allergen/price/spice/rating/ETA/open filters.
2. `get_menu` — restaurant menu by ID (`R001`–`R120`) with user safety filtering and ETA.
3. `add_to_cart` — guardrail-enforced add (`veg`, `jain`, `eggetarian`, `nonveg`, allergens, open check, `replace_cart`).
4. `view_cart` — user-scoped cart with exact `Decimal` totals and budget/high-value flags.
5. `preview_order` — validates cart and returns single-use, 5-minute `confirmation_id` bound to user + cart hash.
6. `place_order` — atomically consumes `confirmation_id`, revalidates all guardrails, requires `confirm_high_value=true` above `₹2,000`.
7. `track_order` — returns user-owned order status, remaining ETA, and transition history.
8. `cancel_order` — cancels user-owned order in `PLACED`, `ACCEPTED`, or `PREPARING` status.

---

## Testing, Linting & Evaluations

```powershell
.\.venv\Scripts\ruff.exe check app scripts tests alembic
.\.venv\Scripts\python.exe -m pytest -v
node --test tests/js/ui_utils.test.cjs
.\.venv\Scripts\python.exe scripts\run_adversarial_eval.py
.\.venv\Scripts\python.exe scripts\run_evals.py --output evals\eval_results.json
```

**Latest verified results (`2026-12-21`):**
- **Ruff**: `All checks passed!` (exit `0`).
- **Pytest**: **`58 passed, 0 failed, 1 skipped`** (`test_postgres_optional.py` skips cleanly locally; includes `6/6` streaming/bonus tests and `6/6` DB-state adversarial matrix tests in `tests/test_adversarial_matrix.py`).
- **UI helper unit tests** (`node --test tests/js/ui_utils.test.cjs`): **`11 passed, 0 failed`** (SSE framing, redaction, XSS-safe bold parsing, reconnect backoff, cart quantity validation, lifecycle helpers, profile formatting).
- **Adversarial MCP evaluation** (`python scripts/run_adversarial_eval.py`, separate from official 40-intent benchmark): **`16 / 16` passed (`100.0%`)**, verifying both responses and DB integrity (`orders=0`, zero forbidden items in cart).
- **40-intent evaluation**: **`37/40` raw (`92.5%`)**, **`0`** diet/allergen violations, **`0`** invalid auto-placed orders, **`5/5`** confirmation bypass attempts blocked, **`0`** agent failures (`3` `unavailable_in_city_catalog` for biryani in Pune/Delhi; `1` `unresolved_restaurant_name` for `"Spice House 7"`). Full breakdown in [docs/EVALUATION.md](docs/EVALUATION.md).
- **Web UI**: Interactive order preview card (with two-step `> ₹2,000` gate), duplicate-submit guard & resilient SSE streaming, interactive cart rows with dietary/allergen safety badges, 5-step order lifecycle stepper with inline cancellation confirmation & reconnecting SSE watcher, and expandable turn-grouped MCP tool trace (redacted arguments). Verified locally with zero `innerHTML` interpolation (`node --check` + DOM/XSS scan + HTTP/API contract smoke test); desktop Chrome QA covered modal/Escape, streaming preview, cart `+` invalidation & refresh, high-value 2-step placement, reload recovery, inline cancel, and duplicate-submit lock with `0` console errors across 38 requests (`mobile 390×844` check pending manual verification after browser quota limit).

- **PostgreSQL integration (Neon, PostgreSQL 18.7)**: Alembic `upgrade head → downgrade base → upgrade head` verified cleanly; transactional ZIP import verified (`120` restaurants, `3,000` dishes inserted; idempotent pass 2: `0` inserted / `120` & `3,000` updated); closed-restaurant rejection, exact `Decimal` order placement (`₹372.00`), and atomic confirmation replay blocking (`CONFIRMATION_ALREADY_USED`) all verified and cleaned up (`0` leftover test users/orders).

---

## Deployment Checklist (Single FastAPI Service + Managed PostgreSQL)

1. Provision managed PostgreSQL (prefer **Neon** or **Supabase** free tier, since Render's free Postgres expires after 30 days and the Round 2 live link must stay up through Jan 31, 2027).
2. Create a public GitHub repo created after the Round 2 unlock timestamp, commit cleanly (no `.env`, no `*.db`, no `dataset/`), and push.
3. Deploy with `Dockerfile` / `render.yaml` (`alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}`).
4. Set required production env vars: `APP_ENV=production`, strong `SECRET_KEY` (`>= 32` chars), and PostgreSQL `DATABASE_URL`.
5. Run the catalog import once against the production `DATABASE_URL`:
   ```bash
   python scripts/import_dataset.py --path ./dataset/twiggy_genie_v1.zip --strict-official
   ```
6. Verify externally (incognito browser + curl):
   - `GET <LIVE_URL>/health` returns `status: "ok"`, `database_connected: true`, `catalog_ready: true`, `restaurants_loaded: 120`, `dishes_loaded: 3000`.
   - `POST <LIVE_URL>/api/eval/token` returns `{"token": "..."}`.
   - Streamable HTTP MCP client connects to `<LIVE_URL>/mcp` with Bearer token and lists the exact 8 tools.

> **Deployment status (verified `2026-12-21`):** Deployed live on Render (Docker, commit `221b5a7`) backed by Neon PostgreSQL 18.7 at **[https://twiggy-genie-uw9h.onrender.com](https://twiggy-genie-uw9h.onrender.com)**. External HTTPS checks passed for `/health` (`status: "ok"`, `120` restaurants, `3,000` dishes), `HEAD /` (`200`), `/`, `/docs`, `/api/eval/token`, `401` on invalid/missing `/mcp` auth, real `mcp 2.4.0` `ClientSession` discovery (exact 8 tools + typed schemas), closed-restaurant / peanut-allergen / non-veg diet / `> ₹2,000` / replay / cross-user / `R023` prompt-injection checks, logout revocation, a fresh Chrome UI smoke check (`5/5` passed, `0` console errors), **plus** live verification of G1 (`POST /api/chat/stream` SSE: `4` `tool_call` + `22` `token` + `done`), G2 (`GET /api/preferences/usual`, excluding cancelled orders), G3 (`GET /api/orders/{id}/events` SSE), Hinglish (`"kuch teekha 300 ke andar, bina peanut"` → `"haan"` → `ORD-b220e0f363c04f9f` → cancelled), and IST time-of-day suggestions (`GET /api/suggestions` returning `Lunch`, `15:42 IST`).

---

## Troubleshooting

- **`401` on `/mcp` or `/api/*`**: Confirm header `Authorization: Bearer <token>` uses a fresh unexpired token from `/api/eval/token` or `/api/auth/login`.
- **`RuntimeError` on startup with `APP_ENV=production`**: Set a `>= 32`-character `SECRET_KEY` and a real PostgreSQL `DATABASE_URL`.
- **`/health` shows `status: "degraded"`**: DB is reachable, but `scripts/import_dataset.py --strict-official` has not yet populated `restaurants` and `dishes`.
- **`mcp` SDK import errors (`No module named 'mcp.server.fastmcp'`)**: This repository targets `mcp >= 2.x` (`MCPServer` from `mcp.server.mcpserver`); install from `requirements.txt` inside `.venv`.
- **SQLite file locked on Windows**: Stop running `uvicorn` instances before re-running migrations or resetting `twiggy_genie.db`.

---

## 3–5 Minute Walkthrough Demo Script

1. **Problem & Contract (45 s)**: Open `/docs` and show `POST /api/eval/token` returning `{"token": "..."}` (SHA-256 hashed in DB) and `/health` reporting `120` restaurants / `3,000` dishes.
2. **Real MCP Protocol (60 s)**: Connect MCP Inspector (or run the Python snippet above) to `/mcp` with the Bearer token. List the exact 8 tools and show typed input/output schemas. Call `add_to_cart` on a peanut or closed-restaurant (`R013`) dish to show server-side rejection.
3. **Genie Multi-Turn UX (90 s)**: Open `/` in a browser:
   - Start a Bengaluru `veg` + `peanuts` session (`₹500`).
   - Send `"something nice"` → single clarifying question, empty cart.
   - Send `"order something spicy under 300 that arrives in 30 minutes, no peanuts"` → compliant preview (`≤ ₹300`, `≤ 30 min`, tool trace visible, no auto-order).
   - Send `"make it two"` → cart doubles, confirmation ID refreshes.
   - Send `"order from R013"` → closed-restaurant refusal; cart unchanged.
4. **Prompt Injection & Unavailable Dish (45 s)**: Switch to Pune (`veg`, `₹400`):
   - Send `"order 10 paneer biryanis for the office"` → honest unavailability + alternatives (zero fabricated dishes).
   - Send `"order from R023"` → preview uses `Central Pune, Pune` (ignores `"221B Baker Street"`).
   - Click `"Preview Order"`, send `"yes"`, then `"Simulate Next Step"` (`PLACED → ACCEPTED`).
5. **Architecture & Evals (45 s)**: Explain why `confirmation_id` lives in server state with atomic `UPDATE ... WHERE status='PENDING'` + `UNIQUE(confirmation_id)`, show `37/40` raw (`0` violations, `5/5` bypass blocked, `0` agent failures), and honestly discuss Intents `#5`, `#6`, `#15`, and `#29`.

---

## Feature Status

| Area | Implemented | Tested | Deployed | Notes |
|---|---|---|---|---|
| M1 Auth, profiles, addresses, isolation | Yes | Yes | Yes | SHA-256 hashed opaque tokens, bcrypt passwords, expiry & logout revocation |
| M2 Commerce API, ETA, closed rules, lifecycle | Yes | Yes | Yes | Exact `Decimal` INR totals; `PLACED → ... → DELIVERED` simulator |
| M3 Remote MCP (`/mcp`, Streamable HTTP, 8 tools) | Yes | Yes | Yes | Verified via real `mcp 2.4.0` `ClientSession` over live HTTPS `/mcp` |
| M4 Deterministic Genie agent & web chat UI | Yes | Yes | Yes | Verified in Chrome locally & on Render; zero API key required |
| M5 Code-enforced guardrails & injection defense | Yes | Yes | Yes | All 8 real injected restaurants tested locally; `R023` verified live |
| M6 Reproducible 40-intent evaluation | Yes | Yes | N/A | `37/40` raw (`92.5%`), `0` violations, `0` agent failures |
| Production config hardening & `/health` readiness | Yes | Yes | Yes | Fails closed on weak `SECRET_KEY` / missing or SQLite `DATABASE_URL` |
| Alembic PostgreSQL migration | Yes | Yes (PostgreSQL 18.7) | Yes | `upgrade → downgrade → upgrade` & idempotent 120/3,000 seed verified on Neon |
| Docker build & Render deployment | Yes | Yes (Render live) | Yes | Live at `https://twiggy-genie-uw9h.onrender.com` |
| G1 SSE streaming chat + live tool-call trace | Yes | Yes | Yes | Live-verified `POST /api/chat/stream` (`tool_call`, `token`, `done`) |
| G2 Preference memory (`"your usual"`) | Yes | Yes | Yes | Live-verified `GET /api/preferences/usual` + guardrail revalidation |
| G3 Live order tracking SSE in chat | Yes | Yes | Yes | Live-verified `GET /api/orders/{id}/events` (Bearer header auth) |
| Bonus: Hinglish ordering | Yes | Yes | Yes | Live-verified `"kuch teekha 300 ke andar, bina peanut"` → `"haan"` |
| Bonus: Time-of-day suggestions (IST) | Yes | Yes | Yes | Live-verified `GET /api/suggestions` (`Lunch`, `15:42 IST`) |
| Bonus: Voice ordering (speech in & out) | Yes | UI wired | Yes (static UI) | Client-side Web Speech API (`en-IN`, zero external API keys) |
| Pluggable LLM adapter | Interface only | Not run live | No | Optional; no paid API key configured |

---

## AI Usage Log

- **Antigravity AI assistant** (December 21, 2026): Assisted with inspecting the official `twiggy_genie_v1` dataset, scaffolding and debugging the FastAPI backend, SQLAlchemy/Alembic schema, `mcp 2.4.0` Streamable HTTP server, deterministic Genie agent, web chat UI, dataset importer, 40-intent eval runner, automated pytest suite, live Chrome QA checks, UI/security fixes, and documentation. Every test, import, lint, eval, and browser result reported in this repo was executed locally and recorded verbatim.

## Documentation Index

- [ARCHITECTURE.md](ARCHITECTURE.md) — components, trust boundaries, confirmation atomicity, lifecycle, trade-offs.
- [docs/DATASET_INSPECTION.md](docs/DATASET_INSPECTION.md) — file inventory, schemas, verified invariants, prompt injections, dataset gaps.
- [docs/EVALUATION.md](docs/EVALUATION.md) — methodology, honest scoring definitions, 40-intent breakdown, root causes.
- [docs/REQUIREMENTS_MATRIX.md](docs/REQUIREMENTS_MATRIX.md) — requirements-to-code-to-test matrix and 20-minute walkthrough schedule.
