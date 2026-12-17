# OAE LLM brain

Chat-simple in, premium software out — with honest labels. Every brain
output carries `brain_mode`: `llm` when a model produced it, `heuristic`
when deterministic inference did. No model is required to use OAE.

## Configure a model

Operator (env): `OAE_LLM_PROVIDER` (`openai`|`anthropic`), `OAE_LLM_API_KEY`,
optional `OAE_LLM_MODEL`, `OAE_LLM_BASE_URL`. Legacy `AI_GATEWAY_API_KEY`
(Vercel AI Gateway, OpenAI-compatible) still works.

Per-tenant BYOK (owner only, key stored encrypted, never returned):
`PUT /v1/brain/config` with `{provider, model?, base_url?, api_key}`;
`DELETE /v1/brain/config` removes it. Status: `GET /v1/brain/status`.
Usage audit (tokens/model only): `GET /v1/brain/usage`.

## Loop and guards

Simple prompt → structured brief (schema-validated, one repair iteration,
heuristic fallback) → plan → approval gate → build/preview → verification
critique → iterate once on failure. Chat (`POST /v1/ai/respond`) uses the
brain with conversation context; `POST /v1/ai/tool-plan` only proposes
connected-tool calls — write calls still go through the approval gate.

Guards: `OAE_LLM_MAX_TOKENS_PER_MISSION` (default 8000),
`OAE_LLM_MAX_ITERATIONS` (default 3), `OAE_LLM_TIMEOUT_SECONDS` (default 45).
