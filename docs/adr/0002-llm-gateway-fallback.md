# Free-LLM Gateway First with Opt-In OpenAI Fallback

- Status: accepted (amended 2026-12-05 via [#1707](https://github.com/lihor-hub/news-dashboard/issues/1707))
- Deciders: ioachim-hub, Antigravity
- Date: 2026-06-30

Technical Story: [Issue #633](https://github.com/lihor-hub/news-dashboard/issues/633), [Issue #1707](https://github.com/lihor-hub/news-dashboard/issues/1707), [ai_client.py](../../backend/news_dashboard/ai_client.py)

## Context and Problem Statement

Ingestion processes, entity extraction, text-to-speech generation, daily briefings, embeddings, and article summaries consume a significant number of LLM tokens. To keep hosting costs minimal or zero for self-hosters, all AI calls (chat completions, embeddings, and TTS audio synthesis) route through the self-hosted free LLM gateway (`FREE_LLM_API_KEY` / `FREE_LLM_BASE_URL`) when configured.

Originally, any `openai.OpenAIError` from the free LLM gateway automatically retried against `OPENAI_API_KEY` (`api.openai.com`), and non-briefing features defaulted to OpenAI-specific model names such as `gpt-4o-mini`, `text-embedding-3-small`, `tts-1`, and `gpt-4o-mini-tts`. In deployments where the free gateway uses `"auto"` routing and `OPENAI_API_KEY` is depleted or legacy, sending OpenAI model IDs caused gateway rejections that silently fell back to OpenAI and generated continuous `429` credit-exhaustion errors.

## Decision Drivers

- Cost optimization: keep all AI traffic (chat, embeddings, TTS) on the free LLM gateway by default with zero surprise paid API traffic.
- Gateway compatibility: automatically default chat, embedding, and TTS models to `"auto"` whenever `FREE_LLM_BASE_URL` is configured, and explicitly pass `dimensions=1536` on embedding requests to match the pgvector schema.
- Opt-in resilience: preserve runtime fallback to `OPENAI_API_KEY` for operators who explicitly opt in via `AI_OPENAI_FALLBACK_ENABLED=true`.
- Seamless developer and self-hoster configuration: retain full single-key (`OPENAI_API_KEY` only) and per-feature `OPENAI_*_MODEL` override compatibility.

## Decision Outcome

1. **All AI features route through `free_llm_config()`**: chat completions, embeddings, and TTS audio synthesis all prefer `FREE_LLM_API_KEY` / `FREE_LLM_BASE_URL`, falling back to `OPENAI_API_KEY` / `OPENAI_BASE_URL` only for single-key setups where `FREE_LLM_*` is unset.
2. **Gateway-aware model resolution**: `resolve_chat_model()`, `resolve_embedding_model()`, and `resolve_tts_model()` follow precedence `per-feature override > FREE_LLM_*_MODEL > "auto" (when FREE_LLM_BASE_URL is set) > OpenAI default`.
3. **Opt-in OpenAI runtime fallback**: runtime retry against `OPENAI_API_KEY` is disabled by default (`AI_OPENAI_FALLBACK_ENABLED=false`) and only activates when explicitly enabled (`AI_OPENAI_FALLBACK_ENABLED=true`).

### Consequences

- **Good (Pros)**:
  - Zero unexpected OpenAI API traffic or `429` credit errors when running against the free LLM gateway.
  - Every AI feature (including entity extraction, translation, embeddings, and TTS) works out of the box with `FREE_LLM_BASE_URL` without setting a dozen per-feature model env vars.
  - Embeddings stay locked to 1536 dimensions across both gateway `"auto"` models and OpenAI `text-embedding-3-small`.
  - Operators who maintain a funded OpenAI backup key can still enable automatic failover via `AI_OPENAI_FALLBACK_ENABLED=true`.
- **Bad (Cons)**:
  - When `AI_OPENAI_FALLBACK_ENABLED` is `false` (default), free LLM gateway outages surface directly as errors rather than silently failing over to paid OpenAI.
