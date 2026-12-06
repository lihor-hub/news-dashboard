"""AI Q&A feature: embedding generation and retrieval-augmented answering.

Embedding model : text-embedding-3-small (OpenAI)
Answer model    : gpt-4o-mini (OpenAI)
Storage         : articles.embedding_vec (pgvector, cosine ops, HNSW index)
Retrieval       : SQL top-k via the `<=>` cosine-distance operator
"""

from __future__ import annotations

import logging
import os
import time
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletion

    from news_dashboard.assistant.service import AskExecutionPolicy

logger = logging.getLogger(__name__)

MIN_ARTICLES = 5  # refuse to answer if fewer than this many articles are embedded
TOP_K = 8  # articles to include as context
DEFAULT_ANSWER_MODEL = "gpt-4o-mini"
DEFAULT_EMBEDDING_MODEL = "text-embedding-3-small"
LEGACY_EMBEDDING_MODEL = "text-embedding-3-small"

# Retry budget for transient (e.g. 429 rate-limit) embedding failures.
EMBED_MAX_ATTEMPTS = 4
EMBED_BACKOFF_SECONDS = 1.0

# Local fallback for the Ask AI system prompt. The live prompt is managed in
# Langfuse (name "ask-system", label "production"); this string is used verbatim
# when Langfuse is disabled or unreachable, so behaviour never depends on it.
ASK_SYSTEM_PROMPT = (
    "You are a helpful assistant that answers questions based on the user's "
    "curated news articles. "
    "Use only the provided article excerpts to answer. "
    "Cite articles by their bracketed number, e.g. [1], [2]. "
    "If the articles do not contain enough information, say so clearly. "
    "Be concise (2-4 sentences unless a longer answer is clearly needed)."
)


class MissingAICredentialsError(RuntimeError):
    """Raised when Ask AI is used without the required provider credentials."""


class EmbeddingUnavailableError(RuntimeError):
    """Raised when the embedding provider stays unavailable after retries (e.g. persistent 429s)."""


class EmbeddingModelMismatchError(RuntimeError):
    """Raised when the embedding provider returns an unexpected model or vector width."""


def _require_env(name: str, purpose: str) -> str:
    value = os.getenv(name)
    if value:
        return value
    message = f"Ask AI requires {name} to {purpose}. Set {name} in the app environment."
    raise MissingAICredentialsError(message)


# ── pgvector (de)serialisation ──────────────────────────────────────────────


def vector_literal(vector: list[float]) -> str:
    """Format a Python float vector as a pgvector input literal, e.g. "[0.1,0.2]"."""
    return "[" + ",".join(repr(float(x)) for x in vector) + "]"


def parse_vector(value: Any) -> list[float]:
    """Parse a pgvector column value (returned as text) into a float vector."""
    text = value.strip("[]") if isinstance(value, str) else str(value).strip("[]")
    if not text:
        return []
    return [float(x) for x in text.split(",")]


# ── Embedding source text ──────────────────────────────────────────────────


def embedding_text(
    title: str | None,
    summary: str | None,
    reason: str | None = None,
    tags: str | None = None,
) -> str:
    """Build the text fed to the embedding model from an article's fields.

    Uses title, summary, reason, and tags — no full-body extraction required.
    Empty fields are dropped so missing data never adds noise.
    """
    parts = [part.strip() for part in (title, summary, reason, tags) if part and part.strip()]
    return " ".join(parts)


# ── OpenAI-compatible embedding ────────────────────────────────────────────


def active_embedding_model(override: str | None = None) -> str:
    """Return the active concrete embedding model name (never ``"auto"``)."""
    from news_dashboard.ai_client import resolve_embedding_model

    return resolve_embedding_model(
        override if override is not None else os.getenv("OPENAI_EMBEDDING_MODEL"),
        default=DEFAULT_EMBEDDING_MODEL,
    )


def uses_legacy_embedding_column(model: str) -> bool:
    """True when *model* uses the legacy ``articles.embedding_vec`` index."""
    return model == LEGACY_EMBEDDING_MODEL


def _normalize_model_id(name: str) -> str:
    cleaned = name.strip().lower()
    if cleaned.startswith("models/"):
        return cleaned[len("models/") :]
    return cleaned


def _validate_embedding_response(
    response: Any,
    expected_model: str,
    expected_dims: int,
) -> list[float]:
    response_model = getattr(response, "model", None)
    if (
        isinstance(response_model, str)
        and response_model.strip()
        and _normalize_model_id(response_model) != _normalize_model_id(expected_model)
    ):
        msg = f"Embedding provider returned model {response_model!r}, expected {expected_model!r}"
        raise EmbeddingModelMismatchError(msg)
    vector = list(response.data[0].embedding)
    if len(vector) != expected_dims:
        msg = (
            f"Expected {expected_dims}-dimensional embedding for "
            f"{expected_model!r}, got {len(vector)}"
        )
        raise EmbeddingModelMismatchError(msg)
    return vector


def store_article_embedding(
    conn: Any,
    article_id: int,
    vector: list[float],
    *,
    model: str,
    overwrite: bool = False,
) -> None:
    """Persist an article embedding scoped strictly to *model*.

    Always writes to ``article_embeddings(article_id, model)``. Only updates
    the legacy ``articles.embedding_vec`` column when *model* is
    :data:`LEGACY_EMBEDDING_MODEL`, keeping the legacy index untouched for
    rollback whenever a newer embedding model is active.
    """
    literal = vector_literal(vector)
    if overwrite:
        conn.execute(
            """
            INSERT INTO article_embeddings (article_id, model, dimensions, embedding_vec)
            VALUES (%s, %s, %s, %s::vector)
            ON CONFLICT (article_id, model) DO UPDATE SET
                dimensions = EXCLUDED.dimensions,
                embedding_vec = EXCLUDED.embedding_vec,
                updated_at = NOW()
            """,
            (article_id, model, len(vector), literal),
        )
    else:
        conn.execute(
            """
            INSERT INTO article_embeddings (article_id, model, dimensions, embedding_vec)
            VALUES (%s, %s, %s, %s::vector)
            ON CONFLICT (article_id, model) DO NOTHING
            """,
            (article_id, model, len(vector), literal),
        )
    if uses_legacy_embedding_column(model):
        if overwrite:
            conn.execute(
                "UPDATE articles SET embedding_vec=%s::vector WHERE id=%s",
                (literal, article_id),
            )
        else:
            conn.execute(
                (
                    "UPDATE articles SET embedding_vec=%s::vector "
                    "WHERE id=%s AND embedding_vec IS NULL"
                ),
                (literal, article_id),
            )


def _embeddings_ai_config(model: str | None = None) -> tuple[str, str | None, str]:
    """Resolve the (api_key, base_url, model) for embedding generation via the free LLM gateway."""
    from news_dashboard.ai_client import free_llm_config

    api_key, base_url = free_llm_config()
    if not api_key:
        msg = (
            "Ask AI requires FREE_LLM_API_KEY (or OPENAI_API_KEY) to "
            "generate article embeddings. Set it in the app environment."
        )
        raise MissingAICredentialsError(msg)
    resolved_model = active_embedding_model(model)
    return api_key, base_url, resolved_model


def _is_retryable_embedding_error(exc: Exception) -> bool:
    """True for transient upstream errors (429 rate limits) worth retrying."""
    from openai import APIStatusError, RateLimitError

    if isinstance(exc, RateLimitError):
        return True
    return isinstance(exc, APIStatusError) and exc.status_code == 429


def _embed(
    text: str,
    *,
    model: str | None = None,
    timeout_seconds: float | None = None,
    trace_content: bool = True,
    operation: str = "query-embedding",
) -> list[float]:
    """Embed *text* via the configured OpenAI-compatible endpoint.

    Retries transient rate-limit (429) errors with exponential backoff. Once
    the retry budget is exhausted, raises EmbeddingUnavailableError instead of
    the raw provider exception so callers can distinguish "provider is
    rate-limiting us" from other failures (e.g. bad credentials).
    Validates response model provenance and vector dimensionality before
    returning so incompatible embeddings can never enter an index.
    """
    from news_dashboard.ai_client import SafeAIObservation, get_chat_client, trace_params
    from news_dashboard.db import EMBEDDING_DIMENSIONS

    api_key, base_url, resolved_model = (
        _embeddings_ai_config() if model is None else _embeddings_ai_config(model)
    )
    client_kwargs: dict[str, Any] = {"api_key": api_key, "base_url": base_url}
    if timeout_seconds is not None:
        client_kwargs["timeout_seconds"] = timeout_seconds
    if not trace_content:
        client_kwargs["enable_tracing"] = False
        client_kwargs["safe_observation"] = SafeAIObservation(
            operation=operation,
            as_type="embedding",
            model=resolved_model,
        )
    client = get_chat_client(**client_kwargs)

    attempt = 0
    while True:
        try:
            response = client.embeddings.create(
                model=resolved_model,
                input=text,
                dimensions=EMBEDDING_DIMENSIONS,
                **(
                    trace_params("article-embedding", tags=["embedding"], user_id="system")
                    if trace_content
                    else {}
                ),
            )
            return _validate_embedding_response(response, resolved_model, EMBEDDING_DIMENSIONS)
        except Exception as exc:
            if not _is_retryable_embedding_error(exc):
                raise
            attempt += 1
            if attempt >= EMBED_MAX_ATTEMPTS:
                message = f"embedding provider rate-limited after {attempt} attempts: {exc}"
                raise EmbeddingUnavailableError(message) from exc
            wait = EMBED_BACKOFF_SECONDS * (2 ** (attempt - 1))
            logger.warning(
                "embedding request rate-limited (attempt %d/%d); retrying in %.1fs",
                attempt,
                EMBED_MAX_ATTEMPTS,
                wait,
            )
            time.sleep(wait)


def _answer(
    system_prompt: str,
    user_prompt: str,
    *,
    max_tokens: int | None = None,
    timeout_seconds: float | None = None,
    trace_content: bool = True,
) -> str:
    """Generate an answer with a vanilla LangChain prompt/model/parser pipeline."""
    from langchain_core.messages import SystemMessage
    from langchain_core.output_parsers import StrOutputParser
    from langchain_core.prompts import ChatPromptTemplate

    from news_dashboard.ai_client import (
        SafeAIObservation,
        free_llm_config,
        get_chat_client,
        get_chat_model,
        resolve_chat_model,
    )

    api_key, base_url = free_llm_config()
    if not api_key:
        _require_env("FREE_LLM_API_KEY", "use Ask AI")
    model_name = resolve_chat_model(os.getenv("OPENAI_ANSWER_MODEL"), default=DEFAULT_ANSWER_MODEL)
    if not trace_content:
        client = get_chat_client(
            api_key=api_key,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            enable_tracing=False,
            safe_observation=SafeAIObservation(
                operation="answer-generation",
                as_type="generation",
                model=model_name,
                model_parameters={"max_tokens": max_tokens} if max_tokens is not None else {},
            ),
        )
        request: dict[str, Any] = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if max_tokens is not None:
            request["max_tokens"] = max_tokens
        response = cast("ChatCompletion", client.chat.completions.create(**request))
        content = response.choices[0].message.content
        if not isinstance(content, str):
            message = "AI response must contain string content"
            raise TypeError(message)
        return content
    model_kwargs: dict[str, Any] = {
        "api_key": api_key,
        "base_url": base_url,
        "model": model_name,
    }
    if max_tokens is not None:
        model_kwargs["max_tokens"] = max_tokens
    if timeout_seconds is not None:
        model_kwargs["timeout_seconds"] = timeout_seconds
    model = get_chat_model(
        **model_kwargs,
    )
    chain = (
        ChatPromptTemplate.from_messages(
            [SystemMessage(content=system_prompt), ("human", "{user_prompt}")]
        )
        | model
        | StrOutputParser()
    )
    return chain.invoke({"user_prompt": user_prompt})


def graph_context_for_articles(article_ids: list[int]) -> dict[str, Any] | None:
    """Fetch optional Neo4j context for article IDs already authorized by Ask retrieval."""
    from news_dashboard.graph_store import GraphUnavailableError, graph_store_from_env

    try:
        graph_store = graph_store_from_env()
    except GraphUnavailableError:
        logger.exception("Neo4j graph store is configured but unavailable")
        return None
    if graph_store is None:
        return None
    try:
        return graph_store.ask_context(article_ids=article_ids)
    except Exception:
        logger.exception("Failed to load Ask AI graph context")
        return None
    finally:
        close = getattr(graph_store, "close", None)
        if callable(close):
            close()


def _format_graph_context(context: dict[str, Any] | None) -> str:
    if not context:
        return ""
    entities = context.get("entities")
    relationships = context.get("relationships")
    if not isinstance(entities, list) or not isinstance(relationships, list):
        return ""

    entity_names = {
        str(entity.get("id")): str(entity.get("name"))
        for entity in entities
        if isinstance(entity, dict) and entity.get("id") and entity.get("name")
    }
    lines: list[str] = []
    for relationship in relationships[:8]:
        if not isinstance(relationship, dict):
            continue
        source_id = str(relationship.get("source") or "")
        target_id = str(relationship.get("target") or "")
        if not source_id or not target_id:
            continue
        label = str(
            relationship.get("label")
            or str(relationship.get("relationship_type") or "").replace("_", " ")
        ).strip()
        article_ids = relationship.get("article_ids")
        if not isinstance(article_ids, list):
            article_ids = []
        refs = ", ".join(str(int(article_id)) for article_id in article_ids if article_id)
        source = str(relationship.get("source_name") or entity_names.get(source_id, source_id))
        target = str(relationship.get("target_name") or entity_names.get(target_id, target_id))
        suffix = f" (articles [{refs}])" if refs else ""
        lines.append(f"- {source} {label} {target}{suffix}")
    if not lines:
        return ""
    return "Knowledge graph:\n" + "\n".join(lines)


def _answer_with_policy(
    system_prompt: str,
    user_prompt: str,
    execution_policy: AskExecutionPolicy | None,
) -> str:
    if execution_policy is None:
        return _answer(system_prompt, user_prompt)
    return _answer(
        system_prompt,
        user_prompt,
        max_tokens=execution_policy.answer_max_tokens,
        timeout_seconds=execution_policy.provider_timeout_seconds,
        trace_content=execution_policy.trace_content,
    )


def _generate_answer(
    *,
    query: str,
    include_all: bool,
    user_id: int | None,
    session_id: str | None,
    prompt: Any,
    user_prompt: str,
    execution_policy: AskExecutionPolicy | None,
) -> tuple[str, str | None]:
    from news_dashboard.ai_client import _client, langfuse_enabled

    if not langfuse_enabled():
        return _answer_with_policy(prompt.text, user_prompt, execution_policy), None

    from langfuse import propagate_attributes

    trace_content = execution_policy is None or execution_policy.trace_content
    retrieval_limit = execution_policy.retrieval_limit if execution_policy is not None else TOP_K
    corpus = "all_visible" if include_all else "saved_and_read"
    trace_input = (
        {"query": query, "include_all": include_all}
        if trace_content
        else {"question_chars": len(query), "corpus": corpus, "retrieval_limit": retrieval_limit}
    )
    client = _client()
    if not trace_content:
        failure: BaseException | None = None
        failure_traceback = None
        answer: str | None = None
        trace_id: str | None = None
        with client.start_as_current_observation(
            name="answer-pipeline",
            as_type="chain",
            input=trace_input,
            prompt=prompt.langfuse_prompt,
        ) as root:
            try:
                answer = _answer_with_policy(prompt.text, user_prompt, execution_policy)
            except BaseException as exc:
                failure = exc
                failure_traceback = exc.__traceback__
                root.update(
                    output={"status": "error"},
                    level="ERROR",
                    status_message="answer generation failed",
                )
            else:
                root.update(output={"answer_chars": len(answer), "status": "ok"})
                trace_id = client.get_current_trace_id()
        if failure is not None:
            raise failure.with_traceback(failure_traceback)
        if answer is None:
            message = "Answer generation returned no result"
            raise RuntimeError(message)
        return answer, trace_id

    attribute_kwargs: dict[str, Any] = {
        "user_id": str(user_id) if user_id is not None else None,
        "session_id": session_id,
        "tags": ["ask-ai"],
        "prompt": prompt.langfuse_prompt,
    }
    with (
        propagate_attributes(**attribute_kwargs),
        client.start_as_current_observation(
            name="ask-ai", as_type="chain", input=trace_input
        ) as root,
    ):
        answer = _answer_with_policy(prompt.text, user_prompt, execution_policy)
        root.update(
            output=answer if trace_content else {"answer_chars": len(answer), "status": "ok"}
        )
        return answer, client.get_current_trace_id()


# ── Cosine similarity ──────────────────────────────────────────────────────


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(x * x for x in b) ** 0.5
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return float(dot / (norm_a * norm_b))


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Public helper: cosine similarity between two embedding vectors."""
    return _cosine(a, b)


# ── Lazy embedding of saved/read articles ─────────────────────────────────


def ensure_article_embedded(
    article_id: int,
    db_path: Any = None,
    *,
    model: str | None = None,
) -> None:
    """Generate and persist an embedding for *article_id* for the active model if missing."""
    from news_dashboard.db import connect, init_db

    target_model = active_embedding_model(model)
    init_db(db_path)
    with connect(db_path) as conn:
        if uses_legacy_embedding_column(target_model):
            row = conn.execute(
                "SELECT id, title, summary, reason, tags, embedding_vec FROM articles WHERE id=%s",
                (article_id,),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT a.id, a.title, a.summary, a.reason, a.tags, ae.embedding_vec
                FROM articles a
                LEFT JOIN article_embeddings ae
                  ON ae.article_id = a.id AND ae.model = %s
                WHERE a.id = %s
                """,
                (target_model, article_id),
            ).fetchone()
        if row is None or row["embedding_vec"] is not None:
            return  # already embedded for this model or gone
        text = embedding_text(row["title"], row["summary"], row["reason"], row["tags"])
        if not text:
            return
    # Provider calls (including 429 retries/backoff) must not occupy a pooled
    # PostgreSQL connection or leave an idle transaction holding article locks.
    vector = _embed(text) if model is None else _embed(text, model=target_model)
    with connect(db_path) as conn:
        store_article_embedding(conn, article_id, vector, model=target_model, overwrite=False)


def _versioned_left_join(legacy: bool) -> tuple[str, str]:
    if legacy:
        return "", "a.embedding_vec IS NULL"
    join_sql = (
        "LEFT JOIN article_embeddings ae ON ae.article_id = a.id AND ae.model = %(embedding_model)s"
    )
    return join_sql, "ae.article_id IS NULL"


def _fetch_unembedded_eligible_rows(
    conn: Any,
    *,
    target_model: str,
    include_all: bool,
    user_id: int | None,
    max_articles: int | None,
) -> list[Any]:
    legacy = uses_legacy_embedding_column(target_model)
    emb_join, missing_cond = _versioned_left_join(legacy)
    params: dict[str, Any] = {"embedding_model": target_model}
    if user_id is not None:
        params["user_id"] = user_id
        join_kind = "LEFT JOIN" if include_all else "JOIN"
        uas_join = (
            f"{join_kind} user_article_state uas "
            "ON uas.article_id = a.id AND uas.user_id = %(user_id)s"
        )
        state_filter = (
            "COALESCE(uas.state, 'today') != 'archived'"
            if include_all
            else "(uas.state = 'done' OR uas.starred = TRUE)"
        )
        query = f"""
            SELECT a.id, a.title, a.summary, a.reason, a.tags
            FROM articles a
            {emb_join}
            LEFT JOIN sources src ON src.slug = a.source_slug
            LEFT JOIN user_sources us_src
                ON us_src.user_id = %(user_id)s AND us_src.source_slug = a.source_slug
            {uas_join}
            WHERE {state_filter}
              AND {missing_cond}
              AND (
                (src.owner_user_id IS NULL AND COALESCE(us_src.enabled, TRUE))
                OR src.owner_user_id = %(user_id)s
              )
            ORDER BY a.id
        """
    else:
        status_filter = "a.status != 'archived'" if include_all else "a.status IN ('saved', 'read')"
        query = (
            f"SELECT a.id, a.title, a.summary, a.reason, a.tags FROM articles a {emb_join} "
            f"WHERE {status_filter} AND {missing_cond} ORDER BY a.id"
        )
    if max_articles is not None:
        query += " LIMIT %(limit)s"
        params["limit"] = max_articles
    return list(conn.execute(query, params).fetchall())


def embed_all_eligible(
    db_path: Any = None,
    *,
    include_all: bool = False,
    user_id: int | None = None,
    max_articles: int | None = None,
    provider_timeout_seconds: float | None = None,
    trace_content: bool = True,
    model: str | None = None,
) -> int:
    """Embed eligible articles that don't have an embedding yet for the active model.

    Called lazily on the first /api/ask request to backfill existing articles.
    When user_id is provided, only backfills articles visible to that user.
    A single article's embedding failure (e.g. exhausted rate-limit retries)
    is logged and skipped rather than aborting the rest of the backfill.
    Returns the number of articles newly embedded.
    """
    from news_dashboard.db import connect, init_db

    target_model = active_embedding_model(model)
    init_db(db_path)
    with connect(db_path) as conn:
        rows = _fetch_unembedded_eligible_rows(
            conn,
            target_model=target_model,
            include_all=include_all,
            user_id=user_id,
            max_articles=max_articles,
        )

    base_embed_kwargs: dict[str, Any] = {}
    if model is not None:
        base_embed_kwargs["model"] = target_model
    if provider_timeout_seconds is not None:
        base_embed_kwargs["timeout_seconds"] = provider_timeout_seconds
        base_embed_kwargs["trace_content"] = trace_content
        base_embed_kwargs["operation"] = "article-backfill"
    elif not trace_content:
        base_embed_kwargs["trace_content"] = False
        base_embed_kwargs["operation"] = "article-backfill"

    count = 0
    for row in rows:
        text = embedding_text(row["title"], row["summary"], row["reason"], row["tags"])
        if not text:
            continue
        try:
            vector = _embed(text, **base_embed_kwargs) if base_embed_kwargs else _embed(text)
            with connect(db_path) as conn:
                store_article_embedding(
                    conn, int(row["id"]), vector, model=target_model, overwrite=True
                )
            count += 1
        except Exception:
            if trace_content:
                logger.warning(
                    "failed to embed article %s during backfill; skipping",
                    row["id"],
                    exc_info=True,
                )
            else:
                logger.warning("failed to embed article during private backfill; skipping")
    return count


_BACKFILL_SCOPES = frozenset({"saved_read", "recent", "eligible", "all"})


def _build_backfill_queries(
    *,
    target_model: str,
    scope: str,
    days: int | None,
    limit: int | None,
) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    saved_read_cond = (
        "(a.status IN ('saved', 'read') OR EXISTS ("
        "SELECT 1 FROM user_article_state uas "
        "WHERE uas.article_id = a.id AND (uas.state = 'done' OR uas.starred = TRUE)"
        "))"
    )
    params: dict[str, Any] = {"embedding_model": target_model}
    if scope == "saved_read":
        scope_cond = saved_read_cond
    elif scope == "recent":
        params["days"] = 7 if days is None else days
        scope_cond = (
            "a.status != 'archived' AND a.discovered_at >= NOW() - INTERVAL '1 day' * %(days)s"
        )
    elif scope == "eligible" and days is not None:
        params["days"] = days
        scope_cond = (
            f"({saved_read_cond} OR ("
            "a.status != 'archived' AND a.discovered_at >= NOW() - INTERVAL '1 day' * %(days)s"
            "))"
        )
    else:
        scope_cond = f"({saved_read_cond} OR a.status != 'archived')"

    emb_join, missing_cond = _versioned_left_join(uses_legacy_embedding_column(target_model))
    select_sql = f"""
        SELECT a.id, a.title, a.summary, a.reason, a.tags
        FROM articles a
        {emb_join}
        WHERE {scope_cond}
          AND {missing_cond}
        ORDER BY
          CASE WHEN {saved_read_cond} THEN 0 ELSE 1 END,
          a.discovered_at DESC,
          a.id DESC
    """
    count_sql = f"""
        SELECT COUNT(*) AS remaining
        FROM articles a
        {emb_join}
        WHERE {scope_cond}
          AND {missing_cond}
    """
    query_params = dict(params)
    if limit is not None:
        select_sql += " LIMIT %(limit)s"
        query_params["limit"] = limit
    return select_sql, count_sql, query_params, params


def backfill_embeddings(
    db_path: Any = None,
    *,
    model: str | None = None,
    scope: str = "eligible",
    limit: int | None = None,
    days: int | None = None,
    sleep_seconds: float = 0.0,
    database_url: str | None = None,
) -> dict[str, Any]:
    """Idempotently backfill versioned article embeddings for a concrete *model*.

    Prioritizes saved/read articles (including multi-user starred/done rows)
    first, then most recently discovered non-archived articles. Stops cleanly
    on :class:`EmbeddingUnavailableError` (e.g. 429 quota exhaustion) so runs
    can be resumed later without losing partial progress or touching the legacy
    ``articles.embedding_vec`` column when *model* is non-legacy.
    """
    from news_dashboard.db import connect, init_db

    if scope not in _BACKFILL_SCOPES:
        msg = f"Invalid backfill scope {scope!r}; expected one of {sorted(_BACKFILL_SCOPES)}"
        raise ValueError(msg)

    target_model = active_embedding_model(model)
    init_db(db_path, database_url=database_url)
    select_sql, count_sql, query_params, params = _build_backfill_queries(
        target_model=target_model, scope=scope, days=days, limit=limit
    )

    with connect(db_path, database_url=database_url) as conn:
        rows = conn.execute(select_sql, query_params).fetchall()

    embedded = 0
    skipped_empty = 0
    failed = 0
    stopped_reason: str | None = None

    for row in rows:
        text = embedding_text(row["title"], row["summary"], row["reason"], row["tags"])
        if not text:
            skipped_empty += 1
            continue
        try:
            vector = _embed(text, model=target_model, operation="article-backfill")
            with connect(db_path, database_url=database_url) as conn:
                store_article_embedding(
                    conn, int(row["id"]), vector, model=target_model, overwrite=True
                )
            embedded += 1
            if sleep_seconds > 0:
                time.sleep(sleep_seconds)
        except EmbeddingUnavailableError:
            logger.warning(
                "Backfill for model %s paused due to provider rate limit after %d embedded",
                target_model,
                embedded,
            )
            stopped_reason = "rate_limited"
            break
        except Exception:
            failed += 1
            logger.warning(
                "Failed to backfill embedding for article %s (model=%s); continuing",
                row["id"],
                target_model,
                exc_info=True,
            )

    with connect(db_path, database_url=database_url) as conn:
        remaining_row = conn.execute(count_sql, params).fetchone()
    remaining = int(remaining_row["remaining"]) if remaining_row is not None else 0

    return {
        "model": target_model,
        "embedded": embedded,
        "skipped_empty": skipped_empty,
        "failed": failed,
        "remaining": remaining,
        "stopped_reason": stopped_reason,
    }


# ── Main Q&A entry-point ───────────────────────────────────────────────────


def _retrieve_ask_rows(
    conn: Any,
    *,
    query_vec: str,
    target_model: str,
    include_all: bool,
    user_id: int | None,
    retrieval_limit: int,
) -> list[Any]:
    legacy = uses_legacy_embedding_column(target_model)
    emb_join = (
        ""
        if legacy
        else (
            "JOIN article_embeddings ae ON ae.article_id = a.id AND ae.model = %(embedding_model)s"
        )
    )
    vec_col = "a.embedding_vec" if legacy else "ae.embedding_vec"
    non_null_cond = "AND a.embedding_vec IS NOT NULL" if legacy else ""
    params: dict[str, Any] = {
        "query_vec": query_vec,
        "top_k": retrieval_limit,
        "embedding_model": target_model,
    }
    if user_id is not None:
        params["user_id"] = user_id
        join_kind = "LEFT JOIN" if include_all else "JOIN"
        uas_join = (
            f"{join_kind} user_article_state uas "
            "ON uas.article_id = a.id AND uas.user_id = %(user_id)s"
        )
        state_filter = (
            "COALESCE(uas.state, 'today') != 'archived'"
            if include_all
            else "(uas.state = 'done' OR uas.starred = TRUE)"
        )
        sql = f"""
            SELECT a.id, a.title, a.url, a.summary,
              COUNT(*) OVER () AS eligible_count
            FROM articles a
            {emb_join}
            LEFT JOIN sources src ON src.slug = a.source_slug
            LEFT JOIN user_sources us_src
                ON us_src.user_id = %(user_id)s AND us_src.source_slug = a.source_slug
            {uas_join}
            WHERE {state_filter}
              {non_null_cond}
              AND (
                (src.owner_user_id IS NULL AND COALESCE(us_src.enabled, TRUE))
                OR src.owner_user_id = %(user_id)s
              )
            ORDER BY {vec_col} <=> %(query_vec)s::vector
            LIMIT %(top_k)s
        """
        return list(conn.execute(sql, params).fetchall())
    status_filter = "a.status != 'archived'" if include_all else "a.status IN ('saved', 'read')"
    return list(
        conn.execute(
            f"SELECT a.id, a.title, a.url, a.summary, COUNT(*) OVER () AS eligible_count "
            f"FROM articles a {emb_join} "
            f"WHERE {status_filter} {non_null_cond} "
            f"ORDER BY {vec_col} <=> %(query_vec)s::vector LIMIT %(top_k)s",
            params,
        ).fetchall()
    )


def _ask_impl(
    query: str,
    db_path: Any = None,
    *,
    include_all: bool = False,
    user_id: int | None = None,
    session_id: str | None = None,
    execution_policy: AskExecutionPolicy | None = None,
    embedding_model: str | None = None,
) -> dict[str, Any]:
    """Answer *query* using RAG over saved/read articles.

    Args:
        include_all: When True, includes all non-archived articles instead of
            only Starred (saved) + Done (read) articles.
        user_id: Authenticated user; scopes retrieval to articles visible to this
            user via user_article_state and user_sources. Also attached to Langfuse trace.

    Returns:
        {
          "answer": str,
          "sources": [{"id": int, "title": str, "url": str}, ...]
        }
    """
    from news_dashboard.db import connect, init_db

    target_model = active_embedding_model(embedding_model)

    # 1. Backfill embeddings for any eligible articles not yet embedded
    backfill_limit = execution_policy.backfill_limit if execution_policy is not None else None
    provider_timeout = (
        execution_policy.provider_timeout_seconds if execution_policy is not None else None
    )
    retrieval_limit = execution_policy.retrieval_limit if execution_policy is not None else TOP_K
    backfill_extra: dict[str, Any] = {}
    if embedding_model is not None:
        backfill_extra["model"] = target_model
    if execution_policy is None:
        embed_all_eligible(db_path, include_all=include_all, user_id=user_id, **backfill_extra)
    else:
        embed_all_eligible(
            db_path,
            include_all=include_all,
            user_id=user_id,
            max_articles=backfill_limit,
            provider_timeout_seconds=provider_timeout,
            trace_content=execution_policy.trace_content,
            **backfill_extra,
        )

    # 2. Embed the user's question, then let Postgres rank + return the top-k
    #    nearest articles in one query via the pgvector `<=>` cosine-distance
    #    operator (scoped strictly to the active embedding model), with a
    #    COUNT(*) in the same round trip for the MIN_ARTICLES check.
    embed_extra: dict[str, Any] = {}
    if embedding_model is not None:
        embed_extra["model"] = target_model
    query_embedding = (
        _embed(query, **embed_extra)
        if execution_policy is None
        else _embed(
            query,
            timeout_seconds=provider_timeout,
            trace_content=execution_policy.trace_content,
            **embed_extra,
        )
    )
    query_vec = vector_literal(query_embedding)
    init_db(db_path)
    with connect(db_path) as conn:
        rows = _retrieve_ask_rows(
            conn,
            query_vec=query_vec,
            target_model=target_model,
            include_all=include_all,
            user_id=user_id,
            retrieval_limit=retrieval_limit,
        )

    eligible_count = rows[0]["eligible_count"] if rows else 0
    if eligible_count < MIN_ARTICLES:
        return {
            "answer": (
                f"Not enough articles yet — I need at least {MIN_ARTICLES} saved or read "
                f"articles to answer questions. You currently have {eligible_count}."
            ),
            "sources": [],
            "trace_id": None,
        }

    # 3. Build context for the prompt (rows already top-k, nearest first)
    context_blocks = []
    for i, row in enumerate(rows, 1):
        context_blocks.append(
            f"[{i}] Title: {row['title']}\nURL: {row['url']}\nSummary: {row['summary']}"
        )
    context_text = "\n\n".join(context_blocks)
    graph_context = graph_context_for_articles([int(row["id"]) for row in rows])
    graph_context_text = _format_graph_context(graph_context)

    from news_dashboard.ai_client import get_prompt
    from news_dashboard.ai_memory.service import format_memories_for_prompt

    prompt = get_prompt("ask-system", fallback=ASK_SYSTEM_PROMPT)
    memory_text = format_memories_for_prompt(user_id)
    memory_block = f"{memory_text}\n\n" if memory_text else ""
    graph_block = f"\n\n{graph_context_text}" if graph_context_text else ""
    user_prompt = f"{memory_block}Articles:\n\n{context_text}{graph_block}\n\nQuestion: {query}"

    answer_text, trace_id = _generate_answer(
        query=query,
        include_all=include_all,
        user_id=user_id,
        session_id=session_id,
        prompt=prompt,
        user_prompt=user_prompt,
        execution_policy=execution_policy,
    )

    # 7. Return answer + source list (top-k order)
    sources = [{"id": row["id"], "title": row["title"], "url": row["url"]} for row in rows]
    result: dict[str, Any] = {
        "answer": answer_text,
        "sources": sources,
        "trace_id": trace_id,
    }
    if graph_context is not None:
        result["graph_context"] = graph_context
    return result


def ask(
    query: str,
    db_path: Any = None,
    *,
    include_all: bool = False,
    user_id: int | None = None,
    session_id: str | None = None,
    execution_policy: AskExecutionPolicy | None = None,
    embedding_model: str | None = None,
) -> dict[str, Any]:
    """Answer a question over the caller's authorized article corpus."""
    from news_dashboard.ai_client import langfuse_enabled

    if execution_policy is None or execution_policy.trace_content or not langfuse_enabled():
        return _ask_impl(
            query,
            db_path,
            include_all=include_all,
            user_id=user_id,
            session_id=session_id,
            execution_policy=execution_policy,
            embedding_model=embedding_model,
        )

    from langfuse import propagate_attributes

    from news_dashboard.ai_client import _client

    corpus = "all_visible" if include_all else "saved_and_read"
    failure: BaseException | None = None
    failure_traceback = None
    result: dict[str, Any] | None = None
    with (
        propagate_attributes(
            user_id=str(user_id) if user_id is not None else None,
            tags=["ask-ai", "mcp"],
            metadata={"surface": execution_policy.trace_surface, "corpus": corpus},
            trace_name="ask-news",
        ),
        _client().start_as_current_observation(
            name="ask-ai",
            as_type="chain",
            input={
                "question_chars": len(query),
                "corpus": corpus,
                "retrieval_limit": execution_policy.retrieval_limit,
            },
        ) as root,
    ):
        try:
            result = _ask_impl(
                query,
                db_path,
                include_all=include_all,
                user_id=user_id,
                session_id=session_id,
                execution_policy=execution_policy,
                embedding_model=embedding_model,
            )
        except BaseException as exc:
            failure = exc
            failure_traceback = exc.__traceback__
            root.update(
                output={"status": "error"},
                level="ERROR",
                status_message="ask failed",
            )
        else:
            if result.get("trace_id") is None:
                result["trace_id"] = _client().get_current_trace_id()
            root.update(
                output={
                    "answer_chars": len(str(result.get("answer", ""))),
                    "source_count": len(result.get("sources", [])),
                    "status": "ok",
                }
            )
    if failure is not None:
        raise failure.with_traceback(failure_traceback)
    if result is None:
        message = "Ask returned no result"
        raise RuntimeError(message)
    return result
