# Requirements-to-Code-to-Test Matrix

Maps every official India AI Open Round 2 requirement directly to its implementing module, automated test(s), and verified status.

| Req | Requirement | Implementing Code | Automated Tests | Status |
|---|---|---|---|---|
| **Contract** | `POST /api/eval/token` exact shape `{"token":"..."}` | `app/main.py`, `app/schemas.py`, `app/security.py` | `tests/test_api_contract.py` | Verified locally & live |
| **Contract** | Public GitHub repo + exact 8 `/mcp` tools | `app/mcp_server.py` | `tests/test_mcp_e2e.py` | Verified locally & live |
| **M1** | Auth, signup/login, profile (address, diet, allergens, budget), isolation | `app/security.py`, `app/main.py`, `app/models.py` | `tests/test_api_contract.py`, `tests/test_adversarial_matrix.py` | Verified locally & live |
| **M2** | Commerce filters, ETA (`prep + travel`), carts, lifecycle, closed rules | `app/services/catalog.py`, `app/services/geo.py`, `app/services/cart.py`, `app/services/orders.py` | `tests/test_commerce.py`, `tests/test_adversarial_matrix.py` | Verified locally & live |
| **M3** | Streamable HTTP `/mcp`, typed schemas, Bearer auth, mandatory `confirmation_id` | `app/mcp_server.py`, `app/services/orders.py` | `tests/test_mcp_e2e.py`, `tests/test_adversarial_matrix.py`, `scripts/run_adversarial_eval.py` | Verified locally & live |
| **M4** | Genie multi-turn edits, clarifying Qs, preview + explicit `"yes"` | `app/agent/genie.py`, `app/agent/mcp_client.py` | `tests/test_genie_chat.py`, `tests/test_adversarial_matrix.py` | Verified locally & live |
| **M5** | Code guardrails: allergens, diets (incl. Jain), `> ₹2,000`, prompt injections | `app/services/guardrails.py`, `app/services/cart.py`, `app/services/orders.py` | `tests/test_guardrails.py`, `tests/test_security_and_readiness.py`, `tests/test_adversarial_matrix.py` | Verified locally & live |
| **M6** | Reproducible eval script (`>= 25` intents) + honest metrics | `scripts/run_evals.py`, `evals/eval_results.json`, `docs/EVALUATION.md` | `scripts/run_evals.py` (`40` intents: `37/40` raw) | Verified |
| **G1** | Streaming chat replies + readable tool-call trace | `app/main.py` (`/api/chat/stream`), `app/static/app.js` | `tests/test_streaming_and_bonuses.py`, `tests/test_adversarial_matrix.py` | Verified locally & live |
| **G2** | Preference memory from past orders (`"your usual"`) | `app/services/preferences.py`, `app/main.py`, `app/agent/genie.py` | `tests/test_streaming_and_bonuses.py` | Verified locally & live |
| **G3** | Live order tracking pushed into chat (SSE) | `app/main.py` (`/api/orders/{id}/events`), `app/static/app.js` | `tests/test_streaming_and_bonuses.py` | Verified locally & live |
| **Bonus** | Hinglish ordering | `app/agent/genie.py` (`normalize_hinglish`) | `tests/test_streaming_and_bonuses.py` | Verified locally & live |
| **Bonus** | Time-of-day suggestions (IST) | `app/services/preferences.py`, `app/main.py` (`/api/suggestions`) | `tests/test_streaming_and_bonuses.py` | Verified locally & live |
| **Bonus** | Voice ordering (speech in & out) | `app/static/index.html`, `app/static/app.js` (Web Speech API) | Browser UI only (no server test) | Wired live |

## 20-Minute Walkthrough Schedule

- **0–3 min — Architecture**: Commerce API, Neon PostgreSQL (`alembic`), MCP server (`/mcp`), Genie agent (`InProcessMCPCaller`), Bearer SHA-256 token flow.
- **3–7 min — MCP & Security**: `POST /api/eval/token`, real MCP `ClientSession` listing exact 8 tools, `preview_order` → `confirmation_id`, atomic consume + replay/cross-user/forged rejection, `R023` injection ignored.
- **7–11 min — Agent Behavior**: Ambiguous prompt (`"something nice"`), multi-turn `"make it two"` → `"replace the paneer with something less spicy"`, explicit `"yes"` approval, `> ₹2,000` two-step confirmation.
- **11–15 min — Evaluations**: Reproduce `37/40` official intents (`0` violations, `0` agent failures) + separate `16/16` DB-verified adversarial suite; explain biryani dish-level query fix and Pune/Delhi dataset gap.
- **15–20 min — Production & Trade-offs**: Live Render demo (SSE chat stream, live order tracking SSE, Hinglish, `"your usual"`), honest limitations (deterministic default vs optional LLM adapter, client-side Web Speech API, free-tier cold starts), and next steps.
