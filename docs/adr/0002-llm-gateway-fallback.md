# Free-LLM Gateway First with Opt-In OpenAI Fallback

- Status: accepted (amended 2026-12-06 via [#1707](https://github.com/lihor-hub/news-dashboard/issues/1707), [#1721](https://github.com/lihor-hub/news-dashboard/issues/1721))
- Deciders: ioachim-hub, Antigravity
- Date: 2026-06-30

Technical Story: [Issue #633](https://github.com/lihor-hub/news-dashboard/issues/633), [Issue #1707](https://github.com/lihor-hub/news-dashboard/issues/1707), [Issue #1721](https://github.com/lihor-hub/news-dashboard/issues/1721), [ai_client.py](../../backend/news_dashboard/ai_client.py)

## Context and Problem Statement

Ingestion processes, entity extraction, text-to-speech generation, daily briefings, embeddings, and article summaries consume a significant number of LLM tokens. To keep hosting costs minimal or zero for self-hosters, all AI calls (chat completions, embeddings, and TTS audio synthesis) route through the self-hosted free LLM gateway (`FREE_LLM_API_KEY` / `FREE_LLM_BASE_URL`) when configured.

Originally, any `openai.OpenAIError` from the free LLM gateway automatically retried against `OPENAI_API_KEY` (`api.openai.com`), and non-briefing features defaulted to OpenAI-specific model names such as `gpt-4o-mini`, `text-embedding-3-small`, `tts-1`, and `gpt-4o-mini-tts`. In deployments where the free gateway uses `"auto"` routing and `OPENAI_API_KEY` is depleted or legacy, sending OpenAI model IDs caused gateway rejections that silently fell back to OpenAI and generated continuous `429` credit-exhaustion errors.

A subsequent review ([#1721](https://github.com/lihor-hub/news-dashboard/issues/1721)) identified two additional hazards when using `"auto"` routing alongside OpenAI fallback and persistent vector indexes:
- Replaying the gateway's `"auto"` chat model alias verbatim to `api.openai.com` fails on OpenAI when `AI_OPENAI_FALLBACK_ENABLED=true`.
- Defaulting embeddings to `"auto"` or falling back from a non-OpenAI embedding model (such as `gemini-embedding-001`) to OpenAI mixes incompatible vector spaces in the same pgvector index (~0 cosine similarity across generations, even at matching 1536 dimensions).

## Decision Drivers

- Cost optimization: keep all AI traffic (chat, embeddings, TTS) on the free LLM gateway by default with zero surprise paid API traffic.
- Gateway compatibility: default chat and TTS models to `"auto"` whenever `FREE_LLM_BASE_URL` is configured, while mapping OpenAI fallback chat requests to an OpenAI-supported model (`OPENAI_FALLBACK_MODEL`, defaulting to `gpt-4o-mini`).
- Vector-space integrity: require concrete embedding model IDs (never `"auto"`), verify `response.model` and 1536-dim width on every embedding call, store non-legacy model vectors in a model-keyed `article_embeddings (article_id, model)` table with its own HNSW index, keep legacy `articles.embedding_vec` (`text-embedding-3-small`) untouched for rollback, and never cross-model fall back to OpenAI for non-OpenAI embedding models.
- Opt-in resilience: preserve runtime fallback to `OPENAI_API_KEY` for operators who explicitly opt in via `AI_OPENAI_FALLBACK_ENABLED=true`.
- Seamless developer and self-hoster configuration: retain full single-key (`OPENAI_API_KEY` only) and per-feature `OPENAI_*_MODEL` override compatibility.

## Decision Outcome

1. **All AI features route through `free_llm_config()`**: chat completions, embeddings, and TTS audio synthesis all prefer `FREE_LLM_API_KEY` / `FREE_LLM_BASE_URL`, falling back to `OPENAI_API_KEY` / `OPENAI_BASE_URL` only for single-key setups where `FREE_LLM_*` is unset.
2. **Gateway-aware model resolution with pinned embeddings**:
   - `resolve_chat_model()` and `resolve_tts_model()` follow precedence `per-feature override > FREE_LLM_*_MODEL > "auto" (when FREE_LLM_BASE_URL is set) > OpenAI default`.
   - `resolve_embedding_model()` follows precedence `per-feature override > FREE_LLM_EMBEDDING_MODEL > "text-embedding-3-small"` and explicitly rejects `"auto"` so stored vectors always belong to a known concrete model.
3. **Model-versioned embedding storage**: `article_embeddings (article_id, model, dimensions, embedding_vec)` stores embeddings keyed by concrete model name. Legacy `text-embedding-3-small` retains compatibility with `articles.embedding_vec`; any other concrete model (e.g. `gemini-embedding-001`) reads and writes exclusively from `article_embeddings WHERE model = <active>` across Ask AI, embedding dedup, insights clustering, recommendations, and AI stats. Operators migrate between embedding models using the resumable `news-dashboard backfill-embeddings --model <model>` CLI before switching active reads.
4. **Opt-in OpenAI runtime fallback with model separation**:
   - Runtime retry against `OPENAI_API_KEY` is disabled by default (`AI_OPENAI_FALLBACK_ENABLED=false`).
   - When enabled, chat fallbacks resolve an OpenAI-supported model via `resolve_openai_fallback_chat_model()` (`OPENAI_FALLBACK_MODEL` > `gpt-4o-mini`) and never send `"auto"` to `api.openai.com`.
   - Embedding fallbacks only retry on OpenAI when the requested model is an OpenAI-native embedding model (`text-embedding-3-small`, `text-embedding-3-large`, `text-embedding-ada-002`).

### Consequences

- **Good (Pros)**:
  - Zero unexpected OpenAI API traffic or `429` credit errors when running against the free LLM gateway.
  - Opt-in OpenAI chat fallback works reliably even when primary gateway requests use `"auto"` or gateway-specific model names.
  - Switching embedding models can never silently mix vector generations or corrupt legacy `articles.embedding_vec` rollback data.
- **Bad (Cons)**:
  - Switching an existing deployment to a new gateway embedding model requires setting a concrete `FREE_LLM_EMBEDDING_MODEL` and running `news-dashboard backfill-embeddings --model <model>` before full retrieval coverage is available.
  - When `AI_OPENAI_FALLBACK_ENABLED` is `false` (default), free LLM gateway outages surface directly as errors rather than silently failing over to paid OpenAI.
